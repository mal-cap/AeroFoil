import importlib.util
import inspect
import os
import unittest
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from werkzeug.security import check_password_hash, generate_password_hash


_IMPORT_ERROR = None
try:
    import sqlalchemy as sa
    from alembic.operations import Operations
    from alembic.runtime.migration import MigrationContext
    from flask import Flask, jsonify, render_template_string, session
    from flask_login import LoginManager, UserMixin, login_user

    from app.app import app as flask_app
    from app import auth
    from app.db import User, db
    from app.web_security import (
        AeroFoilSessionInterface,
        csrf_protect,
        init_web_security,
    )
except ModuleNotFoundError as exc:
    _IMPORT_ERROR = exc


REPO_ROOT = Path(__file__).resolve().parents[1]
TEMPLATES_DIR = REPO_ROOT / 'app' / 'templates'
MIGRATION_PATH = REPO_ROOT / 'app' / 'migrations' / 'versions' / 'a7c3e9f1b2d4_add_user_session_token.py'

TRUSTED_PROXY_SETTINGS = {
    'security': {
        'trust_proxy_headers': True,
        'trusted_proxies': ['172.16.0.0/12'],
    }
}


class _SessionUser(UserMixin):
    def __init__(self, user_id):
        self.id = user_id


def _build_session_app(env=None):
    """Small app with the production cookie/CSRF setup and a stub user loader."""
    with patch.dict(os.environ, env or {}, clear=False):
        test_app = Flask(__name__)
        test_app.config['SECRET_KEY'] = 'example-secret-key'
        init_web_security(test_app)
    manager = LoginManager()
    manager.init_app(test_app)
    manager.user_loader(lambda user_id: _SessionUser(user_id) if user_id == 'example-user' else None)

    @test_app.route('/login-example', methods=['GET'])
    def login_example():
        login_user(_SessionUser('example-user'), remember=True)
        return jsonify({'token': render_template_string('{{ csrf_token() }}')})

    @test_app.route('/token', methods=['GET'])
    def token():
        return jsonify({'token': render_template_string('{{ csrf_token() }}')})

    @test_app.route('/api/example', methods=['POST', 'PUT', 'PATCH', 'DELETE'])
    def example_action():
        return jsonify({'success': True})

    return test_app


def _set_cookies(response):
    return response.headers.getlist('Set-Cookie')


def _cookie(response, name):
    for cookie in _set_cookies(response):
        if cookie.startswith(f'{name}='):
            return cookie
    return None


def _has_attribute(cookie, attribute):
    return attribute.lower() in [part.strip().lower() for part in cookie.split(';')[1:]]


class CsrfProtectionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if _IMPORT_ERROR is not None:
            raise unittest.SkipTest(f'Missing dependency for session tests: {_IMPORT_ERROR}')

    def setUp(self):
        self.app = _build_session_app()
        self.client = self.app.test_client()

    def _login(self):
        response = self.client.get('/login-example')
        return response.get_json()['token']

    def test_session_post_without_token_is_rejected(self):
        self._login()
        response = self.client.post('/api/example', json={})
        self.assertEqual(response.status_code, 403)
        self.assertFalse(response.get_json()['success'])

    def test_session_post_with_header_token_is_allowed(self):
        token = self._login()
        for method in ('post', 'put', 'patch', 'delete'):
            response = getattr(self.client, method)('/api/example', json={}, headers={'X-CSRFToken': token})
            self.assertEqual(response.status_code, 200, method)

    def test_session_post_with_wrong_token_is_rejected(self):
        self._login()
        response = self.client.post('/api/example', json={}, headers={'X-CSRFToken': 'not-the-token'})
        self.assertEqual(response.status_code, 403)

    def test_plain_form_with_hidden_field_is_allowed(self):
        token = self._login()
        response = self.client.post('/api/example', data={'csrf_token': token, 'title_id': '0100000000001000'})
        self.assertEqual(response.status_code, 200)
        response = self.client.post('/api/example', data={'title_id': '0100000000001000'})
        self.assertEqual(response.status_code, 403)

    def test_multipart_form_with_hidden_field_is_allowed(self):
        import io
        token = self._login()
        response = self.client.post(
            '/api/example',
            data={'csrf_token': token, 'file': (io.BytesIO(b'example'), 'Example Title.txt')},
            content_type='multipart/form-data',
        )
        self.assertEqual(response.status_code, 200)

    def test_cross_site_form_without_token_is_rejected(self):
        self._login()
        response = self.client.post(
            '/api/example',
            data={'confirm': '1'},
            headers={'Origin': 'https://attacker.example', 'Referer': 'https://attacker.example/'},
        )
        self.assertEqual(response.status_code, 403)

    def test_safe_methods_do_not_need_token(self):
        self._login()
        self.assertEqual(self.client.get('/token').status_code, 200)

    def test_basic_auth_client_without_session_is_exempt(self):
        response = self.client.post(
            '/api/example',
            data=b'save-archive',
            headers={'Authorization': 'Basic ZXhhbXBsZS11c2VyOmV4YW1wbGUtcGFzc3dvcmQ='},
        )
        self.assertEqual(response.status_code, 200)

    def test_template_token_matches_session_token(self):
        token = self._login()
        with self.client.session_transaction() as sess:
            self.assertEqual(sess['_csrf_token'], token)
        self.assertEqual(self.client.get('/token').get_json()['token'], token)


class CookieFlagTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if _IMPORT_ERROR is not None:
            raise unittest.SkipTest(f'Missing dependency for session tests: {_IMPORT_ERROR}')

    def test_cookie_config_defaults(self):
        test_app = _build_session_app()
        self.assertEqual(test_app.config['SESSION_COOKIE_SAMESITE'], 'Lax')
        self.assertEqual(test_app.config['REMEMBER_COOKIE_SAMESITE'], 'Lax')
        self.assertTrue(test_app.config['SESSION_COOKIE_HTTPONLY'])
        self.assertTrue(test_app.config['REMEMBER_COOKIE_HTTPONLY'])
        self.assertEqual(test_app.config['REMEMBER_COOKIE_DURATION'], timedelta(days=30))
        self.assertIsInstance(test_app.session_interface, AeroFoilSessionInterface)

    def test_remember_cookie_days_env_override(self):
        test_app = _build_session_app({'AEROFOIL_REMEMBER_COOKIE_DAYS': '7'})
        self.assertEqual(test_app.config['REMEMBER_COOKIE_DURATION'], timedelta(days=7))

    def test_http_login_cookies_are_lax_httponly_not_secure(self):
        client = _build_session_app().test_client()
        response = client.get('/login-example')
        for name in ('session', 'remember_token'):
            cookie = _cookie(response, name)
            self.assertIsNotNone(cookie, name)
            self.assertIn('SameSite=Lax', cookie)
            self.assertTrue(_has_attribute(cookie, 'HttpOnly'), name)
            self.assertFalse(_has_attribute(cookie, 'Secure'), name)

    def test_https_login_cookies_are_secure(self):
        client = _build_session_app().test_client()
        response = client.get('/login-example', base_url='https://localhost')
        for name in ('session', 'remember_token'):
            self.assertTrue(_has_attribute(_cookie(response, name), 'Secure'), name)

    def test_forwarded_proto_from_trusted_proxy_marks_cookies_secure(self):
        client = _build_session_app().test_client()
        with patch('app.settings.load_settings', return_value=TRUSTED_PROXY_SETTINGS):
            response = client.get(
                '/login-example',
                headers={'X-Forwarded-Proto': 'https'},
                environ_base={'REMOTE_ADDR': '172.20.0.10'},
            )
        for name in ('session', 'remember_token'):
            self.assertTrue(_has_attribute(_cookie(response, name), 'Secure'), name)

    def test_forwarded_proto_from_untrusted_peer_is_ignored(self):
        client = _build_session_app().test_client()
        with patch('app.settings.load_settings', return_value=TRUSTED_PROXY_SETTINGS):
            response = client.get(
                '/login-example',
                headers={'X-Forwarded-Proto': 'https'},
                environ_base={'REMOTE_ADDR': '203.0.113.42'},
            )
        for name in ('session', 'remember_token'):
            self.assertFalse(_has_attribute(_cookie(response, name), 'Secure'), name)

    def test_secure_cookies_can_be_forced(self):
        client = _build_session_app({'AEROFOIL_SECURE_COOKIES': 'true'}).test_client()
        response = client.get('/login-example')
        for name in ('session', 'remember_token'):
            self.assertTrue(_has_attribute(_cookie(response, name), 'Secure'), name)

    def test_main_app_uses_hardened_session_setup(self):
        self.assertEqual(flask_app.config['SESSION_COOKIE_SAMESITE'], 'Lax')
        self.assertEqual(flask_app.config['REMEMBER_COOKIE_SAMESITE'], 'Lax')
        self.assertEqual(flask_app.config['REMEMBER_COOKIE_DURATION'], timedelta(days=30))
        self.assertIsInstance(flask_app.session_interface, AeroFoilSessionInterface)
        self.assertIn(csrf_protect, flask_app.before_request_funcs.get(None, []))


class LogoutTemplateTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if _IMPORT_ERROR is not None:
            raise unittest.SkipTest(f'Missing dependency for session tests: {_IMPORT_ERROR}')

    def test_logout_is_post_only(self):
        rules = [rule for rule in flask_app.url_map.iter_rules() if rule.endpoint == 'auth.logout']
        self.assertEqual(len(rules), 1)
        self.assertIn('POST', rules[0].methods)
        self.assertNotIn('GET', rules[0].methods)

    def test_nav_logout_is_a_token_carrying_post_form(self):
        nav = (TEMPLATES_DIR / 'nav.html').read_text(encoding='utf-8')
        self.assertNotIn('href="/logout"', nav)
        self.assertIn('<form method="post" action="/logout"', nav)
        self.assertIn('name="csrf_token" value="{{ csrf_token() }}"', nav)

    def test_base_template_exposes_token_to_scripts(self):
        base = (TEMPLATES_DIR / 'base.html').read_text(encoding='utf-8')
        self.assertIn('<meta name="csrf-token"', base)
        self.assertIn("'X-CSRFToken'", base)
        self.assertIn('window.fetch = function', base)
        self.assertIn('xhrProto.send = function', base)


class _DbTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if _IMPORT_ERROR is not None:
            raise unittest.SkipTest(f'Missing dependency for session tests: {_IMPORT_ERROR}')

    def setUp(self):
        self.app = Flask(__name__)
        self.app.config['SQLALCHEMY_DATABASE_URI'] = 'sqlite://'
        self.app.config['SECRET_KEY'] = 'example-secret-key'
        db.init_app(self.app)
        self.ctx = self.app.app_context()
        self.ctx.push()
        db.create_all()
        self.addCleanup(self._teardown_db)

    def _teardown_db(self):
        db.session.remove()
        db.drop_all()
        self.ctx.pop()

    def _make_user(self, name='example-user', password='old-secret', admin=False):
        user = User(
            user=name,
            password=generate_password_hash(password, method='scrypt'),
            admin_access=admin,
            shop_access=True,
            backup_access=admin,
        )
        db.session.add(user)
        db.session.commit()
        return user


class SessionTokenTests(_DbTestCase):
    def test_new_users_get_a_session_token_in_their_id(self):
        user = self._make_user()
        self.assertTrue(user.session_token)
        self.assertEqual(user.get_id(), f'{user.id}:{user.session_token}')
        self.assertIs(auth.load_user_from_session_id(user.get_id()), user)

    def test_legacy_and_tampered_ids_are_rejected(self):
        user = self._make_user()
        self.assertIsNone(auth.load_user_from_session_id(str(user.id)))
        self.assertIsNone(auth.load_user_from_session_id(f'{user.id}:'))
        self.assertIsNone(auth.load_user_from_session_id(f'{user.id}:wrong-token'))
        self.assertIsNone(auth.load_user_from_session_id(f'abc:{user.session_token}'))
        self.assertIsNone(auth.load_user_from_session_id(None))

    def test_user_without_token_cannot_be_loaded(self):
        user = self._make_user()
        user.session_token = None
        db.session.commit()
        self.assertIsNone(auth.load_user_from_session_id(f'{user.id}:'))

    def test_own_password_change_ends_other_sessions(self):
        user = self._make_user()
        old_id = user.get_id()
        requester = SimpleNamespace(is_authenticated=True, is_admin=False, id=user.id, user=user.user)
        handler = inspect.unwrap(auth.reset_user_password)
        with self.app.test_request_context('/api/user/password', method='PATCH', json={
            'password': 'new-secret',
            'current_password': 'old-secret',
        }):
            with patch('app.auth.current_user', requester), patch('app.auth.login_user') as login_mock:
                payload = handler().get_json()
        self.assertTrue(payload['success'])
        self.assertIsNone(auth.load_user_from_session_id(old_id))
        self.assertIs(auth.load_user_from_session_id(user.get_id()), user)
        # The browser that made the change is logged back in with the new token.
        login_mock.assert_called_once()

    def test_admin_password_reset_ends_target_sessions(self):
        admin = self._make_user(name='example-admin', admin=True)
        target = self._make_user()
        old_id = target.get_id()
        requester = SimpleNamespace(is_authenticated=True, is_admin=True, id=admin.id, user=admin.user)
        handler = inspect.unwrap(auth.reset_user_password)
        with self.app.test_request_context('/api/user/password', method='PATCH', json={
            'user_id': target.id,
            'password': 'admin-reset-secret',
        }):
            with patch('app.auth.current_user', requester), patch('app.auth.login_user') as login_mock:
                payload = handler().get_json()
        self.assertTrue(payload['success'])
        self.assertIsNone(auth.load_user_from_session_id(old_id))
        login_mock.assert_not_called()

    def test_admin_user_edit_with_password_ends_target_sessions(self):
        admin = self._make_user(name='example-admin', admin=True)
        target = self._make_user()
        old_id = target.get_id()
        requester = SimpleNamespace(is_authenticated=True, is_admin=True, id=admin.id, user=admin.user)
        handler = inspect.unwrap(auth.update_user)
        with self.app.test_request_context('/api/user', method='PATCH', json={
            'user_id': target.id,
            'user': target.user,
            'password': 'edited-secret',
            'admin_access': False,
            'shop_access': True,
            'backup_access': False,
            'cheat_access': True,
        }):
            with patch('app.auth.current_user', requester):
                payload = handler().get_json()
        self.assertTrue(payload['success'])
        self.assertIsNone(auth.load_user_from_session_id(old_id))

    def test_admin_user_edit_without_password_keeps_sessions(self):
        admin = self._make_user(name='example-admin', admin=True)
        target = self._make_user()
        old_id = target.get_id()
        requester = SimpleNamespace(is_authenticated=True, is_admin=True, id=admin.id, user=admin.user)
        handler = inspect.unwrap(auth.update_user)
        with self.app.test_request_context('/api/user', method='PATCH', json={
            'user_id': target.id,
            'user': target.user,
            'admin_access': False,
            'shop_access': True,
            'backup_access': True,
            'cheat_access': True,
        }):
            with patch('app.auth.current_user', requester):
                payload = handler().get_json()
        self.assertTrue(payload['success'])
        self.assertIs(auth.load_user_from_session_id(old_id), target)

    def test_freezing_ends_sessions(self):
        target = self._make_user()
        old_id = target.get_id()
        handler = inspect.unwrap(auth.freeze_user)
        with self.app.test_request_context('/api/user/freeze', method='PATCH', json={
            'user_id': target.id,
            'frozen': True,
            'message': 'Example notice.',
        }):
            payload = handler().get_json()
        self.assertTrue(payload['success'])
        self.assertTrue(target.frozen)
        self.assertIsNone(auth.load_user_from_session_id(old_id))

    def test_login_issues_token_for_user_without_one(self):
        user = self._make_user()
        user.session_token = None
        db.session.commit()
        login_handler = inspect.unwrap(auth.login)
        with self.app.test_request_context('/login', method='POST', data={
            'user': user.user,
            'password': 'old-secret',
        }):
            session['_csrf_token'] = 'pre-login-token'
            with (
                patch('app.auth.load_settings', return_value={}),
                patch('app.auth._log_login_event'),
                patch('app.auth.login_user') as login_mock,
            ):
                login_handler()
            self.assertNotIn('_csrf_token', session)
        self.assertTrue(user.session_token)
        login_mock.assert_called_once()


class EnvironmentUserTests(_DbTestCase):
    def _env(self, **extra):
        values = {'USER_ADMIN_NAME': 'example-admin', 'USER_ADMIN_PASSWORD': 'env-secret'}
        values.update(extra)
        return patch.dict(os.environ, values, clear=False)

    def test_env_admin_is_created_when_missing(self):
        with self._env():
            os.environ.pop('AEROFOIL_RESET_ADMIN_PASSWORD', None)
            auth.init_user_from_environment('USER_ADMIN', admin=True)
        user = User.query.filter_by(user='example-admin').first()
        self.assertIsNotNone(user)
        self.assertTrue(user.admin_access)
        self.assertTrue(check_password_hash(user.password, 'env-secret'))

    def test_existing_env_admin_password_is_not_reset_on_restart(self):
        user = self._make_user(name='example-admin', password='changed-in-ui', admin=True)
        old_id = user.get_id()
        with self._env():
            os.environ.pop('AEROFOIL_RESET_ADMIN_PASSWORD', None)
            auth.init_user_from_environment('USER_ADMIN', admin=True)
        self.assertTrue(check_password_hash(user.password, 'changed-in-ui'))
        self.assertIs(auth.load_user_from_session_id(old_id), user)

    def test_existing_env_admin_password_is_reset_with_opt_in(self):
        user = self._make_user(name='example-admin', password='changed-in-ui', admin=True)
        old_id = user.get_id()
        with self._env(AEROFOIL_RESET_ADMIN_PASSWORD='1'):
            auth.init_user_from_environment('USER_ADMIN', admin=True)
        self.assertTrue(check_password_hash(user.password, 'env-secret'))
        self.assertIsNone(auth.load_user_from_session_id(old_id))


class SessionTokenMigrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if _IMPORT_ERROR is not None:
            raise unittest.SkipTest(f'Missing dependency for session tests: {_IMPORT_ERROR}')

    def _load_migration(self):
        spec = importlib.util.spec_from_file_location('session_token_migration', MIGRATION_PATH)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def test_upgrade_adds_column_and_gives_every_user_a_token(self):
        migration = self._load_migration()
        self.assertEqual(migration.down_revision, 'd8e7f6a5b4c3')
        engine = sa.create_engine('sqlite://')
        with engine.begin() as conn:
            conn.execute(sa.text('CREATE TABLE "user" (id INTEGER PRIMARY KEY, user VARCHAR(100))'))
            conn.execute(sa.text('INSERT INTO "user" (id, user) VALUES (1, \'example-admin\'), (2, \'example-user\')'))
            context = MigrationContext.configure(conn)
            with Operations.context(context):
                migration.upgrade()
            tokens = [row[0] for row in conn.execute(sa.text('SELECT session_token FROM "user" ORDER BY id'))]
        self.assertEqual(len(tokens), 2)
        self.assertTrue(all(tokens))
        self.assertNotEqual(tokens[0], tokens[1])


if __name__ == '__main__':
    unittest.main()
