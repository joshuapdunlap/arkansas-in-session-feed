import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from scripts import refresh_legislation
from scripts.refresh_legislation import inventory_from_export, parse_bill


class RefreshLegislationTests(unittest.TestCase):
    def test_catalog_supports_resolutions_and_filters_the_session(self):
        def row(chamber, measure_type, number, session):
            return '|'.join([chamber, measure_type, str(number), 'Official title']
                            + [''] * 13 + [session])

        export = '\r\n'.join([
            row('S', 'B', 3, '2027R'),
            row('H', 'CR', 1001, '2027R'),
            row('S', 'R', 2, '2025R'),
        ]).encode('utf-16')

        self.assertEqual(inventory_from_export(export), {'SB3', 'HCR1001'})

    def test_bill_uses_the_official_record_and_validates_history(self):
        def cells(values):
            return '<div role="row">' + ''.join(
                f'<div role="gridcell" aria-colindex="{index}">{value}</div>'
                for index, value in enumerate(values, 1)
            ) + '</div>'

        html = '<span class="siteBienniumSessionName">96th General Assembly - Regular Session, 2027</span>'
        html += '<h1>SB3 - Official title</h1><div role="grid">'
        html += cells(['Bill Number:', '<a href="/Home/FTPDocument?path=%2FBills%2F2027R%2FPublic%2FSB3.pdf">PDF</a> SB3'])
        html += cells(['Status:', 'Senate -- Referred'])
        html += cells(['Lead Sponsor:', '<a href="/Legislators/Detail?member=Simon">Simon</a>'])
        html += '</div><h3>Bill Status History</h3><div role="grid" aria-rowcount="3">'
        html += '<div role="row">' + ''.join(
            f'<div role="columnheader">{label}</div>' for label in ('Chamber', 'Date', 'Action', 'Vote')
        ) + '</div>'
        html += cells(['Senate', '11/16/2026&nbsp;3:20:51 PM', 'Filed', ''])
        html += cells(['Senate', '11/17/2026&nbsp;1:30:00 PM', 'Referred to the Committee on STATE AGENCIES - SENATE',
                       '<a href="/Bills/Votes?id=SB3">Senate Votes</a>'])
        html += '</div>'

        bill = parse_bill(html, 'SB3', {'simon': 'Brad Simon'})
        self.assertEqual(bill['leadSponsor'], 'Brad Simon')
        self.assertEqual(bill['title'], 'Official title')
        self.assertIsNone(bill['committee'])
        self.assertIsNone(bill['additionalSponsors'])
        self.assertEqual(bill['committeeReferrals'], ['STATE AGENCIES - SENATE'])
        self.assertEqual(bill['actions'][0]['date'], '2026-11-17')
        self.assertTrue(bill['actions'][0]['voteUrl'].endswith('/Bills/Votes?id=SB3'))
        self.assertIsNone(bill['actions'][1]['vote'])

        with self.assertRaisesRegex(ValueError, 'history'):
            parse_bill(html.replace('aria-rowcount="3"', 'aria-rowcount="4"'), 'SB3', {})
        with self.assertRaisesRegex(ValueError, 'identity'):
            parse_bill(html, 'SB4', {})
        with self.assertRaisesRegex(ValueError, 'session'):
            parse_bill(html.replace('Session, 2027', 'Session, 2025'), 'SB3', {})

    def test_refresh_does_not_replace_the_snapshot_after_a_source_failure(self):
        with TemporaryDirectory() as directory:
            output = Path(directory) / '2027R.json'
            prior = '{"bills":[{"number":"SB3"}]}\n'
            output.write_text(prior, encoding='utf-8')
            with patch.object(refresh_legislation, 'OUTPUT', output), patch.object(
                refresh_legislation.OfficialRequests, 'get', side_effect=ValueError('HTTP 429'),
            ):
                with self.assertRaisesRegex(ValueError, 'HTTP 429'):
                    refresh_legislation.refresh()
            self.assertEqual(output.read_text(encoding='utf-8'), prior)


if __name__ == '__main__':
    unittest.main()
