import os
import time
import unittest
from unittest.mock import patch

from flask import Flask, jsonify
from werkzeug.http import parse_date
from werkzeug.security import generate_password_hash


_IMPORT_ERROR = None
try:
    from app import auth
    from app.addon_services import current_viewer
    from app.app import app as flask_app
    from app.db import User, db
except ModuleNotFoundError as exc:
    _IMPORT_ERROR = exc


PASSWORD = 'example-password'


def parse_cookie_date(cookie):
    return parse_date(cookie.split('Expires=')[1].split(';')[0])


class BrowserRequestTests(unittest.TestCase):
    def setUp(self):
        if _IMPORT_ERROR is not None:
            self.skipTest(f'Missing dependency for session tests: {_IMPORT_ERROR}')
        self.enterContext(patch('app.app._touch_client'))
        self.enterContext(patch('app.app.load_settings', return_value={}))
        self.enterContext(patch('app.auth.load_settings', return_value={}))
        self.enterContext(patch('app.auth._log_login_event'))
        self.client = flask_app.test_client()

    def test_login_cookies_are_limited_to_this_site_and_a_month(self):
        user = User(id=7, user='example-user', password=generate_password_hash(PASSWORD, method='scrypt'))
        with patch('app.auth.User') as model:
            model.query.filter_by.return_value.first.return_value = user
            response = self.client.post('/login', data={'user': user.user, 'password': PASSWORD, 'remember': '1'})
        cookies = response.headers.getlist('Set-Cookie')
        self.assertEqual({cookie.split('=')[0] for cookie in cookies}, {'session', 'remember_token'})
        for cookie in cookies:
            self.assertIn('SameSite=Lax', cookie)
        expires = next(parse_cookie_date(c) for c in cookies if c.startswith('remember_token='))
        self.assertAlmostEqual(expires.timestamp(), time.time() + 30 * 86400, delta=60)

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


class SessionLifetimeTests(unittest.TestCase):
    def setUp(self):
        if _IMPORT_ERROR is not None:
            self.skipTest(f'Missing dependency for session tests: {_IMPORT_ERROR}')
        self.enterContext(patch('app.auth.load_settings', return_value={'security': {'setup_complete': True}}))
        self.enterContext(patch('app.auth._log_login_event'))
        self.app = Flask('app')
        self.app.config.update(SECRET_KEY='fixture', SQLALCHEMY_DATABASE_URI='sqlite://')
        db.init_app(self.app)
        auth.login_manager.init_app(self.app)
        self.app.register_blueprint(auth.auth_blueprint)
        self.app.add_url_rule('/viewer', view_func=lambda: jsonify(current_viewer()))
        with self.app.app_context():
            db.create_all()
            auth.create_or_update_user('example-admin', PASSWORD, admin_access=True)
            auth.create_or_update_user('example-user', PASSWORD, shop_access=True)

    def sign_in(self, username):
        client = self.app.test_client()
        client.post('/login', data={'user': username, 'password': PASSWORD, 'remember': '1'})
        self.assertEqual(self.viewer(client), username)
        return client

    def viewer(self, client):
        return (client.get('/viewer').get_json() or {}).get('username')

    def assertSignedOut(self, client):
        self.assertIsNone(self.viewer(client))
        client.delete_cookie('session')
        self.assertIsNone(self.viewer(client), 'remember-me cookie still works')

    def test_own_password_change_keeps_only_this_browser(self):
        for username in ('example-user', 'example-admin'):
            here, elsewhere = self.sign_in(username), self.sign_in(username)
            response = here.patch('/api/user/password', json={'password': 'new-password', 'current_password': PASSWORD})
            self.assertTrue(response.get_json()['success'])
            self.assertSignedOut(elsewhere)
            self.assertEqual(self.viewer(here), username)
            here.delete_cookie('session')
            self.assertEqual(self.viewer(here), username, 'remember-me cookie was not renewed')

    def test_admin_edits_end_sessions_only_with_a_new_password(self):
        admin, user = self.sign_in('example-admin'), self.sign_in('example-user')
        edit = dict(user_id=2, user='example-user', admin_access=False, shop_access=True,
                    backup_access=True, cheat_access=True)
        self.assertTrue(admin.patch('/api/user', json=edit).get_json()['success'])
        self.assertEqual(self.viewer(user), 'example-user')
        self.assertTrue(admin.patch('/api/user', json={**edit, 'password': 'new-password'}).get_json()['success'])
        self.assertSignedOut(user)
        self.assertEqual(self.viewer(admin), 'example-admin')

    def test_admin_editing_own_password_stays_signed_in(self):
        admin = self.sign_in('example-admin')
        edit = dict(user_id=1, user='example-admin', password='new-password', admin_access=True,
                    shop_access=True, backup_access=True, cheat_access=True)
        self.assertTrue(admin.patch('/api/user', json=edit).get_json()['success'])
        self.assertEqual(self.viewer(admin), 'example-admin')

    def test_logout_needs_a_post(self):
        client = self.sign_in('example-user')
        self.assertEqual(client.get('/logout').status_code, 405)
        self.assertEqual(self.viewer(client), 'example-user')
        client.post('/logout')
        self.assertSignedOut(client)

    def test_restart_with_environment_user_keeps_sessions(self):
        client = self.sign_in('example-admin')
        env = {'USER_ADMIN_NAME': 'example-admin', 'USER_ADMIN_PASSWORD': PASSWORD}
        with patch.dict(os.environ, env):
            auth.init_users(self.app)
        self.assertEqual(self.viewer(client), 'example-admin')

    def test_sessions_from_before_the_upgrade_are_rejected(self):
        client = self.app.test_client()
        with client.session_transaction() as session:
            session['_user_id'] = '1'
        self.assertIsNone(self.viewer(client))

    def test_addons_get_the_plain_user_id(self):
        self.assertEqual(self.sign_in('example-user').get('/viewer').get_json()['id'], '2')


if __name__ == '__main__':
    unittest.main()
