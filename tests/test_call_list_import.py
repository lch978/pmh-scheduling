"""Synthetic files only. No database or external PDF generator required."""
from io import BytesIO
import unittest
from unittest.mock import Mock, patch

from openpyxl import Workbook
from werkzeug.datastructures import FileStorage

from call_list_import import ImportProblem, read_call_list


SURGEONS = [{'name': 'Primary One', 'id': 8}, {'name': 'Supervised Two', 'id': 9}]


def excel(*rows):
    book = Workbook()
    book.create_sheet('Call Schedule')
    for row in rows:
        book['Call Schedule'].append(row)
    stream = BytesIO()
    book.save(stream)
    stream.seek(0)
    return FileStorage(stream, filename='list.XLSX')


class CallListImportTests(unittest.TestCase):
    def test_reordered_partial_columns_and_repeated_headers(self):
        header = ['Date', '2a', '1A']
        file = excel(['February'], header, [2, 'Supervised Two'], header, ['01/02/2027', '-', 'Primary One'])
        rows, count, missing = read_call_list(file, 2027, 2, SURGEONS)
        self.assertEqual(rows, {'2027-02-01': {'1A': 8}, '2027-02-02': {'2A': 9}})
        self.assertEqual(count, 2)
        self.assertEqual(missing, ['1B', 'Urology', '2B', '3', '4'])

    def test_invalid_rows_are_not_silently_dropped(self):
        header = ['Date', '1A']
        valid = [1, 'Primary One']
        for error, rows in [
            ('Date column', [['Surgeon', 'Calls'], valid]),
            ('Duplicate column', [['Date', '1A', '1a'], valid]),
            ('Unexpected column', [['Date', '1A', '1C'], valid]),
            ('without a column heading', [header, [1, 'Primary One', 'Supervised Two']]),
            ('No assignments', [header, [2, '']]),
            ('outside', [header, valid, ['2027-03-01', 'Primary One']]),
            ('date in row', [header, valid, [29, 'Primary One']]),
            ('twice', [header, valid, ['2027-02-01', 'Primary One']]),
            ('Unknown surgeon', [header, valid, [2, 'Unknown']]),
            ('formula', [header, valid, [2, '=B2']]),
        ]:
            with self.subTest(error=error), self.assertRaisesRegex(ImportProblem, error):
                read_call_list(excel(*rows), 2027, 2, SURGEONS)
        with self.assertRaisesRegex(ImportProblem, 'Ambiguous'):
            read_call_list(excel(header, valid), 2027, 2, SURGEONS + [{'name': 'primary one', 'id': 10}])

    @patch('pdfplumber.open')
    def test_pdf_preserves_empty_columns_and_multi_word_names(self, pdf):
        page = Mock()
        pdf.return_value.__enter__.return_value.pages = [page]
        page.chars = ['text']
        page.edges = []
        page.extract_tables.return_value = []
        def word(text, x, top):
            return dict(text=text, x0=x, x1=x+len(text)*5, top=top, height=10)
        page.extract_words.return_value = [
            word('Date', 10, 20), word('1A', 110, 20), word('1B', 210, 20),
            word('2A', 310, 20), word('2B', 410, 20),
            word('2027-02-01', 10, 50), word('Primary', 110, 50), word('One', 148, 50),
            word('Supervised', 310, 50), word('Two', 363, 50)]
        upload = FileStorage(BytesIO(), filename='list.pdf')
        rows, _, _ = read_call_list(upload, 2027, 2, SURGEONS)
        self.assertEqual(rows, {'2027-02-01': {'1A': 8, '2A': 9}})
        page.chars = []
        with self.assertRaisesRegex(ImportProblem, 'selectable text'):
            read_call_list(upload, 2027, 2, SURGEONS)
