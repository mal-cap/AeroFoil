import base64
import os
import unittest
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from werkzeug.security import generate_password_hash


_IMPORT_ERROR = None
flask_app = None
appmod = None
authmod = None
User = None
try:
    from app import app as appmod
    from app import auth as authmod
    from app.app import app as flask_app
    from app.db import User
except ModuleNotFoundError as exc:
    _IMPORT_ERROR = exc


PASSWORD = 'example-password'
# Documentation ranges (203.0.113.0/24 etc.) count as private in ipaddress,
# so use a globally routable address for the "public client" fixture.
PUBLIC_IP = '8.8.8.8'


def _basic_header(username, password):
    token = base64.b64encode(f'{username}:{password}'.encode()).decode()
    return {'Authorization': f'Basic {token}'}


def _make_user(username='example-user', *, admin=False, shop=True, backup=True, frozen=False, frozen_message=None):
    return User(
        id=7,
        user=username,
        password=generate_password_hash(PASSWORD, method='pbkdf2:sha256:1000'),
        admin_access=admin,
        shop_access=shop,
        backup_access=backup,
        cheat_access=True,
        frozen=frozen,
        frozen_message=frozen_message,
    )


class _UserQueryStub:
    def __init__(self, users):
        self._users = {u.user: u for u in users}

    def filter_by(self, **kwargs):
        user = self._users.get(kwargs.get('user'))
        return SimpleNamespace(first=lambda: user)


def _user_model(*users):
    return SimpleNamespace(query=_UserQueryStub(users))


class _AnonymousUser:
    is_authenticated = False


class LoginHardeningTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if _IMPORT_ERROR is not None:
            raise unittest.SkipTest(f'Missing dependency for login hardening tests: {_IMPORT_ERROR}')

    def setUp(self):
        self._clear_auth_state()
        self.addCleanup(self._clear_auth_state)
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(patch('app.auth.load_settings', return_value={}))
        self.log_event = self.stack.enter_context(patch('app.auth._log_login_event'))

    @staticmethod
    def _clear_auth_state():
        authmod._auth_failed_attempts.clear()
        authmod._auth_ip_lockouts.clear()
        authmod._auth_failure_burst.clear()
        authmod._invalidate_admin_exists_cache()

    def use_users(self, *users):
        self.stack.enter_context(patch('app.auth.User', _user_model(*users)))

    def request_context(self, path='/', headers=None, **kwargs):
        kwargs.setdefault('environ_base', {'REMOTE_ADDR': PUBLIC_IP})
        return flask_app.test_request_context(path, headers=headers or {}, **kwargs)


class BasicAuthMessageTests(LoginHardeningTestCase):
    def test_unknown_user_and_wrong_password_return_same_generic_message(self):
        self.use_users(_make_user())
        with self.request_context(headers=_basic_header('missing-user', PASSWORD)):
            unknown = authmod.basic_auth(appmod.request)
        with self.request_context(headers=_basic_header('example-user', 'wrong-password')):
            wrong = authmod.basic_auth(appmod.request)

        self.assertEqual(unknown, (False, authmod.GENERIC_AUTH_FAILURE_MESSAGE, False))
        self.assertEqual(wrong, unknown)
        self.assertNotIn('missing-user', unknown[1])

    def test_unknown_user_still_runs_a_password_hash_check(self):
        self.use_users()
        with patch('app.auth.check_password_hash', return_value=False) as check:
            with self.request_context(headers=_basic_header('missing-user', PASSWORD)):
                authmod.basic_auth(appmod.request)
        check.assert_called_once()

    def test_web_login_unknown_user_runs_dummy_hash_check(self):
        self.use_users()
        with patch('app.auth._dummy_password_check') as dummy:
            with self.request_context('/login', method='POST', data={'user': 'missing-user', 'password': PASSWORD}):
                response = authmod.login()
        dummy.assert_called_once_with(PASSWORD)
        self.assertEqual(response.status_code, 302)


class SaveSyncAuthTests(LoginHardeningTestCase):
    def resolve(self, username, password):
        with self.request_context('/api/saves/list', headers=_basic_header(username, password)):
            with patch('app.app.current_user', _AnonymousUser()):
                return appmod._resolve_save_sync_user()

    def test_wrong_password_and_unknown_user_get_identical_401(self):
        self.use_users(_make_user(frozen=True, frozen_message='Frozen notice'))
        wrong = self.resolve('example-user', 'wrong-password')
        unknown = self.resolve('missing-user', 'wrong-password')
        self.assertEqual(wrong, (None, 'Invalid save sync credentials.', 401))
        self.assertEqual(unknown, wrong)

    def test_no_backup_access_is_only_reported_after_password_verifies(self):
        self.use_users(_make_user(backup=False))
        self.assertEqual(self.resolve('example-user', 'wrong-password')[2], 401)
        user, error, status = self.resolve('example-user', PASSWORD)
        self.assertIsNone(user)
        self.assertEqual(status, 403)
        self.assertEqual(error, 'Backup access is required for save sync.')

    def test_frozen_state_is_only_reported_after_password_verifies(self):
        self.use_users(_make_user(frozen=True, frozen_message='Frozen notice'))
        self.assertEqual(self.resolve('example-user', PASSWORD), (None, 'Frozen notice', 403))

    def test_failures_count_towards_ip_lockout_and_block_later_attempts(self):
        self.use_users(_make_user())
        for attempt in range(5):
            self.resolve('example-user', f'wrong-password-{attempt}')
        self.assertIn(PUBLIC_IP, authmod._auth_ip_lockouts)

        with patch('app.auth.check_password_hash') as check:
            result = self.resolve('example-user', PASSWORD)
        check.assert_not_called()
        self.assertEqual(result, (None, 'Invalid save sync credentials.', 401))

    def test_valid_credentials_with_access_succeed(self):
        stored = _make_user()
        self.use_users(stored)
        self.assertEqual(self.resolve('example-user', PASSWORD), (stored, None, None))


class FrozenDisclosureTests(LoginHardeningTestCase):
    def setUp(self):
        super().setUp()
        self.frozen_user = _make_user(frozen=True, frozen_message='Frozen notice')
        self.use_users(self.frozen_user)
        shop_settings = {'public': False, 'encrypt': False, 'external_tinfoil_only': False}
        self.stack.enter_context(patch('app.app._maybe_sync_request_settings', return_value=None))
        self.stack.enter_context(patch('app.app.app_settings', {'shop': shop_settings}))
        self.stack.enter_context(patch('app.app.User', _user_model(self.frozen_user)))

        @appmod.tinfoil_access
        def protected_endpoint():
            return 'unreachable'

        self.endpoint = protected_endpoint

    def call_shop(self, password):
        headers = _basic_header('example-user', password)
        headers['User-Agent'] = 'Tinfoil/1.0'
        with self.request_context('/', headers=headers):
            with patch('app.app.current_user', _AnonymousUser()):
                return self.endpoint()

    def test_wrong_password_does_not_reveal_frozen_state(self):
        response = self.call_shop('wrong-password')
        body = response.get_json()
        self.assertEqual(body, {'error': authmod.GENERIC_AUTH_FAILURE_MESSAGE})
        self.assertNotIn('Frozen notice', response.get_data(as_text=True))

    def test_correct_password_shows_frozen_notice(self):
        response = self.call_shop(PASSWORD)
        self.assertEqual(response.get_json()['error'], 'Frozen notice')

    def test_verified_request_user_ignores_unverified_authorization_header(self):
        with self.request_context('/', headers=_basic_header('example-user', 'wrong-password')):
            with patch('app.app.current_user', _AnonymousUser()):
                self.assertIsNone(appmod._verified_request_user())


class FrozenAccessTests(LoginHardeningTestCase):
    def test_frozen_admin_fails_every_access_check(self):
        user = _make_user(admin=True, frozen=True)
        for access in ('admin', 'shop', 'backup', 'cheats'):
            self.assertFalse(user.has_access(access), access)
        self.assertFalse(user.is_admin)
        self.assertFalse(user.has_admin_access())

    def test_unfrozen_admin_keeps_access(self):
        user = _make_user(admin=True)
        self.assertTrue(user.has_access('admin'))
        self.assertTrue(user.is_admin)

    def _block(self, path, user_agent):
        user = SimpleNamespace(is_authenticated=True, admin_access=True, frozen=True, frozen_message='Frozen notice')
        headers = {'User-Agent': user_agent}
        with self.request_context(path, headers=headers):
            with patch('app.app.current_user', user):
                return appmod._block_frozen_web_ui()

    def test_tinfoil_user_agent_does_not_bypass_frozen_block_on_admin_api(self):
        result = self._block('/api/settings', 'Tinfoil/1.0')
        self.assertIsNotNone(result)
        response, status = result
        self.assertEqual(status, 403)

    def test_frozen_notice_paths_remain_reachable(self):
        self.assertIsNone(self._block('/api/frozen/notice', 'Mozilla/5.0'))
        self.assertIsNone(self._block('/api/shop/sections', 'Tinfoil/1.0'))


class SetupModeTests(LoginHardeningTestCase):
    def test_admin_account_created_fails_closed_on_db_error(self):
        broken = SimpleNamespace(query=MagicMock())
        broken.query.filter_by.side_effect = RuntimeError('database unavailable')
        with patch('app.auth.User', broken), patch.object(authmod.logger, 'exception'):
            with flask_app.app_context():
                self.assertTrue(authmod.admin_account_created())

    def test_admin_from_environment_marks_setup_complete(self):
        env = {'USER_ADMIN_NAME': 'example-admin', 'USER_ADMIN_PASSWORD': PASSWORD}
        with (
            patch.dict(os.environ, env),
            # The env user does not exist yet, so it is created.
            patch('app.auth.User') as user_model,
            patch('app.auth.create_or_update_user') as create,
            patch('app.auth.set_security_settings') as set_security,
        ):
            user_model.query.filter_by.return_value.first.return_value = None
            authmod.init_user_from_environment('USER_ADMIN', admin=True)
        create.assert_called_once()
        set_security.assert_called_once_with({'setup_complete': True})

    def test_guest_from_environment_does_not_touch_setup_state(self):
        env = {'USER_GUEST_NAME': 'example-guest', 'USER_GUEST_PASSWORD': PASSWORD}
        with (
            patch.dict(os.environ, env),
            # The env user does not exist yet, so it is created.
            patch('app.auth.User') as user_model,
            patch('app.auth.admin_account_created', return_value=True),
            patch('app.auth.create_or_update_user'),
            patch('app.auth.set_security_settings') as set_security,
        ):
            user_model.query.filter_by.return_value.first.return_value = None
            authmod.init_user_from_environment('USER_GUEST', admin=False)
        set_security.assert_not_called()


class SignupValidationTests(LoginHardeningTestCase):
    def signup(self, payload):
        with self.request_context('/api/user/signup', method='POST', json=payload):
            return authmod.signup_post.__wrapped__()

    def test_duplicate_username_returns_409_json(self):
        self.use_users(_make_user())
        response, status = self.signup({'user': 'example-user', 'password': PASSWORD, 'admin_access': True})
        self.assertEqual(status, 409)
        self.assertFalse(response.get_json()['success'])

    def test_missing_fields_return_400_json(self):
        self.use_users()
        for payload in ({}, {'user': 'example-user'}, {'user': 'example-user', 'password': PASSWORD, 'admin_access': False}):
            response, status = self.signup(payload)
            self.assertEqual(status, 400, payload)
            self.assertFalse(response.get_json()['success'])

    def test_non_json_body_returns_400(self):
        with self.request_context('/api/user/signup', method='POST', data='not-json'):
            response, status = authmod.signup_post.__wrapped__()
        self.assertEqual(status, 400)


class ProxyTrustWarningTests(LoginHardeningTestCase):
    def setUp(self):
        super().setUp()
        appmod._proxy_trust_warning_logged = False
        self.addCleanup(setattr, appmod, '_proxy_trust_warning_logged', False)

    def run_hook(self, remote_addr, settings):
        with patch('app.app.load_settings', return_value=settings), patch.object(appmod.logger, 'warning') as warning:
            with self.request_context('/', environ_base={'REMOTE_ADDR': remote_addr}):
                self.assertIsNone(appmod._warn_untrusted_local_proxy_once())
                self.assertIsNone(appmod._warn_untrusted_local_proxy_once())
        return warning

    def test_warns_once_for_loopback_peer_without_proxy_trust(self):
        warning = self.run_hook('127.0.0.1', {})
        warning.assert_called_once()
        self.assertIn('trusted_proxies', warning.call_args[0][0])

    def test_no_warning_for_public_peer(self):
        self.run_hook(PUBLIC_IP, {}).assert_not_called()

    def test_no_warning_when_proxy_trust_configured(self):
        settings = {'security': {'trust_proxy_headers': True, 'trusted_proxies': ['127.0.0.1']}}
        self.run_hook('127.0.0.1', settings).assert_not_called()


if __name__ == '__main__':
    unittest.main()


class CheatAccessIdentityTests(unittest.TestCase):
    def test_unverified_header_username_does_not_grant_cheat_access(self):
        import app.app as app_module
        privileged = type("U", (), {"has_access": lambda self, role: role == "cheats"})()
        with app_module.app.test_request_context("/", headers={"Authorization": "Basic ZXhhbXBsZTp3cm9uZw=="}), \
                patch.object(app_module.User, "query") as query_mock, \
                patch.object(app_module, "basic_auth_verified_user", return_value=None), \
                patch.dict(app_module.app_settings, {"shop": {"public": False}}):
            query_mock.filter_by.return_value.first.return_value = privileged
            self.assertFalse(app_module._request_has_cheat_access())

    def test_verified_user_permission_is_used(self):
        import app.app as app_module
        privileged = type("U", (), {"has_access": lambda self, role: role == "cheats"})()
        with app_module.app.test_request_context("/"), \
                patch.object(app_module, "basic_auth_verified_user", return_value=privileged):
            self.assertTrue(app_module._request_has_cheat_access())
