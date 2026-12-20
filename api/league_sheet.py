"""Competition (English Learning League) — Google Sheets/CSV jadvalini o'qish.

Admin guruh sozlamasida Google Sheets havolasini kiritadi. Sayt o'sha
jadvalni CSV ko'rinishida yuklab, ustunlar (hafta/skill) va qatorlarni
tuzilgan JSON ga aylantiradi.
"""

import csv
import io
import re
from urllib.parse import parse_qs, urlparse

import requests

FETCH_TIMEOUT = 15


def sheet_csv_url(url):
    """Google Sheets havolasini CSV export havolasiga aylantiradi."""
    url = (url or '').strip()
    if not url:
        raise ValueError('Jadval havolasi kiritilmagan.')
    match = re.search(r'/spreadsheets/d/([a-zA-Z0-9_-]+)', url)
    if match:
        sheet_id = match.group(1)
        gid = None
        query = parse_qs(urlparse(url).query)
        if query.get('gid'):
            gid = query['gid'][0]
        fragment = re.search(r'(?:^|[#&?])gid=(\d+)', url)
        if fragment:
            gid = fragment.group(1)
        export = f'https://docs.google.com/spreadsheets/d/{sheet_id}/export?format=csv'
        if gid:
            export += f'&gid={gid}'
        return export
    # Allaqachon CSV export / published CSV havolasi bo'lsa — o'zini ishlatamiz.
    if '/export?' in url or 'output=csv' in url or url.lower().split('?')[0].endswith('.csv'):
        return url
    if 'docs.google.com/spreadsheets' in url:
        sep = '&' if '?' in url else '?'
        return f'{url}{sep}output=csv'
    return url


def _is_number(value):
    return bool(re.match(r'^-?\d+(?:[.,]\d+)?%?$', str(value or '').strip()))


def _looks_like_subheader(row, start_idx):
    cells = [str(c or '').strip() for c in row[start_idx:]]
    if not any(cells):
        return False
    filled = [c for c in cells if c]
    short = sum(1 for c in filled if len(c) <= 6 and not _is_number(c))
    return short >= max(1, len(filled) // 2) and not any(_is_number(c) for c in filled)


def parse_league_csv(text):
    """CSV matnini Competition jadval strukturasiga aylantiradi."""
    if not text or not text.strip():
        raise ValueError("Jadval bo'sh.")
    rows = [[str(cell or '').strip() for cell in row] for row in csv.reader(io.StringIO(text))]
    rows = [row for row in rows if any(cell for cell in row)]
    if not rows:
        raise ValueError("Jadval bo'sh.")

    header_idx = None
    name_idx = None
    for idx, row in enumerate(rows):
        for col, cell in enumerate(row):
            if cell.strip().upper() in ('NAME', 'ISM', 'F.I.O', 'FIO', 'STUDENT'):
                header_idx, name_idx = idx, col
                break
        if header_idx is not None:
            break
    if header_idx is None:
        raise ValueError("Jadvalda NAME (o'quvchi) ustuni topilmadi.")

    title_parts = []
    for row in rows[:header_idx]:
        val = next((c for c in row if c), '')
        if val:
            title_parts.append(val)
    title = title_parts[0] if title_parts else ''
    subtitle = ' '.join(title_parts[1:]) if len(title_parts) > 1 else ''

    header = rows[header_idx]
    max_cols = max(len(r) for r in rows[header_idx:])

    def cell_at(row, col):
        return row[col] if col < len(row) else ''

    # Kichik sarlavha qatori (W, WR, RT, S, R) bormi?
    sub_idx = None
    if header_idx + 1 < len(rows):
        next_row = rows[header_idx + 1]
        next_name = cell_at(next_row, name_idx)
        if (not next_name or next_name.upper() == 'NAME') and _looks_like_subheader(next_row, name_idx + 1):
            sub_idx = header_idx + 1
    subheader = rows[sub_idx] if sub_idx is not None else None
    data_start = (sub_idx + 1) if sub_idx is not None else (header_idx + 1)

    rank_idx = 0 if name_idx > 0 else None
    overall_idx = None
    columns = []
    weeks = []
    current_week = ''

    for col in range(name_idx + 1, max_cols):
        raw_header = cell_at(header, col)
        sub = cell_at(subheader, col) if subheader is not None else ''
        if re.search(r'OVERALL|TOTAL|JAMI', raw_header, re.I):
            overall_idx = col
            continue
        if raw_header:
            if re.search(r'OVERALL|TOTAL|JAMI', raw_header, re.I):
                overall_idx = col
                continue
            # Agar sarlavhaning o'zi "WEEK 1 W" kabi bo'lsa ham ishlaydi.
            current_week = raw_header
            week_label = raw_header
            skill = sub or ''
        else:
            week_label = current_week
            skill = sub or ''
        if not week_label and not skill:
            continue
        # Name ustunidan keyingi bo'sh ustunlarni o'tkazib yuboramiz.
        if not sub and not raw_header and subheader is not None:
            continue
        key = f'c{len(columns)}'
        columns.append({
            'key': key,
            'col': col,
            'week': week_label,
            'skill': skill or raw_header or '',
        })
        if not weeks or weeks[-1]['label'] != week_label:
            weeks.append({
                'label': week_label or f'{len(weeks) + 1}-ustun',
                'columns': [],
            })
        weeks[-1]['columns'].append({'key': key, 'skill': columns[-1]['skill']})

    if not columns:
        raise ValueError("Jadvalda hafta/skill ustunlari topilmadi.")

    data_rows = []
    for row in rows[data_start:]:
        name = cell_at(row, name_idx).strip()
        if not name:
            continue
        values = [cell_at(row, col['col']) for col in columns]
        rank = cell_at(row, rank_idx).strip() if rank_idx is not None else ''
        if not rank:
            rank = str(len(data_rows) + 1)
        overall = cell_at(row, overall_idx).strip() if overall_idx is not None else ''
        data_rows.append({
            'rank': rank,
            'name': name,
            'values': values,
            'overall': overall,
        })

    if not data_rows:
        raise ValueError("Jadvalda o'quvchilar qatorlari topilmadi.")

    return {
        'title': title,
        'subtitle': subtitle,
        'overall_label': cell_at(header, overall_idx) if overall_idx is not None else '',
        'weeks': weeks,
        'columns': [{'key': c['key'], 'week': c['week'], 'skill': c['skill']} for c in columns],
        'rows': data_rows,
    }


def fetch_league_table(url):
    csv_url = sheet_csv_url(url)
    try:
        response = requests.get(
            csv_url,
            timeout=FETCH_TIMEOUT,
            headers={'User-Agent': 'Mozilla/5.0 (IELTS Beruniy League)'},
        )
    except requests.RequestException:
        raise ValueError("Jadvalni yuklab bo'lmadi. Havolani tekshiring.")
    if response.status_code >= 400:
        raise ValueError("Jadval ochiq emas yoki havola noto'g'ri.")
    text = response.content.decode('utf-8-sig', errors='replace')
    content_type = response.headers.get('Content-Type', '')
    if 'html' in content_type.lower() and '<table' not in text.lower():
        raise ValueError("Havola CSV jadvalga olib kelmadi. Google Sheets havolasini tekshiring.")
    table = parse_league_csv(text)
    table['source'] = 'google_sheet'
    return table
