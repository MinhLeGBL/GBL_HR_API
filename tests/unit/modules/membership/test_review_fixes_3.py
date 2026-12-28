"""
Third round of PR #95 review fixes (membership 1.0.0, 2026-12-26):

  1. A rejected upgrade stays rejected for 12 months: it is matched on the
     customer and the tier, not the fingerprint, which changes when the
     rejection moves the Valid from while the same bills still qualify.
  2. Text starting with '=' is written to the IT workbook as text, not a formula.
  3. A sync that brings back far fewer customers than are held is refused and
     changes nothing (it would have closed every live alert).
  4. An UNDATED_CHANGE alert is identified by its history entry only, so a
     renewal or tier change neither closes it as 'date_set' nor undoes a dismissal.
  5. The exchange rate refuses NaN, infinity and numbers too big to store.
  6. The backfill's "history already exists" check runs under the lock.
"""
from datetime import date
from io import BytesIO
from unittest.mock import MagicMock, patch

import pytest
from openpyxl import load_workbook

from app.modules.membership import it_email
from app.modules.membership.repository import (HistoryNotEmpty, MembershipRepository,
                                               SyncLooksWrong)
from app.modules.membership.routes import _ERROR_STATUS
from app.modules.membership.rules import DEFAULT_SETTINGS, undated_key
from app.modules.membership.service import MembershipService

TODAY = date(2026, 12, 26)
PG = 'app.modules.membership.repository.get_postgres_connection'
USD = {**DEFAULT_SETTINGS, 'usd_vnd_rate': 1}


def _conn(fetchall=None, fetchone=None):
    conn, cur = MagicMock(), MagicMock()
    cur.fetchall.return_value = fetchall or []
    cur.fetchone.return_value = fetchone
    conn.cursor.return_value = cur
    return conn, cur


def _sqls(cur):
    return [c[0][0] for c in cur.execute.call_args_list]


@pytest.fixture
def svc():
    s = MembershipService()
    s.repo = MagicMock()
    s.repo.valid_from_overrides.return_value = {}
    s.repo.declined_upgrades.return_value = set()
    s.repo.list_exceptions.return_value = []
    s.repo.list_undated_events.return_value = []
    s.repo.get_settings.return_value = USD
    s.repo.apply_findings.return_value = {'created': 0, 'resolved': 0, 'refreshed': 0,
                                          'reopened': 0}
    return s


def _kinds(svc):
    return [(f['kind'], f['target_tier']) for f in svc.repo.apply_findings.call_args[0][0]]


# ----------------------------------------------------------------------
# 1. A rejected upgrade does not come back when the Valid from moves
# ----------------------------------------------------------------------
class TestRejectedUpgradeHolds:
    # Gold since 01-Jun-25; one 11,000 USD bill on 10-Jul-26, after the review
    # date, so it falls in the next year too. Rejecting the Diamond upgrade
    # moved the Valid from to 01-Jun-26 (the tool's own date).
    BILLS = {1: [{'bill_date': date(2026, 7, 10), 'amount': 11000, 'doc_no': 1,
                  'store_code': 'S'}]}

    def _run(self, svc, vf, declined):
        svc.repo.list_customers.return_value = {
            1: {'customer_sid': 1, 'tier': 'GOLD', 'valid_from_raw': vf}}
        svc.repo.fetch_bills.return_value = self.BILLS
        svc.repo.declined_upgrades.return_value = declined
        svc.evaluate(today=TODAY)
        return _kinds(svc)

    def test_the_same_bills_qualify_after_the_move(self, svc):
        # Without the rejection the upgrade is found on both dates: this is
        # why a fingerprint match could not hold it.
        assert self._run(svc, '01-Jun-25', set()) == [('UPGRADE', 'DIAMOND')]
        assert self._run(svc, '01-Jun-26', set()) == [('UPGRADE', 'DIAMOND')]

    def test_not_raised_again_on_the_moved_valid_from(self, svc):
        assert ('UPGRADE', 'DIAMOND') not in self._run(svc, '01-Jun-26', {(1, 'DIAMOND')})

    def test_a_rejection_of_another_tier_does_not_hold_it(self, svc):
        assert self._run(svc, '01-Jun-26', {(1, 'GOLD')}) == [('UPGRADE', 'DIAMOND')]

    def test_another_customers_rejection_does_not_hold_it(self, svc):
        assert self._run(svc, '01-Jun-26', {(2, 'DIAMOND')}) == [('UPGRADE', 'DIAMOND')]

    @patch(PG)
    def test_declined_upgrades_returns_customer_and_tier(self, mock_pg):
        recent, old = TODAY.replace(month=6), date(2025, 12, 1)
        conn, cur = _conn(fetchall=[(1, 'DIAMOND', recent), (2, 'GOLD', old)])
        mock_pg.return_value = conn
        assert MembershipRepository().declined_upgrades(today=TODAY) == {(1, 'DIAMOND')}
        assert 'target_tier' in _sqls(cur)[0]


# ----------------------------------------------------------------------
# 2. '=' at the start of a cell is text
# ----------------------------------------------------------------------
class TestWorkbookText:

    def test_equals_sign_is_kept_as_text(self):
        item = {'cust_code': '900001', 'name': '=HYPERLINK("x")', 'phone': '=0901',
                'current_tier': 'GOLD', 'target_tier': 'GOLD', 'decided_by': 'u@x',
                'note': '=> keep gold', 'new_valid_from': '2026-12-01',
                'valid_from': '2025-12-01', 'rp_valid_from': '01-Dec-25'}
        wb = load_workbook(BytesIO(it_email.workbook({'extend': [item]})))
        cells = [c for ws in wb for row in ws.iter_rows(min_row=2) for c in row
                 if isinstance(c.value, str) and c.value.startswith('=')]
        assert {c.value for c in cells} == {'=HYPERLINK("x")', '=0901', '=> keep gold'}
        assert all(c.data_type == 's' for c in cells)


# ----------------------------------------------------------------------
# 3. A sync that lost most customers is refused
# ----------------------------------------------------------------------
def _rows(n):
    return [{'customer_sid': i, 'cust_code': str(i), 'name': 'X', 'tier': 'GOLD',
             'valid_from_raw': None, 'active': True} for i in range(n)]


class TestSyncRefused:

    @pytest.mark.parametrize('current', [0, 499])
    @patch(PG)
    def test_refused_and_nothing_changed(self, mock_pg, current):
        conn, cur = _conn(fetchall=[], fetchone=(1000,))
        mock_pg.return_value = conn
        with pytest.raises(SyncLooksWrong, match='1,000 are held'):
            MembershipRepository().record_sync(_rows(current), {}, TODAY)
        assert not any('DELETE' in s for s in _sqls(cur))
        cur.executemany.assert_not_called()
        conn.rollback.assert_called_once()
        conn.commit.assert_not_called()

    @pytest.mark.parametrize('held, current', [(1000, 500), (0, 0), (0, 3)])
    @patch(PG)
    def test_allowed(self, mock_pg, held, current):
        conn, cur = _conn(fetchall=[], fetchone=(held,))
        mock_pg.return_value = conn
        MembershipRepository().record_sync(_rows(current), {}, TODAY)
        assert any('DELETE FROM membership_customers' in s for s in _sqls(cur))
        conn.commit.assert_called_once()

    def test_sync_answers_refused_and_logs_it(self, svc):
        svc.repo.count_events.return_value = 10
        svc.repo.fetch_current_tiers.return_value = []
        svc.repo.fetch_customer_phones.return_value = {}
        svc.repo.record_sync.side_effect = SyncLooksWrong('Retail Pro returned 0 customers')
        out = svc.sync('u', today=TODAY)
        assert out['code'] == 'SYNC_REFUSED' and 'returned 0' in out['error']
        assert svc.repo.log_run.call_args[0][4] == 'Retail Pro returned 0 customers'
        assert _ERROR_STATUS['SYNC_REFUSED'] == 502

    def test_daily_run_still_checks_on_the_tiers_held(self, svc):
        svc.repo.count_events.return_value = 10
        svc.repo.stuck_emails.return_value = []
        svc.repo.fetch_current_tiers.return_value = []
        svc.repo.fetch_customer_phones.return_value = {}
        svc.repo.record_sync.side_effect = SyncLooksWrong('refused')
        svc.repo.list_customers.return_value = {}
        svc.repo.fetch_bills.return_value = {}
        out = svc.run_daily('u')
        assert out['code'] == 'SYNC_REFUSED' and out['evaluate']['success'] is True


# ----------------------------------------------------------------------
# 4. UNDATED_CHANGE keyed on the entry
# ----------------------------------------------------------------------
class TestUndatedKey:
    EV = {'id': 77, 'customer_sid': 1, 'old_tier': 'DIAMOND', 'new_tier': 'GOLD',
          'effective_date': TODAY, 'source': 'snapshot', 'date_unknown': True}

    @pytest.mark.parametrize('tier, vf', [('GOLD', '01-Jun-26'), ('GOLD', '01-Jun-27'),
                                          ('DIAMOND', '01-Jun-26'), ('MEMBER', None)])
    def test_same_alert_whatever_the_customer_holds_now(self, svc, tier, vf):
        svc.repo.list_customers.return_value = {
            1: {'customer_sid': 1, 'tier': tier, 'valid_from_raw': vf}}
        svc.repo.fetch_bills.return_value = {}
        svc.repo.list_undated_events.return_value = [self.EV]
        svc.evaluate(today=TODAY)
        (f,) = [f for f in svc.repo.apply_findings.call_args[0][0] if f['kind'] == 'UNDATED_CHANGE']
        assert f['fingerprint'] == undated_key(self.EV) == 'UNDATED_CHANGE:77'

    def test_evaluate_one_uses_the_same_key(self, svc):
        svc.repo.get_customer.return_value = {'customer_sid': 1, 'tier': 'GOLD',
                                              'valid_from_raw': '01-Jun-27'}
        svc.repo.fetch_bills.return_value = {}
        svc.repo.list_undated_events.return_value = [self.EV]
        svc.evaluate_one(1, today=TODAY)
        fps = [f['fingerprint'] for f in svc.repo.apply_findings.call_args[0][0]]
        assert 'UNDATED_CHANGE:77' in fps

    @patch(PG)
    def test_a_dismissed_one_stays_dismissed(self, mock_pg):
        conn, cur = _conn(fetchall=[(5, 1, 'UNDATED_CHANGE:77', 'dismissed', 'GOLD', None, None)])
        mock_pg.return_value = conn
        f = {'customer_sid': 1, 'fingerprint': 'UNDATED_CHANGE:77', 'kind': 'UNDATED_CHANGE',
             'current_tier': 'GOLD', 'target_tier': 'GOLD', 'approval_required': False,
             'evidence': {}}
        out = MembershipRepository().apply_findings(
            [f], {1: {'tier': 'GOLD', 'valid_from_raw': '01-Jun-27'}}, TODAY)
        assert out['created'] == 0 and out['resolved'] == 0 and out['reopened'] == 0


# ----------------------------------------------------------------------
# 5. The exchange rate must be a usable number
# ----------------------------------------------------------------------
class TestRateRefused:
    BASE = {'usd_vnd_rate': 26080, 'gold_single_usd': 5000, 'gold_annual_usd': 10000,
            'diamond_single_usd': 10000, 'diamond_annual_usd': 20000,
            'review_notice_days': 90}

    @pytest.mark.parametrize('field, value', [
        ('usd_vnd_rate', 'NaN'), ('usd_vnd_rate', 'nan'), ('usd_vnd_rate', 'inf'),
        ('usd_vnd_rate', '-Infinity'), ('usd_vnd_rate', 1e10), ('usd_vnd_rate', True),
        ('gold_single_usd', 3_000_000_000), ('diamond_annual_usd', 'inf'),
    ])
    def test_refused(self, svc, field, value):
        out = svc.update_settings({**self.BASE, field: value}, 'u')
        assert out['success'] is False and field in out['error']
        svc.repo.update_settings.assert_not_called()

    def test_a_decimal_rate_is_still_fine(self, svc):
        svc.repo.get_settings.return_value = {**USD, 'it_recipients': [], 'updated_at': None,
                                              'updated_by': None}
        assert svc.update_settings({**self.BASE, 'usd_vnd_rate': '26080.5'}, 'u')['success']
        assert svc.repo.update_settings.call_args[0][0]['usd_vnd_rate'] == 26080.5


# ----------------------------------------------------------------------
# 6. The backfill checks for history under the lock
# ----------------------------------------------------------------------
class TestBackfillUnderLock:
    EV = {'customer_sid': 1, 'old_tier': None, 'new_tier': 'GOLD', 'effective_date': TODAY,
          'source': 'snapshot', 'estimated': False, 'valid_from_raw': None, 'note': None}

    @patch(PG)
    def test_refused_when_history_exists(self, mock_pg):
        conn, cur = _conn(fetchone=(3,))
        mock_pg.return_value = conn
        with pytest.raises(HistoryNotEmpty, match='3 rows'):
            MembershipRepository().insert_backfill_events([self.EV])
        sqls = _sqls(cur)
        assert 'pg_advisory_xact_lock' in sqls[0] and 'COUNT(*) FROM membership_history' in sqls[1]
        cur.executemany.assert_not_called()
        conn.commit.assert_not_called()

    @patch(PG)
    def test_written_when_empty(self, mock_pg):
        conn, cur = _conn(fetchone=(0,))
        cur.rowcount = 1
        mock_pg.return_value = conn
        assert MembershipRepository().insert_backfill_events([self.EV]) == 1
        conn.commit.assert_called_once()
