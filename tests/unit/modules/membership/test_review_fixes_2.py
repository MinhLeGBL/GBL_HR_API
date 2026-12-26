"""
Second round of PR #95 review fixes (membership 1.0.0, 2026-12-25):

  1. One IT email that cannot be recorded no longer blocks every later send:
     recovery goes email by email, Send survives a recovery failure, and an
     item with no new Valid from is never sent (nor stored as one).
  2. A user's rejection lasts DECLINE_DAYS (12 months): after that the same
     condition raises the alert again, so a Member or untiered customer, whose
     fingerprint never moves, can be flagged for that tier again.
  3. Sync now answers with an error status when the run failed.
  4. Fields of the wrong type are refused (400), not a 500.
  5. The year view carries last year's closing tier (January's "from").
"""
from datetime import date, datetime
from unittest.mock import MagicMock, patch

import pytest

from app.main import create_app
from app.modules.membership.repository import DECLINE_DAYS, MembershipRepository
from app.modules.membership.rules import DEFAULT_SETTINGS
from app.modules.membership.service import MembershipService
from app.modules.membership.tracking import build_year_view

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


def _queued(**over):
    return {'id': 2, 'customer_sid': 8, 'kind': 'RENEW', 'status': 'approved',
            'current_tier': 'GOLD', 'target_tier': 'GOLD', 'tier_now': 'GOLD',
            'valid_from_raw': '01-Dec-25', 'cust_code': '8', 'name': 'C', 'phone': None,
            'approval_required': False, 'decided_by': 'system', 'status_note': None,
            'new_valid_from': None, **over}


# --------------------------------------------- 1. a stuck email blocks nothing
class TestStuckEmailBlocksNothing:

    def test_recovery_goes_on_past_an_email_it_cannot_record(self, svc):
        svc.repo.stuck_emails.return_value = [
            {'id': 55, 'created_by': 'u', 'items': [], 'result': 'ok', 'sent_at': datetime(2026, 12, 25)},
            {'id': 56, 'created_by': 'u', 'items': [], 'result': 'ok', 'sent_at': datetime(2026, 12, 25)},
            {'id': 57, 'created_by': 'v', 'items': [], 'result': None, 'sent_at': None},
        ]
        svc.repo.finish_email.side_effect = [RuntimeError('NOT NULL'), None]
        assert svc.recover_stuck_emails() == {'finished': 1, 'requeued': 1, 'failed': 1}
        assert [c[0][0] for c in svc.repo.finish_email.call_args_list] == [55, 56]

    def test_send_goes_ahead_when_recovery_fails(self, svc):
        svc.repo.stuck_emails.side_effect = RuntimeError('db hiccup')
        svc.repo.list_queue.return_value = [_queued()]
        svc.repo.claim_queue.return_value = 70
        with patch(MAILER) as get_mailer:
            get_mailer.return_value.send.return_value = 'sent to 1'
            out = svc.send_it_email('u', TODAY)
        assert out['success'] is True and out['email_id'] == 70

    @pytest.mark.parametrize('row', [
        _queued(valid_from_raw='not a date'),                                   # renew
        _queued(kind='DOWNGRADE', status='rejected', new_valid_from=None),     # extend
        _queued(kind='REVIEW_MOVED', new_valid_from=None, evidence={}),        # review
    ])
    def test_an_item_with_no_new_valid_from_is_not_sent(self, svc, row):
        svc.repo.list_queue.return_value = [row]
        assert svc._queue_items(TODAY) == []

    def test_a_missing_valid_from_item_is_still_sent(self, svc):
        svc.repo.list_queue.return_value = [_queued(kind='MISSING_VALID_FROM', valid_from_raw=None)]
        assert [i['section'] for i in svc._queue_items(TODAY)] == ['missing_valid_from']

    @patch(PG)
    def test_finish_never_stores_an_empty_valid_from(self, mock_pg):
        conn, cur = _conn()
        mock_pg.return_value = conn
        MembershipRepository().finish_email(5, [
            {'alert_id': 1, 'customer_sid': '8', 'section': 'renew', 'new_valid_from': None},
            {'alert_id': 2, 'customer_sid': '9', 'section': 'renew', 'new_valid_from': '2026-12-01'},
        ], 'u', 'ok')
        inserts = [c for c in cur.execute.call_args_list if 'INSERT INTO membership_valid_from_overrides' in c[0][0]]
        assert len(inserts) == 1 and inserts[0][0][1][1] == '2026-12-01'
        conn.commit.assert_called_once()


# ------------------------------------------------- 2. a rejection lasts a year
class TestRejectionLastsAYear:

    FP = 'UPGRADE:GOLD:MEMBER:-'

    def _finding(self):
        return {'customer_sid': 1, 'fingerprint': self.FP, 'kind': 'UPGRADE', 'current_tier': 'MEMBER',
                'target_tier': 'GOLD', 'approval_required': False, 'evidence': {'single': 15000}}

    def _apply(self, mock_pg, resolved_at, resolution='rejected'):
        conn, cur = _conn(fetchall=[(10, 1, self.FP, 'resolved', 'MEMBER', resolution, resolved_at)])
        mock_pg.return_value = conn
        return MembershipRepository().apply_findings([self._finding()], {}, TODAY), cur

    @patch(PG)
    def test_reopens_a_rejection_over_a_year_old(self, mock_pg):
        old = datetime(2025, 12, 25, 9, 0)          # exactly DECLINE_DAYS before TODAY
        assert (TODAY - old.date()).days == DECLINE_DAYS
        out, cur = self._apply(mock_pg, old)
        assert out['reopened'] == 1
        assert "status = %s, resolution = NULL" in _sqls(cur)[-1] and cur.execute.call_args[0][1][0] == 'open'

    @patch(PG)
    def test_a_recent_rejection_still_holds(self, mock_pg):
        out, cur = self._apply(mock_pg, datetime(2026, 6, 1))
        assert out['reopened'] == 0 and out['created'] == 0

    @patch(PG)
    def test_other_user_closures_never_expire(self, mock_pg):
        out, _ = self._apply(mock_pg, datetime(2020, 1, 1), resolution='sent_to_it')
        assert out['reopened'] == 0

    @patch(PG)
    def test_declined_upgrades_leaves_out_an_expired_rejection(self, mock_pg):
        conn, cur = _conn(fetchall=[(1, self.FP, datetime(2025, 12, 1)),
                                    (2, self.FP, datetime(2026, 11, 1))])
        mock_pg.return_value = conn
        assert MembershipRepository().declined_upgrades(today=TODAY) == {(2, self.FP)}

    def test_nightly_check_passes_today(self, svc):
        svc.repo.count_events.return_value = 5
        svc.repo.list_customers.return_value = {}
        svc.repo.fetch_bills.return_value = {}
        svc.repo.list_exceptions.return_value = []
        svc.repo.list_undated_events.return_value = []
        svc.repo.apply_findings.return_value = {'created': 0, 'resolved': 0, 'refreshed': 0, 'reopened': 0}
        svc.evaluate(today=TODAY)
        assert svc.repo.declined_upgrades.call_args.kwargs == {'today': TODAY}


# ---------------------------------------------------- 3. Sync now status code
class TestSyncNowStatus:

    @pytest.fixture
    def client(self):
        app = create_app()
        app.config['TESTING'] = True
        with app.test_client() as c, \
                patch('app.core.auth.middleware.auth_service.verify_token') as verify, \
                patch('app.core.auth.middleware.auth_service.get_user_by_sid') as get_user, \
                patch('app.modules.permissions.service.PermissionService.get_user_permissions_v2',
                      return_value=[{'section_code': 'MEMBERSHIP'}]):
            verify.return_value = {'sid': 1, 'email': 'it@test.com', 'role': 'employee',
                                   'role_code': 'EMPLOYEE', 'type': 'access'}
            get_user.return_value = {'sid': 1, 'role': 'employee', 'role_code': 'EMPLOYEE',
                                     'department_id': 1, 'department_code': 'IT',
                                     'department': {'id': 1, 'code': 'IT', 'name': 'IT'}}
            yield c

    @pytest.mark.parametrize('sync,evaluate,code,status', [
        ({'success': False, 'code': 'NO_BACKFILL', 'error': 'backfill first'}, None, 'NO_BACKFILL', 409),
        (RuntimeError('ORA-12541'), {'success': True}, 'SYNC_FAILED', 502),
        ({'success': True}, RuntimeError('boom'), 'EVALUATE_FAILED', 500),
    ])
    def test_a_failed_run_is_an_error(self, client, sync, evaluate, code, status):
        with patch('app.modules.membership.routes.membership_service.sync',
                   side_effect=sync if isinstance(sync, Exception) else None,
                   return_value=sync), \
                patch('app.modules.membership.routes.membership_service.evaluate',
                      side_effect=evaluate if isinstance(evaluate, Exception) else None,
                      return_value=evaluate), \
                patch('app.modules.membership.routes.membership_service.recover_stuck_emails',
                      return_value={}):
            res = client.post('/api/v1/membership/sync', headers={'Authorization': 'Bearer t'})
        body = res.get_json()
        assert res.status_code == status and body['code'] == code and body['error']
        assert 'sync' in body          # the details are still there

    def test_a_good_run_is_200(self, client):
        with patch('app.modules.membership.routes.membership_service.run_daily',
                   return_value={'success': True, 'sync': {'success': True}, 'evaluate': {'success': True}}):
            res = client.post('/api/v1/membership/sync', headers={'Authorization': 'Bearer t'})
        assert res.status_code == 200 and 'code' not in res.get_json()


# ---------------------------------------------------- 4. wrong-typed fields
class TestWrongTypes:

    def test_exception_valid_until_not_a_string(self, svc):
        out = svc.add_exception(5, {'tier': 'GOLD', 'granted_by': 'CEO', 'reason': 'x',
                                    'valid_until': 20271231}, 'u', TODAY)
        assert out == {'success': False, 'error': 'valid_until must be YYYY-MM-DD'}

    def test_exception_granted_by_not_a_string(self, svc):
        out = svc.add_exception(5, {'tier': 'GOLD', 'granted_by': 7, 'reason': 'x'}, 'u', TODAY)
        assert out['success'] is False and 'required' in out['error']

    def _settings(self, **over):
        return {'gold_single_usd': 5000, 'gold_annual_usd': 10000, 'diamond_single_usd': 10000,
                'diamond_annual_usd': 20000, 'usd_vnd_rate': 25000, 'review_notice_days': 90, **over}

    @pytest.mark.parametrize('recipients', [[123], 'x', {'a': 1}])
    def test_recipients_must_be_text(self, svc, recipients):
        if isinstance(recipients, str):
            recipients = [None, 5]
        out = svc.update_settings(self._settings(it_recipients=recipients), 'u')
        assert out['success'] is False and 'list of email addresses' in out['error']
        svc.repo.update_settings.assert_not_called()

    def test_recipients_as_text_still_split(self, svc):
        svc.repo.get_settings.return_value = {**USD, 'it_recipients': ['a@gbl.vn', 'b@gbl.vn'],
                                              'updated_at': None, 'updated_by': None}
        svc.update_settings(self._settings(it_recipients='a@gbl.vn, b@gbl.vn'), 'u')
        assert svc.repo.update_settings.call_args[0][0]['it_recipients'] == ['a@gbl.vn', 'b@gbl.vn']

    @pytest.mark.parametrize('field,value', [('gold_single_usd', 5000.5), ('review_notice_days', 30.7),
                                             ('gold_annual_usd', True)])
    def test_whole_numbers_are_not_cut_down(self, svc, field, value):
        out = svc.update_settings(self._settings(**{field: value}), 'u')
        assert out == {'success': False, 'error': f'{field} must be a number with no decimals'}

    def test_a_whole_float_is_fine(self, svc):
        svc.update_settings(self._settings(gold_single_usd=5000.0), 'u')
        assert svc.repo.update_settings.call_args[0][0]['gold_single_usd'] == 5000

    def test_note_not_a_string(self, svc):
        out = svc.add_correction(5, {'new_tier': 'GOLD', 'effective_date': '2026-01-01', 'note': 9}, 'u', TODAY)
        assert out['success'] is False and 'note' in out['error']


# ---------------------------------------------- 5. last year's closing tier
class TestPrevYearTier:

    def _ev(self, d, tier, estimated=False):
        return {'id': d.toordinal(), 'effective_date': d, 'new_tier': tier, 'date_estimated': estimated,
                'superseded_by': None, 'source': 'sync'}

    def test_row_carries_the_tier_at_last_year_end(self):
        evs = {1: [self._ev(date(2025, 3, 1), 'GOLD'), self._ev(date(2026, 1, 10), 'DIAMOND')]}
        view = build_year_view(2026, TODAY, {1: {'tier': 'DIAMOND'}}, evs, {}, date(2025, 1, 1))
        row = view['customers'][0]
        assert row['prev_year_tier'] == 'GOLD' and row['changes'][0] == 'upgrade'

    def test_none_when_not_known(self):
        evs = {1: [self._ev(date(2026, 1, 10), 'GOLD')]}
        view = build_year_view(2026, TODAY, {1: {'tier': 'GOLD'}}, evs, {}, date(2026, 1, 1))
        assert view['customers'][0]['prev_year_tier'] is None

    def test_year_defaults_to_the_local_year(self, svc):
        svc.repo.tracking_info.return_value = {'event_count': 0}
        out = svc.get_year(today=TODAY)
        assert out['code'] == 'NOT_TRACKED'          # got past the year check with 2026
        assert svc.get_year(2027, today=TODAY)['code'] == 'INVALID_YEAR'
