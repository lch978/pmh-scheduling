"""Read a monthly call list into workspace surgeon IDs without saving the file."""
import datetime as dt
from collections import defaultdict
from io import StringIO
from pathlib import Path
from zipfile import ZipFile

from scheduling_rules import LEVELS


class ImportProblem(ValueError):
    """An actionable error safe to show to the administrator."""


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


def _pdf_rows(stream):
    import pdfplumber

    with pdfplumber.open(stream) as pdf:
        if len(pdf.pages) > 12:
            raise ImportProblem('Upload only the call list pages for one month.')
        anchors = None
        for page in pdf.pages:
            if not page.chars:
                raise ImportProblem('Use a PDF with selectable text or an Excel workbook. Scanned pages cannot be read.')
            if len(page.chars) > 30000 or len(page.edges) > 5000:
                raise ImportProblem('This PDF is too complex. Try exporting the call list as Excel.')
            # Prefer cell borders when available. This preserves blank duties and wrapped names.
            tables = [table for table in page.extract_tables() if any(_is_header(row) for row in table)]
            if tables:
                for table in tables:
                    yield from table
                anchors = None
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


def _parse(rows, year, month, surgeons):
    people = defaultdict(list)
    for surgeon in surgeons:
        people[_text(surgeon['name']).casefold()].append(surgeon['id'])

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
            if name in ('', '-', '--', '---', '—', '–'):
                continue
            matches = people.get(name.casefold(), [])
            if len(matches) != 1:
                reason = 'Ambiguous' if matches else 'Unknown'
                raise ImportProblem(f'{reason} surgeon “{name[:80]}” on {day} at {level}. Check the surgeon list.')
            assignments[level] = matches[0]
            count += 1
        schedule[day.isoformat()] = assignments
    if not columns:
        raise ImportProblem('Include a Date column and call level headings on the Call Schedule or first sheet.')
    if not count:
        raise ImportProblem('No assignments found. Enter surgeon names under the call levels.')
    return schedule, count, [level for level in LEVELS if level not in columns]


def read_call_list(upload, year, month, surgeons):
    extension = Path(upload.filename or '').suffix.lower() if upload else ''
    if extension not in ('.xlsx', '.xls', '.pdf'):
        raise ImportProblem('Choose a PDF, XLSX or XLS call list.')
    rows = _pdf_rows(upload.stream) if extension == '.pdf' else _excel_rows(upload.stream, extension)
    try:
        return _parse(rows, year, month, surgeons)
    except ImportProblem:
        raise
    except Exception:
        # Parser diagnostics can contain file contents and implementation details.
        raise ImportProblem('Cannot read this file. Check its format and remove any password protection.') from None
    finally:
        rows.close()
