import unittest
from unittest.mock import patch

from werkzeug.security import generate_password_hash


_IMPORT_ERROR = None
try:
    from app import app as appmod
    from app.app import app as flask_app
    from app.db import User
except ModuleNotFoundError as exc:
    _IMPORT_ERROR = exc


PASSWORD = 'example-password'


class BrowserRequestTests(unittest.TestCase):
    def setUp(self):
        if _IMPORT_ERROR is not None:
            self.skipTest(f'Missing dependency for session tests: {_IMPORT_ERROR}')
        self.enterContext(patch('app.app._touch_client'))
        self.enterContext(patch('app.app.load_settings', return_value={}))
        self.enterContext(patch('app.auth.load_settings', return_value={}))
        self.enterContext(patch('app.auth._log_login_event'))
        self.client = flask_app.test_client()

    def test_login_cookies_are_not_sent_by_other_sites(self):
        user = User(id=7, user='example-user', password=generate_password_hash(PASSWORD, method='scrypt'))
        with patch('app.auth.User') as model:
            model.query.filter_by.return_value.first.return_value = user
            response = self.client.post('/login', data={'user': user.user, 'password': PASSWORD, 'remember': '1'})
        cookies = response.headers.getlist('Set-Cookie')
        self.assertEqual({cookie.split('=')[0] for cookie in cookies}, {'session', 'remember_token'})
        for cookie in cookies:
            self.assertIn('SameSite=Lax', cookie)

    def test_changes_requested_by_other_sites_are_blocked(self):
        # The probe route rejects POST by itself, so 405 means the request got through.
        for method in ('POST', 'PUT', 'PATCH', 'DELETE'):
            for site, status in (('cross-site', 403), ('same-site', 403), ('same-origin', 405), ('none', 405), (None, 405)):
                headers = {'Sec-Fetch-Site': site} if site else {}
                with self.subTest(method=method, site=site):
                    self.assertEqual(self.client.open('/healthz', method=method, headers=headers).status_code, status)

    def test_links_from_other_sites_and_probes_still_work(self):
        response = self.client.get('/healthz', headers={'Sec-Fetch-Site': 'cross-site'})
        self.assertEqual(response.status_code, 200)
        self.assertNotIn('Set-Cookie', response.headers)


if __name__ == '__main__':
    unittest.main()
