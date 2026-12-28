"""
Moving a customer's review date (membership 1.0.0, user 2026-12-25).

The user opens the customer, edits the review date to a later day and saves.
The move goes to the Send to IT pile FIRST (IT sets Valid from = new review - 1
year); the customer's open downgrade / renew / at-risk alerts close for now.
Once the email is sent the tool holds the new Valid from and re-checks the
customer, so one whose new review is near shows as AT_RISK.
"""
import json
from datetime import date, datetime
from unittest.mock import MagicMock, patch

import pytest

from app.core.mail import DryRunMailer
from app.modules.membership import it_email
from app.modules.membership.repository import MembershipRepository
from app.modules.membership.rules import DEFAULT_SETTINGS, minus_one_year
from app.modules.membership.service import MembershipService

TODAY = date(2026, 12, 25)
USD = {**DEFAULT_SETTINGS, 'usd_vnd_rate': 1, 'it_recipients': ['it@gbl.vn'],
       'updated_at': None, 'updated_by': None}
PG = 'app.modules.membership.repository.get_postgres_connection'
MAILER = 'app.core.mail.get_mailer'


def _gold(vf='01-Dec-25', **extra):
    return {'customer_sid': 7, 'cust_code': '7', 'name': 'A', 'phone': None, 'tier': 'GOLD',
            'valid_from_raw': vf, 'active': True, 'synced_at': datetime(2026, 12, 25), **extra}


def _conn(fetchall=None, fetchone=None):
    conn = MagicMock()
    cur = conn.cursor.return_value
    cur.fetchall.return_value = fetchall or []
    if isinstance(fetchone, list):
        cur.fetchone.side_effect = fetchone
    else:
        cur.fetchone.return_value = fetchone
    return conn, cur


@pytest.fixture
def svc():
    s = MembershipService()
    s.repo = MagicMock()
    s.repo.valid_from_overrides.return_value = {}
    s.repo.get_settings.return_value = USD
    s.repo.get_customer.return_value = _gold()
    s.repo.list_alerts.return_value = []
    s.repo.fetch_bills.return_value = {}
    s.repo.list_exceptions.return_value = []
    s.repo.list_undated_events.return_value = []
    s.repo.move_review.return_value = (50, None)
    s.repo.apply_findings.return_value = {'created': 1, 'resolved': 0, 'refreshed': 0}
    return s


class TestRules:

    @pytest.mark.parametrize('d,expected', [
        (date(2027, 3, 1), date(2026, 3, 1)), (date(2028, 2, 29), date(2027, 2, 28))])
    def test_minus_one_year(self, d, expected):
        assert minus_one_year(d) == expected


class TestSetReviewDate:

    def test_queues_the_move_for_it(self, svc):
        out = svc.set_review_date(7, {'review_date': '2027-03-01', 'note': ' CEO '}, 'u@x', TODAY)
        assert out == {'success': True, 'alert_id': 50, 'updated': None, 'review_date': '2027-03-01',
                       'previous_review_date': '2026-12-01', 'valid_from': '2025-12-01',
                       'new_valid_from': '2026-03-01'}
        sid, tier, new_vf, evidence, note, user = svc.repo.move_review.call_args[0]
        assert (sid, tier, new_vf, note, user) == (7, 'GOLD', date(2026, 3, 1), 'CEO', 'u@x')
        assert evidence['review_date'] == '2027-03-01'
        # Nothing takes effect yet: no re-check before IT is told.
        svc.repo.apply_findings.assert_not_called()

    def test_starts_from_the_tools_own_valid_from(self, svc):
        svc.repo.valid_from_overrides.return_value = {
            7: {'valid_from': date(2026, 12, 1), 'previous_raw': '01-Dec-25'}}
        out = svc.set_review_date(7, {'review_date': '2028-01-15'}, 'u', TODAY)
        assert out['previous_review_date'] == '2027-12-01' and out['new_valid_from'] == '2027-01-15'

    @pytest.mark.parametrize('body,msg', [
        ({'review_date': 'soon'}, 'YYYY-MM-DD'),
        ({'review_date': '2026-12-25'}, 'after today'),
        ({'review_date': '2026-01-01'}, 'after today'),
        ({'review_date': '2031-01-01'}, '3 years'),
    ])
    def test_rejects_bad_dates(self, svc, body, msg):
        out = svc.set_review_date(7, body, 'u', TODAY)
        assert out['success'] is False and msg in out['error']
        svc.repo.move_review.assert_not_called()

    def test_same_date_is_refused(self, svc):
        svc.repo.get_customer.return_value = _gold('01-Jan-26')
        assert 'already the review date' in svc.set_review_date(7, {'review_date': '2027-01-01'}, 'u', TODAY)['error']

    @pytest.mark.parametrize('cust', [_gold(tier='MEMBER'), _gold(vf=None)])
    def test_needs_a_vip_with_valid_from(self, svc, cust):
        svc.repo.get_customer.return_value = cust
        assert 'Gold or Diamond' in svc.set_review_date(7, {'review_date': '2027-06-01'}, 'u', TODAY)['error']

    def test_not_after_a_change_was_emailed(self, svc):
        svc.repo.list_alerts.side_effect = lambda statuses, **kw: [{'id': 1}] if statuses == ['waiting'] else []
        assert 'already emailed' in svc.set_review_date(7, {'review_date': '2027-06-01'}, 'u', TODAY)['error']
        svc.repo.list_alerts.assert_any_call(['waiting'], customer_sid=7)

    def test_a_second_move_updates_the_first(self, svc):
        svc.repo.move_review.return_value = (50, 'review')
        out = svc.set_review_date(7, {'review_date': '2027-06-01'}, 'u', TODAY)
        assert out['success'] is True and (out['alert_id'], out['updated']) == (50, 'review')

    def test_refused_only_while_its_email_is_being_sent(self, svc):
        svc.repo.move_review.return_value = (None, None)
        assert 'being sent right now' in svc.set_review_date(7, {'review_date': '2027-06-01'}, 'u', TODAY)['error']

    def test_unknown_customer(self, svc):
        svc.repo.get_customer.return_value = None
        assert svc.set_review_date(7, {'review_date': '2027-06-01'}, 'u', TODAY)['code'] == 'NOT_FOUND'

    def test_undo_cancels_moves_too(self, svc):
        svc.repo.undo_decisions.return_value = 1
        svc.repo.cancel_review_moves.return_value = 1
        assert svc.decide([1, 50], 'undo', None, 'u', TODAY) == {'success': True, 'updated': 2, 'skipped': 0}
        svc.repo.cancel_review_moves.assert_called_once_with([1, 50], 'u')


class TestSendThenRecheck:

    MOVE = {'id': 50, 'customer_sid': 7, 'kind': 'REVIEW_MOVED', 'status': 'approved',
            'current_tier': 'GOLD', 'target_tier': 'GOLD', 'tier_now': 'GOLD',
            'valid_from_raw': '01-Dec-25', 'cust_code': '7', 'name': 'A', 'phone': None,
            'approval_required': False, 'decided_by': 'u@x', 'status_note': 'CEO',
            'new_valid_from': date(2026, 3, 1),
            'evidence': {'review_date': '2027-03-01', 'previous_review_date': '2026-12-01'}}

    def test_preview_lists_it_in_its_own_section(self, svc):
        svc.repo.list_queue.return_value = [self.MOVE]
        with patch(MAILER, return_value=DryRunMailer()):
            out = svc.it_email_preview(TODAY)
        item = out['sections']['review'][0]
        assert item['new_valid_from'] == '2026-03-01' and item['review_date'] == '2027-03-01'

    def test_send_then_recheck_raises_at_risk(self, svc):
        svc.repo.list_queue.return_value = [self.MOVE]
        svc.repo.claim_queue.return_value = 9
        # After the send the tool holds Valid from 2026-03-01 -> review 2027-03-01,
        # 66 days away with no spend: AT_RISK.
        svc.repo.finish_email.side_effect = lambda *a: svc.repo.valid_from_overrides.configure_mock(
            return_value={7: {'valid_from': date(2026, 3, 1), 'previous_raw': '01-Dec-25'}})
        mailer = DryRunMailer()
        with patch(MAILER, return_value=mailer):
            out = svc.send_it_email('u@x', TODAY)
        assert out['success'] is True and out['rechecked'] == {'7': ['AT_RISK']}
        from io import BytesIO
        from openpyxl import load_workbook
        xlsx = next(mailer.sent[0][0].iter_attachments()).get_content()
        renew = load_workbook(BytesIO(xlsx))['Renew']
        assert renew['G2'].value.date() == date(2026, 3, 1)
        assert renew['H2'].value == 'Review date moved (next review 01-Mar-27)'
        findings = svc.repo.apply_findings.call_args[0][0]
        assert findings[0]['fingerprint'] == 'AT_RISK:GOLD:GOLD:2026-03-01'
        assert svc.repo.apply_findings.call_args[1] == {'customer_sid': 7}


class TestEmailBuilder:

    def test_review_goes_to_the_renew_sheet(self):
        assert it_email.section_of('REVIEW_MOVED', 'approved') == 'review'
        assert dict(it_email.SHEETS)['Renew'] == ('renew', 'extend', 'review', 'valid_from', 'missing_valid_from')


class TestRepository:

    @patch(PG)
    def test_new_move_queues_and_closes_unsent_alerts(self, mock_pg):
        conn, cur = _conn()
        cur.fetchone.side_effect = [None, (50,)]
        mock_pg.return_value = conn
        ev = {'review_date': '2027-03-01'}
        assert MembershipRepository().move_review(7, 'GOLD', date(2026, 3, 1), ev, 'CEO', 'u') == (50, None)
        calls = cur.execute.call_args_list
        insert = next(c for c in calls if 'INSERT INTO membership_alerts' in c[0][0])
        assert insert[0][1][1] == 'REVIEW_MOVED' and json.loads(insert[0][1][4]) == ev
        close = calls[-1]
        assert "resolution = 'review_moved'" in close[0][0] and 'it_email_id IS NULL' in close[0][0]
        assert close[0][1][0] == 50 and close[0][1][3] == ['DOWNGRADE', 'RENEW', 'AT_RISK', 'UPGRADE',
                                                                  'VALID_FROM_UPDATE']
        conn.commit.assert_called_once()

    @patch(PG)
    def test_a_queued_move_is_updated_in_place(self, mock_pg):
        conn, cur = _conn(fetchone=(50, 'REVIEW_MOVED', None))
        mock_pg.return_value = conn
        ev = {'review_date': '2027-06-01'}
        assert MembershipRepository().move_review(7, 'GOLD', date(2026, 6, 1), ev, 'CEO', 'u') == (50, 'review')
        sql, params = cur.execute.call_args_list[-1][0]
        assert sql.strip().startswith('UPDATE membership_alerts') and 'evidence = %s' in sql
        assert json.loads(params[0]) == ev and params[1] == date(2026, 6, 1) and params[-1] == 50
        assert not any('INSERT' in c[0][0] for c in cur.execute.call_args_list)

    @patch(PG)
    def test_an_approved_upgrade_takes_the_new_valid_from(self, mock_pg):
        conn, cur = _conn(fetchone=(60, 'UPGRADE', None))
        mock_pg.return_value = conn
        out = MembershipRepository().move_review(7, 'GOLD', date(2026, 6, 1),
                                                 {'review_date': '2027-06-01'}, None, 'u')
        assert out == (60, 'upgrade')
        sql, params = cur.execute.call_args_list[-1][0]
        assert 'new_valid_from = %s' in sql and params[0] == date(2026, 6, 1)
        assert params[1] == 'Review moved to 2027-06-01' and params[-1] == 60

    @patch(PG)
    def test_refused_while_in_an_email_being_sent(self, mock_pg):
        conn, cur = _conn(fetchone=(50, 'REVIEW_MOVED', 77))
        mock_pg.return_value = conn
        assert MembershipRepository().move_review(7, 'GOLD', date(2026, 3, 1),
                                                  {'review_date': 'x'}, None, 'u') == (None, None)
        conn.rollback.assert_called_once()

    @patch(PG)
    def test_cancel_restores_the_closed_alerts(self, mock_pg):
        conn, cur = _conn(fetchall=[(50,)])
        mock_pg.return_value = conn
        assert MembershipRepository().cancel_review_moves([50, 1], 'u') == 1
        restore = cur.execute.call_args_list[-1]
        assert 'superseded_by_alert = ANY' in restore[0][0] and restore[0][1][-1] == [50]

    @patch(PG)
    def test_cancel_nothing(self, mock_pg):
        conn, cur = _conn(fetchall=[])
        mock_pg.return_value = conn
        assert MembershipRepository().cancel_review_moves([1], 'u') == 0
        assert cur.execute.call_count == 1

    @patch(PG)
    def test_nightly_check_never_closes_a_queued_move(self, mock_pg):
        conn, cur = _conn(fetchall=[(50, 7, 'REVIEW_MOVED:2027-03-01:2026122509', 'approved', 'GOLD', None, None)])
        mock_pg.return_value = conn
        assert MembershipRepository().apply_findings([], {}, TODAY)['resolved'] == 0

    @patch(PG)
    def test_sending_resolves_the_move_and_holds_the_valid_from(self, mock_pg):
        conn, cur = _conn()
        mock_pg.return_value = conn
        MembershipRepository().finish_email(9, [{'alert_id': 50, 'customer_sid': '7', 'section': 'review',
                                                 'new_valid_from': '2026-03-01', 'rp_valid_from': '01-Dec-25'}],
                                            'u', 'sent')
        calls = cur.execute.call_args_list
        assert calls[0][0][1][0] == 'sent_to_it'
        assert calls[1][0][1] == ('7', '2026-03-01', '01-Dec-25', 50, 'u')


class TestInit:

    @patch('app.modules.membership.service.get_postgres_connection')
    def test_adds_the_link_column(self, mock_pg):
        conn = MagicMock()
        mock_pg.return_value = conn
        assert MembershipService().init_database() == {'success': True}
        sql = '\n'.join(c[0][0] for c in conn.cursor.return_value.execute.call_args_list)
        assert 'ADD COLUMN IF NOT EXISTS superseded_by_alert BIGINT' in sql
