"""
Unit tests for MembershipRepository (membership 1.0.0). DB connections mocked.
"""
import json
from datetime import date, datetime
from unittest.mock import MagicMock, patch

import pytest

from app.modules.membership.repository import MembershipRepository

ORACLE = 'app.modules.membership.repository.get_oracle_connection'
PG = 'app.modules.membership.repository.get_postgres_connection'


def _conn(fetchall=None, fetchone=None, rowcount=1):
    conn = MagicMock()
    cur = MagicMock()
    cur.fetchall.return_value = fetchall or []
    if isinstance(fetchone, list):
        cur.fetchone.side_effect = fetchone
    else:
        cur.fetchone.return_value = fetchone
    cur.rowcount = rowcount
    conn.cursor.return_value = cur
    return conn, cur


def _sqls(cur):
    return [c[0][0] for c in cur.execute.call_args_list]


class TestOracleReads:

    @patch(ORACLE)
    def test_fetch_current_tiers_normalises(self, mock_oracle):
        mock_oracle.return_value, _ = _conn(fetchall=[
            (11, 900009, ' Nguyen A ', 'diamond ', '01-Apr-24', 1),
            (12, None, None, '  ', '  ', 0),
        ])
        rows = MembershipRepository().fetch_current_tiers()
        assert rows[0] == {'customer_sid': 11, 'cust_code': '900009', 'name': 'Nguyen A',
                           'tier': 'DIAMOND', 'valid_from_raw': '01-Apr-24', 'active': True}
        assert rows[1]['tier'] is None and rows[1]['valid_from_raw'] is None
        assert rows[1]['active'] is False

    @patch(ORACLE)
    def test_fetch_monthly_spend_binds_year(self, mock_oracle):
        conn, cur = _conn(fetchall=[(11, 3, 1_500_000, 2)])
        mock_oracle.return_value = conn
        assert MembershipRepository().fetch_monthly_spend(2026) == {
            11: {3: {'revenue': 1_500_000, 'invoices': 2}}}
        assert cur.execute.call_args[0][1] == {'year_start': datetime(2026, 1, 1),
                                               'year_end': datetime(2027, 1, 1)}
        conn.close.assert_called_once()

    @patch(ORACLE)
    def test_fetch_bills_nets_returns(self, mock_oracle):
        conn, cur = _conn(fetchall=[
            (11, 900, 'A1', datetime(2026, 5, 1), 'S1', 300_000_000, 100_000_000),
            (11, 901, 'A2', date(2026, 6, 1), 'S2', 50_000_000, None),
        ])
        mock_oracle.return_value = conn
        out = MembershipRepository().fetch_bills(date(2026, 1, 1))
        assert [b['amount'] for b in out[11]] == [200_000_000, 50_000_000]
        assert out[11][0]['bill_date'] == date(2026, 5, 1) and out[11][0]['doc_sid'] == '900'
        assert cur.execute.call_args[0][1] == {'since': datetime(2026, 1, 1)}

    @patch(ORACLE)
    def test_fetch_bills_one_customer_wraps_query(self, mock_oracle):
        conn, cur = _conn(fetchall=[])
        mock_oracle.return_value = conn
        MembershipRepository().fetch_bills(date(2026, 1, 1), customer_sid=42)
        sql, params = cur.execute.call_args[0]
        assert sql.strip().startswith('SELECT * FROM (') and 'customer_sid = :sid' in sql
        assert params['sid'] == 42

    @patch(ORACLE)
    def test_oracle_connection_closed_on_error(self, mock_oracle):
        conn, cur = _conn()
        cur.execute.side_effect = RuntimeError('ORA-1')
        mock_oracle.return_value = conn
        with pytest.raises(RuntimeError):
            MembershipRepository().fetch_customer_phones()
        conn.close.assert_called_once()


class TestHistoryWrites:

    @patch(PG)
    def test_record_sync_locks_appends_and_replaces(self, mock_pg):
        conn, cur = _conn(fetchall=[(11, 'GOLD')], fetchone=(1,))
        mock_pg.return_value = conn
        current = [{'customer_sid': 11, 'cust_code': '1', 'name': 'A', 'tier': 'DIAMOND',
                    'valid_from_raw': None, 'active': True}]
        out = MembershipRepository().record_sync(current, {11: '090'}, date(2026, 12, 26))
        sqls = _sqls(cur)
        assert 'pg_advisory_xact_lock' in sqls[0]
        assert 'superseded_by IS NULL' in sqls[1]           # corrections replace the old row
        assert 'DELETE FROM membership_customers' in sqls
        events = cur.executemany.call_args_list[0][0][1]
        assert (events[0]['old_tier'], events[0]['new_tier']) == ('GOLD', 'DIAMOND')
        assert cur.executemany.call_args_list[1][0][1][0]['phone'] == '090'
        assert len(out['events']) == 1 and out['customers'] == 1
        conn.commit.assert_called_once()

    @patch(PG)
    def test_record_sync_no_change_appends_nothing(self, mock_pg):
        conn, cur = _conn(fetchall=[(11, 'GOLD')], fetchone=(1,))
        mock_pg.return_value = conn
        current = [{'customer_sid': 11, 'cust_code': '1', 'name': 'A', 'tier': 'GOLD',
                    'valid_from_raw': None, 'active': True}]
        assert MembershipRepository().record_sync(current, {}, date(2026, 12, 26))['events'] == []
        assert cur.executemany.call_count == 1               # only the customers table

    @patch(PG)
    def test_record_sync_rolls_back_on_error(self, mock_pg):
        conn, cur = _conn(fetchall=[], fetchone=(0,))
        cur.executemany.side_effect = RuntimeError('boom')
        mock_pg.return_value = conn
        current = [{'customer_sid': 11, 'cust_code': '1', 'name': 'A', 'tier': 'GOLD',
                    'valid_from_raw': None, 'active': True}]
        with pytest.raises(RuntimeError):
            MembershipRepository().record_sync(current, {}, date(2026, 12, 26))
        conn.rollback.assert_called_once()
        conn.commit.assert_not_called()

    @patch(PG)
    def test_insert_backfill_writes_date_unknown(self, mock_pg):
        conn, cur = _conn(fetchone=(0,))
        cur.rowcount = 2
        mock_pg.return_value = conn
        base = {'customer_sid': 1, 'old_tier': None, 'new_tier': 'GOLD', 'effective_date': date(2026, 12, 25),
                'source': 'snapshot', 'estimated': False, 'valid_from_raw': None, 'note': 'n'}
        assert MembershipRepository().insert_backfill_events([base, {**base, 'date_unknown': True}]) == 2
        sql, rows = cur.executemany.call_args[0]
        assert 'date_unknown' in sql and [r['date_unknown'] for r in rows] == [False, True]

    @patch(PG)
    def test_list_undated_events_skips_corrected(self, mock_pg):
        conn, cur = _conn(fetchall=[])
        mock_pg.return_value = conn
        MembershipRepository().list_undated_events()
        sql = cur.execute.call_args[0][0]
        assert 'date_unknown' in sql and 'superseded_by IS NULL' in sql

    def test_insert_backfill_empty_is_noop(self):
        assert MembershipRepository().insert_backfill_events([]) == 0

    @patch(PG)
    def test_add_correction_supersedes(self, mock_pg):
        conn, cur = _conn(fetchone=[(7, None), ('GOLD',), (99,)])
        mock_pg.return_value = conn
        out = MembershipRepository().add_correction(7, 'DIAMOND', date(2025, 3, 1),
                                                    'per manager', 'a@x', supersedes_id=5)
        assert out == {'id': 99}
        insert = next(c for c in cur.execute.call_args_list if 'INSERT INTO membership_history' in c[0][0])
        assert insert[0][1] == (7, 'GOLD', 'DIAMOND', date(2025, 3, 1), 'per manager', 'a@x')
        assert cur.execute.call_args_list[-1][0] == (
            'UPDATE membership_history SET superseded_by = %s WHERE id = %s', (99, 5))
        conn.commit.assert_called_once()

    @pytest.mark.parametrize('row,msg', [
        (None, 'does not belong'),
        ((8, None), 'does not belong'),
        ((7, 12), 'already been replaced'),
    ])
    @patch(PG)
    def test_add_correction_rejects_bad_supersede(self, mock_pg, row, msg):
        conn, cur = _conn(fetchone=row)
        mock_pg.return_value = conn
        with pytest.raises(ValueError, match=msg):
            MembershipRepository().add_correction(7, 'GOLD', date(2025, 3, 1), 'n', 'a@x', 5)
        conn.rollback.assert_called_once()

    @patch(PG)
    def test_add_correction_without_previous_event(self, mock_pg):
        conn, cur = _conn(fetchone=[None, (3,)])
        mock_pg.return_value = conn
        MembershipRepository().add_correction(7, 'GOLD', date(2024, 1, 1), 'n', 'a@x')
        insert = next(c for c in cur.execute.call_args_list if 'INSERT INTO membership_history' in c[0][0])
        assert insert[0][1][1] is None
        assert not any('superseded_by = %s' in s for s in _sqls(cur))


class TestReads:

    @patch(PG)
    def test_list_events_filters(self, mock_pg):
        conn, cur = _conn(fetchall=[])
        mock_pg.return_value = conn
        repo = MembershipRepository()
        repo.list_events(date(2026, 12, 31), customer_sid=4)
        sql, params = cur.execute.call_args[0]
        assert 'superseded_by IS NULL' in sql and params == [date(2026, 12, 31), 4]
        repo.list_events(date(2026, 12, 31), include_superseded=True)
        assert 'superseded_by IS NULL' not in cur.execute.call_args[0][0]

    @patch(PG)
    def test_get_settings_defaults_when_missing(self, mock_pg):
        conn, cur = _conn(fetchall=[])
        cur.description = [('x',)]
        mock_pg.return_value = conn
        s = MembershipRepository().get_settings()
        assert s['gold_single_usd'] == 5000 and s['updated_by'] is None

    @patch(PG)
    def test_count_alerts(self, mock_pg):
        conn, cur = _conn(fetchall=[('open', 'DOWNGRADE', 3), ('open', 'UPGRADE', 2),
                                    ('waiting', 'RENEW', 1)])
        mock_pg.return_value = conn
        assert MembershipRepository().count_alerts() == {
            'open': 5, 'approved': 0, 'rejected': 0, 'waiting': 1,
            'open_DOWNGRADE': 3, 'open_UPGRADE': 2, 'waiting_RENEW': 1}


class TestApplyFindings:

    def _finding(self, sid=1, fp='DOWNGRADE:MEMBER:GOLD:01-Dec-25'):
        return {'customer_sid': sid, 'fingerprint': fp, 'kind': 'DOWNGRADE',
                'current_tier': 'GOLD', 'target_tier': 'MEMBER',
                'approval_required': False, 'evidence': {'cumulative': 1}}

    @patch(PG)
    def test_creates_new_alert(self, mock_pg):
        conn, cur = _conn(fetchall=[])
        mock_pg.return_value = conn
        out = MembershipRepository().apply_findings([self._finding()], {}, date(2026, 12, 25))
        assert out == {'created': 1, 'resolved': 0, 'refreshed': 0, 'reopened': 0}
        insert = next(c for c in cur.execute.call_args_list if 'INSERT INTO membership_alerts' in c[0][0])
        assert insert[0][1][5] == json.dumps({'cumulative': 1})
        conn.commit.assert_called_once()

    @patch(PG)
    def test_refreshes_open_and_never_reraises_dismissed(self, mock_pg):
        fp_a, fp_b = 'DOWNGRADE:MEMBER:GOLD:01-Dec-25', 'RENEW:GOLD:GOLD:01-Nov-25'
        conn, cur = _conn(fetchall=[(10, 1, fp_a, 'waiting', 'GOLD', None, None),
                                    (11, 2, fp_b, 'dismissed', 'GOLD', None, None)])
        mock_pg.return_value = conn
        out = MembershipRepository().apply_findings(
            [self._finding(1, fp_a), self._finding(2, fp_b)], {}, date(2026, 12, 25))
        assert out == {'created': 0, 'resolved': 0, 'refreshed': 1, 'reopened': 0}
        assert not any('INSERT INTO membership_alerts' in s for s in _sqls(cur))

    @pytest.mark.parametrize('now,resolution', [
        ({'tier': 'MEMBER', 'valid_from_raw': '01-Dec-25'}, 'tier_updated'),
        ({'tier': 'GOLD', 'valid_from_raw': '01-Dec-26'}, 'tier_updated'),
        ({'tier': 'GOLD', 'valid_from_raw': '01-Dec-25'}, 'no_longer_applies'),
    ])
    @patch(PG)
    def test_resolves_alert_no_longer_found(self, mock_pg, now, resolution):
        conn, cur = _conn(fetchall=[(10, 1, 'DOWNGRADE:MEMBER:GOLD:01-Dec-25', 'open', 'GOLD', None, None)])
        mock_pg.return_value = conn
        out = MembershipRepository().apply_findings([], {1: now}, date(2026, 12, 25))
        assert out['resolved'] == 1
        assert cur.execute.call_args_list[-1][0][1] == (resolution, 10)

    @patch(PG)
    def test_corrected_undated_change_resolves_as_date_set(self, mock_pg):
        conn, cur = _conn(fetchall=[(10, 1, 'UNDATED_CHANGE:GOLD:GOLD:01-Apr-24:77', 'open', 'GOLD', None, None)])
        mock_pg.return_value = conn
        MembershipRepository().apply_findings([], {1: {'tier': 'GOLD', 'valid_from_raw': '01-Apr-24'}},
                                              date(2026, 12, 25))
        assert cur.execute.call_args_list[-1][0][1] == ('date_set', 10)

    @patch(PG)
    def test_already_closed_alert_is_left_alone(self, mock_pg):
        conn, cur = _conn(fetchall=[(10, 1, 'DOWNGRADE:MEMBER:GOLD:01-Dec-25', 'resolved', 'GOLD', None, None)])
        mock_pg.return_value = conn
        assert MembershipRepository().apply_findings([], {}, date(2026, 12, 25))['resolved'] == 0

    @patch(PG)
    def test_rolls_back_on_error(self, mock_pg):
        conn, cur = _conn(fetchall=[])
        cur.execute.side_effect = [None, None, RuntimeError('x')]
        mock_pg.return_value = conn
        with pytest.raises(RuntimeError):
            MembershipRepository().apply_findings([self._finding()], {}, date(2026, 12, 25))
        conn.rollback.assert_called_once()


class TestAlertAndExceptionWrites:

    @patch(PG)
    def test_update_alert_status_reports_missing(self, mock_pg):
        conn, cur = _conn(rowcount=0)
        mock_pg.return_value = conn
        assert MembershipRepository().update_alert_status(5, 'dismissed', 'x', 'a@x') is False
        sql, params = cur.execute.call_args[0]
        assert "status IN ('open', 'dismissed')" in sql
        assert 'UPGRADE' in params[-1] and 'RENEW' in params[-1]   # not for decision kinds

    @patch(PG)
    def test_revoke_exception(self, mock_pg):
        conn, cur = _conn(rowcount=1)
        mock_pg.return_value = conn
        assert MembershipRepository().revoke_exception(3, 'a@x') is True
        assert 'revoked_at IS NULL' in cur.execute.call_args[0][0]

    @patch(PG)
    def test_list_exceptions_active_on(self, mock_pg):
        conn, cur = _conn(fetchall=[])
        mock_pg.return_value = conn
        MembershipRepository().list_exceptions(customer_sid=1, active_on=date(2026, 12, 25))
        sql, params = cur.execute.call_args[0]
        assert 'revoked_at IS NULL' in sql and params == [1, date(2026, 12, 25)]
