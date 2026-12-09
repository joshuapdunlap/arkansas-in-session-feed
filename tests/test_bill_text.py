import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from scripts.bill_text import compare_body
from scripts.refresh_legislation import enrich_bill_text, parse_versions


class BillTextTest(unittest.TestCase):
    def test_additions_removals_and_replacements_ignore_pdf_line_wrap(self):
        self.assertEqual(compare_body('one\n two', 'one two'), [])
        self.assertEqual(compare_body('a b c', 'a b new c'), [{'context': 'a b', 'before': '', 'after': 'new'}])
        self.assertEqual(compare_body('a b c', 'a c'), [{'context': 'a', 'before': 'b', 'after': ''}])
        self.assertEqual(compare_body('a b c', 'a fixed c'), [{'context': 'a', 'before': 'b', 'after': 'fixed'}])
        self.assertIsNone(compare_body('', 'a c'))

    def test_new_bill_receives_an_automatic_summary_without_an_app_change(self):
        url = 'https://arkleg.state.ar.us/Home/FTPDocument?path=/Bills/2027R/Public/HB1999.pdf'
        bill = {'number': 'HB1999', 'textUrl': url, 'actions': [{'action': 'Filed'}]}
        request = SimpleNamespace(get=Mock(return_value=b'pdf'))
        with patch('scripts.refresh_legislation.read_bill_pdf', return_value=(
            'AN ACT TO CREATE A CREDIT; TO SET AN EFFECTIVE DATE; AND FOR OTHER PURPOSES.', 'wording', False,
        )):
            enrich_bill_text(bill, request, {}, None)
        self.assertEqual(bill['filedBrief'], {
            'kind': 'official-purpose', 'textUrl': url,
            'summary': ['AN ACT TO CREATE A CREDIT', 'TO SET AN EFFECTIVE DATE'],
        })
        request.get.assert_called_once_with(url)

    def test_version_index_rejects_missing_intermediate_versions(self):
        html = '''<h1>HB1999 Previous Versions</h1>
          <span class="siteBienniumSessionName redText">Regular Session, 2027</span>
          <a href="/Home/FTPDocument?path=/Bills/2027R/Public/HB1999/HB1999-O.pdf">HB1999 Original</a>
          <a href="/Home/FTPDocument?path=/Bills/2027R/Public/HB1999/HB1999-2.pdf">HB1999 V2</a>'''
        versions = parse_versions(html, 'HB1999', '2027R', 'Regular Session, 2027')
        self.assertEqual([version['label'] for version in versions], ['As filed', 'Version 2'])
        with self.assertRaisesRegex(ValueError, 'complete series'):
            parse_versions(html.replace('HB1999 V2', 'HB1999 V3'), 'HB1999', '2027R', 'Regular Session, 2027')
