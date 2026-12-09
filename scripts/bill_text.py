"""Extract and compare wording from official Arkansas bill PDFs."""

import re
from difflib import SequenceMatcher


def read_bill_pdf(source, number, session):
    import pymupdf

    measure = re.fullmatch(r'(HB|SB|HR|SR|HCR|SCR|HJR|SJR)(\d+)', number)
    if not measure:
        raise ValueError('Unsupported measure type for PDF extraction')
    prefix, digits = measure.groups()
    words = {
        'B': 'BILL', 'R': 'RESOLUTION', 'CR': 'CONCURRENT RESOLUTION', 'JR': 'JOINT RESOLUTION',
    }
    identity = f'{"HOUSE" if prefix[0] == "H" else "SENATE"} {words[prefix[1:]]} {digits}'
    pages = []
    with pymupdf.open(stream=source, filetype='pdf') as pdf:
        if not 0 < len(pdf) <= 250:
            raise ValueError('Unsupported bill PDF length')
        for page in pdf:
            page_text = page.get_text(sort=True)
            lines = []
            for row in page_text.splitlines():
                match = re.fullmatch(r'\s*(\d{1,2})(?: {2,}(.*))?\s*', row)
                if match and int(match[1]) == len(lines) + 1:
                    lines.append((match[2] or '').strip())
                if len(lines) == 36:
                    break
            if len(lines) != 36:
                raise ValueError(f'Could not verify numbered text on PDF page {page.number + 1}')
            pages.append(lines)

    first_page = ' '.join(' '.join(pages[0]).split())
    if (not re.search(rf'\b{identity}\b', first_page, re.I) or
            not re.search(rf'\bRegular Session,\s*{session[:4]}\b', first_page, re.I)):
        raise ValueError('PDF bill number or session did not match the official record')

    text = ' '.join(' '.join(line for page in pages for line in page).split())
    purpose = re.search(r'\bFor (?:An Act|A Resolution) To Be Entitled\s+(.*?)\s+Subtitle\b', text, re.I)
    enacting = re.search(r'\b(?:BE IT (?:ENACTED|RESOLVED)|NOW THEREFORE,? BE IT RESOLVED)\b[^:]*:', text, re.I)
    wording_start = purpose.start(1) if purpose else enacting.end() if enacting else None
    return (purpose[1] if purpose else None, text[wording_start:].strip() if wording_start is not None else None,
            bool(re.search(r'\bAs Engrossed:', first_page, re.I)))


def official_purposes(purpose):
    if not purpose:
        return []
    # Keep the legislature's wording, including qualifiers and capitalization.
    return [part.strip() for part in purpose.split(';')
            if part.strip() and not re.fullmatch(r'\s*(?:AND )?FOR OTHER PURPOSES\.?\s*', part, re.I)]


def compare_body(before, after):
    left, right = before.split(), after.split()
    if not left or not right or max(len(left), len(right)) > 30_000:
        return None
    edits = []
    for operation, i, j, x, y in SequenceMatcher(None, left, right, autojunk=False).get_opcodes():
        if operation != 'equal':
            edits.append({
                'context': ' '.join(left[max(0, i - 8):i]),
                'before': ' '.join(left[i:j]),
                'after': ' '.join(right[x:y]),
            })
    # Large rewrites stay available through the paired official PDFs.
    if len(edits) > 150 or sum(len(edit['before']) + len(edit['after']) for edit in edits) > 24_000:
        return None
    return edits
