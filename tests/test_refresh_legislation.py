import unittest
from io import BytesIO
from pathlib import Path
from ssl import SSLCertVerificationError, SSLEOFError
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.error import HTTPError, URLError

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

    def test_transient_tls_eof_retries_the_same_request_and_caches_the_response(self):
        url = refresh_legislation.MEMBERS_URL
        response = BytesIO(b'official member directory')
        response.url = url
        response.headers = {'ETag': '"verified"'}
        aborted = URLError(SSLEOFError(8, 'unexpected EOF while reading'))
        with TemporaryDirectory() as directory, patch.object(
            refresh_legislation, 'CACHE', Path(directory),
        ), patch.object(
            refresh_legislation, 'urlopen', side_effect=[aborted, response],
        ) as fetch, patch.object(refresh_legislation.time, 'sleep') as sleep, self.assertLogs(level='WARNING') as logs:
            self.assertEqual(refresh_legislation.OfficialRequests().get(url), b'official member directory')
            self.assertEqual(fetch.call_count, 2)
            for request_call in fetch.call_args_list:
                self.assertEqual(request_call.args[0].full_url, url)
                self.assertEqual(request_call.kwargs, {'timeout': 20})
            self.assertEqual(len(list(Path(directory).glob('*.json'))), 1)
            sleep.assert_any_call(2)
            self.assertIn('Retrying in 2s', logs.output[0])

    def test_exhausted_connection_retries_keep_the_published_snapshot(self):
        with TemporaryDirectory() as directory:
            output = Path(directory) / '2027R.json'
            previous = '{"bills":[{"number":"SB3"}]}\n'
            output.write_text(previous, encoding='utf-8')
            with patch.object(refresh_legislation, 'OUTPUT', output), patch.object(
                refresh_legislation, 'CACHE', Path(directory) / 'cache',
            ), patch.object(
                refresh_legislation, 'urlopen', side_effect=TimeoutError('timed out'),
            ) as fetch, patch.object(refresh_legislation.time, 'sleep') as sleep, self.assertLogs(level='WARNING') as logs:
                with self.assertRaisesRegex(ValueError, 'timed out'):
                    refresh_legislation.refresh()
                self.assertEqual(fetch.call_count, 3)
                sleep.assert_any_call(2)
                sleep.assert_any_call(5)
                self.assertEqual(len(logs.output), 2)
            self.assertEqual(output.read_text(encoding='utf-8'), previous)
            self.assertFalse((Path(directory) / 'cache').exists())

    def test_access_denials_rate_limits_and_certificate_errors_are_not_retried(self):
        url = refresh_legislation.MEMBERS_URL
        errors = [
            (HTTPError(url, 403, 'Forbidden', {}, None), 'HTTP 403'),
            (HTTPError(url, 429, 'Too Many Requests', {'Retry-After': '60'}, None), 'Retry-After: 60'),
            (URLError(SSLCertVerificationError(1, 'certificate verify failed')), 'certificate verify failed'),
        ]
        with TemporaryDirectory() as directory, patch.object(
            refresh_legislation, 'CACHE', Path(directory),
        ), patch.object(refresh_legislation.time, 'sleep'):
            for error, message in errors:
                with self.subTest(message=message), patch.object(
                    refresh_legislation, 'urlopen', side_effect=error,
                ) as fetch:
                    with self.assertRaisesRegex(ValueError, message):
                        refresh_legislation.OfficialRequests().get(url)
                    fetch.assert_called_once()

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
