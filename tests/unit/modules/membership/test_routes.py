"""Route-level tests for membership — service mocked, MEMBERSHIP section granted."""
import json
from unittest.mock import patch

import pytest

from app.main import create_app

PERMS = 'app.modules.permissions.service.PermissionService.get_user_permissions_v2'
VERIFY = 'app.core.auth.middleware.auth_service.verify_token'
GET_USER = 'app.core.auth.middleware.auth_service.get_user_by_sid'
SVC = 'app.modules.membership.routes.membership_service'
HEADERS = {'Authorization': 'Bearer testtoken'}


@pytest.fixture
def client():
    app = create_app()
    app.config['TESTING'] = True
    with app.test_client() as c:
        yield c


@pytest.fixture(autouse=True)
def auth():
    """Signed in as an IT staff user holding the MEMBERSHIP section."""
    with patch(VERIFY) as verify, patch(GET_USER) as get_user, \
            patch(PERMS, return_value=[{'section_code': 'MEMBERSHIP'}]) as perms:
        verify.return_value = {'sid': 1, 'email': 'it@test.com', 'role': 'employee',
                               'role_code': 'EMPLOYEE', 'type': 'access'}
        get_user.return_value = {'sid': 1, 'role': 'employee', 'role_code': 'EMPLOYEE',
                                 'department_id': 1, 'department_code': 'IT',
                                 'department': {'id': 1, 'code': 'IT', 'name': 'IT'}}
        yield perms


ROUTES = [
    ('get', '/api/v1/membership/status'),
    ('post', '/api/v1/membership/sync'),
    ('get', '/api/v1/membership/changes'),
    ('get', '/api/v1/membership/alerts'),
    ('get', '/api/v1/membership/alerts/count'),
    ('patch', '/api/v1/membership/alerts/1'),
    ('post', '/api/v1/membership/alerts/decision'),
    ('get', '/api/v1/membership/it-email'),
    ('post', '/api/v1/membership/it-email/send'),
    ('get', '/api/v1/membership/it-email/history'),
    ('get', '/api/v1/membership/customers?q=ng'),
    ('get', '/api/v1/membership/customers/5'),
    ('post', '/api/v1/membership/customers/5/history'),
    ('put', '/api/v1/membership/customers/5/review-date'),
    ('post', '/api/v1/membership/customers/5/exceptions'),
    ('post', '/api/v1/membership/exceptions/3/revoke'),
    ('get', '/api/v1/membership/settings'),
    ('put', '/api/v1/membership/settings'),
]


class TestAccess:

    @pytest.mark.parametrize('method,url', ROUTES)
    def test_every_route_needs_the_section(self, client, auth, method, url):
        auth.return_value = [{'section_code': 'CRM'}]
        with patch(SVC) as svc:
            resp = getattr(client, method)(url, headers=HEADERS, json={})
        assert resp.status_code == 403
        assert svc.method_calls == []

    def test_needs_a_token(self, client):
        assert client.get('/api/v1/membership/status').status_code == 401


class TestRoutes:

    @patch(SVC)
    def test_sync_runs_daily_as_user(self, svc, client):
        svc.run_daily.return_value = {'success': True}
        assert client.post('/api/v1/membership/sync', headers=HEADERS).status_code == 200
        svc.run_daily.assert_called_once_with(triggered_by='it@test.com')

    @patch(SVC)
    def test_changes_days_clamped(self, svc, client):
        svc.list_changes.return_value = {'success': True, 'changes': []}
        client.get('/api/v1/membership/changes?days=9999', headers=HEADERS)
        svc.list_changes.assert_called_once_with(366)

    @patch(SVC)
    def test_alerts_filters(self, svc, client):
        svc.list_alerts.return_value = {'success': True, 'alerts': []}
        client.get('/api/v1/membership/alerts?status=dismissed&kind=RENEW', headers=HEADERS)
        svc.list_alerts.assert_called_once_with('dismissed', 'RENEW')

    @patch(SVC)
    def test_alerts_default_active(self, svc, client):
        svc.list_alerts.return_value = {'success': True, 'alerts': []}
        client.get('/api/v1/membership/alerts', headers=HEADERS)
        svc.list_alerts.assert_called_once_with('active', None)

    @patch(SVC)
    def test_update_alert(self, svc, client):
        svc.update_alert.return_value = {'success': True}
        resp = client.patch('/api/v1/membership/alerts/7', headers=HEADERS,
                            json={'status': 'dismissed', 'note': 'CEO said keep'})
        assert resp.status_code == 200
        svc.update_alert.assert_called_once_with(7, 'dismissed', 'CEO said keep', 'it@test.com')

    @pytest.mark.parametrize('result,status', [
        ({'success': False, 'error': 'x'}, 400),
        ({'success': False, 'code': 'NOT_FOUND', 'error': 'x'}, 404),
    ])
    @patch(SVC)
    def test_update_alert_errors(self, svc, client, result, status):
        svc.update_alert.return_value = result
        assert client.patch('/api/v1/membership/alerts/7', headers=HEADERS,
                            json={'status': 'open'}).status_code == status

    @patch(SVC)
    def test_customer_sid_beyond_js_safe_integer(self, svc, client):
        svc.get_customer.return_value = {'success': True}
        client.get('/api/v1/membership/customers/690000000000000123', headers=HEADERS)
        svc.get_customer.assert_called_once_with(690000000000000123)

    @patch(SVC)
    def test_correction_created(self, svc, client):
        svc.add_correction.return_value = {'success': True, 'id': 9}
        body = {'new_tier': 'GOLD', 'effective_date': '2025-01-01', 'note': 'n'}
        resp = client.post('/api/v1/membership/customers/5/history', headers=HEADERS, json=body)
        assert resp.status_code == 201
        svc.add_correction.assert_called_once_with(5, body, 'it@test.com')

    @patch(SVC)
    def test_exception_created(self, svc, client):
        svc.add_exception.return_value = {'success': True, 'id': 2}
        assert client.post('/api/v1/membership/customers/5/exceptions', headers=HEADERS,
                           json={'tier': 'GOLD'}).status_code == 201

    @patch(SVC)
    def test_settings_put(self, svc, client):
        svc.update_settings.return_value = {'success': True}
        client.put('/api/v1/membership/settings', headers=HEADERS, json={'usd_vnd_rate': 1})
        svc.update_settings.assert_called_once_with({'usd_vnd_rate': 1}, 'it@test.com')

    @patch(SVC)
    def test_500_on_exception(self, svc, client):
        svc.get_status.side_effect = RuntimeError('db down')
        resp = client.get('/api/v1/membership/status', headers=HEADERS)
        assert resp.status_code == 500
        assert json.loads(resp.data) == {'success': False, 'error': 'db down'}


class TestItWorkflowRoutes:

    @patch(SVC)
    def test_decision_passes_through(self, svc, client):
        svc.decide.return_value = {'success': True, 'updated': 2, 'skipped': 0}
        resp = client.post('/api/v1/membership/alerts/decision', headers=HEADERS,
                           json={'ids': [1, '2'], 'decision': 'reject', 'note': 'CEO', 'tier': 'MEMBER'})
        assert resp.status_code == 200
        svc.decide.assert_called_once_with([1, '2'], 'reject', 'CEO', 'it@test.com', tier='MEMBER')

    @pytest.mark.parametrize('body', [{}, {'ids': 'all'}, {'ids': [1, 'x']}, {'ids': [None]}])
    @patch(SVC)
    def test_decision_needs_a_list_of_ids(self, svc, client, body):
        resp = client.post('/api/v1/membership/alerts/decision', headers=HEADERS, json=body)
        assert resp.status_code == 400
        svc.decide.assert_not_called()

    @patch(SVC)
    def test_preview(self, svc, client):
        svc.it_email_preview.return_value = {'success': True, 'total': 0, 'sections': {}}
        assert client.get('/api/v1/membership/it-email', headers=HEADERS).status_code == 200

    @pytest.mark.parametrize('code,status', [
        (None, 200), ('QUEUE_CHANGED', 409), ('SEND_FAILED', 502), ('NO_RECIPIENTS', 400)])
    @patch(SVC)
    def test_send_status_codes(self, svc, client, code, status):
        svc.send_it_email.return_value = ({'success': True} if code is None
                                          else {'success': False, 'code': code, 'error': 'x'})
        resp = client.post('/api/v1/membership/it-email/send', headers=HEADERS)
        assert resp.status_code == status
        svc.send_it_email.assert_called_once_with('it@test.com')

    @patch(SVC)
    def test_history(self, svc, client):
        svc.list_it_emails.return_value = {'success': True, 'emails': []}
        assert client.get('/api/v1/membership/it-email/history', headers=HEADERS).status_code == 200

    @patch(SVC)
    def test_review_date_put(self, svc, client):
        svc.set_review_date.return_value = {'success': True, 'review_date': '2027-06-01'}
        resp = client.put('/api/v1/membership/customers/690000000000000001/review-date', headers=HEADERS,
                          json={'review_date': '2027-06-01', 'note': 'CEO'})
        assert resp.status_code == 200
        svc.set_review_date.assert_called_once_with(690000000000000001,
                                                    {'review_date': '2027-06-01', 'note': 'CEO'}, 'it@test.com')

    @patch(SVC)
    def test_review_date_rejected(self, svc, client):
        svc.set_review_date.return_value = {'success': False, 'error': 'after today'}
        assert client.put('/api/v1/membership/customers/5/review-date', headers=HEADERS,
                          json={}).status_code == 400
