import unittest
from datetime import date, datetime, timezone
from unittest.mock import patch

from scripts import refresh_legislation as importer


START = date(2026, 12, 4)
END = date(2026, 12, 17)
SOURCE = importer.ARKLEG + '/Calendars/Meetings'
STAMP = datetime(2026, 12, 4, 22, tzinfo=timezone.utc)

PAGE = '''
<span class="siteBienniumSessionName">96th General Assembly - Regular Session, 2027</span>
<h1>Meetings and Events</h1>
<input id="meetingStartDate" value="2026-12-04">
<input id="meetingEndDate" value="2026-12-17">
<a id="meetingsAnchor"></a>
'''

GRID = '''
<div id="meetingBodyWrapper" role="grid" aria-rowcount="5">
  <div role="row" aria-rowindex="1"><div><div role="columnheader">Time</div>
    <div role="columnheader">Committee &amp; Room</div><div role="columnheader">Resources</div></div></div>
  <div role="row" aria-rowindex="2"><div role="gridcell">Friday, December 11, 2026</div></div>
  <div role="row" aria-rowindex="3">
    <div role="gridcell"><b>11:00 AM</b></div>
    <div role="gridcell"><b><a href="/Calendars/MeetingRoster?id=58203430">PUBLIC HEALTH</a></b><br>Room A</div>
    <div role="gridcell">
      <a id="calendarAgenda58203430" href="/Home/FTPDocument?path=%2Fmeeting.pdf">Agenda</a>
      <a href="/Calendars/AddToCalendar?id=58203430">Cal</a>
    </div>
  </div>
  <div role="row" aria-rowindex="5">
    <div role="gridcell"><b>Meeting Cancelled<dialog>Calendar confirmation</dialog></b></div>
    <div role="gridcell"><b>OTHER COMMITTEE</b><br></div>
    <div role="gridcell"></div>
  </div>
</div>
'''


class CalendarTests(unittest.TestCase):
    def test_valid_calendar_reads_titles_rooms_cancellation_and_only_official_agendas(self):
        meetings = importer.parse_calendar(PAGE + GRID, START, END)
        self.assertEqual([meeting['title'] for meeting in meetings], ['PUBLIC HEALTH', 'OTHER COMMITTEE'])
        self.assertEqual(meetings[0]['time'], '11:00 AM')
        self.assertEqual(meetings[0]['location'], 'Room A')
        self.assertEqual(meetings[0]['date'], '2026-12-11')
        self.assertEqual(meetings[0]['agendaUrl'], importer.ARKLEG + '/Home/FTPDocument?path=%2Fmeeting.pdf')
        self.assertIn('meetingStartDate=2026-12-11', meetings[0]['recordUrl'])
        self.assertEqual(meetings[1]['time'], 'Meeting Cancelled')
        self.assertIsNone(meetings[1]['location'])
        self.assertIsNone(meetings[1]['agendaUrl'])
        non_official = GRID.replace('/Home/FTPDocument?path=%2Fmeeting.pdf', 'https://example.org/agenda.pdf')
        self.assertIsNone(importer.parse_calendar(PAGE + non_official, START, END)[0]['agendaUrl'])

    def test_empty_calendar_is_distinct_from_an_unverified_response(self):
        no_events = '<p class="errormessage">No events found from 12/4/2026 to 12/17/2026.</p>'
        self.assertEqual(importer.parse_calendar(PAGE + no_events, START, END), [])
        for page in (PAGE, PAGE + GRID.replace('aria-rowcount="5"', 'aria-rowcount="6"'),
                     PAGE.replace('2026-12-17', '2026-12-20') + GRID,
                     PAGE.replace('Regular Session, 2027', 'Regular Session, 2025') + GRID):
            with self.subTest(page=page[:70]), self.assertRaises(ValueError):
                importer.parse_calendar(page, START, END)

    def test_calendar_failure_keeps_prior_calendar_and_lets_bill_refresh_continue(self):
        prior = {'checkedAt': '2026-12-03T22:00:00Z', 'meetings': []}
        request = importer.OfficialRequests()
        with patch.object(request, 'get', side_effect=ValueError('HTTP 429')), self.assertLogs(level='WARNING') as logs:
            fields = importer.calendar_fields(request, prior, STAMP)
        self.assertEqual(fields, {'calendar': prior, 'calendarRefreshFailed': True})
        self.assertIn('HTTP 429', logs.output[0])


if __name__ == '__main__':
    unittest.main()
