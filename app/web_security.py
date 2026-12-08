"""Browser session hardening: CSRF tokens and session/remember cookie flags.

Only requests authenticated by the Flask-Login cookie session need CSRF
protection. Tinfoil/Sphaira/shop and save-sync clients authenticate with
HTTP Basic auth and carry no logged-in session, so they are left alone.
"""

import hmac
import logging
import os
import secrets
from datetime import timedelta

from flask import jsonify, request, session
from flask.sessions import SecureCookieSessionInterface
from flask_login import current_user

logger = logging.getLogger('main')

CSRF_SESSION_KEY = '_csrf_token'
CSRF_FORM_FIELD = 'csrf_token'
CSRF_HEADER_NAMES = ('X-CSRFToken', 'X-CSRF-Token')
CSRF_UNSAFE_METHODS = frozenset({'POST', 'PUT', 'PATCH', 'DELETE'})
CSRF_FORM_MIMETYPES = frozenset({'application/x-www-form-urlencoded', 'multipart/form-data'})

DEFAULT_REMEMBER_COOKIE_DAYS = 30
SECURE_COOKIES_ENV = 'AEROFOIL_SECURE_COOKIES'
REMEMBER_COOKIE_DAYS_ENV = 'AEROFOIL_REMEMBER_COOKIE_DAYS'


def csrf_token():
    """Return the per-session CSRF token, creating it on first use."""
    token = session.get(CSRF_SESSION_KEY)
    if not token:
        token = secrets.token_urlsafe(32)
        session[CSRF_SESSION_KEY] = token
    return token


def reset_csrf_token():
    """Drop the current CSRF token so the next page render issues a new one."""
    session.pop(CSRF_SESSION_KEY, None)


def _session_authenticated():
    try:
        return bool(current_user.is_authenticated)
    except Exception:
        return False


def _supplied_csrf_token():
    for header_name in CSRF_HEADER_NAMES:
        value = request.headers.get(header_name)
        if value:
            return value
    if request.mimetype in CSRF_FORM_MIMETYPES:
        return request.form.get(CSRF_FORM_FIELD)
    return None


def csrf_request_is_valid():
    """True when the request needs no CSRF token or carries the session's token."""
    if request.method not in CSRF_UNSAFE_METHODS:
        return True
    if not _session_authenticated():
        # No cookie session (anonymous, or HTTP Basic clients such as
        # Tinfoil/Sphaira/save-sync): nothing for a cross-site request to ride on.
        return True
    expected = session.get(CSRF_SESSION_KEY)
    supplied = _supplied_csrf_token()
    if not expected or not supplied:
        return False
    return hmac.compare_digest(str(expected), str(supplied))


def csrf_protect():
    if csrf_request_is_valid():
        return None
    logger.warning('Rejected %s %s: missing or invalid CSRF token.', request.method, request.path)
    return jsonify({
        'success': False,
        'error': 'Missing or invalid CSRF token. Reload the page and try again.',
    }), 403


def _secure_cookie_mode():
    raw = str(os.environ.get(SECURE_COOKIES_ENV, 'auto') or 'auto').strip().lower()
    if raw in ('1', 'true', 'yes', 'on', 'always'):
        return 'always'
    if raw in ('0', 'false', 'no', 'off', 'never'):
        return 'never'
    return 'auto'


def request_is_https():
    """Whether the current request reached us over HTTPS.

    X-Forwarded-Proto is only honoured from a trusted proxy, using the same
    security.trust_proxy_headers / trusted_proxies settings as client IPs.
    """
    try:
        if request.is_secure:
            return True
    except RuntimeError:
        return False
    forwarded_proto = (request.headers.get('X-Forwarded-Proto') or '').split(',')[0].strip().lower()
    if forwarded_proto != 'https':
        return False
    try:
        from app.auth import _peer_is_trusted_proxy, _trust_proxy_headers
        from app.settings import load_settings
        settings = load_settings()
        return _trust_proxy_headers(settings) and _peer_is_trusted_proxy(settings)
    except Exception:
        return False


def _cookie_secure_for_request(app):
    mode = app.config.get('AEROFOIL_SECURE_COOKIES', 'auto')
    if mode == 'always':
        return True
    if mode == 'never':
        return False
    return request_is_https()


def _mark_cookie_secure(response, cookie_name):
    cookies = response.headers.getlist('Set-Cookie')
    prefix = f'{cookie_name}='
    if not any(c.startswith(prefix) for c in cookies):
        return
    updated = []
    for cookie in cookies:
        if cookie.startswith(prefix):
            attributes = [part.strip().lower() for part in cookie.split(';')[1:]]
            if 'secure' not in attributes:
                cookie = f'{cookie}; Secure'
        updated.append(cookie)
    del response.headers['Set-Cookie']
    for cookie in updated:
        response.headers.add('Set-Cookie', cookie)


class AeroFoilSessionInterface(SecureCookieSessionInterface):
    """Cookie session that sets Secure whenever the request arrived over HTTPS."""

    def get_cookie_secure(self, app):
        if super().get_cookie_secure(app):
            return True
        return _cookie_secure_for_request(app)

    def save_session(self, app, session, response):
        super().save_session(app, session, response)
        # Flask-Login writes the remember cookie in an after_request hook,
        # which runs before the session is saved, so it is visible here.
        if not app.config.get('REMEMBER_COOKIE_SECURE') and _cookie_secure_for_request(app):
            _mark_cookie_secure(response, app.config.get('REMEMBER_COOKIE_NAME', 'remember_token'))


def _remember_cookie_days():
    raw = os.environ.get(REMEMBER_COOKIE_DAYS_ENV)
    try:
        days = int(str(raw).strip()) if raw is not None else DEFAULT_REMEMBER_COOKIE_DAYS
    except (TypeError, ValueError):
        days = DEFAULT_REMEMBER_COOKIE_DAYS
    return max(1, min(days, 365))


def init_web_security(app):
    """Apply cookie flags and register CSRF protection on the app."""
    secure_mode = _secure_cookie_mode()
    app.config['AEROFOIL_SECURE_COOKIES'] = secure_mode
    app.config['SESSION_COOKIE_HTTPONLY'] = True
    app.config['SESSION_COOKIE_SAMESITE'] = 'Lax'
    app.config['SESSION_COOKIE_SECURE'] = secure_mode == 'always'
    app.config['REMEMBER_COOKIE_HTTPONLY'] = True
    app.config['REMEMBER_COOKIE_SAMESITE'] = 'Lax'
    app.config['REMEMBER_COOKIE_SECURE'] = secure_mode == 'always'
    app.config['REMEMBER_COOKIE_DURATION'] = timedelta(days=_remember_cookie_days())
    app.session_interface = AeroFoilSessionInterface()
    app.before_request(csrf_protect)
    app.context_processor(lambda: {'csrf_token': csrf_token})
