"""
The IT email: a short request plus an Excel file listing every Retail Pro change
the users approved (user, 2026-12-25). The body carries no customer data; the
workbook does. Three sheets: Upgrade, Downgrade, Renew. Each shows the new tier
and the new Valid from (Renew: the tier kept and the new Valid from).

Pure: builds the subject, the two body parts and the workbook bytes. The service
sends it with `app.core.mail` (dry-run outside production).

Sections, in this order (user, 2026-12-25):
  upgrade             approved UPGRADE: new tier, Valid from = the day the email is sent
  downgrade           approved DOWNGRADE: new tier, Valid from = the start of the
                      membership year now beginning (latest anniversary)
  renew               RENEW (approved automatically): keep the tier, new Valid from
  extend              rejected UPGRADE/DOWNGRADE, renewed: keep the tier, new Valid from
                      (rejected with a decided_tier instead: the Upgrade or
                      Downgrade sheet, by whether that tier is above or below
                      the current one, 1.3.0)
  review              REVIEW_MOVED: a user moved the review date; set Valid from
                      to the new review date - 1 year
  valid_from          VALID_FROM_UPDATE (approved automatically): keep the tier;
                      Retail Pro's stale Valid from becomes the date the tool
                      rolled it to (user, 2026-12-27)
  missing_valid_from  MISSING_VALID_FROM: enter the customer's Valid from
"""
from datetime import date
from html import escape
from io import BytesIO
from typing import Any, Dict, List, Optional

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill

from .tracking import TIER_RANK, parse_valid_from

SECTIONS = ('upgrade', 'downgrade', 'renew', 'extend', 'review', 'valid_from', 'missing_valid_from')

# Sections -> sheets. The Renew sheet holds every "keep the tier, new Valid
# from" row: renewals, rejected upgrades/downgrades and moved review dates, plus
# customers missing a Valid from (no new date: IT enters the card's start date).
SHEETS = (('Upgrade', ('upgrade',)), ('Downgrade', ('downgrade',)),
          ('Renew', ('renew', 'extend', 'review', 'valid_from', 'missing_valid_from')))
XLSX_MIME = 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'

_REASONS = {
    'renew':              'Renewal: still qualifies',
    'extend':             'Upgrade/downgrade not approved: keep the tier',
    'review':             'Review date moved (next review {review})',
    'valid_from':         'Valid from out of date: the latest anniversary (next review {review})',
    'missing_valid_from': 'Missing Valid from: enter the date the card started',
}


def section_of(kind: str, status: str, decided_tier: Optional[str] = None,
               current_tier: Optional[str] = None) -> Optional[str]:
    """Which list a queued alert belongs in; None if it needs no IT action. A
    rejection that chose another tier goes on the Upgrade or Downgrade sheet,
    by whether that tier is above or below the current one."""
    if status == 'rejected':
        if decided_tier:
            up = TIER_RANK.get(decided_tier, 0) > TIER_RANK.get(current_tier, 0)
            return 'upgrade' if up else 'downgrade'
        return 'extend'
    return {'UPGRADE': 'upgrade', 'DOWNGRADE': 'downgrade', 'RENEW': 'renew',
            'REVIEW_MOVED': 'review', 'MISSING_VALID_FROM': 'missing_valid_from',
            'VALID_FROM_UPDATE': 'valid_from'}.get(kind)


def _as_date(d: Optional[Any]) -> Optional[date]:
    if d is None or d == '':
        return None
    return date.fromisoformat(d) if isinstance(d, str) else d


def _current_vf(it: Dict[str, Any]) -> Optional[date]:
    """The Valid from Retail Pro shows now, so IT can find the record; the
    policy's own (rolled or tool-held) date only when Retail Pro's is unreadable."""
    return parse_valid_from(it.get('rp_valid_from')) or _as_date(it.get('valid_from'))


def rp_date(d: Optional[Any]) -> str:
    """A date as Retail Pro's Valid from shows it (``01-Apr-24``)."""
    d = _as_date(d)
    return d.strftime('%d-%b-%y') if d else ''


def _tier(t: Optional[str]) -> str:
    return (t or 'no tier').title()


def attachment_name(today: date) -> str:
    return f'membership_updates_{today.isoformat()}.xlsx'


def subject(sections: Dict[str, List[Dict[str, Any]]], today: date) -> str:
    n = sum(len(v) for v in sections.values())
    return f'[GBL Master] Membership updates for Retail Pro: {n} customer(s), {today.strftime("%d/%m/%Y")}'


def text_body(sections: Dict[str, List[Dict[str, Any]]], sent_by: str, today: date) -> str:
    return '\n'.join([
        'Hello IT,',
        '',
        'Please update the customer memberships in Retail Pro following the attached Excel file',
        f'({attachment_name(today)}: sheets Upgrade, Downgrade and Renew).',
        '',
        'Thank you.',
        '',
        f'Sent from GBL Master > Membership by {sent_by}.',
    ])


def html_body(sections: Dict[str, List[Dict[str, Any]]], sent_by: str, today: date) -> str:
    return (
        '<div style="font-family:Arial,Helvetica,sans-serif;font-size:14px;color:#111827">'
        '<p>Hello IT,</p>'
        '<p>Please update the customer memberships in Retail Pro following the attached Excel file '
        f'(<b>{escape(attachment_name(today))}</b>: sheets Upgrade, Downgrade and Renew).</p>'
        '<p>Thank you.</p>'
        f'<p style="color:#6b7280">Sent from GBL Master &gt; Membership by {escape(sent_by)}.</p></div>'
    )


_HEAD_FILL = PatternFill('solid', fgColor='F3F4F6')
_DATE_FMT = 'dd-mmm-yy'          # how Retail Pro shows Valid from


def _sheet_rows(name: str, items: List[tuple]) -> tuple:
    if name == 'Renew':
        header = ['No.', 'Customer code', 'Customer name', 'Phone', 'Tier (kept)',
                  'Current Valid from', 'New Valid from', 'Reason', 'Decided by', 'Note']
        rows = [[i, it.get('cust_code'), it.get('name'), it.get('phone'), _tier(it.get('current_tier')),
                 _current_vf(it), _as_date(it.get('new_valid_from')),
                 _REASONS[section].format(review=rp_date(it.get('review_date'))),
                 it.get('decided_by'), it.get('note')]
                for i, (section, it) in enumerate(items, 1)]
    else:
        header = ['No.', 'Customer code', 'Customer name', 'Phone', 'Current tier', 'New tier',
                  'Current Valid from', 'New Valid from', 'Decided by', 'Note']
        rows = [[i, it.get('cust_code'), it.get('name'), it.get('phone'), _tier(it.get('current_tier')),
                 _tier(it.get('target_tier')), _current_vf(it),
                 _as_date(it.get('new_valid_from')), it.get('decided_by'), it.get('note')]
                for i, (section, it) in enumerate(items, 1)]
    return header, rows


def workbook(sections: Dict[str, List[Dict[str, Any]]]) -> bytes:
    """The attachment: sheets Upgrade, Downgrade, Renew (always all three)."""
    wb = Workbook()
    wb.remove(wb.active)
    for name, keys in SHEETS:
        ws = wb.create_sheet(name)
        items = [(k, it) for k in keys for it in sections.get(k) or []]
        header, rows = _sheet_rows(name, items)
        ws.append(header)
        for cell in ws[1]:
            cell.font = Font(bold=True)
            cell.fill = _HEAD_FILL
            cell.alignment = Alignment(vertical='center')
        for r in rows:
            ws.append(r)
        if not rows:
            ws.append(['', 'No customers'])
        for row in ws.iter_rows(min_row=2):
            for cell in row:
                if isinstance(cell.value, date):
                    cell.number_format = _DATE_FMT
                elif isinstance(cell.value, str) and cell.value.startswith('='):
                    # openpyxl stores text starting with '=' as a formula: a
                    # reason like '=> keep gold' would corrupt IT's file.
                    cell.data_type = 's'
        ws.freeze_panes = 'A2'
        for col, width in zip('ABCDEFGHIJ', (5, 14, 30, 14, 12, 12, 16, 16, 24, 30)):
            ws.column_dimensions[col].width = width
        if name == 'Renew':
            ws.column_dimensions['H'].width = 44
    out = BytesIO()
    wb.save(out)
    return out.getvalue()
