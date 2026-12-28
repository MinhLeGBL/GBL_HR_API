"""
Customers tab (membership 1.1.0, 2026-12-27): every customer, highest spend
first, a page at a time, with a tier filter. The spend is what the policy
counts (the membership year, or the last 12 months without one), written by
each policy check from the bills it already reads.
"""
from datetime import date, timedelta
from decimal import Decimal
from unittest.mock import MagicMock, patch

import pytest

from app.modules.membership.rules import DEFAULT_SETTINGS
from app.modules.membership.service import MembershipService, spend_row

TODAY = date(2026, 12, 27)


def bill(days_ago, amount, returned=0):
    return {'bill_date': TODAY - timedelta(days=days_ago), 'amount': amount - returned,
            'paid': amount, 'returned': returned, 'doc_sid': str(days_ago), 'doc_no': days_ago,
            'store_code': 'S1'}


@pytest.fixture
def svc():
    with patch('app.modules.membership.service.MembershipRepository'):
        s = MembershipService()
    s.repo = MagicMock()
    s.repo.get_settings.return_value = dict(DEFAULT_SETTINGS)
    return s


NO_TIER = {'tier': None, 'valid_from_raw': None}
YEAR_AGO = TODAY - timedelta(days=364)


class TestSpendRow:

    def test_without_a_membership_year_last_12_months_net_of_returns(self):
        # today and the 364 days before count; day 365 does not
        rows = [bill(0, 100), bill(364, 50), bill(365, 1000), bill(10, 300, returned=120)]
        assert spend_row(7, NO_TIER, rows, TODAY) == (7, 330.0, 180.0, 3, YEAR_AGO, TODAY, 'rolling')

    def test_member_without_valid_from_is_rolling(self):
        assert spend_row(7, {'tier': 'MEMBER', 'valid_from_raw': '01-Jun-26'}, [bill(3, 10)], TODAY)[4:] == \
            (YEAR_AGO, TODAY, 'rolling')

    def test_gold_counts_its_membership_year_only(self):
        # Valid from 1 Oct 2026: bills before it belong to no year of this tier
        gold = {'tier': 'GOLD', 'valid_from_raw': '01-Oct-26'}
        rows = [bill(10, 400), bill(100, 900)]          # 17 Dec and 18 Sep 2026
        assert spend_row(7, gold, rows, TODAY) == (7, 400.0, 400.0, 1, date(2026, 10, 1), TODAY, 'period')

    def test_overdue_year_stops_the_day_before_the_review(self):
        # Valid from 1 Dec 2025: the year ran to 30 Nov 2026; a December bill is next year's
        diamond = {'tier': 'DIAMOND', 'valid_from_raw': '01-Dec-25'}
        rows = [bill(20, 500), bill(40, 700)]           # 7 Dec and 17 Nov 2026
        assert spend_row(7, diamond, rows, TODAY) == \
            (7, 700.0, 700.0, 1, date(2025, 12, 1), date(2026, 11, 30), 'period')

    def test_no_bills(self):
        assert spend_row(7, NO_TIER, [], TODAY) == (7, 0, 0, 0, YEAR_AGO, TODAY, 'rolling')


class TestEvaluateWritesSpend:

    def test_every_customer_gets_a_row(self, svc):
        svc.repo.get_settings.return_value = dict(DEFAULT_SETTINGS)
        svc.repo.valid_from_overrides.return_value = {}
        svc.repo.list_customers.return_value = {
            1: {'customer_sid': 1, 'tier': None, 'valid_from_raw': None},
            2: {'customer_sid': 2, 'tier': 'MEMBER', 'valid_from_raw': None},
        }
        svc.repo.fetch_bills.return_value = {1: [bill(3, 500), bill(1, -0.0)], 2: []}
        svc.repo.list_exceptions.return_value = []
        svc.repo.declined_upgrades.return_value = set()
        svc.repo.list_undated_events.return_value = []
        svc.repo.apply_findings.return_value = {'created': 0, 'refreshed': 0, 'resolved': 0}
        svc.repo.replace_spend.return_value = 2
        out = svc.evaluate(today=TODAY)
        rows, as_of = svc.repo.replace_spend.call_args.args
        assert as_of == TODAY
        assert sorted(r[:4] for r in rows) == [(1, 500.0, 500.0, 2), (2, 0, 0, 0)]
        assert out['spend_customers'] == 2

    def test_bills_after_today_do_not_count(self, svc):
        # a sync before 06:00 checks "yesterday": a bill dated today is not in it
        svc.repo.get_settings.return_value = dict(DEFAULT_SETTINGS)
        svc.repo.valid_from_overrides.return_value = {}
        svc.repo.list_customers.return_value = {1: {'customer_sid': 1, 'tier': None, 'valid_from_raw': None}}
        svc.repo.fetch_bills.return_value = {1: [bill(0, 100), bill(-1, 900)]}
        svc.repo.list_exceptions.return_value = []
        svc.repo.declined_upgrades.return_value = set()
        svc.repo.list_undated_events.return_value = []
        svc.repo.apply_findings.return_value = {}
        svc.evaluate(today=TODAY)
        assert [r[:4] for r in svc.repo.replace_spend.call_args.args[0]] == [(1, 100.0, 100.0, 1)]


class TestSearchCustomers:

    def page(self, rows=(), total=0, counts=None, as_of=None):
        return {'customers': list(rows), 'total': total, 'tier_counts': counts or {}, 'as_of': as_of}

    def test_empty_query_lists_everyone(self, svc):
        svc.repo.valid_from_overrides.return_value = {}
        svc.repo.customers_page.return_value = self.page(
            [{'customer_sid': 9, 'name': 'A', 'spend': Decimal('1500000.50'),
              'largest_bill': Decimal('900000'), 'bills': 2, 'spend_from': date(2026, 4, 1),
              'spend_to': TODAY, 'spend_kind': 'period'}],
            total=6941, counts={'NONE': 4524, 'GOLD': 176}, as_of=TODAY)
        out = svc.search_customers()
        svc.repo.customers_page.assert_called_once_with('', None, 50, 0)
        assert out['total'] == 6941 and out['tier_counts'] == {'NONE': 4524, 'GOLD': 176}
        assert out['customers'][0] == {'customer_sid': '9', 'name': 'A', 'spend': 1500000.5,
                                       'largest_bill': 900000.0, 'bills': 2, 'spend_from': '2026-04-01',
                                       'spend_to': '2026-12-27', 'spend_kind': 'period',
                                       'valid_from_tool': None, 'valid_from_rp': None,
                                       'valid_from_source': None, 'rp_outdated': False,
                                       'progress': {'renew': None, 'upgrade': {
                                           'tier': 'GOLD', 'pct': 0, 'single_pct': 0, 'cumulative_pct': 0}}}
        assert out['spend_as_of'] == '2026-12-27'

    def test_progress_bars_as_on_the_alerts_tab(self, svc):
        rate = DEFAULT_SETTINGS['usd_vnd_rate']
        svc.repo.valid_from_overrides.return_value = {}
        row = {'customer_sid': 1, 'valid_from_raw': None, 'spend': Decimal(6000 * rate),
               'largest_bill': Decimal(1000 * rate), 'bills': 3, 'spend_from': None, 'spend_to': None,
               'spend_kind': 'rolling'}
        svc.repo.customers_page.return_value = self.page(
            [{**row, 'tier': 'GOLD'}, {**row, 'customer_sid': 2, 'tier': 'DIAMOND'},
             {**row, 'customer_sid': 3, 'tier': 'STAFF'},
             {**row, 'customer_sid': 4, 'tier': 'MEMBER', 'spend': None, 'largest_bill': None}], total=4)
        p = {r['customer_sid']: r['progress'] for r in svc.search_customers()['customers']}
        # Gold: 6,000 of the 10,000 USD total keeps it (one 1,000 bill is 20% of 5,000);
        # toward Diamond, 6,000 of 20,000.
        assert p['1'] == {'renew': {'tier': 'GOLD', 'pct': 60, 'single_pct': 20, 'cumulative_pct': 60},
                          'upgrade': {'tier': 'DIAMOND', 'pct': 30, 'single_pct': 10, 'cumulative_pct': 30}}
        assert p['2']['renew']['tier'] == 'DIAMOND' and p['2']['upgrade'] is None   # nothing above Diamond
        assert p['3'] == {'renew': None, 'upgrade': None}                            # Staff: outside the policy
        assert p['4'] == {'renew': None, 'upgrade': None}                            # no check yet

    def test_no_spend_yet_is_null(self, svc):
        svc.repo.customers_page.return_value = self.page(
            [{'customer_sid': 9, 'spend': None, 'largest_bill': None, 'bills': None,
              'spend_from': None, 'spend_to': None, 'spend_kind': None}], total=1)
        out = svc.search_customers()
        assert out['customers'][0]['spend'] is None and out['spend_as_of'] is None

    def test_tier_filter_and_paging(self, svc):
        svc.repo.customers_page.return_value = self.page()
        out = svc.search_customers(' ng ', 'gold', page=3, page_size=20)
        svc.repo.customers_page.assert_called_once_with('ng', 'GOLD', 20, 40)
        assert (out['page'], out['page_size']) == (3, 20)

    def test_no_tier_filter(self, svc):
        svc.repo.customers_page.return_value = self.page()
        svc.search_customers('', 'NONE')
        assert svc.repo.customers_page.call_args.args[1] == 'NONE'

    def test_unknown_tier_refused(self, svc):
        out = svc.search_customers('', 'VIP')
        assert out['success'] is False and out['code'] == 'BAD_TIER'
        svc.repo.customers_page.assert_not_called()

    @pytest.mark.parametrize('page,size,expect', [(0, 0, (1, 50, 0)), (-2, 500, (1, 100, 0)), (2, 100, (2, 100, 100))])
    def test_page_bounds(self, svc, page, size, expect):
        svc.repo.customers_page.return_value = self.page()
        out = svc.search_customers('', None, page, size)
        p, s, off = expect
        assert (out['page'], out['page_size']) == (p, s)
        assert svc.repo.customers_page.call_args.args[2:] == (s, off)


class TestRoute:

    @pytest.fixture
    def client(self):
        from app.main import create_app
        app = create_app()
        app.config['TESTING'] = True
        user = {'sid': 1, 'role': 'employee', 'role_code': 'EMPLOYEE', 'department_id': 1,
                'department_code': 'IT', 'department': {'id': 1, 'code': 'IT', 'name': 'IT'}}
        with app.test_client() as c, \
                patch('app.core.auth.middleware.auth_service.verify_token',
                      return_value={'sid': 1, 'email': 'it@test.com', 'role': 'employee',
                                    'role_code': 'EMPLOYEE', 'type': 'access'}), \
                patch('app.core.auth.middleware.auth_service.get_user_by_sid', return_value=user), \
                patch('app.modules.permissions.service.PermissionService.get_user_permissions_v2',
                      return_value=[{'section_code': 'MEMBERSHIP'}]):
            yield c

    def test_params_reach_the_service(self, client):
        with patch('app.modules.membership.routes.membership_service.search_customers',
                   return_value={'success': True, 'customers': []}) as m:
            r = client.get('/api/v1/membership/customers?q=ng&tier=GOLD&page=2&page_size=25',
                           headers={'Authorization': 'Bearer t'})
        assert r.status_code == 200
        m.assert_called_once_with('ng', 'GOLD', 2, 25)

    def test_bad_tier_is_400(self, client):
        with patch('app.modules.membership.routes.membership_service.search_customers',
                   return_value={'success': False, 'code': 'BAD_TIER', 'error': 'x'}):
            r = client.get('/api/v1/membership/customers?tier=VIP', headers={'Authorization': 'Bearer t'})
        assert r.status_code == 400
