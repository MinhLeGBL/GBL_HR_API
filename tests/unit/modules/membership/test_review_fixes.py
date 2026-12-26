"""
Fixes from the PR #95 review (membership 1.0.0, 2026-12-25):

  1. The sync refuses to run before the one-time backfill.
  2. Send to IT refuses a dry-run mailer outside a local database.
  3. A sent email whose recording failed is finished later, not left claimed.
  4. A finding the system closed comes back when the condition returns; a
     rejected-and-closed upgrade no longer hides the customer's review.
  5. One item per customer in the Send to IT pile: a review move updates what
     waits to be sent, and a waiting item is not also in the alert list.
  6. The strongest active exception applies, not the newest.
"""
import json
from datetime import date, datetime
from unittest.mock import MagicMock, patch

import pytest

from app.core.mail import DryRunMailer
from app.modules.membership.repository import MembershipRepository
from app.modules.membership.rules import (DEFAULT_SETTINGS, evaluate_customer,
                                          strongest_exception)
from app.modules.membership.service import MembershipService

TODAY = date(2026, 12, 25)
PG = 'app.modules.membership.repository.get_postgres_connection'
MAILER = 'app.core.mail.get_mailer'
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
    s.repo.stuck_emails.return_value = []
    s.repo.get_settings.return_value = {**USD, 'it_recipients': ['it@gbl.vn'],
                                        'updated_at': None, 'updated_by': None}
    return s


# ------------------------------------------------------------- 1. backfill first
class TestSyncNeedsBackfill:

    def test_refuses_while_history_is_empty(self, svc):
        svc.repo.count_events.return_value = 0
        out = svc.sync(today=TODAY)
        assert out['success'] is False and out['code'] == 'NO_BACKFILL'
        svc.repo.record_sync.assert_not_called()
        assert 'membership_backfill' in svc.repo.log_run.call_args[0][4]

    def test_allow_initial_starts_without_backfill(self, svc):
        svc.repo.count_events.return_value = 0
        svc.repo.record_sync.return_value = {'customers': 1, 'events': []}
        assert svc.sync(today=TODAY, allow_initial=True)['success'] is True

    def test_daily_run_skips_the_check_before_the_backfill(self, svc):
        svc.repo.count_events.return_value = 0
        out = svc.run_daily()
        assert out['success'] is False and out['sync']['code'] == 'NO_BACKFILL'
        assert 'skipped' in out['evaluate']['error']
        svc.repo.apply_findings.assert_not_called()

    def test_runs_once_history_exists(self, svc):
        svc.repo.count_events.return_value = 5114
        svc.repo.record_sync.return_value = {'customers': 3, 'events': []}
        assert svc.sync(today=TODAY)['success'] is True


# ---------------------------------------------------------- 2. no dry-run sends
class TestDryRunSend:

    QUEUE = [{'id': 2, 'customer_sid': 8, 'kind': 'RENEW', 'status': 'approved',
              'current_tier': 'GOLD', 'target_tier': 'GOLD', 'tier_now': 'GOLD',
              'valid_from_raw': '01-Dec-25', 'cust_code': '8', 'name': 'C', 'phone': None,
              'approval_required': False, 'decided_by': 'system', 'status_note': None,
              'new_valid_from': None}]

    @pytest.mark.parametrize('env', ['remote', 'production'])
    def test_refused_against_a_shared_database(self, svc, env, monkeypatch):
        monkeypatch.setenv('FLASK_ENV', env)
        svc.repo.list_queue.return_value = self.QUEUE
        with patch(MAILER, return_value=DryRunMailer()):
            out = svc.send_it_email('u', TODAY)
            assert out['code'] == 'MAIL_NOT_READY' and 'MAIL_BACKEND=smtp' in out['error']
            assert svc._mail_mode().startswith('error')
        svc.repo.claim_queue.assert_not_called()

    @pytest.mark.parametrize('env', ['development', 'testing'])
    def test_allowed_on_a_local_database(self, svc, env, monkeypatch):
        monkeypatch.setenv('FLASK_ENV', env)
        with patch(MAILER, return_value=DryRunMailer()):
            assert svc._mail_mode() == 'dryrun'

    def test_real_smtp_is_never_blocked(self, svc, monkeypatch):
        monkeypatch.setenv('FLASK_ENV', 'remote')
        with patch(MAILER, return_value=MagicMock()):
            assert svc._mail_mode() == 'smtp'


# ------------------------------------------------------ 3. stuck after sending
class TestUnrecordedSend:

    def _send(self, svc):
        svc.repo.list_queue.return_value = TestDryRunSend.QUEUE
        svc.repo.claim_queue.return_value = 55
        with patch(MAILER) as get_mailer:
            get_mailer.return_value.send.return_value = 'sent to 1'
            return svc.send_it_email('u', TODAY)

    def test_a_transient_failure_is_retried(self, svc):
        svc.repo.finish_email.side_effect = [RuntimeError('reset'), None]
        out = self._send(svc)
        assert out['success'] is True and 'recorded' not in out
        assert svc.repo.finish_email.call_count == 2
        svc.repo.mark_email_unrecorded.assert_not_called()

    def test_a_lasting_failure_is_noted_for_recovery(self, svc):
        svc.repo.finish_email.side_effect = RuntimeError('tunnel down')
        out = self._send(svc)
        assert out['success'] is True and out['recorded'] is False and out['warning']
        assert svc.repo.finish_email.call_count == 3
        email_id, result, error = svc.repo.mark_email_unrecorded.call_args[0]
        assert (email_id, result) == (55, 'sent to 1') and 'tunnel down' in error
        svc.repo.fail_email.assert_not_called()       # the mail went out: never re-queued

    def test_recovery_finishes_a_sent_email_and_requeues_an_unsent_one(self, svc):
        items = [{'alert_id': 2, 'section': 'renew'}]
        svc.repo.stuck_emails.return_value = [
            {'id': 55, 'created_by': 'u', 'items': items, 'result': 'sent to 1',
             'sent_at': datetime(2026, 12, 25, 10, 0)},
            {'id': 56, 'created_by': 'v', 'items': [], 'result': None, 'sent_at': None},
        ]
        assert svc.recover_stuck_emails() == {'finished': 1, 'requeued': 1, 'failed': 0}
        svc.repo.finish_email.assert_called_once_with(55, items, 'u', 'sent to 1')
        assert svc.repo.fail_email.call_args[0][0] == 56

    def test_send_recovers_first(self, svc):
        svc.repo.finish_email.return_value = None
        self._send(svc)
        svc.repo.stuck_emails.assert_called_once_with(30)

    @patch(PG)
    def test_stuck_query_and_unrecorded_mark(self, mock_pg):
        conn, cur = _conn(fetchall=[(55, 'u', json.dumps([{'alert_id': 2}]), 'ok', None)])
        cur.description = [('id',), ('created_by',), ('items',), ('result',), ('sent_at',)]
        mock_pg.return_value = conn
        rows = MembershipRepository().stuck_emails(30)
        assert rows[0]['items'] == [{'alert_id': 2}]
        assert "status = 'sending'" in _sqls(cur)[0] and cur.execute.call_args[0][1] == (30,)
        MembershipRepository().mark_email_unrecorded(55, 'ok', 'boom')
        assert "status = 'sending'" in _sqls(cur)[-1] and 'sent_at = NOW()' in _sqls(cur)[-1]


# ----------------------------------------------------- 4. findings that return
class TestFindingsReturn:

    def _finding(self, fp, kind='DOWNGRADE'):
        return {'customer_sid': 1, 'fingerprint': fp, 'kind': kind, 'current_tier': 'DIAMOND',
                'target_tier': 'GOLD', 'approval_required': False, 'evidence': {'cumulative': 1}}

    @pytest.mark.parametrize('resolution', ['no_longer_applies', 'tier_updated', 'date_set'])
    @patch(PG)
    def test_reopens_what_the_system_closed(self, mock_pg, resolution):
        fp = 'DOWNGRADE:GOLD:DIAMOND:2025-12-01'
        conn, cur = _conn(fetchall=[(10, 1, fp, 'resolved', 'DIAMOND', resolution, None)])
        mock_pg.return_value = conn
        out = MembershipRepository().apply_findings([self._finding(fp)], {}, TODAY)
        assert out == {'created': 0, 'resolved': 0, 'refreshed': 0, 'reopened': 1}
        sql, params = cur.execute.call_args_list[-1][0]
        assert 'resolution = NULL' in sql and 'it_email_id = NULL' in sql
        assert params[0] == 'open' and params[-1] == 10

    @patch(PG)
    def test_reopened_renewal_is_approved_again(self, mock_pg):
        fp = 'RENEW:GOLD:GOLD:2025-12-01'
        conn, cur = _conn(fetchall=[(10, 1, fp, 'resolved', 'GOLD', 'no_longer_applies', None)])
        mock_pg.return_value = conn
        MembershipRepository().apply_findings([self._finding(fp, kind='RENEW')], {}, TODAY)
        params = cur.execute.call_args_list[-1][0][1]
        assert params[0] == 'approved' and params[5] == 'system'

    @pytest.mark.parametrize('status,resolution', [
        ('dismissed', None), ('resolved', 'rejected'), ('resolved', 'sent_to_it'),
        ('resolved', 'review_moved'),
    ])
    @patch(PG)
    def test_never_reraises_a_user_decision(self, mock_pg, status, resolution):
        fp = 'DOWNGRADE:GOLD:DIAMOND:2025-12-01'
        conn, cur = _conn(fetchall=[(10, 1, fp, status, 'DIAMOND', resolution, None)])
        mock_pg.return_value = conn
        out = MembershipRepository().apply_findings([self._finding(fp)], {}, TODAY)
        assert out == {'created': 0, 'resolved': 0, 'refreshed': 0, 'reopened': 0}
        assert not any('UPDATE membership_alerts' in s or 'INSERT' in s for s in _sqls(cur))

    def test_rules_skip_upgrade_lets_the_review_run(self):
        cust = {'customer_sid': 1, 'tier': 'GOLD', 'valid_from_raw': '2025-12-01'}
        bills = [{'bill_date': date(2026, 11, 1), 'amount': 12000, 'doc_no': 1, 'store_code': 'S'}]
        assert [f['kind'] for f in evaluate_customer(cust, bills, USD, TODAY)] == ['UPGRADE']
        out = evaluate_customer(cust, bills, USD, TODAY, skip_upgrade=True)
        assert [(f['kind'], f['target_tier']) for f in out] == [('RENEW', 'GOLD')]

    def test_a_rejected_closed_upgrade_does_not_hide_the_review(self, svc):
        cust = {'customer_sid': 1, 'tier': 'GOLD', 'valid_from_raw': '2025-12-01'}
        bills = [{'bill_date': date(2026, 11, 1), 'amount': 12000, 'doc_no': 1, 'store_code': 'S'}]
        upgrade = evaluate_customer(cust, bills, USD, TODAY)[0]
        declined = {(1, upgrade['target_tier'])}   # (customer, tier) since review 3
        out = svc._findings(1, cust, bills, USD, TODAY, None, declined)
        assert [f['kind'] for f in out] == ['RENEW']
        assert [f['kind'] for f in svc._findings(1, cust, bills, USD, TODAY, None, set())] == ['UPGRADE']

    @patch(PG)
    def test_declined_upgrades_query(self, mock_pg):
        conn, cur = _conn(fetchall=[(1, 'UPGRADE:DIAMOND:GOLD:2025-12-01', datetime(2026, 12, 1))])
        mock_pg.return_value = conn
        assert MembershipRepository().declined_upgrades(today=TODAY) == {(1, 'UPGRADE:DIAMOND:GOLD:2025-12-01')}
        assert "resolution = 'rejected'" in _sqls(cur)[0]


# --------------------------------------- 5. one item per customer in the pile
class TestOneItemPerCustomer:
    """User, 2026-12-25: a review move updates what is waiting to be sent, and
    nothing waiting to be sent also shows in the alert list."""

    def test_active_list_leaves_out_what_waits_to_be_sent(self, svc):
        svc.repo.list_alerts.return_value = []
        svc.list_alerts('active')
        assert svc.repo.list_alerts.call_args[0][0] == ['open', 'waiting']
        svc.list_alerts('queued')
        assert svc.repo.list_alerts.call_args[0][0] == ['approved', 'rejected']

    def test_upgrade_with_a_moved_review_sends_the_new_valid_from(self, svc):
        svc.repo.list_queue.return_value = [{
            'id': 60, 'customer_sid': 7, 'kind': 'UPGRADE', 'status': 'approved', 'current_tier': 'GOLD',
            'target_tier': 'DIAMOND', 'tier_now': 'GOLD', 'valid_from_raw': '2026-03-01', 'cust_code': '7',
            'name': 'C', 'phone': None, 'approval_required': False, 'decided_by': 'u',
            'status_note': 'Review moved to 2027-06-01', 'new_valid_from': date(2026, 6, 1)}]
        item = svc._queue_items(TODAY)[0]
        assert (item['section'], item['new_valid_from']) == ('upgrade', '2026-06-01')

    def test_plain_upgrade_still_starts_on_the_send_date(self, svc):
        svc.repo.list_queue.return_value = [{
            'id': 61, 'customer_sid': 8, 'kind': 'UPGRADE', 'status': 'approved', 'current_tier': None,
            'target_tier': 'GOLD', 'tier_now': None, 'valid_from_raw': None, 'cust_code': '8', 'name': 'D',
            'phone': None, 'approval_required': False, 'decided_by': 'u', 'status_note': None,
            'new_valid_from': None}]
        assert svc._queue_items(TODAY)[0]['new_valid_from'] == TODAY.isoformat()

    @patch(PG)
    def test_no_alert_raised_beside_a_queued_move(self, mock_pg):
        move_fp = 'REVIEW_MOVED:2027-06-01:2026122510'
        conn, cur = _conn(fetchall=[(50, 7, move_fp, 'approved', 'GOLD', None, None)])
        mock_pg.return_value = conn
        f = {'customer_sid': 7, 'fingerprint': 'UPGRADE:DIAMOND:GOLD:2026-03-01', 'kind': 'UPGRADE',
             'current_tier': 'GOLD', 'target_tier': 'DIAMOND', 'approval_required': False, 'evidence': {}}
        out = MembershipRepository().apply_findings([f], {}, TODAY)
        assert out['created'] == 0 and not any('INSERT' in s for s in _sqls(cur))

    @patch(PG)
    def test_others_are_still_raised(self, mock_pg):
        conn, cur = _conn(fetchall=[(50, 7, 'REVIEW_MOVED:2027-06-01:x', 'approved', 'GOLD', None, None)])
        mock_pg.return_value = conn
        f = {'customer_sid': 8, 'fingerprint': 'UPGRADE:GOLD:-:-', 'kind': 'UPGRADE',
             'current_tier': None, 'target_tier': 'GOLD', 'approval_required': False, 'evidence': {}}
        assert MembershipRepository().apply_findings([f], {}, TODAY)['created'] == 1


# ----------------------------------------------------- 6. strongest exception
class TestStrongestException:

    def _ex(self, tier, until=None, revoked=None):
        return {'tier': tier, 'valid_until': until, 'revoked_at': revoked}

    def test_a_newer_gold_does_not_hide_an_older_diamond(self):
        gold, diamond = self._ex('GOLD'), self._ex('DIAMOND')
        assert strongest_exception([gold, diamond], TODAY) is diamond

    def test_expired_or_revoked_do_not_count(self):
        gold = self._ex('GOLD')
        assert strongest_exception([self._ex('DIAMOND', until=date(2026, 1, 1)), gold], TODAY) is gold
        assert strongest_exception([self._ex('DIAMOND', revoked=datetime(2026, 1, 1)), gold], TODAY) is gold
        assert strongest_exception([], TODAY) is None

    def test_evaluate_uses_the_strongest(self, svc):
        svc.repo.list_customers.return_value = {7: {'customer_sid': 7, 'tier': 'DIAMOND',
                                                    'valid_from_raw': '2025-12-01'}}
        svc.repo.fetch_bills.return_value = {}
        svc.repo.list_exceptions.return_value = [   # newest first
            {'customer_sid': 7, **self._ex('GOLD')}, {'customer_sid': 7, **self._ex('DIAMOND')}]
        svc.repo.list_undated_events.return_value = []
        svc.repo.apply_findings.return_value = {'created': 0, 'resolved': 0, 'refreshed': 0}
        svc.evaluate(today=TODAY)
        assert svc.repo.apply_findings.call_args[0][0] == []       # covered: no DOWNGRADE

    def test_customer_dialog_uses_the_strongest(self, svc):
        svc.repo.get_customer.return_value = {'customer_sid': 7, 'tier': 'DIAMOND',
                                              'valid_from_raw': '2025-12-01', 'synced_at': None}
        svc.repo.fetch_bills.return_value = {}
        svc.repo.list_exceptions.return_value = [
            {'id': 2, 'customer_sid': 7, 'created_at': None, **self._ex('GOLD')},
            {'id': 1, 'customer_sid': 7, 'created_at': None, **self._ex('DIAMOND')}]
        svc.repo.list_events.return_value = []
        svc.repo.list_alerts.return_value = []
        assert svc.get_customer(7, today=TODAY)['standing']['findings'] == []
