"""Web push with nothing but the standard library.

Each push is empty: it only wakes the guest's phone, which then asks this server
what to say. So nothing a guest is told ever passes through Apple, Google or
Mozilla, and no encryption library is needed. The one thing the push services
insist on is a signed note saying who is calling (VAPID, RFC 8292), which is an
ES256 signature. The key identifies this server to them and protects nothing else.
"""
import base64, hashlib, hmac, json, os, secrets, time, urllib.error, urllib.request
from urllib.parse import urlparse

P = 0xffffffff00000001000000000000000000000000ffffffffffffffffffffffff
N = 0xffffffff00000000ffffffffffffffffbce6faada7179e84f3b9cac2fc632551
G = (0x6b17d1f2e12c4247f8bce6e563a440f277037d812deb33a0f4a13945d898c296,
     0x4fe342e2fe1a7f9b8ee7eb4a7c0f9e162bce33576b315ececbb6406837bf51f5)
# A phone tells us where to send its pushes, so only real push services are allowed.
HOSTS = ('fcm.googleapis.com', 'updates.push.services.mozilla.com')
HOST_ENDS = ('.push.apple.com', '.notify.windows.com')


def b64(raw):
    return base64.urlsafe_b64encode(raw).decode().rstrip('=')


def _add(a, b):
    if a is None: return b
    if b is None: return a
    if a[0] == b[0]:
        if (a[1] + b[1]) % P == 0: return None
        m = (3 * a[0] * a[0] - 3) * pow(2 * a[1], P - 2, P) % P
    else:
        m = (b[1] - a[1]) * pow(b[0] - a[0], P - 2, P) % P
    x = (m * m - a[0] - b[0]) % P
    return x, (m * (a[0] - x) - a[1]) % P


def _mul(k, pt):
    out = None
    while k:
        if k & 1: out = _add(out, pt)
        pt = _add(pt, pt); k >>= 1
    return out


def _nonce(key, digest):
    """RFC 6979: the same key and message always give the same nonce."""
    x, h = key.to_bytes(32, 'big'), (int.from_bytes(digest, 'big') % N).to_bytes(32, 'big')
    v, k = b'\x01' * 32, b'\x00' * 32
    mac = lambda k, m: hmac.new(k, m, hashlib.sha256).digest()
    k = mac(k, v + b'\x00' + x + h); v = mac(k, v)
    k = mac(k, v + b'\x01' + x + h); v = mac(k, v)
    while True:
        v = mac(k, v); c = int.from_bytes(v, 'big')
        if 1 <= c < N: return c
        k = mac(k, v + b'\x00'); v = mac(k, v)


def sign(key, message):
    digest = hashlib.sha256(message).digest()
    k = _nonce(key, digest)
    r = _mul(k, G)[0] % N
    s = pow(k, N - 2, N) * (int.from_bytes(digest, 'big') + r * key) % N
    return r.to_bytes(32, 'big') + s.to_bytes(32, 'big')


def public_key(key):
    x, y = _mul(key, G)
    return b64(b'\x04' + x.to_bytes(32, 'big') + y.to_bytes(32, 'big'))


def load_key(path):
    """The server's push key, made once. Losing it only means guests turn
    notifications on again."""
    try:
        with open(path) as f:
            key = int(f.read().strip(), 16)
        if 1 <= key < N: return key
    except (OSError, ValueError):
        pass
    key = secrets.randbelow(N - 1) + 1
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), 'w') as f:
            f.write(f'{key:064x}')
    except OSError:
        pass
    return key


def good_endpoint(url):
    if not isinstance(url, str) or len(url) > 1000: return False
    try:
        u = urlparse(url); host = (u.hostname or '').lower()
        return u.scheme == 'https' and u.port in (None, 443) and not u.username \
            and (host in HOSTS or host.endswith(HOST_ENDS))
    except ValueError:
        return False


class _Stay(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a): return None


def wake(endpoint, key, contact, ttl=3600):
    """Nudge one phone. Returns the push service's status code, 0 if unreachable."""
    u = urlparse(endpoint)
    part = lambda o: b64(json.dumps(o, separators=(',', ':')).encode())
    head = part({'typ': 'JWT', 'alg': 'ES256'}) + '.' + part(
        {'aud': f'{u.scheme}://{u.netloc}', 'exp': int(time.time()) + 12 * 3600, 'sub': contact})
    token = head + '.' + b64(sign(key, head.encode()))
    req = urllib.request.Request(endpoint, data=b'', method='POST', headers={
        'Authorization': f'vapid t={token}, k={public_key(key)}', 'TTL': str(ttl), 'Urgency': 'high', 'Content-Length': '0'})
    try:
        return urllib.request.build_opener(_Stay).open(req, timeout=10).status
    except urllib.error.HTTPError as e:
        return e.code
    except Exception:
        return 0
