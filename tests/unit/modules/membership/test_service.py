"""Unit tests for MembershipService (membership 1.0.0). Repository mocked."""
from datetime import date, datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import pytest

from app.modules.membership.rules import DEFAULT_SETTINGS
from app.modules.membership.service import MembershipService, sync_effective_date

TODAY = date(2026, 12, 25)
USD = {**DEFAULT_SETTINGS, 'usd_vnd_rate': 1, 'updated_at': None, 'updated_by': None}


def _ev(sid, old, new, d, estimated=False, source='sync', id_=0):
    return {'id': id_, 'customer_sid': sid, 'old_tier': old, 'new_tier': new,
            'effective_date': d, 'estimated': estimated, 'source': source,
            'detected_at': None, 'valid_from_raw': None, 'note': None,
            'created_by': None, 'superseded_by': None}


def _cust(sid=1, tier='GOLD', vf='01-Dec-25'):
    return {'customer_sid': sid, 'cust_code': str(sid), 'name': 'A', 'phone': None,
            'tier': tier, 'valid_from_raw': vf, 'active': True,
            'synced_at': datetime(2026, 12, 25, 10, 0)}


@pytest.fixture
def svc():
    s = MembershipService()
    s.repo = MagicMock()
    s.repo.valid_from_overrides.return_value = {}
    return s


class TestDailyRun:

    def test_sync_summarises_kinds_and_logs(self, svc):
        svc.repo.fetch_current_tiers.return_value = []
        svc.repo.fetch_customer_phones.return_value = {}
        svc.repo.record_sync.return_value = {'customers': 3, 'events': [
            {'source': 'initial', 'old_tier': None, 'new_tier': 'GOLD'},
            {'source': 'sync', 'old_tier': 'GOLD', 'new_tier': 'DIAMOND'},
            {'source': 'sync', 'old_tier': 'DIAMOND', 'new_tier': 'MEMBER'},
        ]}
        out = svc.sync(today=TODAY)
        assert out == {'success': True, 'date': '2026-12-25', 'customers': 3, 'changes': 3,
                       'initial': 1, 'upgrades': 1, 'downgrades': 1, 'other': 0}
        svc.repo.record_sync.assert_called_once_with([], {}, TODAY)
        kind, by, _, summary, error = svc.repo.log_run.call_args[0]
        assert (kind, by, error) == ('sync', 'system', None) and summary['changes'] == 3

    def test_sync_failure_is_logged_and_raised(self, svc):
        svc.repo.fetch_current_tiers.side_effect = RuntimeError('ORA-12541')
        with pytest.raises(RuntimeError):
            svc.sync(today=TODAY)
        assert svc.repo.log_run.call_args[0][4] == 'ORA-12541'

    def test_evaluate_builds_findings_with_fingerprints(self, svc):
        svc.repo.get_settings.return_value = USD
        svc.repo.list_customers.return_value = {1: _cust(1, 'GOLD', '01-Dec-25'),
                                                2: _cust(2, 'MEMBER', None)}
        svc.repo.fetch_bills.return_value = {2: [
            {'bill_date': TODAY - timedelta(days=3), 'amount': 6000, 'doc_no': 'X', 'store_code': 'S'},
            {'bill_date': TODAY + timedelta(days=1), 'amount': 99999, 'doc_no': 'Y', 'store_code': 'S'},
        ]}
        svc.repo.list_exceptions.return_value = []
        svc.repo.list_undated_events.return_value = []
        svc.repo.apply_findings.return_value = {'created': 2, 'resolved': 0, 'refreshed': 0}
        out = svc.evaluate(today=TODAY)
        findings = svc.repo.apply_findings.call_args[0][0]
        assert {(f['customer_sid'], f['kind'], f['target_tier']) for f in findings} == {
            (1, 'DOWNGRADE', 'MEMBER'), (2, 'UPGRADE', 'GOLD')}
        assert all(f['fingerprint'] for f in findings)
        assert out['by_kind'] == {'DOWNGRADE': 1, 'UPGRADE': 1} and out['created'] == 2
        # Bills from the earliest window start: customer 1's year began 01-Dec-25.
        assert svc.repo.fetch_bills.call_args[0][0] == date(2025, 12, 1)

    def test_evaluate_raises_undated_changes(self, svc):
        svc.repo.get_settings.return_value = USD
        svc.repo.list_customers.return_value = {1: _cust(1, 'GOLD', '01-Jun-26')}
        svc.repo.fetch_bills.return_value = {}
        svc.repo.list_exceptions.return_value = []
        svc.repo.list_undated_events.return_value = [
            {**_ev(1, 'DIAMOND', 'GOLD', TODAY, source='snapshot', id_=77), 'date_unknown': True}]
        svc.repo.apply_findings.return_value = {'created': 1, 'resolved': 0, 'refreshed': 0}
        svc.evaluate(today=TODAY)
        (f,) = svc.repo.apply_findings.call_args[0][0]
        assert f['kind'] == 'UNDATED_CHANGE' and f['customer_sid'] == 1
        assert f['fingerprint'] == 'UNDATED_CHANGE:77'      # the entry only (review 3)
        assert f['evidence']['known_since'] == '2023-12-06'

    def test_evaluate_applies_exception(self, svc):
        svc.repo.get_settings.return_value = USD
        svc.repo.list_customers.return_value = {1: _cust(1, 'GOLD', '01-Dec-25')}
        svc.repo.fetch_bills.return_value = {}
        svc.repo.list_exceptions.return_value = [
            {'customer_sid': 1, 'tier': 'GOLD', 'valid_until': None, 'revoked_at': None}]
        svc.repo.list_undated_events.return_value = []
        svc.repo.apply_findings.return_value = {'created': 0, 'resolved': 0, 'refreshed': 0}
        svc.evaluate(today=TODAY)
        assert svc.repo.apply_findings.call_args[0][0] == []
        svc.repo.list_exceptions.assert_called_once_with(active_on=TODAY)

    @pytest.mark.parametrize('hour,expected', [(2, date(2026, 12, 31)), (5, date(2026, 12, 31)),
                                               (6, date(2027, 1, 1)), (14, date(2027, 1, 1))])
    def test_sync_before_6am_dates_changes_to_the_previous_day(self, hour, expected):
        assert sync_effective_date(datetime(2027, 1, 1, hour, 0)) == expected

    def test_run_daily_evaluates_even_if_sync_fails(self, svc):
        with patch.object(svc, 'sync', side_effect=RuntimeError('oracle down')), \
                patch.object(svc, 'evaluate', return_value={'success': True}) as ev:
            out = svc.run_daily('it@x')
        assert out['success'] is False
        assert out['sync'] == {'success': False, 'error': 'oracle down'}
        ev.assert_called_once_with('it@x')


class TestStatus:

    def test_stale_when_no_sync(self, svc):
        svc.repo.tracking_info.return_value = {'tracking_started': None, 'last_sync': None,
                                               'event_count': 0}
        svc.repo.list_runs.return_value = []
        svc.repo.count_alerts.return_value = {'open': 0, 'waiting': 0}
        out = svc.get_status()
        assert out['sync_stale'] is True and out['last_evaluation'] is None

    def test_fresh_sync_and_last_good_evaluation(self, svc):
        now = datetime.now(timezone.utc)
        svc.repo.tracking_info.return_value = {'tracking_started': date(2026, 12, 25),
                                               'last_sync': now - timedelta(hours=2),
                                               'event_count': 10}
        svc.repo.list_runs.return_value = [
            {'kind': 'evaluate', 'error': 'boom', 'started_at': now, 'finished_at': now},
            {'kind': 'evaluate', 'error': None, 'started_at': now, 'finished_at': now - timedelta(days=1)},
        ]
        svc.repo.count_alerts.return_value = {'open': 3, 'waiting': 1}
        out = svc.get_status()
        assert out['sync_stale'] is False
        assert out['last_evaluation'] == (now - timedelta(days=1)).isoformat()
        assert out['alerts']['open'] == 3


class TestAlerts:

    @pytest.mark.parametrize('group,statuses', [
        ('active', ['open', 'waiting']),          # decided-but-unsent show only under queued
        ('queued', ['approved', 'rejected']),
        ('waiting', ['waiting']),
    ])
    def test_status_groups(self, svc, group, statuses):
        svc.repo.list_alerts.return_value = []
        svc.list_alerts(group)
        svc.repo.list_alerts.assert_called_once_with(statuses, None)

    def test_alerts_carry_progress_at_current_thresholds(self, svc):
        svc.repo.get_settings.return_value = USD
        svc.repo.list_alerts.return_value = [{
            'id': 1, 'customer_sid': 5, 'kind': 'AT_RISK', 'current_tier': 'GOLD',
            'evidence': {'cumulative': 4000, 'largest_bill': {'amount': 3000}},
            'created_at': None, 'updated_at': None, 'resolved_at': None}]
        p = svc.list_alerts('active')['alerts'][0]['progress']
        assert p['renew']['pct'] == 60 and p['upgrade'] == {
            'tier': 'DIAMOND', 'pct': 30, 'single_pct': 30, 'cumulative_pct': 20}

    def test_upgrade_alert_progress_is_toward_its_target(self, svc):
        svc.repo.get_settings.return_value = USD
        svc.repo.list_alerts.return_value = [{
            'id': 2, 'customer_sid': 6, 'kind': 'UPGRADE', 'current_tier': None, 'target_tier': 'DIAMOND',
            'evidence': {'cumulative': 25000, 'largest_bill': {'amount': 12000}},
            'created_at': None, 'updated_at': None, 'resolved_at': None}]
        p = svc.list_alerts('active')['alerts'][0]['progress']
        assert p['renew'] is None and (p['upgrade']['tier'], p['upgrade']['pct']) == ('DIAMOND', 125)

    def test_unknown_status(self, svc):
        assert svc.list_alerts('bogus')['success'] is False

    def test_dismiss_needs_reason(self, svc):
        assert 'reason' in svc.update_alert(1, 'dismissed', '  ', 'u')['error']
        svc.repo.update_alert_status.assert_not_called()

    def test_cannot_set_resolved_by_hand(self, svc):
        assert svc.update_alert(1, 'resolved', 'x', 'u')['success'] is False

    def test_not_found(self, svc):
        svc.repo.update_alert_status.return_value = False
        assert svc.update_alert(1, 'dismissed', 'x', 'u')['code'] == 'NOT_FOUND'

    def test_sent_to_it_is_no_longer_set_by_hand(self, svc):
        assert svc.update_alert(1, 'waiting', None, 'u')['success'] is False
        svc.repo.update_alert_status.assert_not_called()

    def test_dismiss_ok(self, svc):
        svc.repo.update_alert_status.return_value = True
        assert svc.update_alert(1, 'dismissed', ' known ', 'u') == {'success': True}
        svc.repo.update_alert_status.assert_called_once_with(1, 'dismissed', 'known', 'u')


class TestCustomers:

    def test_search_needs_two_characters(self, svc):
        assert svc.search_customers('a') == {'success': True, 'customers': []}
        svc.repo.search_customers.assert_not_called()

    def test_search_sid_as_string(self, svc):
        svc.repo.search_customers.return_value = [{'customer_sid': 690000000000000123, 'name': 'A'}]
        assert svc.search_customers('ng')['customers'][0]['customer_sid'] == '690000000000000123'

    def test_detail_not_found(self, svc):
        svc.repo.get_customer.return_value = None
        assert svc.get_customer(1, today=TODAY)['code'] == 'NOT_FOUND'

    def test_detail_standing(self, svc):
        svc.repo.get_customer.return_value = _cust(1, 'GOLD', '01-Dec-25')
        svc.repo.get_settings.return_value = USD
        svc.repo.fetch_bills.return_value = {1: [
            {'bill_date': TODAY - timedelta(days=40), 'amount': 3000.0, 'paid': 3500.0,
             'returned': 500.0, 'doc_no': 'X', 'store_code': 'S', 'doc_sid': '9'},
            {'bill_date': TODAY - timedelta(days=400), 'amount': 9000.0, 'paid': 9000.0,
             'returned': 0.0, 'doc_no': 'OLD', 'store_code': 'S', 'doc_sid': '8'},
        ]}
        svc.repo.list_exceptions.return_value = []
        svc.repo.list_events.return_value = []
        svc.repo.list_alerts.return_value = []
        out = svc.get_customer(1, today=TODAY)
        assert all(h.get('date_unknown') is False for h in out['history'])
        st = out['standing']
        assert st['spend_window'] == {'start': '2025-12-01', 'end': '2026-11-30', 'kind': 'period',
                                      'cumulative': 3000, 'largest_bill': 3000,
                                      'qualifies_for': None, 'route': None}
        assert st['review_date'] == '2026-12-01'
        assert [f['kind'] for f in st['findings']] == ['DOWNGRADE']
        assert [b['doc_no'] for b in out['bills']] == ['X']          # only from the year's start
        assert out['bills_from'] == '2025-12-01'
        assert out['customer']['customer_sid'] == '1'
        svc.repo.fetch_bills.assert_called_once_with(date(2025, 12, 1), 1)
        svc.repo.list_events.assert_called_once_with(up_to=date(9999, 12, 31), customer_sid=1,
                                                     include_superseded=True)


    def test_detail_keeps_retail_pros_date_and_shows_the_rolled_one(self, svc):
        svc.repo.get_customer.return_value = _cust(1, 'GOLD', '07-Jul-24')
        svc.repo.get_settings.return_value = USD
        svc.repo.fetch_bills.return_value = {}
        svc.repo.list_exceptions.return_value = []
        svc.repo.list_events.return_value = []
        svc.repo.list_alerts.return_value = []
        out = svc.get_customer(1, today=TODAY)
        assert out['customer']['valid_from_raw'] == '07-Jul-24'
        assert 'rp_valid_from' not in out['customer']
        st = out['standing']
        assert (st['valid_from'], st['valid_from_source'], st['rp_valid_from'], st['review_date']) == (
            '2026-07-07', 'rolled', '2024-07-07', '2027-07-07')
        assert st['spend_window']['start'] == '2026-07-07' and st['spend_window']['end'] == '2026-12-25'
        # The year began under 12 months ago: the list still covers 12 months.
        assert out['bills_from'] == '2025-12-26'
        svc.repo.fetch_bills.assert_called_once_with(date(2025, 12, 26), 1)

    def test_detail_lists_undated_change_as_finding(self, svc):
        svc.repo.get_customer.return_value = _cust(1, 'GOLD', '01-Jun-26')
        svc.repo.get_settings.return_value = USD
        svc.repo.fetch_bills.return_value = {}
        svc.repo.list_exceptions.return_value = []
        svc.repo.list_alerts.return_value = []
        svc.repo.list_events.return_value = [
            {**_ev(1, 'DIAMOND', 'GOLD', TODAY, source='snapshot', id_=77), 'date_unknown': True}]
        out = svc.get_customer(1, today=TODAY)
        assert [f['kind'] for f in out['standing']['findings']] == ['UNDATED_CHANGE']
        assert out['history'][0]['date_unknown'] is True


class TestYearAndHistory:

    def test_year_rejects_out_of_range(self, svc):
        assert svc.get_year(2027, today=TODAY)['code'] == 'INVALID_YEAR'
        assert svc.get_year(2019, today=TODAY)['code'] == 'INVALID_YEAR'

    def test_year_not_tracked(self, svc):
        svc.repo.tracking_info.return_value = {'tracking_started': None, 'last_sync': None,
                                               'event_count': 0}
        assert svc.get_year(2026, today=TODAY)['code'] == 'NOT_TRACKED'

    def test_year_view(self, svc):
        svc.repo.tracking_info.return_value = {'tracking_started': TODAY,
                                               'last_sync': datetime(2026, 12, 25, 10, 0),
                                               'event_count': 1}
        svc.repo.list_customers.return_value = {1: _cust(1, 'GOLD', None)}
        svc.repo.list_events.return_value = [_ev(1, None, 'GOLD', TODAY)]
        svc.repo.fetch_monthly_spend.return_value = {}
        out = svc.get_year(2026, today=TODAY)
        assert out['success'] is True and out['tracking_started'] == '2026-12-25'
        assert len(out['months']) == 12 and out['customers'][0]['tiers'][11] == 'GOLD'
        svc.repo.list_events.assert_called_once_with(up_to=date(2026, 12, 31))

    def test_history_newest_first_with_change_labels(self, svc):
        svc.repo.list_events.return_value = [
            _ev(1, None, 'GOLD', date(2023, 12, 6), estimated=True, source='backup'),
            _ev(1, 'GOLD', 'GOLD', date(2025, 12, 25), source='snapshot'),
            _ev(1, 'GOLD', 'DIAMOND', date(2026, 12, 26)),
        ]
        h = svc.get_history(1)['history']
        assert [x['change'] for x in h] == ['upgrade', 'observed', 'initial']
        assert h[2]['estimated'] is True


class TestCorrections:

    BODY = {'new_tier': 'gold', 'effective_date': '2025-03-01', 'note': 'per manager'}

    def test_valid_correction(self, svc):
        svc.repo.get_customer.return_value = _cust()
        svc.repo.add_correction.return_value = {'id': 9}
        out = svc.add_correction(1, {**self.BODY, 'supersedes_id': '4'}, 'u', today=TODAY)
        assert out == {'success': True, 'id': 9}
        svc.repo.add_correction.assert_called_once_with(1, 'GOLD', date(2025, 3, 1),
                                                        'per manager', 'u', 4)

    def test_blank_tier_means_no_tier(self, svc):
        svc.repo.get_customer.return_value = _cust()
        svc.repo.add_correction.return_value = {'id': 1}
        svc.add_correction(1, {**self.BODY, 'new_tier': ''}, 'u', today=TODAY)
        assert svc.repo.add_correction.call_args[0][1] is None

    @pytest.mark.parametrize('patch_body,msg', [
        ({'new_tier': 'PLATINUM'}, 'new_tier'),
        ({'effective_date': '01/03/2025'}, 'YYYY-MM-DD'),
        ({'effective_date': '2027-01-01'}, 'future'),
        ({'note': ' '}, 'note'),
    ])
    def test_rejects(self, svc, patch_body, msg):
        out = svc.add_correction(1, {**self.BODY, **patch_body}, 'u', today=TODAY)
        assert out['success'] is False and msg in out['error']
        svc.repo.add_correction.assert_not_called()

    def test_repo_value_error_becomes_400(self, svc):
        svc.repo.get_customer.return_value = _cust()
        svc.repo.add_correction.side_effect = ValueError('That entry has already been replaced')
        assert svc.add_correction(1, self.BODY, 'u', today=TODAY)['error'].startswith('That entry')

    def test_unknown_customer(self, svc):
        svc.repo.get_customer.return_value = None
        assert svc.add_correction(1, self.BODY, 'u', today=TODAY)['code'] == 'NOT_FOUND'


class TestExceptions:

    BODY = {'tier': 'diamond', 'granted_by': 'CEO', 'reason': 'Long-time client'}

    def test_valid(self, svc):
        svc.repo.get_customer.return_value = _cust()
        svc.repo.add_exception.return_value = 3
        assert svc.add_exception(1, {**self.BODY, 'valid_until': '2027-06-30'}, 'u',
                                 today=TODAY) == {'success': True, 'id': 3}
        svc.repo.add_exception.assert_called_once_with(1, 'DIAMOND', 'CEO', 'Long-time client',
                                                       date(2027, 6, 30), 'u')

    @pytest.mark.parametrize('patch_body,msg', [
        ({'tier': 'MEMBER'}, 'GOLD or DIAMOND'),
        ({'granted_by': ''}, 'required'),
        ({'reason': ' '}, 'required'),
        ({'valid_until': 'soon'}, 'YYYY-MM-DD'),
        ({'valid_until': '2026-01-01'}, 'past'),
    ])
    def test_rejects(self, svc, patch_body, msg):
        out = svc.add_exception(1, {**self.BODY, **patch_body}, 'u', today=TODAY)
        assert out['success'] is False and msg in out['error']

    def test_revoke_missing(self, svc):
        svc.repo.revoke_exception.return_value = False
        assert svc.revoke_exception(3, 'u')['code'] == 'NOT_FOUND'


class TestSettings:

    VALID = {'usd_vnd_rate': '26080', 'gold_single_usd': 5000, 'gold_annual_usd': 10000,
             'diamond_single_usd': 10000, 'diamond_annual_usd': 20000, 'review_notice_days': 30}

    def test_get_includes_vnd_thresholds(self, svc):
        svc.repo.get_settings.return_value = {**DEFAULT_SETTINGS, 'it_recipients': ['it@x.vn'],
                                              'updated_at': None, 'updated_by': None}
        out = svc.get_settings()
        assert out['settings']['it_recipients'] == ['it@x.vn']
        assert out['thresholds_vnd']['GOLD']['single'] == 5000 * 26080

    def test_update_valid(self, svc):
        svc.repo.get_settings.return_value = {**DEFAULT_SETTINGS, 'it_recipients': ['old@x.vn'],
                                              'updated_at': None, 'updated_by': 'u'}
        assert svc.update_settings(self.VALID, 'u')['success'] is True
        values = svc.repo.update_settings.call_args[0][0]
        assert values['usd_vnd_rate'] == 26080.0 and values['review_notice_days'] == 30

    @pytest.mark.parametrize('patch_body,msg', [
        ({'usd_vnd_rate': 'abc'}, 'number'),
        ({'gold_single_usd': 0}, 'greater than 0'),
        ({'review_notice_days': 365}, 'between 0 and 180'),
        ({'diamond_single_usd': 5000}, 'above Gold'),
        ({'diamond_annual_usd': 9000}, 'above Gold'),
    ])
    def test_update_rejects(self, svc, patch_body, msg):
        out = svc.update_settings({**self.VALID, **patch_body}, 'u')
        assert out['success'] is False and msg in out['error']
        svc.repo.update_settings.assert_not_called()

    def test_update_missing_field(self, svc):
        body = dict(self.VALID)
        del body['review_notice_days']
        assert 'Missing field' in svc.update_settings(body, 'u')['error']


class TestInitDatabase:

    @patch('app.modules.membership.service.get_postgres_connection')
    def test_creates_tables_and_renames_old(self, mock_pg):
        conn = MagicMock()
        cur = conn.cursor.return_value
        mock_pg.return_value = conn
        assert MembershipService().init_database() == {'success': True}
        sql = '\n'.join(c[0][0] for c in cur.execute.call_args_list)
        for table in ('membership_customers', 'membership_history', 'membership_settings',
                      'membership_alerts', 'membership_exceptions', 'membership_runs'):
            assert f'CREATE TABLE IF NOT EXISTS {table}' in sql
        assert 'ALTER TABLE crm_membership_history RENAME TO membership_history' in sql
        conn.commit.assert_called_once()

    @patch('app.modules.membership.service.get_postgres_connection')
    def test_rolls_back_on_error(self, mock_pg):
        conn = MagicMock()
        conn.cursor.return_value.execute.side_effect = RuntimeError('x')
        mock_pg.return_value = conn
        assert MembershipService().init_database()['success'] is False
        conn.rollback.assert_called_once()
