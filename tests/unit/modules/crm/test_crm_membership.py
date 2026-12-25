"""
CRM membership card endpoints (crm 1.3.0). The data is owned by the membership
module; CRM only reads it, so these tests check the delegation and HTTP mapping.
"""
import json
from datetime import date
from unittest.mock import patch

import pytest

from app.main import create_app
from app.modules.crm.service import CRMService

SERVICE_PATH = 'app.modules.crm.routes.crm_service'
VERIFY = 'app.core.auth.middleware.auth_service.verify_token'
GET_USER = 'app.core.auth.middleware.auth_service.get_user_by_sid'
HEADERS = {'Authorization': 'Bearer testtoken'}


@pytest.fixture
def client():
    app = create_app()
    app.config['TESTING'] = True
    with app.test_client() as c:
        yield c


@pytest.fixture(autouse=True)
def auth():
    with patch(VERIFY) as verify, patch(GET_USER) as get_user:
        verify.return_value = {'sid': 1, 'email': 'a@test.com', 'role': 'admin',
                               'role_code': 'ADMIN', 'type': 'access'}
        get_user.return_value = {'sid': 1, 'role': 'admin', 'role_code': 'ADMIN',
                                 'department_id': 1, 'department_code': 'IT',
                                 'department': {'id': 1, 'code': 'IT', 'name': 'IT'}}
        yield


class TestDelegation:

    @patch('app.modules.membership.MembershipService')
    def test_year_reads_membership_module(self, mock_cls):
        mock_cls.return_value.get_year.return_value = {'success': True}
        assert CRMService().get_membership_year(2026) == {'success': True}
        mock_cls.return_value.get_year.assert_called_once_with(2026)

    @patch('app.modules.membership.MembershipService')
    def test_history_reads_membership_module(self, mock_cls):
        mock_cls.return_value.get_history.return_value = {'success': True, 'history': []}
        CRMService().get_membership_history(42)
        mock_cls.return_value.get_history.assert_called_once_with(42)


class TestRoutes:

    @patch(SERVICE_PATH)
    def test_year_param(self, svc, client):
        svc.get_membership_year.return_value = {'success': True, 'months': [], 'customers': []}
        assert client.get('/api/v1/crm/membership?year=2025', headers=HEADERS).status_code == 200
        svc.get_membership_year.assert_called_once_with(2025)

    @patch(SERVICE_PATH)
    def test_year_defaults_to_local_current_year(self, svc, client):
        svc.get_membership_year.return_value = {'success': True}
        with patch('app.modules.membership.service.local_today', return_value=date(2026, 12, 25)):
            client.get('/api/v1/crm/membership', headers=HEADERS)
        svc.get_membership_year.assert_called_once_with(2026)

    @pytest.mark.parametrize('code,status', [('INVALID_YEAR', 400), ('NOT_TRACKED', 503)])
    @patch(SERVICE_PATH)
    def test_year_errors(self, svc, client, code, status):
        svc.get_membership_year.return_value = {'success': False, 'code': code, 'error': 'x'}
        assert client.get('/api/v1/crm/membership?year=2026', headers=HEADERS).status_code == status

    @patch(SERVICE_PATH)
    def test_year_500(self, svc, client):
        svc.get_membership_year.side_effect = RuntimeError('oracle down')
        resp = client.get('/api/v1/crm/membership?year=2026', headers=HEADERS)
        assert resp.status_code == 500 and json.loads(resp.data)['success'] is False

    @patch(SERVICE_PATH)
    def test_history(self, svc, client):
        svc.get_membership_history.return_value = {'success': True, 'history': []}
        assert client.get('/api/v1/crm/membership/customers/42/history',
                          headers=HEADERS).status_code == 200
        svc.get_membership_history.assert_called_once_with(42)

    def test_crm_no_longer_has_a_sync_route(self, client):
        assert client.post('/api/v1/crm/admin/membership/sync', headers=HEADERS).status_code == 404
