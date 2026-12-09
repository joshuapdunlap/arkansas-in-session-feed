"""Publish a complete ArkLeg-verified session snapshot for the app."""

import base64
import hashlib
import json
import logging
import re
import sys
import tempfile
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from pathlib import Path
from ssl import SSLEOFError
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlencode, urljoin, urlsplit
from urllib.request import Request, urlopen

if __package__:
    from .bill_text import compare_body, official_purposes, read_bill_pdf
else:
    from bill_text import compare_body, official_purposes, read_bill_pdf

ROOT = Path(__file__).resolve().parents[1]
SESSION = '2027R'
ARKLEG = 'https://arkleg.state.ar.us'
SESSION_QUERY = urlencode({'ddBienniumSession': '2027/2027R'})
INVENTORY_URL = ('https://webftp.blr.arkansas.gov/Home/FTPDocument?'
                 'path=SessionInformation%2FLegislativeMeasures.txt')
MEMBERS_URL = f'{ARKLEG}/Legislators/List?{SESSION_QUERY}'
SESSION_LABEL = '96th General Assembly - Regular Session, 2027'
OUTPUT = ROOT / 'public' / 'data' / f'{SESSION}.json'
CACHE = ROOT / '.expo' / 'arkleg-cache'
VOID_TAGS = frozenset('area base br col embed hr img input link meta param source track wbr'.split())


@dataclass
class Element:
    tag: str
    attrs: dict[str, str | None] = field(default_factory=dict)
    children: list['Element | str'] = field(default_factory=list)

    def descendants(self):
        for child in self.children:
            if isinstance(child, Element):
                yield child
                yield from child.descendants()

    def text(self, *, skip=()):
        def parts(element):
            for child in element.children:
                if isinstance(child, str):
                    yield child
                elif child.tag not in ('script', 'style') and child.tag not in skip:
                    yield from parts(child)

        return ' '.join(''.join(parts(self)).split())


class PageParser(HTMLParser):
    def __init__(self, html):
        super().__init__()
        self.root = Element('document')
        self.stack = [self.root]
        self.feed(html)
        self.close()

    def handle_starttag(self, tag, attrs):
        element = Element(tag, dict(attrs))
        self.stack[-1].children.append(element)
        if tag not in VOID_TAGS:
            self.stack.append(element)

    def handle_endtag(self, tag):
        for index in range(len(self.stack) - 1, 0, -1):
            if self.stack[index].tag == tag:
                del self.stack[index:]
                break

    def handle_data(self, data):
        self.stack[-1].children.append(data)


def inventory_from_export(raw):
    encoding = 'utf-16' if raw.startswith((b'\xff\xfe', b'\xfe\xff')) else 'utf-8-sig'
    measures = set()
    for line in raw.decode(encoding).splitlines():
        if not line.strip():
            continue
        columns = [column.strip() for column in line.split('|')]
        if len(columns) < 18:
            raise ValueError('Unexpected LegislativeMeasures.txt row format')
        if columns[-1] != SESSION:
            continue
        number = ''.join(columns[:3]).upper()
        if not re.fullmatch(r'[HS][A-Z]+[0-9]+', number):
            raise ValueError(f'Invalid official measure number: {number}')
        measures.add(number)
    if not measures:
        raise ValueError(f'The official export returned no measures for {SESSION}')
    return measures


def official_url(href):
    url = urljoin(ARKLEG, href)
    parsed = urlsplit(url)
    if parsed.scheme == 'https' and parsed.netloc in ('arkleg.state.ar.us', 'www.arkleg.state.ar.us'):
        return url
    return None


def links(element):
    if element is None:
        return
    for child in element.descendants():
        href = child.attrs.get('href')
        if child.tag == 'a' and href:
            url = official_url(href)
            if url:
                yield child, url


def member_key(url):
    parsed = urlsplit(url)
    if parsed.path.lower() == '/legislators/detail':
        member = parse_qs(parsed.query).get('member', [''])[0]
        return member.replace('+', ' ').casefold() or None
    return None


def member_directory(html):
    names = {}
    for anchor, url in links(PageParser(html).root):
        key = member_key(url)
        name = anchor.text()
        if key and name:
            names[key] = name
    if not names:
        raise ValueError('Could not verify ArkLeg legislator names')
    return names


def grid_cells(row, role='gridcell'):
    return [child for child in row.children
            if isinstance(child, Element) and child.attrs.get('role') == role]


def names_in(cell, members):
    if cell is None:
        return None
    names = [members.get(key, anchor.text()) for anchor, url in links(cell)
             if (key := member_key(url)) and anchor.text()]
    return ', '.join(dict.fromkeys(names)) or cell.text() or None


def published_datetime(text):
    for pattern in ('%m/%d/%Y %I:%M:%S %p', '%m/%d/%Y %I:%M %p', '%m/%d/%Y'):
        try:
            parsed = datetime.strptime(text, pattern)
        except ValueError:
            continue
        clock = text.split(' ', 1)[1] if ' ' in text else None
        return parsed, clock
    raise ValueError(f'Unrecognized official action date: {text}')


def parse_history(elements):
    for grid in elements:
        if grid.attrs.get('role') != 'grid':
            continue
        rows = [row for row in grid.descendants() if row.attrs.get('role') == 'row']
        if not rows or [cell.text() for cell in grid_cells(rows[0], 'columnheader')] != [
            'Chamber', 'Date', 'Action', 'Vote',
        ]:
            continue
        expected = grid.attrs.get('aria-rowcount')
        if expected is None or int(expected) != len(rows):
            raise ValueError('Incomplete official action history grid')

        actions = []
        for row in rows[1:]:
            cells = grid_cells(row)
            if len(cells) != 4:
                raise ValueError('Unexpected official action history row')
            chamber, stamp, action, vote = [cell.text() for cell in cells]
            when, clock = published_datetime(stamp)
            actions.append((when, {
                'chamber': chamber or None,
                'date': when.date().isoformat(),
                'time': clock,
                'action': action or None,
                'vote': vote or None,
                'voteUrl': next((url for _, url in links(cells[-1])), None),
            }))
        return [action for _, action in sorted(actions, key=lambda item: item[0], reverse=True)]
    if any('no history found' in element.text().lower() for element in elements if element.tag == 'p'):
        return []
    raise ValueError('Could not verify the official action history')


def parse_bill(html, number, members, *, session_label=SESSION_LABEL, session=SESSION):
    elements = list(PageParser(html).root.descendants())
    source_session = next((element.text() for element in elements
                           if 'siteBienniumSessionName' in (element.attrs.get('class') or '').split()), '')
    if source_session != session_label:
        raise ValueError(f'Official page session could not be verified for {number}')
    heading = next((element.text() for element in elements if element.tag == 'h1'), '')
    prefix = f'{number} - '
    if not heading.startswith(prefix) or not heading.removeprefix(prefix):
        raise ValueError(f'Official bill identity could not be verified for {number}')
    facts = {}
    for row in elements:
        if row.attrs.get('role') == 'row':
            cells = grid_cells(row)
            if len(cells) == 2:
                facts[cells[0].text().rstrip(':').casefold()] = cells[1]
    if 'bill number' not in facts:
        raise ValueError(f'Official bill detail grid is missing for {number}')
    actions = parse_history(elements)
    version_history_url = None
    amendments = {}
    query = urlencode({'ddBienniumSession': f'{session[:4]}/{session}', 'id': number})
    for _, url in links_from_elements(elements):
        path = urlsplit(url).path.lower()
        params = parse_qs(urlsplit(url).query)
        if (path == '/bills/previousversions' and params.get('id') == [number] and
                params.get('ddBienniumSession') == [f'{session[:4]}/{session}']):
            version_history_url = url
        pdf_path = params.get('path', [''])[0]
        match = re.fullmatch(rf'/AMEND/{session}/Public/{number}-([HS]\d+)\.pdf', pdf_path, re.I)
        if match:
            amendments[match[1].upper()] = url
    referrals = []
    for action in actions:
        amendment = re.match(r'^Amendment No\.\s+(\d+)\b', action['action'] or '', re.I)
        chamber = {'House': 'H', 'Senate': 'S'}.get(action['chamber'])
        if amendment and chamber and (url := amendments.get(f'{chamber}{amendment[1]}')):
            action['amendmentUrl'] = url
        referred = re.search(r'\breferred to (?:the Committee on )?(.+)$',
                             action['action'] or '', re.IGNORECASE)
        if referred:
            name = referred[1].rstrip('.')
            if name and name not in referrals:
                referrals.append(name)

    def fact(label):
        return (facts[label].text() or None) if label in facts else None

    return {
        'number': number,
        'title': heading.removeprefix(prefix),
        'status': fact('status'),
        'recordUrl': f'{ARKLEG}/Bills/Detail?{query}',
        'textUrl': next((url for _, url in links(facts['bill number'])
                         if parse_qs(urlsplit(url).query).get('path', [''])[0].lower().endswith('.pdf')), None),
        'leadSponsor': names_in(facts.get('lead sponsor'), members),
        'additionalSponsors': names_in(facts.get('cosponsors'), members),
        'committee': fact('committee'),
        'committeeReferrals': referrals,
        'actions': actions,
        **({'versionHistoryUrl': version_history_url} if version_history_url else {}),
    }


def links_from_elements(elements):
    for anchor in elements:
        if anchor.tag == 'a' and (href := anchor.attrs.get('href')) and (url := official_url(href)):
            yield anchor, url


def parse_versions(html, number, session, session_label):
    elements = list(PageParser(html).root.descendants())
    if (not any(node.tag == 'h1' and node.text() == f'{number} Previous Versions' for node in elements) or
            not any('siteBienniumSessionName' in (node.attrs.get('class') or '').split() and node.text() == session_label
                    for node in elements)):
        raise ValueError('Could not verify the bill version index')
    versions = {}
    for anchor, url in links_from_elements(elements):
        label = re.fullmatch(rf'{number} (Original|V([2-9]|[1-9]\d+))', anchor.text(), re.I)
        if not label:
            continue
        path = parse_qs(urlsplit(url).query).get('path', [''])[0]
        index = int(label[2]) if label[2] else 1
        if index in versions or not re.fullmatch(rf'/Bills/{session}/Public/{number}/{number}[^/]*\.pdf', path, re.I):
            raise ValueError('Unexpected official bill version link')
        versions[index] = {'label': f'Version {index}' if label[2] else 'As filed', 'url': url}
    if not versions or sorted(versions) != list(range(1, len(versions) + 1)):
        raise ValueError('The version index does not contain a complete series')
    return [versions[index] for index in sorted(versions)]


def enrich_bill_text(bill, request, reviewed, previous, *, session=SESSION, session_label=SESSION_LABEL):
    number = bill['number']
    versions = []
    if url := bill.get('versionHistoryUrl'):
        versions = parse_versions(request.get(url).decode('utf-8-sig'), number, session, session_label)
    edited = any(re.search(r'amendment.*\badopted\b|engross|substitute', action['action'] or '', re.I)
                 for action in bill['actions'])
    filed_url = versions[0]['url'] if versions else (None if edited else bill['textUrl'])
    bodies = {}

    def pdf(url):
        if url not in bodies:
            bodies[url] = read_bill_pdf(request.get(url), number, session)
        return bodies[url]

    if number in reviewed and filed_url:
        bill['filedBrief'] = {**reviewed[number], 'kind': 'reviewed', 'textUrl': filed_url}
    elif previous and (brief := previous.get('filedBrief')) and brief['textUrl'] == filed_url:
        bill['filedBrief'] = brief
    elif filed_url:
        purpose, _, engrossed = pdf(filed_url)
        if (summary := official_purposes(purpose)) and not engrossed:
            bill['filedBrief'] = {'kind': 'official-purpose', 'textUrl': filed_url, 'summary': summary}

    prior_revisions = {(entry['before']['url'], entry['after']['url']): entry
                       for entry in (previous or {}).get('textRevisions', []) if entry['edits'] is not None}
    if len(versions) > 1:
        bill['textRevisions'] = revisions = []
        for before, after in zip(versions, versions[1:]):
            pair = (before['url'], after['url'])
            if pair in prior_revisions:
                revisions.append(prior_revisions[pair])
                continue
            try:
                old, new = (pdf(version['url'])[1] for version in (before, after))
                edits = compare_body(old, new) if old and new else None
            except (OSError, RuntimeError, ValueError) as error:
                if re.search(r'HTTP (?:403|429)\b', str(error)):
                    raise
                logging.warning('%s version text unavailable. %s', number, error)
                edits = None
            revisions.append({'before': before, 'after': after, 'edits': edits})


def calendar_url(start, end):
    dates = urlencode({'meetingStartDate': start, 'meetingEndDate': end, 'nonleg': 0})
    return f'{ARKLEG}/Calendars/Meetings?{SESSION_QUERY}&{dates}#meetingsAnchor'


def parse_calendar(html, start, end):
    elements = list(PageParser(html).root.descendants())
    date_inputs = {element.attrs.get('id'): element.attrs.get('value')
                   for element in elements if element.tag == 'input'}
    if (not any(element.tag == 'h1' and element.text() == 'Meetings and Events' for element in elements)
            or not any(element.attrs.get('class') == 'siteBienniumSessionName'
                       and element.text() == SESSION_LABEL for element in elements)
            or date_inputs.get('meetingStartDate') != start.isoformat()
            or date_inputs.get('meetingEndDate') != end.isoformat()):
        raise ValueError('Could not verify the official calendar date range and session')

    grid = next((element for element in elements
                 if element.attrs.get('id') == 'meetingBodyWrapper' and element.attrs.get('role') == 'grid'), None)
    if grid is None:
        if any(element.tag == 'p' and element.attrs.get('class') == 'errormessage'
               and element.text().startswith('No events found from ') for element in elements):
            return []
        raise ValueError('Could not verify the official calendar results')

    rows = [element for element in grid.descendants() if element.attrs.get('role') == 'row']
    headers = [element.text() for element in rows[0].descendants()
               if element.attrs.get('role') == 'columnheader'] if rows else []
    count = grid.attrs.get('aria-rowcount') or ''
    if (headers != ['Time', 'Committee & Room', 'Resources'] or not count.isdecimal()
            or rows[-1].attrs.get('aria-rowindex') != count):
        raise ValueError('Incomplete or unexpected official calendar grid')

    meetings = []
    meeting_date = None
    for row in rows[1:]:
        cells = grid_cells(row)
        if len(cells) == 1:
            meeting_date = datetime.strptime(cells[0].text(), '%A, %B %d, %Y').date()
            if not start <= meeting_date <= end:
                raise ValueError('Official meeting date is outside the requested range')
            continue
        if meeting_date is None or len(cells) != 3:
            raise ValueError('Unexpected official calendar row')
        clock, committee, resources = cells
        name = next((element.text() for element in committee.descendants() if element.tag == 'b'), '')
        if not name:
            raise ValueError('Official calendar row is missing a meeting name')
        time_label = clock.text(skip=('dialog',)) or None
        location = committee.text(skip=('b',)) or None
        agenda = next((url for anchor, url in links(resources)
                       if re.fullmatch(r'calendarAgenda\d+', anchor.attrs.get('id') or '')
                       and parse_qs(urlsplit(url).query).get('path', [''])[0].lower().endswith('.pdf')), None)
        meetings.append({
            'date': meeting_date.isoformat(),
            'title': name,
            'time': time_label,
            'location': location,
            'recordUrl': calendar_url(meeting_date, meeting_date),
            'agendaUrl': agenda,
        })
    if not meetings:
        raise ValueError('The official calendar grid contained no meeting rows')
    return meetings


def calendar_fields(request, previous, now):
    # The window includes the current Arkansas date on either side of UTC midnight.
    start = now.date() - timedelta(days=1)
    end = start + timedelta(days=13)
    url = calendar_url(start, end)
    try:
        meetings = parse_calendar(request.get(url.split('#', 1)[0]).decode('utf-8-sig'), start, end)
    except (OSError, ValueError) as error:
        logging.warning('Calendar refresh unavailable. %s', error)
        return {'calendar': previous, 'calendarRefreshFailed': True}
    logging.info('Verified %s calendar entries from %s to %s', len(meetings), start, end)
    return {'calendar': {
        'checkedAt': datetime.now(timezone.utc).isoformat(timespec='milliseconds'),
        'startDate': start.isoformat(),
        'endDate': end.isoformat(),
        'recordUrl': url,
        'meetings': meetings,
    }}


def write_json(path, data, *, indent=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent,
                                     delete=False, suffix='.tmp') as file:
        temporary = Path(file.name)
        try:
            json.dump(data, file, ensure_ascii=False, indent=indent)
            file.write('\n')
            file.close()
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


class OfficialRequests:
    def __init__(self):
        self.last_request = 0.0

    def get(self, url):
        cache_path = CACHE / (hashlib.sha256(url.encode()).hexdigest() + '.json')
        try:
            cached = json.loads(cache_path.read_text(encoding='utf-8'))
            cached_body = base64.b64decode(cached['body'], validate=True)
        except (OSError, ValueError, KeyError):
            cached, cached_body = {}, None

        headers = {'User-Agent': 'ArkansasInSession/1.0 (public legislative records refresh)'}
        if cached.get('etag'):
            headers['If-None-Match'] = cached['etag']
        if cached.get('lastModified'):
            headers['If-Modified-Since'] = cached['lastModified']
        retry_delays = iter((2, 5))
        while True:
            time.sleep(max(0.0, 1.0 - (time.monotonic() - self.last_request)))
            self.last_request = time.monotonic()
            try:
                with urlopen(Request(url, headers=headers), timeout=20) as response:
                    source = urlsplit(response.url)
                    if source.scheme != 'https' or source.hostname not in (
                        'arkleg.state.ar.us', 'www.arkleg.state.ar.us', 'webftp.blr.arkansas.gov',
                    ):
                        raise ValueError('The request redirected outside the official legislative sites')
                    body = response.read(8_000_001)
                    if not body or len(body) > 8_000_000:
                        raise ValueError('Unexpected response size')
                break
            except HTTPError as error:
                if error.code == 304 and cached_body is not None:
                    return cached_body
                detail = f'HTTP {error.code}'
                if retry_after := error.headers.get('Retry-After'):
                    detail += f' (Retry-After: {retry_after})'
                raise ValueError(f'{url}: {detail}') from error
            except (URLError, ConnectionError, TimeoutError, SSLEOFError) as error:
                reason = error.reason if isinstance(error, URLError) else error
                delay = next(retry_delays, None)
                if delay is None or not isinstance(reason, (ConnectionError, TimeoutError, SSLEOFError)):
                    raise ValueError(f'{url}: {error}') from error
                logging.warning('Connection interrupted for %s. Retrying in %ss. %s', url, delay, error)
                time.sleep(delay)

        write_json(cache_path, {
            'etag': response.headers.get('ETag'),
            'lastModified': response.headers.get('Last-Modified'),
            'body': base64.b64encode(body).decode('ascii'),
        })
        return body


def refresh():
    request = OfficialRequests()
    numbers = inventory_from_export(request.get(INVENTORY_URL))
    previous = {}
    if OUTPUT.exists():
        previous = json.loads(OUTPUT.read_text(encoding='utf-8'))
        missing = {bill['number'] for bill in previous['bills']} - numbers
        if missing:
            raise ValueError('Official inventory dropped previously published records: ' + ', '.join(sorted(missing)))
    members = member_directory(request.get(MEMBERS_URL).decode('utf-8-sig'))
    bills = []
    for number in sorted(numbers, key=lambda value: (value.rstrip('0123456789'), int(re.search(r'\d+$', value)[0]))):
        url = f'{ARKLEG}/Bills/Detail?{SESSION_QUERY}&{urlencode({"id": number})}'
        try:
            bills.append(parse_bill(request.get(url).decode('utf-8-sig'), number, members))
        except ValueError as error:
            raise ValueError(f'{number}: {error}') from error
        logging.info('Verified %s', number)

    calendar = calendar_fields(request, previous.get('calendar'), datetime.now(timezone.utc))
    reviews = json.loads((ROOT / 'scripts' / f'filed-briefs-{SESSION}.json').read_text(encoding='utf-8'))
    prior_bills = {bill['number']: bill for bill in previous.get('bills', [])}
    text_source_blocked = False
    for bill in bills:
        prior = prior_bills.get(bill['number'])
        if prior and prior.get('versionHistoryUrl') == bill.get('versionHistoryUrl') and prior['textUrl'] == bill['textUrl']:
            # Version URLs are explicit archive documents. The unversioned PDF can change after a new action.
            if bill.get('versionHistoryUrl') or prior['actions'] == bill['actions']:
                for field in ('filedBrief', 'textRevisions'):
                    if field in prior:
                        bill[field] = prior[field]
        if text_source_blocked:
            continue
        try:
            enrich_bill_text(bill, request, reviews, prior)
        except (OSError, RuntimeError, ValueError) as error:
            logging.warning('%s bill text unavailable. %s', bill['number'], error)
            text_source_blocked = bool(re.search(r'HTTP (?:403|429)\b', str(error)))
    write_json(OUTPUT, {
        'session': SESSION,
        'checkedAt': datetime.now(timezone.utc).isoformat(timespec='milliseconds'),
        'bills': bills,
        **calendar,
    }, indent=2)
    logging.info('Published %s verified measures to %s', len(bills), OUTPUT)


def main():
    CACHE.mkdir(parents=True, exist_ok=True)
    handlers = [logging.FileHandler(CACHE / 'refresh.log', encoding='utf-8')]
    if sys.stderr is not None:
        handlers.append(logging.StreamHandler())
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s', handlers=handlers)
    try:
        refresh()
    except (OSError, ValueError) as error:
        logging.error('Refresh stopped. Previous snapshot kept. %s', error)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
