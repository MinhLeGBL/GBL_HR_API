"""
Retail Pro's stale Valid from goes to IT (membership 1.2.0, user 2026-12-27).

The tool already rolls a stale Retail Pro Valid from forward to its latest
anniversary before 2026-12-01 (01-Apr-24 -> 2026-04-01). Retail Pro was never
told. Now:
  * a VALID_FROM_UPDATE is raised for that Gold/Diamond customer, approved
    automatically, and goes in the next IT email's Renew sheet;
  * not beside an UPGRADE / RENEW / DOWNGRADE, which carry their own new date;
  * once Retail Pro shows the date, the alert resolves as 'tier_updated';
  * the Customers list carries both dates and flags where Retail Pro is behind.
"""
from datetime import date
from io import BytesIO
from unittest.mock import MagicMock, patch

import pytest
from openpyxl import load_workbook

from app.modules.membership import it_email
from app.modules.membership.repository import MembershipRepository
from app.modules.membership.rules import (AUTO_APPROVED_KINDS, DEFAULT_SETTINGS, REVIEW_SUPERSEDES,
                                          evaluate_customer, fingerprint)
from app.modules.membership.service import MembershipService, apply_override

TODAY = date(2026, 12, 27)
RATE = DEFAULT_SETTINGS['usd_vnd_rate']
PG = 'app.modules.membership.repository.get_postgres_connection'


def _cust(tier='GOLD', rp='01-Apr-24', override=None):
    return apply_override({'customer_sid': 1, 'tier': tier, 'valid_from_raw': rp}, override)


def _bill(usd, d):
    return {'bill_date': d, 'amount': usd * RATE, 'doc_no': 1, 'store_code': 'S1'}


def _kinds(cust, bills=()):
    return [f['kind'] for f in evaluate_customer(cust, list(bills), DEFAULT_SETTINGS, TODAY)]


class TestRule:

    def test_a_rolled_date_asks_it_to_enter_the_tools_date(self):
        cust = _cust()
        assert cust['valid_from_source'] == 'rolled' and cust['valid_from_raw'] == '2026-04-01'
        (f,) = evaluate_customer(cust, [_bill(6000, date(2026, 6, 1))], DEFAULT_SETTINGS, TODAY)
        assert f['kind'] == 'VALID_FROM_UPDATE'
        assert f['current_tier'] == 'GOLD' and f['target_tier'] == 'GOLD'
        assert f['evidence']['valid_from'] == '2026-04-01'
        assert f['evidence']['review_date'] == '2027-04-01'
        assert f['evidence']['rp_valid_from'] == '01-Apr-24'

    def test_it_needs_no_decision_and_a_moved_review_replaces_it(self):
        assert 'VALID_FROM_UPDATE' in AUTO_APPROVED_KINDS
        assert 'VALID_FROM_UPDATE' in REVIEW_SUPERSEDES

    @pytest.mark.parametrize('source_cust', [
        _cust(rp='01-Apr-26'),                                           # Retail Pro is current
        _cust(rp='01-Apr-24', override={'valid_from': date(2026, 4, 1),  # the tool holds a date
                                        'previous_raw': '01-Apr-24'}),
    ])
    def test_not_raised_unless_the_date_was_rolled(self, source_cust):
        assert 'VALID_FROM_UPDATE' not in _kinds(source_cust, [_bill(6000, date(2026, 6, 1))])

    def test_not_for_customers_without_a_membership_year(self):
        assert _kinds(_cust(tier='MEMBER')) == []
        assert _kinds(_cust(tier=None)) == []

    def test_not_beside_a_renewal_or_downgrade(self):
        # 15-Dec-24 rolls to 2025-12-15: its review (2026-12-15) has passed.
        assert _kinds(_cust(rp='15-Dec-24'), [_bill(6000, date(2026, 3, 1))]) == ['RENEW']
        assert _kinds(_cust(rp='15-Dec-24'), [_bill(100, date(2026, 3, 1))]) == ['DOWNGRADE']

    def test_not_beside_an_upgrade(self):
        assert _kinds(_cust(), [_bill(21000, date(2026, 6, 1))]) == ['UPGRADE']

    def test_beside_an_at_risk_notice(self):
        # 01-Mar-24 rolls to 2026-03-01: review 2027-03-01 is within 90 days.
        assert _kinds(_cust(rp='01-Mar-24'), [_bill(100, date(2026, 6, 1))]) == ['AT_RISK', 'VALID_FROM_UPDATE']

    def test_fingerprint_follows_the_tools_date(self):
        f = {'kind': 'VALID_FROM_UPDATE', 'target_tier': 'GOLD'}
        assert fingerprint(_cust(), f) == 'VALID_FROM_UPDATE:GOLD:GOLD:2026-04-01'


class TestItEmail:

    def test_goes_in_the_renew_sheet_with_both_dates(self):
        assert it_email.section_of('VALID_FROM_UPDATE', 'approved') == 'valid_from'
        item = {'section': 'valid_from', 'cust_code': '900001', 'name': 'Customer A', 'phone': None,
                'current_tier': 'GOLD', 'rp_valid_from': '01-Apr-24', 'valid_from': '2026-04-01',
                'new_valid_from': '2026-04-01', 'review_date': '2027-04-01',
                'decided_by': 'system', 'note': None}
        sections = {s: [] for s in it_email.SECTIONS}
        sections['valid_from'] = [item]
        ws = load_workbook(BytesIO(it_email.workbook(sections)))['Renew']
        row = [c.value for c in ws[2]]
        assert row[1:5] == ['900001', 'Customer A', None, 'Gold']
        assert row[5].date() == date(2024, 4, 1) and row[6].date() == date(2026, 4, 1)
        assert row[7] == 'Valid from out of date: the latest anniversary (next review 01-Apr-27)'


@pytest.fixture
def svc():
    s = MembershipService()
    s.repo = MagicMock()
    s.repo.valid_from_overrides.return_value = {}
    s.repo.get_settings.return_value = {**DEFAULT_SETTINGS, 'it_recipients': ['it@gbl.vn'],
                                        'updated_at': None, 'updated_by': None}
    return s


def _queued(vf):
    return {'id': 5, 'customer_sid': 7, 'kind': 'VALID_FROM_UPDATE', 'status': 'approved',
            'current_tier': 'GOLD', 'target_tier': 'GOLD', 'tier_now': 'GOLD', 'valid_from_raw': vf,
            'cust_code': '7', 'name': 'Cust 7', 'phone': None, 'approval_required': False,
            'decided_by': 'system', 'status_note': None, 'new_valid_from': None, 'evidence': {}}


class TestQueue:

    def test_the_item_carries_the_rolled_date_and_next_review(self, svc):
        svc.repo.list_queue.return_value = [_queued('01-Apr-24')]
        (it,) = svc._queue_items(TODAY)
        assert it['section'] == 'valid_from'
        assert it['new_valid_from'] == '2026-04-01' and it['review_date'] == '2027-04-01'
        assert it['rp_valid_from'] == '01-Apr-24'
        assert it['current_valid_from'] == '2024-04-01'     # what Retail Pro shows, for the preview

    def test_left_out_once_retail_pro_shows_a_current_date(self, svc):
        svc.repo.list_queue.return_value = [_queued('01-Apr-26')]
        assert svc._queue_items(TODAY) == []


class TestResolution:

    def _conn(self, rows):
        conn, cur = MagicMock(), MagicMock()
        cur.fetchall.return_value = rows
        conn.cursor.return_value = cur
        return conn, cur

    @pytest.mark.parametrize('now,resolution', [
        (_cust(rp='01-Apr-26'), 'tier_updated'),          # IT entered the date
        (_cust(tier='MEMBER', rp='01-Apr-24'), 'tier_updated'),
        ({**_cust(), 'valid_from_source': 'rolled'}, 'no_longer_applies'),
    ])
    @patch(PG)
    def test_resolves_as_updated_once_retail_pro_shows_it(self, mock_pg, now, resolution):
        conn, cur = self._conn([(10, 1, 'VALID_FROM_UPDATE:GOLD:GOLD:2026-04-01', 'waiting', 'GOLD', None, None)])
        mock_pg.return_value = conn
        out = MembershipRepository().apply_findings([], {1: now}, TODAY)
        assert out['resolved'] == 1
        assert cur.execute.call_args_list[-1][0][1] == (resolution, 10)


class TestCustomersList:

    def _row(self, sid, tier, rp):
        return {'customer_sid': sid, 'name': 'X', 'tier': tier, 'valid_from_raw': rp, 'spend': None,
                'largest_bill': None, 'bills': None, 'spend_from': None, 'spend_to': None,
                'spend_kind': None}

    def test_both_dates_and_where_retail_pro_is_behind(self, svc):
        svc.repo.valid_from_overrides.return_value = {
            3: {'valid_from': date(2026, 9, 1), 'previous_raw': '01-Sep-25'}}
        svc.repo.customers_page.return_value = {
            'customers': [self._row(1, 'GOLD', '01-Apr-24'), self._row(2, 'DIAMOND', '01-Apr-26'),
                          self._row(3, 'GOLD', '01-Sep-25'), self._row(4, 'MEMBER', '01-Apr-24')],
            'total': 4, 'tier_counts': {}, 'as_of': TODAY}
        rows = {r['customer_sid']: r for r in svc.search_customers()['customers']}
        pick = ('valid_from_tool', 'valid_from_rp', 'valid_from_source', 'rp_outdated')
        assert [rows['1'][k] for k in pick] == ['2026-04-01', '2024-04-01', 'rolled', True]
        assert [rows['2'][k] for k in pick] == ['2026-04-01', '2026-04-01', 'retail_pro', False]
        # A decision sent to IT that IT has not entered yet.
        assert [rows['3'][k] for k in pick] == ['2026-09-01', '2025-09-01', 'tool', True]
        # No membership year: no tool date, nothing behind.
        assert [rows['4'][k] for k in pick] == [None, '2024-04-01', None, False]
        assert rows['1']['valid_from_raw'] == '01-Apr-24'
