"""
Customers tab (membership 1.1.0, 2026-12-27): every customer, highest
last-12-months spend first, a page at a time, with a tier filter. The spend
is written by each policy check from the bills it already reads.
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
    return s


class TestSpendRow:

    def test_last_12_months_net_of_returns(self):
        # today and the 364 days before count; day 365 does not
        rows = [bill(0, 100), bill(364, 50), bill(365, 1000), bill(10, 300, returned=120)]
        assert spend_row(7, rows, TODAY) == (7, 330.0, 180.0, 3)

    def test_no_bills(self):
        assert spend_row(7, [], TODAY) == (7, 0, 0, 0)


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
        assert sorted(rows) == [(1, 500.0, 500.0, 2), (2, 0, 0, 0)]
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
        assert svc.repo.replace_spend.call_args.args[0] == [(1, 100.0, 100.0, 1)]


class TestSearchCustomers:

    def page(self, rows=(), total=0, counts=None, as_of=None):
        return {'customers': list(rows), 'total': total, 'tier_counts': counts or {}, 'as_of': as_of}

    def test_empty_query_lists_everyone(self, svc):
        svc.repo.customers_page.return_value = self.page(
            [{'customer_sid': 9, 'name': 'A', 'spend_12m': Decimal('1500000.50'),
              'largest_bill_12m': Decimal('900000'), 'bills_12m': 2}],
            total=6941, counts={'NONE': 4524, 'GOLD': 176}, as_of=TODAY)
        out = svc.search_customers()
        svc.repo.customers_page.assert_called_once_with('', None, 50, 0)
        assert out['total'] == 6941 and out['tier_counts'] == {'NONE': 4524, 'GOLD': 176}
        assert out['customers'][0] == {'customer_sid': '9', 'name': 'A', 'spend_12m': 1500000.5,
                                       'largest_bill_12m': 900000.0, 'bills_12m': 2}
        assert out['spend_as_of'] == '2026-12-27'

    def test_no_spend_yet_is_null(self, svc):
        svc.repo.customers_page.return_value = self.page(
            [{'customer_sid': 9, 'spend_12m': None, 'largest_bill_12m': None, 'bills_12m': None}], total=1)
        out = svc.search_customers()
        assert out['customers'][0]['spend_12m'] is None and out['spend_as_of'] is None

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
