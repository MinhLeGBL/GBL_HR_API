"""
The approve/reject workflow and the single IT email (membership 1.0.0, user 2026-12-25).

  * UPGRADE / DOWNGRADE: a user approves or rejects them.
  * RENEW / MISSING_VALID_FROM: approved automatically.
  * A rejection keeps the tier and moves Valid from on 12 months, recorded by
    the tool and listed in the email for IT.
  * One button emails IT the whole queue. Renewals and rejections are then
    resolved; approved changes wait for the nightly sync to see them.
"""
import json
from datetime import date, datetime
from unittest.mock import MagicMock, patch

import pytest

from app.core.mail import DryRunMailer, MailError
from app.modules.membership import it_email
from app.modules.membership.repository import MembershipRepository
from app.modules.membership.rules import DEFAULT_SETTINGS, latest_anniversary, vf_key
from app.modules.membership.service import MembershipService, apply_override

TODAY = date(2026, 12, 25)
PG = 'app.modules.membership.repository.get_postgres_connection'
MAILER = 'app.core.mail.get_mailer'


def _conn(fetchall=None, fetchone=None, rowcount=1):
    conn = MagicMock()
    cur = MagicMock()
    cur.fetchall.return_value = fetchall or []
    cur.fetchone.return_value = fetchone
    cur.rowcount = rowcount
    conn.cursor.return_value = cur
    return conn, cur


def _sqls(cur):
    return [c[0][0] for c in cur.execute.call_args_list]


def _alert(id_=1, kind='DOWNGRADE', status='open', tier='GOLD', target='MEMBER',
           vf='01-Dec-24', sid=7, **extra):
    return {'id': id_, 'customer_sid': sid, 'kind': kind, 'status': status,
            'current_tier': tier, 'target_tier': target, 'tier_now': tier,
            'valid_from_raw': vf, 'cust_code': str(sid), 'name': f'Cust {sid}',
            'phone': '0901', 'approval_required': False, 'decided_by': 'u@x',
            'status_note': None, 'new_valid_from': None, **extra}


@pytest.fixture
def svc():
    s = MembershipService()
    s.repo = MagicMock()
    s.repo.valid_from_overrides.return_value = {}
    s.repo.get_settings.return_value = {**DEFAULT_SETTINGS, 'it_recipients': ['it@gbl.vn'],
                                        'updated_at': None, 'updated_by': None}
    return s


# ---------------------------------------------------------------------- rules
class TestRules:

    @pytest.mark.parametrize('vf,expected', [
        (date(2026, 6, 1), date(2026, 6, 1)),      # first year still running
        (date(2025, 12, 25), date(2026, 12, 25)),  # review due today
        (date(2025, 12, 1), date(2026, 12, 1)),    # normal: 12 months on
        (date(2024, 3, 1), date(2026, 3, 1)),      # review missed in 2025: rolls twice
        (date(2024, 2, 29), date(2026, 2, 28)),    # leap day
    ])
    def test_latest_anniversary(self, vf, expected):
        assert latest_anniversary(vf, TODAY) == expected

    @pytest.mark.parametrize('raw,key', [
        ('01-Dec-25', '2025-12-01'), ('2025-12-01', '2025-12-01'),
        ('soon', 'soon'), (None, '-'), ('  ', '-'),
    ])
    def test_vf_key(self, raw, key):
        assert vf_key(raw) == key


class TestApplyOverride:

    OV = {'valid_from': date(2026, 12, 1), 'previous_raw': '01-Dec-25'}

    def test_applies_while_retail_pro_unchanged(self):
        c = apply_override({'valid_from_raw': '01-Dec-25'}, self.OV)
        assert c['valid_from_raw'] == '2026-12-01' and c['valid_from_source'] == 'tool'
        assert c['rp_valid_from'] == '01-Dec-25'

    def test_retail_pro_wins_once_it_changes(self):
        c = apply_override({'valid_from_raw': '15-Dec-26'}, self.OV)
        assert c['valid_from_raw'] == '15-Dec-26' and c['valid_from_source'] == 'retail_pro'

    def test_blank_previous_matches_blank(self):
        c = apply_override({'valid_from_raw': None},
                           {'valid_from': date(2026, 1, 1), 'previous_raw': None})
        assert c['valid_from_raw'] == '2026-01-01'

    @pytest.mark.parametrize('raw,rolled', [('07-Jul-24', '2026-07-07'), ('01-May-24', '2026-05-01'), ('15-Dec-24', '2025-12-15')])
    def test_an_old_retail_pro_date_rolls_forward(self, raw, rolled):
        c = apply_override({'valid_from_raw': raw}, None)
        assert c['valid_from_raw'] == rolled and c['valid_from_source'] == 'rolled'
        assert c['rp_valid_from'] == raw

    def test_a_date_already_after_the_baseline_is_kept(self):
        c = apply_override({'valid_from_raw': '10-Dec-26'}, None)
        assert c['valid_from_raw'] == '10-Dec-26' and c['valid_from_source'] == 'retail_pro'

    def test_unparseable_is_left_alone(self):
        c = apply_override({'valid_from_raw': 'soon'}, None)
        assert c['valid_from_raw'] == 'soon' and c['valid_from_source'] == 'retail_pro'

    def test_tool_date_wins_over_the_roll(self):
        c = apply_override({'valid_from_raw': '07-Jul-24'},
                           {'valid_from': date(2026, 7, 7), 'previous_raw': '07-Jul-24'})
        assert c['valid_from_raw'] == '2026-07-07' and c['valid_from_source'] == 'tool'


# ------------------------------------------------------------------ the email
class TestEmailBuilder:

    def _sections(self):
        s = {k: [] for k in it_email.SECTIONS}
        s['downgrade'] = [{'cust_code': '100', 'name': 'An <b>', 'phone': '0901',
                           'current_tier': 'GOLD', 'target_tier': 'MEMBER',
                           'valid_from': '2024-12-01'}]
        s['renew'] = [{'cust_code': '200', 'name': 'Binh', 'phone': None,
                       'current_tier': 'DIAMOND', 'target_tier': 'DIAMOND',
                       'valid_from': '2025-12-01', 'new_valid_from': '2026-12-01'}]
        return s

    @pytest.mark.parametrize('kind,status,section', [
        ('UPGRADE', 'approved', 'upgrade'), ('DOWNGRADE', 'approved', 'downgrade'),
        ('RENEW', 'approved', 'renew'), ('MISSING_VALID_FROM', 'approved', 'missing_valid_from'),
        ('DOWNGRADE', 'rejected', 'extend'), ('UPGRADE', 'rejected', 'extend'),
        ('AT_RISK', 'approved', None),
    ])
    def test_section_of(self, kind, status, section):
        assert it_email.section_of(kind, status) == section

    def test_rp_date_matches_retail_pro_format(self):
        assert it_email.rp_date('2026-12-01') == '01-Dec-26'
        assert it_email.rp_date(date(2026, 4, 9)) == '09-Apr-26'
        assert it_email.rp_date(None) == ''

    def test_subject_counts_customers(self):
        assert it_email.subject(self._sections(), TODAY) == \
            '[GBL Master] Membership updates for Retail Pro: 2 customer(s), 25/12/2026'

    def test_body_is_a_short_request_without_customer_data(self):
        text = it_email.text_body(self._sections(), 'u@x', TODAY)
        html = it_email.html_body(self._sections(), 'u@x', TODAY)
        for body in (text, html):
            assert 'membership_updates_2026-12-25.xlsx' in body
            assert 'Upgrade, Downgrade and Renew' in body
            assert 'Binh' not in body and '0901' not in body and '100' not in body
        assert 'by u@x' in text and 'by u@x' in html

    def test_workbook_has_three_sheets_with_new_tier_and_valid_from(self):
        from io import BytesIO
        from openpyxl import load_workbook
        s = self._sections()
        s['upgrade'] = [{'cust_code': '300', 'name': 'Chi', 'phone': '0903', 'current_tier': None,
                         'target_tier': 'GOLD', 'valid_from': None, 'new_valid_from': '2026-12-25'}]
        s['extend'] = [{'cust_code': '400', 'name': 'Dung', 'current_tier': 'GOLD', 'target_tier': 'MEMBER',
                        'valid_from': '2025-04-01', 'new_valid_from': '2026-04-01', 'decided_by': 'mai',
                        'note': 'CEO'}]
        s['downgrade'][0]['new_valid_from'] = '2025-12-01'
        wb = load_workbook(BytesIO(it_email.workbook(s)))
        assert wb.sheetnames == ['Upgrade', 'Downgrade', 'Renew']
        up = [c.value for c in wb['Upgrade'][2]]
        assert up[1:6] == ['300', 'Chi', '0903', 'No Tier', 'Gold'] and up[7].date() == date(2026, 12, 25)
        down = [c.value for c in wb['Downgrade'][2]]
        assert down[4:6] == ['Gold', 'Member'] and down[7].date() == date(2025, 12, 1)
        assert wb['Downgrade']['H2'].number_format == 'dd-mmm-yy'
        renew = wb['Renew']
        assert [c.value for c in renew[1]][4:8] == ['Tier (kept)', 'Current Valid from', 'New Valid from', 'Reason']
        assert renew['E2'].value == 'Diamond' and renew['G2'].value.date() == date(2026, 12, 1)
        assert renew['H2'].value == 'Renewal: still qualifies'
        assert renew['E3'].value == 'Gold' and renew['H3'].value.startswith('Upgrade/downgrade not approved')
        assert (renew['I3'].value, renew['J3'].value) == ('mai', 'CEO')

    def test_current_valid_from_is_what_retail_pro_shows(self):
        from io import BytesIO
        from openpyxl import load_workbook
        s = {k: [] for k in it_email.SECTIONS}
        s['renew'] = [{'cust_code': '500', 'name': 'Em', 'current_tier': 'GOLD', 'target_tier': 'GOLD',
                       'valid_from': '2025-07-07', 'rp_valid_from': '07-Jul-24',
                       'new_valid_from': '2026-07-07'}]
        s['downgrade'] = [{'cust_code': '600', 'name': 'Gia', 'current_tier': 'GOLD', 'target_tier': 'MEMBER',
                           'valid_from': '2025-08-01', 'rp_valid_from': 'garbled',
                           'new_valid_from': '2026-08-01'}]
        wb = load_workbook(BytesIO(it_email.workbook(s)))
        assert wb['Renew']['F2'].value.date() == date(2024, 7, 7)       # not the rolled 2025
        assert wb['Downgrade']['G2'].value.date() == date(2025, 8, 1)   # unreadable: the tool's

    def test_empty_sheet_says_so(self):
        from io import BytesIO
        from openpyxl import load_workbook
        wb = load_workbook(BytesIO(it_email.workbook({k: [] for k in it_email.SECTIONS})))
        assert wb['Upgrade']['B2'].value == 'No customers'


# ----------------------------------------------------------------- repository
class TestRepository:

    def _finding(self, kind, fp):
        return {'customer_sid': 1, 'fingerprint': fp, 'kind': kind, 'current_tier': 'GOLD',
                'target_tier': 'GOLD', 'approval_required': False, 'evidence': {}}

    @pytest.mark.parametrize('kind,status,by', [
        ('RENEW', 'approved', 'system'), ('MISSING_VALID_FROM', 'approved', 'system'),
        ('DOWNGRADE', 'open', None), ('AT_RISK', 'open', None),
    ])
    @patch(PG)
    def test_new_alert_status_depends_on_kind(self, mock_pg, kind, status, by):
        conn, cur = _conn(fetchall=[])
        mock_pg.return_value = conn
        MembershipRepository().apply_findings([self._finding(kind, f'{kind}:GOLD:GOLD:-')], {}, TODAY)
        insert = next(c for c in cur.execute.call_args_list if 'INSERT INTO membership_alerts' in c[0][0])
        assert insert[0][1][7:9] == (status, by)

    @pytest.mark.parametrize('status', ['approved', 'rejected'])
    @patch(PG)
    def test_decided_but_unsent_alert_closes_when_no_longer_found(self, mock_pg, status):
        conn, cur = _conn(fetchall=[(10, 1, 'DOWNGRADE:MEMBER:GOLD:2025-12-01', status, 'GOLD', None, None)])
        mock_pg.return_value = conn
        out = MembershipRepository().apply_findings(
            [], {1: {'tier': 'MEMBER', 'valid_from_raw': '01-Dec-25'}}, TODAY)
        assert out['resolved'] == 1
        assert cur.execute.call_args_list[-1][0][1] == ('tier_updated', 10)

    @patch(PG)
    def test_legacy_raw_fingerprint_compares_as_a_date(self, mock_pg):
        conn, cur = _conn(fetchall=[(10, 1, 'DOWNGRADE:MEMBER:GOLD:01-Dec-25', 'open', 'GOLD', None, None)])
        mock_pg.return_value = conn
        MembershipRepository().apply_findings(
            [], {1: {'tier': 'GOLD', 'valid_from_raw': '2025-12-01'}}, TODAY)
        assert cur.execute.call_args_list[-1][0][1] == ('no_longer_applies', 10)

    @patch(PG)
    def test_record_decisions_only_touches_open_decision_kinds(self, mock_pg):
        conn, cur = _conn(rowcount=1)
        mock_pg.return_value = conn
        n = MembershipRepository().record_decisions(
            [{'id': 1, 'status': 'approved'},
             {'id': 2, 'status': 'rejected', 'new_valid_from': date(2026, 12, 1)}], 'ok', 'u@x')
        assert n == 2
        sql, params = cur.execute.call_args_list[0][0]
        assert "status = 'open'" in sql and params[-1] == ['UPGRADE', 'DOWNGRADE']
        assert cur.execute.call_args_list[1][0][1][1] == date(2026, 12, 1)
        conn.commit.assert_called_once()

    @patch(PG)
    def test_undo_only_unsent_user_decisions(self, mock_pg):
        conn, cur = _conn(rowcount=1)
        mock_pg.return_value = conn
        assert MembershipRepository().undo_decisions([1], 'u@x') == 1
        sql = cur.execute.call_args[0][0]
        assert 'it_email_id IS NULL' in sql and "status = 'open'" in sql

    @patch(PG)
    def test_claim_refuses_a_changed_queue(self, mock_pg):
        conn, cur = _conn(fetchall=[(1,)])          # only one of the two still queued
        mock_pg.return_value = conn
        assert MembershipRepository().claim_queue([1, 2], 'u', ['it@x'], 's', {}, []) is None
        conn.rollback.assert_called_once()
        assert not any('INSERT INTO membership_it_emails' in s for s in _sqls(cur))

    @patch(PG)
    def test_claim_records_the_email_and_marks_alerts(self, mock_pg):
        conn, cur = _conn(fetchall=[(1,), (2,)], fetchone=(55,))
        mock_pg.return_value = conn
        assert MembershipRepository().claim_queue([1, 2], 'u', ['a@x', 'b@x'], 's',
                                                  {'renew': 2}, [{'d': date(2026, 1, 1)}]) == 55
        insert = next(c for c in cur.execute.call_args_list if 'INSERT INTO membership_it_emails' in c[0][0])
        assert insert[0][1][1] == 'a@x,b@x' and json.loads(insert[0][1][3]) == {'renew': 2}
        assert cur.execute.call_args_list[-1][0][1] == (55, [1, 2])
        conn.commit.assert_called_once()

    @patch(PG)
    def test_finish_moves_each_alert_on(self, mock_pg):
        conn, cur = _conn()
        mock_pg.return_value = conn
        MembershipRepository().finish_email(55, [
            {'alert_id': 1, 'customer_sid': '7', 'section': 'downgrade'},
            {'alert_id': 2, 'customer_sid': '8', 'section': 'renew',
             'new_valid_from': '2026-12-01', 'rp_valid_from': '01-Dec-25'},
            {'alert_id': 3, 'customer_sid': '9', 'section': 'extend',
             'new_valid_from': '2026-06-01', 'rp_valid_from': '01-Jun-25'},
        ], 'u@x', 'sent')
        calls = cur.execute.call_args_list
        assert "status = 'waiting'" in calls[0][0][0]
        assert calls[1][0][1][0] == 'sent_to_it'
        assert 'membership_valid_from_overrides' in calls[2][0][0]
        assert calls[2][0][1] == ('8', '2026-12-01', '01-Dec-25', 2, 'u@x')
        assert calls[3][0][1][0] == 'rejected'
        assert "status = 'sent'" in calls[-1][0][0]
        conn.commit.assert_called_once()

    @patch(PG)
    def test_fail_puts_alerts_back(self, mock_pg):
        conn, cur = _conn()
        mock_pg.return_value = conn
        MembershipRepository().fail_email(55, 'boom')
        assert 'it_email_id = NULL' in _sqls(cur)[0]
        assert cur.execute.call_args_list[1][0][1] == ('boom', 55)

    @patch(PG)
    def test_overrides_newest_per_customer(self, mock_pg):
        conn, cur = _conn(fetchall=[(7, date(2026, 12, 1), '01-Dec-25')])
        mock_pg.return_value = conn
        assert MembershipRepository().valid_from_overrides() == {
            7: {'valid_from': date(2026, 12, 1), 'previous_raw': '01-Dec-25'}}
        assert 'DISTINCT ON (customer_sid)' in _sqls(cur)[0]


# -------------------------------------------------------------------- service
class TestDecide:

    def test_approve(self, svc):
        svc.repo.get_alerts.return_value = [_alert(1), _alert(2, kind='UPGRADE', tier='MEMBER')]
        svc.repo.record_decisions.return_value = 2
        assert svc.decide([2, 1, 1], 'approve', None, 'u@x', TODAY) == {
            'success': True, 'updated': 2, 'skipped': 0}
        svc.repo.get_alerts.assert_called_once_with([1, 2])
        assert svc.repo.record_decisions.call_args[0][0] == [
            {'id': 1, 'status': 'approved'}, {'id': 2, 'status': 'approved'}]

    def test_reject_moves_valid_from_twelve_months(self, svc):
        svc.repo.get_alerts.return_value = [_alert(1, vf='01-Dec-25')]
        svc.repo.record_decisions.return_value = 1
        svc.decide([1], 'reject', ' CEO kept her ', 'u@x', TODAY)
        decisions, note, user = svc.repo.record_decisions.call_args[0]
        assert decisions == [{'id': 1, 'status': 'rejected', 'new_valid_from': date(2026, 12, 1)}]
        assert (note, user) == ('CEO kept her', 'u@x')

    def test_reject_rolls_an_overdue_review_to_the_latest_anniversary(self, svc):
        # Retail Pro 15-Dec-24 -> the tool's 15-Dec-25 (review 15-Dec-26, overdue).
        svc.repo.get_alerts.return_value = [_alert(1, vf='15-Dec-24')]
        svc.decide([1], 'reject', 'x', 'u', TODAY)
        assert svc.repo.record_decisions.call_args[0][0][0]['new_valid_from'] == date(2026, 12, 15)

    def test_reject_of_a_rolled_year_still_running_closes_now(self, svc):
        # Retail Pro 01-Mar-24 -> the tool's 01-Mar-26: nothing left to move.
        svc.repo.get_alerts.return_value = [_alert(1, vf='01-Mar-24')]
        svc.decide([1], 'reject', 'x', 'u', TODAY)
        assert svc.repo.record_decisions.call_args[0][0] == [
            {'id': 1, 'status': 'resolved', 'resolution': 'rejected'}]

    def test_reject_uses_the_tools_own_valid_from(self, svc):
        svc.repo.valid_from_overrides.return_value = {
            7: {'valid_from': date(2025, 12, 1), 'previous_raw': '01-Dec-24'}}
        svc.repo.get_alerts.return_value = [_alert(1, vf='01-Dec-24')]
        svc.decide([1], 'reject', 'x', 'u', TODAY)
        assert svc.repo.record_decisions.call_args[0][0][0]['new_valid_from'] == date(2026, 12, 1)

    @pytest.mark.parametrize('alert', [
        _alert(1, kind='UPGRADE', tier=None, target='GOLD', vf=None),     # no tier yet
        _alert(1, kind='UPGRADE', tier='GOLD', target='DIAMOND', vf='01-Jun-26'),  # first year
    ])
    def test_reject_with_nothing_for_it_closes_now(self, svc, alert):
        svc.repo.get_alerts.return_value = [alert]
        svc.decide([1], 'reject', 'x', 'u', TODAY)
        assert svc.repo.record_decisions.call_args[0][0] == [
            {'id': 1, 'status': 'resolved', 'resolution': 'rejected'}]

    def test_reject_needs_no_reason(self, svc):
        # 1.3.0 (user, 2026-12-28): the popup offers choices, no typed reason.
        svc.repo.get_alerts.return_value = [_alert(1, vf='01-Dec-25')]
        svc.repo.record_decisions.return_value = 1
        assert svc.decide([1], 'reject', '  ', 'u', TODAY)['updated'] == 1
        decisions, note, _ = svc.repo.record_decisions.call_args[0]
        assert decisions[0]['status'] == 'rejected' and note is None

    @pytest.mark.parametrize('alert', [
        _alert(1, status='approved'), _alert(1, kind='RENEW'), _alert(1, kind='AT_RISK')])
    def test_only_open_upgrades_and_downgrades_are_decided(self, svc, alert):
        svc.repo.get_alerts.return_value = [alert]
        assert svc.decide([1], 'approve', None, 'u', TODAY) == {
            'success': True, 'updated': 0, 'skipped': 1}
        svc.repo.record_decisions.assert_not_called()

    def test_undo(self, svc):
        svc.repo.undo_decisions.return_value = 1
        svc.repo.cancel_review_moves.return_value = 0
        assert svc.decide([1, 2], 'undo', None, 'u', TODAY)['skipped'] == 1
        svc.repo.undo_decisions.assert_called_once_with([1, 2], 'u')

    @pytest.mark.parametrize('ids,decision,msg', [
        ([], 'approve', 'at least one'), ([1], 'maybe', 'approve, reject or undo')])
    def test_rejects_bad_input(self, svc, ids, decision, msg):
        assert msg in svc.decide(ids, decision, 'x', 'u', TODAY)['error']


class TestItEmail:

    QUEUE = [
        _alert(1, kind='DOWNGRADE', status='approved', sid=7, name='Zed'),
        _alert(2, kind='RENEW', status='approved', target='GOLD', vf='01-Dec-25', sid=8),
        _alert(3, kind='UPGRADE', status='rejected', target='DIAMOND', vf='01-Jun-25', sid=9,
               new_valid_from=date(2026, 6, 1)),
        _alert(4, kind='AT_RISK', status='approved', sid=10),     # never emailed
    ]

    def test_preview_groups_the_queue(self, svc):
        svc.repo.list_queue.return_value = self.QUEUE
        with patch(MAILER, return_value=DryRunMailer()):
            out = svc.it_email_preview(TODAY)
        assert out['total'] == 3 and out['mail_mode'] == 'dryrun'
        assert out['counts'] == {'upgrade': 0, 'downgrade': 1, 'renew': 1, 'extend': 1,
                                 'review': 0, 'valid_from': 0, 'missing_valid_from': 0}
        assert out['recipients'] == ['it@gbl.vn']
        renew = out['sections']['renew'][0]
        assert renew['new_valid_from'] == '2026-12-01' and renew['customer_sid'] == '8'
        assert renew['rp_valid_from'] == '01-Dec-25'
        assert out['sections']['extend'][0]['new_valid_from'] == '2026-06-01'

    def test_preview_reports_a_broken_mail_config(self, svc):
        svc.repo.list_queue.return_value = []
        with patch(MAILER, side_effect=MailError('SMTP_HOST is not configured')):
            assert svc.it_email_preview(TODAY)['mail_mode'].startswith('error')

    def test_send_needs_recipients(self, svc):
        svc.repo.get_settings.return_value = {**DEFAULT_SETTINGS, 'it_recipients': []}
        assert svc.send_it_email('u', TODAY)['code'] == 'NO_RECIPIENTS'
        svc.repo.claim_queue.assert_not_called()

    def test_send_needs_something_to_send(self, svc):
        svc.repo.list_queue.return_value = []
        assert 'Nothing to send' in svc.send_it_email('u', TODAY)['error']

    def test_send_one_email_then_finish(self, svc):
        svc.repo.list_queue.return_value = self.QUEUE
        svc.repo.claim_queue.return_value = 55
        mailer = DryRunMailer()
        with patch(MAILER, return_value=mailer):
            out = svc.send_it_email('u@x', TODAY)
        assert out['success'] is True and out['email_id'] == 55 and out['total'] == 3
        assert len(mailer.sent) == 1
        message, to = mailer.sent[0]
        assert to == ['it@gbl.vn'] and '3 customer(s)' in message['Subject']
        attachments = list(message.iter_attachments())
        assert [p.get_filename() for p in attachments] == ['membership_updates_2026-12-25.xlsx']
        assert 'Zed' not in message.get_body(('plain',)).get_content()
        ids = svc.repo.claim_queue.call_args[0][0]
        assert ids == [1, 2, 3]
        email_id, items, user, result = svc.repo.finish_email.call_args[0]
        assert email_id == 55 and user == 'u@x' and 'DRY RUN' in result
        assert [i['section'] for i in items] == ['downgrade', 'renew', 'extend']
        # Downgrade and renew start the membership year now beginning.
        assert [i['new_valid_from'] for i in items] == ['2026-12-01', '2026-12-01', '2026-06-01']
        svc.repo.fail_email.assert_not_called()

    def test_send_refuses_a_changed_queue(self, svc):
        svc.repo.list_queue.return_value = self.QUEUE
        svc.repo.claim_queue.return_value = None
        with patch(MAILER) as get_mailer:
            assert svc.send_it_email('u', TODAY)['code'] == 'QUEUE_CHANGED'
        get_mailer.return_value.send.assert_not_called()

    def test_failed_send_puts_the_queue_back(self, svc):
        svc.repo.list_queue.return_value = self.QUEUE
        svc.repo.claim_queue.return_value = 55
        with patch(MAILER) as get_mailer:
            get_mailer.return_value.send.side_effect = MailError('SMTP authentication failed')
            out = svc.send_it_email('u', TODAY)
        assert out['code'] == 'SEND_FAILED' and 'authentication' in out['error']
        svc.repo.fail_email.assert_called_once_with(55, 'SMTP authentication failed')
        svc.repo.finish_email.assert_not_called()

    def test_history_hides_the_item_snapshot(self, svc):
        svc.repo.list_it_emails.return_value = [{
            'id': 1, 'created_at': datetime(2026, 12, 25, 9), 'created_by': 'u',
            'recipients': 'a@x,b@x', 'subject': 's', 'status': 'sent', 'counts': {},
            'items': [{'x': 1}], 'result': 'ok', 'error': None, 'sent_at': None}]
        e = svc.list_it_emails()['emails'][0]
        assert 'items' not in e and e['recipients'] == ['a@x', 'b@x']


class TestEvaluateWithOverrides:

    def test_policy_sees_the_tools_valid_from(self, svc):
        svc.repo.get_settings.return_value = {**DEFAULT_SETTINGS, 'usd_vnd_rate': 1}
        svc.repo.list_customers.return_value = {7: {
            'customer_sid': 7, 'tier': 'GOLD', 'valid_from_raw': '01-Dec-24'}}
        svc.repo.valid_from_overrides.return_value = {
            7: {'valid_from': date(2026, 12, 1), 'previous_raw': '01-Dec-24'}}
        svc.repo.fetch_bills.return_value = {}
        svc.repo.list_exceptions.return_value = []
        svc.repo.list_undated_events.return_value = []
        svc.repo.apply_findings.return_value = {'created': 0, 'resolved': 0, 'refreshed': 0}
        svc.evaluate(today=TODAY)
        # Without the override the review (01-Dec-25) is overdue -> DOWNGRADE.
        # With it the year runs to 01-Dec-27: nothing to raise yet.
        findings = svc.repo.apply_findings.call_args[0][0]
        assert findings == []


class TestRecipientsSetting:

    VALID = {'usd_vnd_rate': 26080, 'gold_single_usd': 5000, 'gold_annual_usd': 10000,
             'diamond_single_usd': 10000, 'diamond_annual_usd': 20000, 'review_notice_days': 90}

    def test_cleans_and_dedupes(self, svc):
        svc.update_settings({**self.VALID, 'it_recipients': ' IT@gbl.vn; it@gbl.vn, b@gbl.vn '}, 'u')
        assert svc.repo.update_settings.call_args[0][0]['it_recipients'] == ['it@gbl.vn', 'b@gbl.vn']

    def test_list_input(self, svc):
        svc.update_settings({**self.VALID, 'it_recipients': ['a@gbl.vn']}, 'u')
        assert svc.repo.update_settings.call_args[0][0]['it_recipients'] == ['a@gbl.vn']

    def test_bad_address(self, svc):
        out = svc.update_settings({**self.VALID, 'it_recipients': 'a@gbl.vn, nope'}, 'u')
        assert out['success'] is False and 'nope' in out['error']
        svc.repo.update_settings.assert_not_called()

    def test_missing_field_keeps_the_list(self, svc):
        svc.update_settings(dict(self.VALID), 'u')
        assert svc.repo.update_settings.call_args[0][0]['it_recipients'] == ['it@gbl.vn']

    def test_empty_list_clears(self, svc):
        svc.update_settings({**self.VALID, 'it_recipients': ''}, 'u')
        assert svc.repo.update_settings.call_args[0][0]['it_recipients'] == []


class TestInit:

    @patch('app.modules.membership.service.get_postgres_connection')
    def test_adds_workflow_schema(self, mock_pg):
        conn = MagicMock()
        mock_pg.return_value = conn
        assert MembershipService().init_database() == {'success': True}
        sql = '\n'.join(c[0][0] for c in conn.cursor.return_value.execute.call_args_list)
        for piece in ('CREATE TABLE IF NOT EXISTS membership_it_emails',
                      'CREATE TABLE IF NOT EXISTS membership_valid_from_overrides',
                      'ADD COLUMN IF NOT EXISTS it_recipients',
                      'ADD COLUMN IF NOT EXISTS it_email_id',
                      "'open', 'approved', 'rejected', 'waiting', 'dismissed', 'resolved'",
                      "WHERE status = 'open' AND kind IN ('RENEW', 'MISSING_VALID_FROM')"):
            assert piece in sql
