"""Single-operator local prototype. Not SaaS authentication."""
import base64
import hmac
import os
import ipaddress


def local_host(handler):
    host = handler.headers.get('Host', '')
    port = handler.server.server_address[1]
    try:
        peer = ipaddress.ip_address(handler.client_address[0]).is_loopback
    except ValueError:
        return False
    return peer and host in {f'127.0.0.1:{port}', f'localhost:{port}'}


def authenticated(handler):
    password = os.environ.get('VINTED_LOCAL_PASSWORD', '')
    if len(password) < 24 or not local_host(handler):
        return False
    auth = handler.headers.get('Authorization', '')
    try:
        if not auth.startswith('Basic ') or len(auth) > 1024:
            return False
        raw = base64.b64decode(auth[6:], validate=True)
        return hmac.compare_digest(raw, ('admin:' + password).encode())
    except (ValueError, UnicodeError):
        return False


def same_origin(handler):
    origin = handler.headers.get('Origin', '')
    return local_host(handler) and origin == 'http://' + handler.headers.get('Host', '')


def guard(handler, mutation=False):
    if not local_host(handler):
        handler.send_error(403)
        return False
    if not authenticated(handler):
        handler.send_response(401)
        handler.send_header('WWW-Authenticate', 'Basic realm="Local tracker", charset="UTF-8"')
        handler.send_header('Cache-Control', 'no-store')
        handler.send_header('Content-Length', '0')
        handler.end_headers()
        return False
    if mutation and not same_origin(handler):
        handler.send_error(403)
        return False
    return True
