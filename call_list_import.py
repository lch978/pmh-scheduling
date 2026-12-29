"""Read a monthly call list into workspace surgeon IDs without saving the file."""
import datetime as dt
from collections import defaultdict
from io import StringIO
from pathlib import Path
import re
from zipfile import ZipFile

from scheduling_rules import LEVELS


class ImportProblem(ValueError):
    """An actionable error safe to show to the administrator."""


class ImportChoices(ImportProblem):
    def __init__(self, message, **choices):
        super().__init__(message)
        self.choices = choices


# The legacy call list has a weekday column and an unlabeled day number.
_SPLIT_HEADER = ('', '', '1A(9-5)', '1B(9-5)', '1A(5-9)', '1B(5-9)', '2A', '2B', '3', '4')
_MONTHS = ('jan', 'feb', 'mar', 'apr', 'may', 'jun', 'jul', 'aug', 'sep', 'oct', 'nov', 'dec')
_EMPTY = ('', '-', '--', '---', '—', '–')


def _split_header(row):
    labels = tuple(_text(cell).upper().replace(' ', '') for cell in row)
    # Some files print the overnight 1B heading with a mistyped opening bracket.
    return tuple('1B(5-9)' if label == '1B95-9)' else label for label in labels) == _SPLIT_HEADER


def _split_rows(table, title, year, month, shift):
    match = re.search(r'\b([a-z]{3,9})\s+(20[0-9]{2})\s+call\s+list\b', title, re.I)
    if not match or match[1][:3].lower() not in _MONTHS:
        raise ImportProblem('Include a month and year in the PDF title, such as Jan 2027 Call List.')
    if (int(match[2]), _MONTHS.index(match[1][:3].lower()) + 1) != (year, month):
        raise ImportProblem(f'This call list is for {match[1]} {match[2]}. Open that month before importing.')
    if shift not in ('day', 'night'):
        raise ImportChoices('Choose which 1A and 1B shifts to import.', needs_shift=True)
    start = 2 if shift == 'day' else 4
    yield ['Date', '1A', '1B', 'Urology', '2A', '2B', '3', '4']
    for row in table[1:]:
        primary, backup = row[start:start+2]
        yield [row[1], primary, backup, backup, *row[6:]]


def _text(value):
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    return ' '.join(str(value if value is not None else '').split())


def _excel_rows(stream, extension):
    # Workbooks from the scheduler include unrelated statistics and requests tabs.
    if extension == '.xls':
        import xlrd
        with xlrd.open_workbook(file_contents=stream.read(), on_demand=True, logfile=StringIO()) as book:
            sheet = (book.sheet_by_name('Call Schedule') if 'Call Schedule' in book.sheet_names()
                     else book.sheet_by_index(0))
            if sheet.nrows > 500 or sheet.ncols > 100:
                raise ImportProblem('Upload a single month of calls in a smaller worksheet.')
            for i in range(sheet.nrows):
                yield [xlrd.xldate_as_datetime(c.value, book.datemode)
                       if c.ctype == xlrd.XL_CELL_DATE else c.value for c in sheet.row(i)]
        return

    from openpyxl import load_workbook
    with ZipFile(stream) as archive:
        if sum(item.file_size for item in archive.infolist()) > 20 * 1024 * 1024:
            raise ImportProblem('The workbook expands to over 20 MB. Copy the call list into a new file.')
    book = load_workbook(stream, read_only=True, keep_links=False)
    try:
        sheet = book['Call Schedule'] if 'Call Schedule' in book else book.worksheets[0]
        if (sheet.max_row or 0) > 500 or (sheet.max_column or 0) > 100:
            raise ImportProblem('Upload a single month of calls in a smaller worksheet.')
        for i, row in enumerate(sheet.rows):
            if i >= 500 or len(row) > 100:
                raise ImportProblem('Upload a single month of calls in a smaller worksheet.')
            if any(cell.data_type in ('f', 'e') for cell in row):
                raise ImportProblem(f'Excel row {i + 1} contains a formula or error. Paste values before importing.')
            yield [cell.value for cell in row]
    finally:
        book.close()


def _is_header(row):
    labels = {_text(value).upper() for value in row}
    return 'DATE' in labels and any(level.upper() in labels for level in LEVELS)


def _pdf_rows(stream, year, month, shift):
    import pdfplumber

    with pdfplumber.open(stream) as pdf:
        if len(pdf.pages) > 12:
            raise ImportProblem('Upload only the call list pages for one month.')
        anchors = None
        for page in pdf.pages:
            if not page.chars:
                raise ImportProblem('Use a PDF with selectable text or an Excel workbook. Scanned pages cannot be read.')
            if len(page.chars) > 30000 or len(page.edges) > 8000:
                raise ImportProblem('This PDF is too complex. Try exporting the call list as Excel.')
            # Prefer cell borders when available. This preserves blank duties and wrapped names.
            tables = [table for table in page.extract_tables() if any(_is_header(row) for row in table)]
            if tables:
                for table in tables:
                    yield from table
                anchors = None
                continue

            if re.search(r'1A\s*\(9-5\)', page.extract_text() or '', re.I):
                # Merge the doubled borders in the split-shift call list.
                for table in page.find_tables({'snap_tolerance': 6}):
                    rows = table.extract()
                    if rows and _split_header(rows[0]):
                        title = page.crop((0, 0, page.width, table.bbox[1])).extract_text() or ''
                        yield from _split_rows(rows, title, year, month, shift)
                        break
                else:
                    raise ImportProblem('Could not read the split-shift table. Check its column headings.')
                continue

            # Borderless lists need horizontal positions. Never shift later names
            # left across an empty duty by splitting the line on whitespace.
            lines = []
            for word in sorted(page.extract_words(), key=lambda w: w['top']):
                if not lines or word['top'] - lines[-1][0]['top'] > 3:
                    lines.append([])
                lines[-1].append(word)
            if any(_is_header([w['text'] for w in line]) for line in lines):
                anchors = None  # Skip page titles before a repeated header.
            elif anchors is None:
                raise ImportProblem(f'No call list header on PDF page {page.page_number}. Include Date and the call levels.')
            for line in lines:
                line.sort(key=lambda w: w['x0'])
                words = [w['text'] for w in line]
                if _is_header(words):
                    anchors = [(word['x0'] + word['x1']) / 2 for word in line]
                    yield words
                elif anchors:
                    row = [''] * len(anchors)
                    # Keep words in a multi-part name together even when the
                    # last word extends past the midpoint between two headings.
                    phrases = []
                    for word in line:
                        if not phrases or word['x0'] - phrases[-1][-1]['x1'] > word['height'] * 0.5:
                            phrases.append([])
                        phrases[-1].append(word)
                    for phrase in phrases:
                        center = (phrase[0]['x0'] + phrase[-1]['x1']) / 2
                        index = min(range(len(anchors)), key=lambda i: abs(anchors[i] - center))
                        row[index] += ' ' + ' '.join(word['text'] for word in phrase)
                    yield row


def _date(value, year, month):
    if isinstance(value, dt.datetime):
        return value.date()
    if isinstance(value, dt.date):
        return value
    text = _text(value)
    if text.isdecimal() and len(text) <= 2:
        return dt.date(year, month, int(text))
    for fmt in ('%Y-%m-%d', '%Y/%m/%d', '%d/%m/%Y', '%d-%m-%Y', '%d %b %Y', '%d-%b-%Y'):
        try:
            return dt.datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    raise ValueError


def _parse(rows, year, month, surgeons, name_matches):
    people = defaultdict(list)
    for surgeon in surgeons:
        people[_text(surgeon['name']).casefold()].append(surgeon['id'])

    valid_ids = {str(surgeon["id"]): surgeon["id"] for surgeon in surgeons}
    unresolved = {}
    schedule = {}
    columns = {}
    labeled = set()
    count = 0
    labels = {name.upper(): name for name in ('Date', *LEVELS)}
    for number, row in enumerate(rows, 1):
        if _is_header(row):
            header = {}
            labeled = {i for i, cell in enumerate(row) if _text(cell)}
            for i, cell in enumerate(row):
                key = _text(cell).upper()
                if key in ('', 'DAY', 'WEEKDAY', 'NOTES', 'REMARKS'):
                    continue
                if key not in labels:
                    raise ImportProblem(f'Unexpected column “{key[:40]}”. Use the Excel template headings.')
                if labels[key] in header:
                    raise ImportProblem(f'Duplicate column “{key}”.')
                header[labels[key]] = i
            if columns and header.keys() != columns.keys():
                raise ImportProblem('The call list headings changed. Use the same columns throughout.')
            columns = header
            continue
        if not columns or not any(_text(v) for v in row):
            continue
        if any(i not in labeled and _text(v) for i, v in enumerate(row)):
            raise ImportProblem(f'Row {number} contains data without a column heading. Check the call levels.')
        try:
            day = _date(row[columns['Date']], year, month)
        except (IndexError, ValueError):
            raise ImportProblem(f'Check the date in row {number}. Use YYYY-MM-DD or a day number.') from None
        if (day.year, day.month) != (year, month):
            raise ImportProblem(f'{day} is outside {year}-{month:02d}. Open the matching month first.')
        if day.isoformat() in schedule:
            raise ImportProblem(f'{day} appears twice. Keep one row per date.')
        assignments = {}
        for level in LEVELS:
            if level not in columns:
                continue
            index = columns[level]
            name = _text(row[index]) if index < len(row) else ''
            if name in _EMPTY:
                continue
            key = name.casefold()
            matches = people.get(key, [])
            if len(matches) == 1:
                assignments[level] = matches[0]
            else:
                chosen = valid_ids.get(str(name_matches.get(key)))
                if chosen is None:
                    unresolved.setdefault(key, {
                        'key': key, 'name': name, 'date': day.isoformat(), 'level': level,
                        'candidates': matches,
                    })
                    continue
                assignments[level] = chosen
            count += 1
        schedule[day.isoformat()] = assignments
    if not columns:
        raise ImportProblem('Include a Date column and call level headings on the Call Schedule or first sheet.')
    if unresolved:
        first = next(iter(unresolved.values()))
        reason = 'Ambiguous' if first['candidates'] else 'Unknown'
        raise ImportChoices(
            f'{reason} surgeon “{first["name"][:80]}” on {first["date"]} at {first["level"]}.',
            unmatched=list(unresolved.values()))
    if not count:
        raise ImportProblem('No assignments found. Enter surgeon names under the call levels.')
    return schedule, count, [level for level in LEVELS if level not in columns]


def read_call_list(upload, year, month, surgeons, *, shift=None, name_matches=None):
    extension = Path(upload.filename or '').suffix.lower() if upload else ''
    if extension not in ('.xlsx', '.xls', '.pdf'):
        raise ImportProblem('Choose a PDF, XLSX or XLS call list.')
    rows = _pdf_rows(upload.stream, year, month, shift) if extension == '.pdf' else _excel_rows(upload.stream, extension)
    try:
        return _parse(rows, year, month, surgeons, name_matches or {})
    except ImportProblem:
        raise
    except Exception:
        # Parser diagnostics can contain file contents and implementation details.
        raise ImportProblem('Cannot read this file. Check its format and remove any password protection.') from None
    finally:
        rows.close()
