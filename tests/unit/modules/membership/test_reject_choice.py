"""
Rejecting an upgrade or downgrade picks what happens instead (membership 1.3.0,
user 2026-12-28): "user doesnt need to type a reason for rejection but rather
has 2 option, renew, upgrade / downgrade depends on the proposal".

  * Renew: keep the tier, Valid from moves on (the old rejection).
  * Or any other tier, above or below, except the one suggested ("its posible
    to have a different upgrade option to a different tier from the
    suggestion" ... "same with downgrade"). It goes to IT on the Upgrade or
    Downgrade sheet, by whether it is above or below the current tier.
"""
from datetime import date
from io import BytesIO
from unittest.mock import MagicMock, patch

import pytest
from openpyxl import load_workbook

from app.modules.membership import it_email
from app.modules.membership.repository import MembershipRepository
from app.modules.membership.rules import reject_tiers
from app.modules.membership.service import MembershipService

TODAY = date(2026, 12, 28)
PG = 'app.modules.membership.repository.get_postgres_connection'


def _alert(id_=1, kind='UPGRADE', status='open', tier='GOLD', target='DIAMOND',
           vf='01-Dec-25', **extra):
    return {'id': id_, 'customer_sid': 7, 'kind': kind, 'status': status,
            'current_tier': tier, 'target_tier': target, 'tier_now': tier,
            'valid_from_raw': vf, 'cust_code': '7', 'name': 'Cust 7', 'phone': None,
            'approval_required': False, 'decided_by': 'u@x', 'status_note': None,
            'new_valid_from': None, 'decided_tier': None, 'evidence': {}, **extra}


@pytest.fixture
def svc():
    s = MembershipService()
    s.repo = MagicMock()
    s.repo.valid_from_overrides.return_value = {}
    s.repo.record_decisions.side_effect = lambda d, *_: len(d)
    return s


class TestChoices:

    @pytest.mark.parametrize('kind,tier,target,expected', [
        ('UPGRADE', 'GOLD', 'DIAMOND', ['MEMBER']),
        ('UPGRADE', 'MEMBER', 'DIAMOND', ['GOLD']),            # a smaller upgrade
        ('UPGRADE', 'MEMBER', 'GOLD', ['DIAMOND']),            # a bigger one
        ('UPGRADE', None, 'GOLD', ['MEMBER', 'DIAMOND']),
        ('DOWNGRADE', 'DIAMOND', 'MEMBER', ['GOLD']),          # a smaller downgrade
        ('DOWNGRADE', 'DIAMOND', 'GOLD', ['MEMBER']),          # a bigger one
        ('DOWNGRADE', 'GOLD', 'MEMBER', ['DIAMOND']),          # or an upgrade
        ('RENEW', 'GOLD', 'GOLD', []),
    ])
    def test_any_tier_but_the_current_and_the_suggested(self, kind, tier, target, expected):
        assert reject_tiers(kind, tier, target) == expected


class TestDecide:

    def test_a_rejected_upgrade_can_downgrade(self, svc):
        svc.repo.get_alerts.return_value = [_alert()]
        assert svc.decide([1], 'reject', None, 'u', TODAY, tier='member')['updated'] == 1
        decisions, note, _ = svc.repo.record_decisions.call_args[0]
        assert decisions == [{'id': 1, 'status': 'rejected', 'decided_tier': 'MEMBER'}]
        assert note is None

    def test_a_rejected_downgrade_can_upgrade(self, svc):
        svc.repo.get_alerts.return_value = [_alert(kind='DOWNGRADE', target='MEMBER')]
        svc.decide([1], 'reject', 'note', 'u', TODAY, tier='DIAMOND')
        assert svc.repo.record_decisions.call_args[0][0] == [
            {'id': 1, 'status': 'rejected', 'decided_tier': 'DIAMOND'}]

    @pytest.mark.parametrize('tier', [None, 'RENEW', 'renew'])
    def test_renew_is_the_old_rejection(self, svc, tier):
        svc.repo.get_alerts.return_value = [_alert()]
        svc.decide([1], 'reject', None, 'u', TODAY, tier=tier)
        assert svc.repo.record_decisions.call_args[0][0] == [
            {'id': 1, 'status': 'rejected', 'new_valid_from': date(2026, 12, 1)}]

    def test_a_different_upgrade_than_suggested(self, svc):
        svc.repo.get_alerts.return_value = [_alert(tier='MEMBER', target='DIAMOND')]
        svc.decide([1], 'reject', None, 'u', TODAY, tier='GOLD')
        assert svc.repo.record_decisions.call_args[0][0] == [
            {'id': 1, 'status': 'rejected', 'decided_tier': 'GOLD'}]

    def test_a_tier_not_allowed_for_an_alert_skips_it(self, svc):
        # In bulk: Member for a Gold (allowed), not for a Member or toward the suggestion.
        svc.repo.get_alerts.return_value = [
            _alert(1), _alert(2, tier='MEMBER', target='GOLD'),
            _alert(3, kind='DOWNGRADE', target='MEMBER')]
        out = svc.decide([1, 2, 3], 'reject', None, 'u', TODAY, tier='MEMBER')
        assert out == {'success': True, 'updated': 1, 'skipped': 2}
        assert [d['id'] for d in svc.repo.record_decisions.call_args[0][0]] == [1]

    def test_an_unknown_tier_is_refused(self, svc):
        assert 'Unknown tier' in svc.decide([1], 'reject', None, 'u', TODAY, tier='PLATINUM')['error']
        svc.repo.record_decisions.assert_not_called()


class TestItEmail:

    @pytest.mark.parametrize('kind,current,decided,section', [
        ('UPGRADE', 'GOLD', 'MEMBER', 'downgrade'), ('UPGRADE', 'MEMBER', 'GOLD', 'upgrade'),
        ('UPGRADE', None, 'MEMBER', 'upgrade'),
        ('DOWNGRADE', 'GOLD', 'DIAMOND', 'upgrade'), ('DOWNGRADE', 'DIAMOND', 'GOLD', 'downgrade'),
        ('UPGRADE', 'GOLD', None, 'extend'),
    ])
    def test_section(self, kind, current, decided, section):
        assert it_email.section_of(kind, 'rejected', decided, current) == section

    def test_the_queue_sends_the_chosen_tier(self, svc):
        svc.repo.list_queue.return_value = [
            _alert(1, status='rejected', decided_tier='MEMBER'),
            _alert(2, kind='DOWNGRADE', target='MEMBER', status='rejected', decided_tier='DIAMOND',
                   status_note='CEO'),
        ]
        down, up = svc._queue_items(TODAY)
        assert (down['section'], down['current_tier'], down['target_tier']) == ('downgrade', 'GOLD', 'MEMBER')
        assert down['new_valid_from'] == '2026-12-01'        # the membership year now beginning
        assert down['note'] == 'Upgrade to Diamond not approved: Member instead'
        assert (up['section'], up['target_tier'], up['new_valid_from']) == ('upgrade', 'DIAMOND', '2026-12-28')
        assert up['note'] == 'CEO'                           # the user's own note wins
        ws = load_workbook(BytesIO(it_email.workbook(svc._sections([down, up]))))
        assert [c.value for c in ws['Downgrade'][2]][4:6] == ['Gold', 'Member']
        assert [c.value for c in ws['Upgrade'][2]][4:6] == ['Gold', 'Diamond']


class TestRepository:

    def _conn(self, rows=()):
        conn, cur = MagicMock(), MagicMock()
        cur.fetchall.return_value = list(rows)
        cur.rowcount = 1
        conn.cursor.return_value = cur
        return conn, cur

    @patch(PG)
    def test_the_chosen_tier_is_stored(self, mock_pg):
        conn, cur = self._conn()
        mock_pg.return_value = conn
        MembershipRepository().record_decisions(
            [{'id': 1, 'status': 'rejected', 'decided_tier': 'MEMBER'}], None, 'u')
        sql, params = cur.execute.call_args[0]
        assert 'decided_tier = %s' in sql and 'MEMBER' in params

    @patch(PG)
    def test_undo_forgets_it(self, mock_pg):
        conn, cur = self._conn()
        mock_pg.return_value = conn
        MembershipRepository().undo_decisions([1], 'u')
        assert 'decided_tier = NULL' in cur.execute.call_args[0][0]

    @patch(PG)
    def test_a_downgrade_instead_still_declines_the_upgrade(self, mock_pg):
        from datetime import datetime
        conn, cur = self._conn([(7, 'DIAMOND', datetime(2026, 12, 28))])
        mock_pg.return_value = conn
        assert MembershipRepository().declined_upgrades(today=TODAY) == {(7, 'DIAMOND')}
        sql = cur.execute.call_args[0][0]
        assert 'decided_tier IS NOT NULL AND it_email_id IS NOT NULL' in sql
