#!/usr/bin/env python3
import json, os, re, socket, threading, hashlib, hmac, base64, secrets, time, unicodedata, queue
import smtplib, ssl, urllib.parse, urllib.request, urllib.error
from email.message import EmailMessage
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs
from datetime import datetime, timedelta
import barcode, cabinet
import drinks
import waits
import webpush

# Serializes writes so concurrent requests can't corrupt or lose each other's
# updates once the server handles requests on multiple threads.
_DATA_LOCK = threading.RLock()

PORT = int(os.environ.get('PORT', 8765))

# Cloud hosts run on UTC. Every date and punch here is the club's wall clock, so
# without this a 5 PM clock-in is recorded as 9 PM and "today" ends at 8 PM.
# The rule is spelled out (US Eastern) so it works on images with no tz database;
# set TZ to override it. A machine at the pool already knows its own timezone.
if (os.environ.get('RAILWAY_PUBLIC_DOMAIN') or os.environ.get('PUBLIC_DOMAIN')) and not os.environ.get('TZ'):
    os.environ['TZ'] = 'EST5EDT,M3.2.0,M11.1.0'
    time.tzset()

# Where the club's data lives. Next to the code is right on a laptop, and
# catastrophic on a cloud host: that filesystem is part of the container, so
# every deploy throws it away — staff, menu, deck layout, the lot. The whole
# club silently reverting to nothing after a push is not a footnote, so this
# looks for a mounted volume on its own and says so loudly when there isn't one.
_HERE = os.path.dirname(os.path.abspath(__file__))
_VOLUME_CANDIDATES = ('/data', '/mnt/data', '/var/data', '/app/data', '/storage')


def _find_data_dir():
    """(directory, is_persistent). An explicit DATA_DIR always wins."""
    # Railway sets this itself whenever a volume is attached, wherever it's mounted.
    mount = os.environ.get('RAILWAY_VOLUME_MOUNT_PATH')
    env = os.environ.get('DATA_DIR')
    if env:
        try:
            os.makedirs(env, exist_ok=True)
        except OSError:
            pass
        # DATA_DIR=/data with no volume behind it is just another temporary
        # folder, so on Railway the setting alone doesn't count as permanent.
        if os.environ.get('RAILWAY_PUBLIC_DOMAIN'):
            full = os.path.abspath(env)
            root = os.path.abspath(mount) if mount else None
            return env, bool(root) and (full == root or full.startswith(root.rstrip('/') + '/'))
        return env, True
    if mount and os.path.isdir(mount) and os.access(mount, os.W_OK):
        return mount, True
    # No env var: a writable mount at one of the usual paths is almost certainly
    # a volume somebody attached, so use it rather than making them also
    # remember to set DATA_DIR. Adding the volume is enough.
    for path in _VOLUME_CANDIDATES:
        if os.path.isdir(path) and os.access(path, os.W_OK):
            return path, True
    return _HERE, False


DATA_DIR, STORAGE_IS_PERSISTENT = _find_data_dir()
DATA_FILE  = os.path.join(DATA_DIR, 'data.json')
PHOTOS_DIR = os.path.join(DATA_DIR, 'photos')
GALLERY_DIR = os.path.join(DATA_DIR, 'gallery')   # pictures guests see, unlike PHOTOS_DIR

# ══ Authentication ═════════════════════════════════════════════════════════
# Everything past the sign-in screen is staff data — names, phone numbers,
# hours, sales. None of it should be one URL away once this is on the public
# internet, so the API checks a session on every request instead of trusting
# the browser to have shown a login screen.

SESSION_DAYS = 7
COOKIE_NAME = 'mal_session'

# Set by Railway (and by hand elsewhere) — its presence is how we know this
# instance is reachable from outside the pool's own network.
PUBLIC_HOST = os.environ.get('RAILWAY_PUBLIC_DOMAIN') or os.environ.get('PUBLIC_DOMAIN') or ''
IS_PUBLIC = bool(PUBLIC_HOST)

# Escape hatch for a fresh public deploy, where nobody has a password yet.
ADMIN_PASSWORD = os.environ.get('ADMIN_PASSWORD', '')


def nobody_can_sign_in(data):
    """True when a public deploy has locked everyone out: employees exist, not
    one of them has a password, and there's no ADMIN_PASSWORD to fall back on.
    Sign-in then refuses every account with "a manager must set your password"
    while the only manager is on the wrong side of the door."""
    if not IS_PUBLIC or ADMIN_PASSWORD:
        return False
    emps = data.get('employees') or []
    return bool(emps) and not any(e.get('password') for e in emps)


LAST_WAY_IN = ('This is the only manager who can sign in. Give another manager a password first, '
               'or everybody is locked out.')


def is_last_way_in(data, emp_id):
    """Would losing this account's sign-in leave a public club with no manager?"""
    if not IS_PUBLIC or ADMIN_PASSWORD:
        return False
    able = [str(e['id']) for e in data.get('employees', [])
            if e.get('password') and e.get('role') in MANAGEMENT_ROLES]
    return able == [str(emp_id)]


def claim_code():
    """A short code that only somebody who can read the deploy's log can see —
    which on Railway (or anywhere else) means the person who owns it. Derived
    from the signing key, so it survives a restart without being stored, and
    dies the moment the first password is set."""
    return hmac.new(SECRET, b'account-claim', hashlib.sha256).hexdigest()[:10].upper()


def _load_secret():
    """Key that signs session tokens. From the environment when provided,
    otherwise generated once and kept beside the data (gitignored). Rotating
    it just signs everyone out."""
    env = os.environ.get('SECRET_KEY')
    if env:
        return env.encode()
    path = os.path.join(DATA_DIR, '.secret')
    try:
        with open(path, 'rb') as f:
            saved = f.read().strip()
            if saved:
                return saved
    except OSError:
        pass
    generated = base64.urlsafe_b64encode(secrets.token_bytes(32))
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        with open(path, 'wb') as f:
            f.write(generated)
        os.chmod(path, 0o600)
    except OSError:
        # Read-only disk: fall back to a per-boot key. Sessions won't survive
        # a restart, which is inconvenient but not insecure.
        pass
    return generated


SECRET = _load_secret()
PBKDF2_ROUNDS = 200_000


def hash_password(pw):
    salt = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac('sha256', pw.encode(), salt, PBKDF2_ROUNDS)
    return 'pbkdf2${}${}${}'.format(
        PBKDF2_ROUNDS, base64.b64encode(salt).decode(), base64.b64encode(dk).decode())


def verify_password(pw, stored):
    """Accepts both the hashed form and the plaintext left over from before
    hashing existed, so nobody is locked out by the upgrade."""
    if not stored:
        return False
    if stored.startswith('pbkdf2$'):
        try:
            _, rounds, salt_b64, hash_b64 = stored.split('$')
            dk = hashlib.pbkdf2_hmac('sha256', pw.encode(), base64.b64decode(salt_b64), int(rounds))
            return hmac.compare_digest(dk, base64.b64decode(hash_b64))
        except Exception:
            return False
    return hmac.compare_digest(pw, stored)


def is_legacy_password(stored):
    return bool(stored) and not stored.startswith('pbkdf2$')


# ── Guessing limits ────────────────────────────────────────────────────────
# The sign-in list shows every name, so the password is the only thing a
# stranger has to guess. Ten misses on one account from one address buys a
# ten-minute wait.
MAX_BODY = 25 * 1024 * 1024
FAIL_LIMIT, FAIL_WINDOW = 10, 600
_FAILS = {}
_BOOKING_HITS = {}


def too_many_fails(key, limit=FAIL_LIMIT):
    now = time.time()
    recent = [t for t in _FAILS.get(key, []) if now - t < FAIL_WINDOW]
    if recent:
        _FAILS[key] = recent
    else:
        _FAILS.pop(key, None)
    return len(recent) >= limit


def note_fail(key):
    _FAILS.setdefault(key, []).append(time.time())

def too_many_bookings(ip, limit=30):
    now = time.time()
    recent = [t for t in _BOOKING_HITS.get(ip, []) if now - t < 3600]
    _BOOKING_HITS[ip] = recent
    return len(recent) >= limit

def note_booking(ip):
    _BOOKING_HITS.setdefault(ip, []).append(time.time())


def make_token(emp_id):
    exp = int(time.time()) + SESSION_DAYS * 86400
    msg = '{}:{}'.format(emp_id, exp)
    sig = hmac.new(SECRET, msg.encode(), hashlib.sha256).hexdigest()
    return base64.urlsafe_b64encode('{}:{}'.format(msg, sig).encode()).decode().rstrip('=')


def read_token(token):
    """Return the employee id a token vouches for, or None."""
    try:
        padded = token + '=' * (-len(token) % 4)
        raw = base64.urlsafe_b64decode(padded.encode()).decode()
        emp_id, exp, sig = raw.rsplit(':', 2)
        expect = hmac.new(SECRET, '{}:{}'.format(emp_id, exp).encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(sig, expect):
            return None
        if int(exp) < time.time():
            return None
        return emp_id
    except Exception:
        return None


# Must stay in step with MGR_ROLES in worker.html, or the app offers buttons the
# server then refuses. "Pool Owner" is the most senior role staff can be given,
# so leaving it out locked the owner out of their own club's management.
MANAGEMENT_ROLES = ('Pool Owner', 'Owner', 'Manager', 'Staffer')

# Reachable without a session: the sign-in screen needs the name list, and the
# login call itself obviously can't require being logged in.
PUBLIC_API = ('/api/roster', '/api/auth', '/api/logout', '/api/guest/signin',
              # Guests ordering from a lounger have no staff login and never will.
              # These are the only guest-facing endpoints. Each one returns
              # only what a pass holder or chair-side ordering page should see.
              '/api/guest/menu', '/api/guest/order', '/api/guest/ticket',
              '/api/guest/tab',
              '/api/guest/pools', '/api/guest/seats', '/api/guest/reservation',
              # A guest's own pass. The code in the URL is the credential, and
              # the answer is one household's name and today's chair — nothing
              # about anyone else.
              '/api/pass/public',
              # Making one's own pass, when a manager allows it, and what opens
              # once staff have scanned it.
              '/api/guest/welcome', '/api/guest/pass', '/api/guest/experience', '/api/guest/leave',
              # Turning notifications on and off, and a phone asking what to show.
              '/api/guest/push', '/api/guest/push/off', '/api/guest/notices',
              '/api/pool-service/info', '/api/pool-service/report')

# Routes that change who can get in, or expose the whole club at once.
MANAGEMENT_API = (
    '/api/employee', '/api/employee/delete', '/api/employee/pools',
    '/api/employee/set-password', '/api/pool', '/api/pool/update',
    '/api/pool/delete', '/api/announcement', '/api/announcement/delete',
    '/api/resource', '/api/resource/delete', '/api/shift', '/api/shift/delete',
    '/api/shifts/bulk', '/api/menu', '/api/menu/update', '/api/menu/delete',
    '/api/menu/bulk', '/api/layout', '/api/notification/send',
    '/api/order/void', '/api/order/delete', '/api/order/settle',
    '/api/pass', '/api/pass/delete', '/api/backup', '/api/backups',
    '/api/backup/download',
    '/api/kds-token', '/api/kds-token/revoke', '/api/restore',
    '/api/inventory', '/api/inventory/delete',
    '/api/shift-request/update', '/api/break', '/api/break/delete',
    '/api/equipment', '/api/equipment/delete',
    '/api/tag', '/api/tag/update', '/api/tag/delete', '/api/pool-service/token', '/api/pool_status', '/api/food/open', '/api/bar/follow-stock',
    '/api/experience', '/api/event', '/api/event/delete', '/api/gallery', '/api/gallery/delete', '/api/guest-message',
)

# ── Kitchen display devices ────────────────────────────────────────────────
# A KDS is a tablet bolted to a wall in a hot kitchen. Nobody signs into it, and
# a 7-day staff session dying mid-service means the board silently goes blank —
# which is exactly how you lose a Saturday lunch. So a screen gets its own
# long-lived token instead, scoped to two calls: read today's tickets, and bump
# one along. It cannot read the club, take money, or void a ticket.
KITCHEN_API = ('/api/orders', '/api/order/kitchen', '/api/order/eta', '/api/wait')


def get_mdns_host():
    """Return stable .local mDNS hostname — never changes regardless of IP."""
    import subprocess
    try:
        name = subprocess.check_output(['scutil', '--get', 'LocalHostName'], stderr=subprocess.DEVNULL).decode().strip()
        if name:
            return f'{name}.local'
    except Exception:
        pass
    return socket.gethostname()

def get_base_url():
    """Return the public base URL — HTTPS on Railway/cloud, HTTP locally."""
    # Railway sets RAILWAY_PUBLIC_DOMAIN automatically
    domain = os.environ.get('RAILWAY_PUBLIC_DOMAIN') or os.environ.get('PUBLIC_DOMAIN')
    if domain:
        return f'https://{domain.rstrip("/")}'
    return f'http://{get_mdns_host()}:{PORT}'

def get_local_ip():
    import subprocess
    for iface in ('en0', 'en1', 'en2', 'eth0', 'eth1'):
        try:
            out = subprocess.check_output(['ipconfig', 'getifaddr', iface], stderr=subprocess.DEVNULL).decode().strip()
            if out and not out.startswith('169.'):
                return out
        except Exception:
            pass
    try:
        out = subprocess.check_output(['ifconfig'], stderr=subprocess.DEVNULL).decode()
        import re
        for m in re.finditer(r'inet (192\.168\.\d+\.\d+|172\.\d+\.\d+\.\d+|10\.\d+\.\d+\.\d+).*?netmask (0x\S+)', out):
            ip, mask = m.group(1), m.group(2)
            if mask != '0xffffffff':
                return ip
    except Exception:
        pass
    return '127.0.0.1'

# ── Backups ─────────────────────────────────────────────────────────────────
# The whole club is one JSON file. A snapshot every hour costs a few kilobytes
# and turns "someone deleted the roster" from a catastrophe into a five-minute
# restore. It lives on the same volume as the data, which is the honest limit
# of it: this protects against bad writes and human error, not against losing
# the disk. For that, download a copy off the box now and then.
BACKUP_DIR = os.path.join(DATA_DIR, 'backups')
BACKUP_EVERY_SECONDS = 3600
BACKUP_KEEP_HOURLY = 48      # every snapshot from the last two days
BACKUP_KEEP_DAILY = 30       # then one a day for a month
BACKUP_NAME_RE = re.compile(r'^data-\d{8}-\d{6}(-\d+)?\.json$')

def _file_digest(path):
    try:
        with open(path, 'rb') as f:
            return hashlib.sha256(f.read()).hexdigest()
    except OSError:
        return None

def list_backups():
    """Newest first."""
    try:
        names = [n for n in os.listdir(BACKUP_DIR) if BACKUP_NAME_RE.match(n)]
    except OSError:
        return []
    out = []
    for n in sorted(names, reverse=True):
        try:
            out.append({'name': n, 'size': os.path.getsize(os.path.join(BACKUP_DIR, n)),
                        'taken': f'{n[5:9]}-{n[9:11]}-{n[11:13]} {n[14:16]}:{n[16:18]}'})
        except OSError:
            pass
    return out

def prune_backups():
    """Keep every snapshot from the last two days, then one per day for a month."""
    kept_days, daily_kept = set(), 0
    for i, b in enumerate(list_backups()):
        day = b['name'][5:13]
        if i < BACKUP_KEEP_HOURLY:
            kept_days.add(day)
            continue
        # Past the hourly window, keep the newest snapshot of each day until the
        # daily allowance runs out. Counting distinct days, not files, is the
        # point — an idle week must not use up the month.
        if day not in kept_days and daily_kept < BACKUP_KEEP_DAILY:
            kept_days.add(day)
            daily_kept += 1
            continue
        try:
            os.remove(os.path.join(BACKUP_DIR, b['name']))
        except OSError:
            pass

def make_backup(force=False):
    """Snapshot data.json. Skips when nothing changed, so an idle night doesn't
    push a day of real history out of the retention window."""
    if not os.path.exists(DATA_FILE):
        return None
    with _DATA_LOCK:
        digest = _file_digest(DATA_FILE)
        if digest is None:
            return None
        newest = list_backups()[:1]
        if not force and newest:
            if _file_digest(os.path.join(BACKUP_DIR, newest[0]['name'])) == digest:
                return None
        os.makedirs(BACKUP_DIR, exist_ok=True)
        stamp = datetime.now().strftime('%Y%m%d-%H%M%S')
        name, n = f'data-{stamp}.json', 1
        # Two snapshots in the same second would otherwise silently overwrite
        # each other — easy to do with the "Back up now" button.
        while os.path.exists(os.path.join(BACKUP_DIR, name)):
            n += 1
            name = f'data-{stamp}-{n}.json'
        dest = os.path.join(BACKUP_DIR, name)
        with open(DATA_FILE, 'rb') as src, open(dest, 'wb') as out:
            out.write(src.read())
    prune_backups()
    return name

def backup_loop():
    while True:
        time.sleep(BACKUP_EVERY_SECONDS)
        try:
            name = make_backup()
            if name:
                print(f'[backup] {name}', flush=True)
        except Exception:
            # A failed snapshot must never take the pool app down with it.
            import traceback
            traceback.print_exc()

def storage_warning():
    """Non-empty when this deploy will lose its data on the next restart.

    On a PaaS the code directory is rebuilt every deploy, so a data.json sitting
    next to server.py is temporary storage wearing a convincing disguise: writes
    succeed, the app looks healthy, and the club silently starts from scratch on
    the next push. Only a mounted volume survives, and DATA_DIR is how it gets
    pointed there.
    """
    if not IS_PUBLIC:
        return ''      # a laptop or the pool's own machine keeps its disk
    if not STORAGE_IS_PERSISTENT:
        return ('This site has no permanent storage attached, so staff, schedules, '
                'menu and sales are erased on every deploy.')
    return ''

STORAGE_WARNING = storage_warning()

def default_data():
    return {'employees': [], 'chemicals': [], 'shifts': [], 'punches': [], 'announcements': [], 'resources': [], 'pool_status': 'open', 'shift_requests': [], 'notifications': [], 'shift_confirmations': {}, 'pools': [], 'breaks': [],
            'menu': [], 'layouts': [], 'reservations': [], 'orders': [], 'waitlist': [],
            'kds_devices': [], 'passes': [], 'inventory': [], 'inventory_log': [], 'tags': [], 'service_checks': [], 'service_reports': [], 'equipment_checks': [],
            'events': [], 'gallery': [], 'push_subs': []}

# Entities that belong to a single pool and carry a poolId
POOL_SCOPED = ('shifts', 'chemicals', 'punches', 'announcements', 'resources', 'shift_requests', 'notifications', 'breaks',
               'menu', 'layouts', 'reservations', 'orders', 'waitlist', 'kds_devices', 'passes', 'inventory', 'inventory_log', 'tags', 'service_checks', 'service_reports', 'equipment_checks', 'events', 'gallery', 'push_subs')

# ── Pool equipment ──────────────────────────────────────────────────────────
# What lifeguards check each day. A manager can change the list for their pool.
EQUIPMENT = ('Life ring', 'Reaching pole', 'First aid kit', 'Skimmer net', 'Pump and filter')
EQUIPMENT_STATES = ('ok', 'problem', 'missing')

def equipment_of(pool):
    if isinstance(pool.get('equipment'), list):
        return pool['equipment']
    return [{'id': i + 1, 'name': n} for i, n in enumerate(EQUIPMENT)]

def last_equipment_check(data, pool_id):
    return next((c for c in data.get('equipment_checks', []) if c.get('poolId') == pool_id), None)

# ── NFC tags at the pool ────────────────────────────────────────────────────
# Each tag holds a link, /t/<token>. Tapping it trades the token for a pass that
# lets that one person save one water test. Once a pool has a tag, staff can't
# save a test there without tapping it. Kept in memory: after a restart the worst
# that happens is somebody taps again.
TAG_PASS_SECONDS = 15 * 60
TAG_PASSES = {}

def use_tag_pass(key, emp_id, pool_id):
    """Spend a pass and return the tag it came from, or None if it won't do."""
    rec = TAG_PASSES.get(key) if isinstance(key, str) else None
    if not rec or rec['exp'] < time.time() or rec['emp'] != str(emp_id) or rec['poolId'] != pool_id:
        return None
    return TAG_PASSES.pop(key)

# ── Apple Wallet ────────────────────────────────────────────────────────────
# A .pkpass is a zip whose manifest is signed with an Apple-issued Pass Type ID
# certificate. There is no way around the signature: an unsigned pass is simply
# refused by Wallet. So the files below have to come from the club's own Apple
# Developer account, and nobody but the club should ever hold that key.
#
#   WALLET_DIR/pass-cert.pem   Pass Type ID certificate
#   WALLET_DIR/pass-key.pem    its private key (keep 0600; never commit it)
#   WALLET_DIR/wwdr.pem        Apple Worldwide Developer Relations CA
#
# Without them the QR still works everywhere — the pass page, a screenshot, a
# printout. Only the "Add to Apple Wallet" button needs the signature.
WALLET_DIR = os.environ.get('WALLET_DIR', os.path.join(DATA_DIR, 'wallet'))
PASS_TYPE_ID = os.environ.get('PASS_TYPE_ID', '')      # e.g. pass.com.example.pool
PASS_TEAM_ID = os.environ.get('PASS_TEAM_ID', '')
PASS_KEY_PASSWORD = os.environ.get('PASS_KEY_PASSWORD', '')

def _wallet_file(name):
    return os.path.join(WALLET_DIR, name)

def pkpass_ready():
    return bool(PASS_TYPE_ID and PASS_TEAM_ID
                and all(os.path.exists(_wallet_file(f))
                        for f in ('pass-cert.pem', 'pass-key.pem', 'wwdr.pem')))

PKPASS_READY = pkpass_ready()

# Deck items guests can actually be seated at — everything else is decor
BOOKABLE_TYPES = ('lounger', 'chair', 'cabana', 'table', 'daybed')

# ── Kitchen display ─────────────────────────────────────────────────────────
# An order carries two independent states, because money and food move on
# different clocks: `status` is the tab (open → paid, or void), and `kitchen`
# is the food (new → preparing → ready → served). A guest can pay up front and
# still be waiting on a burger; a tab can stay open long after the food landed.
KITCHEN_FLOW = ['new', 'preparing', 'ready', 'served']
KITCHEN_STAMPS = {'preparing': 'startedTs', 'ready': 'readyTs', 'served': 'servedTs'}

def next_ticket_num(data, pool_id):
    today_str = datetime.now().strftime('%Y-%m-%d')
    same_day = [o for o in data.get('orders', [])
                if o.get('date') == today_str and str(o.get('poolId')) == str(pool_id)]
    return max([o.get('num') or 0 for o in same_day], default=0) + 1

# ── Bar stock ──────────────────────────────────────────────────────────────
# A stock item is something on the shelf, counted in whatever unit the bar
# thinks in (bottle, can, oz). A menu item may carry a recipe, and every sale takes
# it off the shelf. A row is either one stock item, {invId, amount in its unit}, or
# any bottle of a kind, {pour: 'Tequila', amount in oz}. Items without one aren't tracked.
STATIONS = ('kitchen', 'bar')
BAR_ROLES = MANAGEMENT_ROLES + ('Bartender', 'Cashier')
BAR_API = ('/api/bar', '/api/inventory/adjust', '/api/bar/open',
           '/api/inventory/scan', '/api/inventory/scan/fix', '/api/inventory/scan/undo',
           '/api/inventory/barcode', '/api/stock/override')
LOG_KEEP = 2000


def to_amount(v):
    """A finite stock quantity, or None. float() alone lets 'nan' through."""
    try:
        f = round(float(v), 3)
    except (TypeError, ValueError, OverflowError):
        return None
    return f if abs(f) < 1e7 else None


def clean_recipe(data, pool_id, recipe):
    known = {i['id'] for i in data.get('inventory', []) if i.get('poolId') == pool_id}
    out = []
    for row in (recipe if isinstance(recipe, list) else [])[:12]:
        if not isinstance(row, dict):
            continue
        amount = to_amount(row.get('amount'))
        if not amount or amount < 0:
            continue
        if row.get('pour') in drinks.POURS:
            out.append({'pour': row['pour'], 'amount': amount})
        elif row.get('invId') in known:
            out.append({'invId': row['invId'], 'amount': amount})
    return out


def in_stock(data, pool_id):
    """What staff say is there although the count disagrees: {key: {'name', 'by', 'ts'}}"""
    return (next((p for p in data.get('pools', []) if p['id'] == pool_id), None) or {}).get('in_stock') or {}


def plan_stock(data, pool_id, wanted):
    """What to take off the shelf for wanted = [(menu item, choices, qty)].
    Gives back ({invId: amount}, {key of what ran out: (its name, [drinks it stops])}).
    The key is a pour ("Gin") or a stock item's id. Anything staff have marked as
    in stock never runs out, whatever the count says.

    Until a pool has counted any spirits at all, drinks that ask for one aren't
    held back: nobody has said what is on the shelf yet."""
    stock = {i['id']: i for i in data.get('inventory', [])}
    shelf = {}
    for i in stock.values():
        if i.get('poolId') == pool_id and drinks.pour_of(i) and drinks.ounces(i):
            shelf.setdefault(drinks.pour_of(i), []).append(i)
    left, take, out = {k: i.get('qty', 0) for k, i in stock.items()}, {}, {}
    sure = in_stock(data, pool_id)

    def pour(inv_id, amount):
        take[inv_id] = round(take.get(inv_id, 0) + amount, 3)
        left[inv_id] -= amount

    rows = [(row, item, qty) for item, choices, qty in wanted for row in drinks.uses(item, choices, stock)]
    # Exact bottles first, so "any vodka" can't use up one a drink needs by name.
    for row, item, qty in sorted(rows, key=lambda r: 'pour' in r[0]):
        need = row['amount'] * qty
        if 'pour' not in row:
            key = str(row['invId'])
            if left[row['invId']] + 1e-6 < need:
                if key in sure:
                    need = max(0, left[row['invId']])
                else:
                    out.setdefault(key, (stock[row['invId']]['name'], []))[1].append(item['name'])
            if need:
                pour(row['invId'], need)
            continue
        if not shelf:
            continue
        # The bottle already open goes first, then whichever there is most of.
        bottles = sorted(shelf.get(row['pour'], []), key=lambda i: (round(left[i['id']] % 1, 3) == 0, -left[i['id']]))
        for i in bottles:
            got = min(need, max(0, left[i['id']]) * drinks.ounces(i))
            if got > 1e-6:
                pour(i['id'], got / drinks.ounces(i))
                need -= got
        if need > .05 and row['pour'] not in sure:
            out.setdefault(row['pour'], (row['pour'], []))[1].append(item['name'])
            if bottles:                         # staff can still sell it, and the count shows it was short
                pour(bottles[0]['id'], need / drinks.ounces(bottles[0]))
    return take, out


def on_the_shelf(data, pool, item):
    """(sold out?, the drink's choices with any we can't make marked 'out')"""
    options = item.get('options') or []
    if pool.get('stock_menu') is False:
        return False, options
    at = next((n for n, o in enumerate(options) if any(c.get('adds') or c.get('free') for c in o['choices'])), None)
    if at is None:
        return bool(plan_stock(data, pool['id'], [(item, None, 1)])[1]), options
    marked = []
    for n, c in enumerate(options[at]['choices']):
        out = plan_stock(data, pool['id'], [(item, [0] * at + [n], 1)])[1]
        marked.append({**c, 'out': True, 'short': [[key, name] for key, (name, _) in out.items()]} if out else c)
    return all(c.get('out') for c in marked), [{**o, 'choices': marked} if n == at else o for n, o in enumerate(options)]


def can_make(data, pool_id, item):
    """For the people running the bar: what is missing, and roughly how many are left."""
    out = plan_stock(data, pool_id, [(item, None, 1)])[1]
    if out:
        return {'out': [name for name, _ in out.values()], 'keys': list(out), 'left': 0, 'dry': not on_the_shelf(data, {'id': pool_id}, item)[0]}
    take, sure = plan_stock(data, pool_id, [(item, None, 1)])[0], in_stock(data, pool_id)
    if not take or any((r.get('pour') or str(r.get('invId'))) in sure for r in item.get('recipe') or []):
        return {'out': [], 'left': None}
    lo, hi = 1, 1000
    while lo < hi:
        mid = (lo + hi + 1) // 2
        lo, hi = (lo, mid - 1) if plan_stock(data, pool_id, [(item, None, mid)])[1] else (mid, hi)
    return {'out': [], 'left': lo}


def move_stock(data, item, delta, reason, by, note=''):
    """Change one stock level and write down why, so a shortfall can be traced."""
    before = item.get('qty', 0)
    item['qty'] = round(before + delta, 3)
    if reason in ('count', 'receive') and item['qty'] > 0:      # a real number beats "we have it"
        for key in (str(item['id']), drinks.pour_of(item)):
            in_stock(data, item.get('poolId')).pop(key, None)
    now = datetime.now()
    log = data.setdefault('inventory_log', [])
    log.insert(0, {'id': int(now.timestamp() * 1000), 'poolId': item.get('poolId'),
                   'invId': item['id'], 'name': item.get('name', ''), 'unit': item.get('unit', ''),
                   'delta': round(delta, 3), 'qty': item['qty'], 'reason': reason,
                   'by': by, 'note': note, 'ts': now.strftime('%Y-%m-%d %H:%M')})
    del log[LOG_KEEP:]
    low = item.get('low') or 0
    if delta < 0 and before > low >= item['qty']:
        for e in data.get('employees', []):
            if item.get('poolId') in (e.get('poolIds') or []) and e.get('role') in BAR_ROLES:
                data.setdefault('notifications', []).insert(0, {
                    'id': int(now.timestamp() * 1000) + len(data['notifications']) + 1,
                    'empId': str(e['id']), 'poolId': item.get('poolId'),
                    'title': f"{item.get('name', 'Stock')} is low",
                    'message': f"{item['qty']:g} {item.get('unit', '')} left.", 'read': False,
                    'ts': now.strftime('%Y-%m-%d %H:%M')})


# ── Photo scans ────────────────────────────────────────────────────────────
# A photo of the cabinet fills in the stock list by itself. Each scan remembers
# what it changed, so a bad one can be put back in one tap.
SCAN_PHOTOS = 10
SCANS_A_DAY = 60             # every scan costs money, so a stuck button can't run up a bill
SCAN_JOBS, SCAN_TIMES = {}, []


def scan_view(data, scan):
    """A scan as the phone shows it, with today's names and counts."""
    stock = {i['id']: i for i in data['inventory']}
    seen = {r['invId'] for r in scan['rows']}
    return {'id': scan['id'], 'problem': scan.get('problem', ''),
            'rows': [{**r, 'name': stock[r['invId']]['name'], 'unit': stock[r['invId']]['unit'],
                      'kind': stock[r['invId']].get('category', ''), 'size': stock[r['invId']].get('size'),
                      'qty': stock[r['invId']]['qty']} for r in scan['rows'] if r['invId'] in stock],
            'missing': [{'id': i['id'], 'name': i['name'], 'unit': i['unit'], 'qty': i['qty']} for i in data['inventory']
                        if i.get('poolId') == scan['poolId'] and i['id'] not in seen and i.get('qty', 0) > 0]}


def save_scan(data, pool_id, found, problem, by, scan_id=None):
    """Put what the photos show into stock. Another photo added to the same scan
    updates it, and anything a person already corrected stays as they left it."""
    scan = next((x for x in data.setdefault('stock_scans', []) if x['id'] == scan_id and x['poolId'] == pool_id), None)
    if not scan:
        if not found:
            return {'id': None, 'poolId': pool_id, 'rows': [], 'problem': problem}
        scan = {'id': secrets.token_hex(8), 'poolId': pool_id, 'rows': [], 'by': by,
                'ts': datetime.now().strftime('%Y-%m-%d %H:%M')}
        data['stock_scans'].insert(0, scan)
        del data['stock_scans'][20:]
    scan['problem'] = problem
    stock = {i['id']: i for i in data['inventory'] if i.get('poolId') == pool_id}
    for f in found:
        # Same name and size is the same bottle, even if the reader missed that.
        item = stock.get(f['match']) or next((i for i in stock.values() if i['name'].lower() == f['name'].lower()
                                              and (not f['size'] or i.get('size') in (None, f['size']))), None)
        row = item and next((r for r in scan['rows'] if r['invId'] == item['id']), None)
        if row and row.get('fixed'):
            continue
        if not item:
            item = {'id': max([int(datetime.now().timestamp() * 1000)] + [i['id'] + 1 for i in data['inventory']]),
                    'poolId': pool_id, 'qty': 0, 'name': f['name'], 'unit': f['unit'], 'category': f['kind'],
                    'low': 0, 'cost': 0}
            data['inventory'].append(item)
            row = {'invId': item['id'], 'new': True, 'before': 0}
            scan['rows'].append(row)
        elif not row:
            row = {'invId': item['id'], 'new': False, 'before': item.get('qty', 0)}
            scan['rows'].append(row)
        if f['size']:
            item['size'] = f['size']
        qty = cabinet.amount(f, item.get('unit', ''))
        move_stock(data, item, qty - item.get('qty', 0), 'count', by, 'Photo scan')
        row.update(after=item['qty'], levels=f['levels'], levelSeen=f['levelSeen'], sure=f['sure'])
    return scan


def drop_scan_row(data, scan, row, by):
    """Take one line back out. Sales made since the scan still count."""
    item = next((i for i in data['inventory'] if i['id'] == row['invId']), None)
    scan['rows'].remove(row)
    if not item:
        return
    used = any(x.get('invId') == item['id'] for m in data['menu'] for x in m.get('recipe') or [])
    if row['new'] and not used:
        data['inventory'].remove(item)
    else:
        move_stock(data, item, row['before'] - row['after'], 'count', by, 'Photo scan undone')


def undo_scan(data, scan, by):
    for row in list(scan['rows']):
        drop_scan_row(data, scan, row, by)
    data['stock_scans'].remove(scan)


def run_scan(job, pool_id, photos, by, scan_id):
    """Runs on its own thread. Only the saving at the end takes the data lock."""
    try:
        with _DATA_LOCK:
            known = [{'id': i['id'], 'name': i['name']} for i in load_data()['inventory'] if i.get('poolId') == pool_id]
        found, problem = cabinet.read(photos, known)
        with _DATA_LOCK:
            data = load_data()
            scan = save_scan(data, pool_id, found, problem, by, scan_id)
            save_data(data)
            SCAN_JOBS[job].update(state='done', scan=scan_view(data, scan))
    except cabinet.Unreadable as e:
        SCAN_JOBS[job].update(state='error', error=str(e))
    except Exception:
        import traceback
        traceback.print_exc()
        SCAN_JOBS[job].update(state='error', error="Something went wrong and nothing was saved. Try again.")


def take_stock(data, order, wanted, by):
    """Take an order's ingredients off the shelf and remember exactly what went,
    so voiding returns that and not whatever the recipe says later."""
    need = plan_stock(data, order.get('poolId'), wanted)[0]
    stock = {i['id']: i for i in data.get('inventory', [])}
    order['stock'] = [{'invId': k, 'amount': v} for k, v in need.items()]
    for row in order['stock']:
        move_stock(data, stock[row['invId']], -row['amount'], 'sale', by, f"Order #{order.get('num')}")


def return_stock(data, order, by):
    """Put a cancelled order back, but only if nobody started making it: a
    poured drink is gone whether or not it was paid for."""
    rows, order['stock'] = order.get('stock') or [], []
    prep = order['prep'] if order.get('prep') is not None else {'': order.get('kitchen')}
    if any(st != 'new' for st in prep.values()):
        return
    stock = {i['id']: i for i in data.get('inventory', [])}
    for row in rows:
        if row['invId'] in stock:
            move_stock(data, stock[row['invId']], row['amount'], 'void', by, f"Order #{order.get('num')} voided")


def station_of(item):
    return 'bar' if (item or {}).get('station') == 'bar' else 'kitchen'


# Sections of the snack menu that stay on sale when the kitchen isn't cooking.
NOT_FOOD = re.compile(r'drink|beverage|soda|juice|coffee|pass|shop|merch|retail|rental', re.I)

def is_food(item):
    return station_of(item) == 'kitchen' and not NOT_FOOD.search(str(item.get('category') or ''))


def food_off(pool, item):
    """True for food at a pool whose manager has switched food off."""
    return pool.get('food_open') is False and is_food(item)


# Sold over the counter: there is nothing for the kitchen or the bar to make.
NOT_MADE = re.compile(r'pass|shop|merch|retail|rental', re.I)

def made_at(pool, item, staff=False):
    """Whose screen an item belongs on. The kitchen's is for food, so water and
    soda go to the bar, unless the bar is closed and nobody there would see them."""
    if station_of(item) == 'bar':
        return 'bar'
    if is_food(item):
        return 'kitchen'
    if staff and NOT_MADE.search(str((item or {}).get('category') or '')):
        return 'none'                        # whoever rang it up is holding it
    return 'bar' if (pool or {}).get('bar_open') else 'kitchen'


def today_text():
    return datetime.now().strftime('%Y-%m-%d')


def waits_now(data, pool):
    now = int(datetime.now().timestamp() * 1000)
    return {st: waits.current(data, pool, st, now, today_text()) for st in STATIONS}


def start_prep(lines):
    """Bar and kitchen work the same ticket separately, each at its own pace."""
    return {st: 'new' for st in STATIONS if any(li.get('station') == st for li in lines)}


def to_cents(v):
    """Money is stored as whole cents everywhere so totals never drift the way
    floating-point dollars do. Accepts 4, '4', '4.50', '$4.50'."""
    if v is None or v == '':
        return 0
    try:
        if isinstance(v, str):
            v = v.replace('$', '').replace(',', '').strip()
        return max(0, int(round(float(v) * 100)))
    except (TypeError, ValueError):
        return 0

def clamp_num(v, lo, hi):
    try:
        return max(lo, min(hi, float(v)))
    except (TypeError, ValueError):
        return lo

def to_minutes(t):
    """'14:30' → 870. Returns None for blank/garbage."""
    try:
        h, m = str(t).split(':')[:2]
        return int(h) * 60 + int(m)
    except (TypeError, ValueError):
        return None

def overlaps(a_start, a_end, b_start, b_end):
    """Do two chair bookings collide? A booking with no end time is open-ended and
    runs until checkout, so it blocks anything that starts after it."""
    a1, b1 = to_minutes(a_start), to_minutes(b_start)
    if a1 is None or b1 is None:
        return True  # can't reason about it — treat as a clash and let staff sort it out
    a2, b2 = to_minutes(a_end), to_minutes(b_end)
    if a2 is None:
        a2 = 24 * 60
    if b2 is None:
        b2 = 24 * 60
    return a1 < b2 and b1 < a2

def reservation_seat_ids(res):
    """Every chair held by a reservation, including older one-chair records."""
    ids = list(res.get('seatIds') or [])
    if res.get('seatId') is not None and all(str(x) != str(res['seatId']) for x in ids):
        ids.insert(0, res['seatId'])
    return ids

def reservation_clash(data, pool_id, date_str, seat_ids, start, end, ignore_id=None):
    wanted = {str(x) for x in seat_ids}
    return next((r for r in data.get('reservations', [])
                 if str(r.get('poolId')) == str(pool_id) and r.get('date') == date_str
                 and r.get('status') in ('reserved', 'active')
                 and r.get('id') != ignore_id
                 and wanted.intersection(str(x) for x in reservation_seat_ids(r))
                 and overlaps(r.get('start'), r.get('end'), start, end)), None)

def money_str(cents):
    return '${:,.2f}'.format((cents or 0) / 100.0)

def _int_or_none(v):
    try:
        return int(v)
    except (TypeError, ValueError):
        return None

def _label_key(label):
    """Sort chair labels the way people read them: A2 before A10."""
    head = ''.join(c for c in label if c.isalpha())
    tail = ''.join(c for c in label if c.isdigit())
    return (head, int(tail) if tail else 0)

def phone_digits(s):
    """The last ten digits, or '' for anything too short to be a real number."""
    d = re.sub(r'\D', '', str(s or ''))[-10:]
    return d if len(d) == 10 else ''

def send_booking_email(to, guest_name, pool_name, date_str, start, end, seat_labels, party, pass_url):
    """Send a plain-text confirmation when SMTP has been configured."""
    host, sender = os.environ.get('SMTP_HOST', ''), os.environ.get('SMTP_FROM') or os.environ.get('SMTP_USER', '')
    if not host or not sender:
        return False
    msg = EmailMessage()
    msg['Subject'] = f'Reservation confirmed at {pool_name}'
    msg['From'], msg['To'] = sender, to
    msg.set_content(
        f"Hi {guest_name},\n\nYour chair reservation is confirmed.\n\n"
        f"Pool: {pool_name}\nDate: {date_str}\nTime: {start}–{end}\n"
        f"Chairs: {', '.join(seat_labels)}\nParty: {party}\n\n"
        f"Show your QR pass when you arrive: {pass_url}\n\n"
        "A staff member will check you in at the pool."
    )
    try:
        port = int(os.environ.get('SMTP_PORT', '465' if os.environ.get('SMTP_USE_SSL') == '1' else '587'))
        context = ssl.create_default_context()
        if os.environ.get('SMTP_USE_SSL') == '1':
            with smtplib.SMTP_SSL(host, port, timeout=8, context=context) as smtp:
                if os.environ.get('SMTP_USER'):
                    smtp.login(os.environ['SMTP_USER'], os.environ.get('SMTP_PASSWORD', ''))
                smtp.send_message(msg)
        else:
            with smtplib.SMTP(host, port, timeout=8) as smtp:
                smtp.starttls(context=context)
                if os.environ.get('SMTP_USER'):
                    smtp.login(os.environ['SMTP_USER'], os.environ.get('SMTP_PASSWORD', ''))
                smtp.send_message(msg)
        return True
    except (OSError, ValueError, smtplib.SMTPException) as exc:
        print(f'[booking email] delivery failed: {type(exc).__name__}', flush=True)
        return False

def send_booking_sms(to, pool_name, date_str, start, end, seat_labels, pass_url):
    """Optional Twilio SMS, called only when the guest explicitly opts in."""
    sid = os.environ.get('TWILIO_ACCOUNT_SID', '')
    token = os.environ.get('TWILIO_AUTH_TOKEN', '')
    sender = os.environ.get('TWILIO_FROM', '')
    if not (sid and token and sender):
        return False
    body = (f'{pool_name} reservation confirmed: {date_str}, {start}–{end}; '
            f"chairs {', '.join(seat_labels)}. Your QR pass: {pass_url}")
    request = urllib.request.Request(
        f'https://api.twilio.com/2010-04-01/Accounts/{sid}/Messages.json',
        data=urllib.parse.urlencode({'To': '+1' + to, 'From': sender, 'Body': body}).encode(),
        headers={'Authorization': 'Basic ' + base64.b64encode(f'{sid}:{token}'.encode()).decode()},
        method='POST')
    try:
        with urllib.request.urlopen(request, timeout=8) as response:
            return 200 <= response.status < 300
    except (OSError, urllib.error.URLError, urllib.error.HTTPError) as exc:
        print(f'[booking SMS] delivery failed: {type(exc).__name__}', flush=True)
        return False

def name_words(s):
    """A name as plain lowercase words, so "O\u2019Brien" from a phone keyboard
    matches "O'Brien" typed at the desk."""
    s = unicodedata.normalize('NFKD', str(s or '')).lower()
    s = ''.join(c for c in s if not unicodedata.combining(c) and c not in "'\u2018\u2019`")
    return re.findall(r'\w+', s)

def pass_booking(data, rec, pool_id=None):
    """Today's live booking for a pass, or None. Bookings made on the deck map
    don't know about passes, so one is also matched by phone, or by the same
    name when one side has no phone."""
    today_str = datetime.now().strftime('%Y-%m-%d')
    live = [r for r in data.get('reservations', [])
            if r.get('date') == today_str and r.get('status') in ('reserved', 'active')]
    mine = next((r for r in live if r.get('passId') == rec['id']), None)
    if mine:
        return mine
    pool_id = pool_id or rec.get('poolId')
    phone, name = phone_digits(rec.get('phone')), name_words(rec.get('name'))
    loose = [r for r in live if not r.get('passId') and r.get('poolId') == pool_id]
    return (next((r for r in loose if phone and phone_digits(r.get('phone')) == phone), None)
            or next((r for r in loose if name and name_words(r.get('guestName')) == name
                     and not (phone and phone_digits(r.get('phone')))), None))

VISIT_HOURS = 4          # how long one scan lasts, unless a manager picks otherwise
VISIT_CHOICES = (0, 1, 2, 3, 4, 5, 6, 8, 10, 12)       # 0 is the rest of the day

def visit(data, rec):
    """(is this guest in, when that runs out or None, why it ended or ''). A
    visit starts when staff scan the pass or seat its booking, and is over when
    the guest leaves, the time is up, or the day ends."""
    today, booking = datetime.now().strftime('%Y-%m-%d'), pass_booking(data, rec)
    starts = [rec['lastScan']] if (rec.get('lastScan') or '').startswith(today) else []
    if booking and booking.get('status') == 'active':
        starts.append(f"{today} {booking.get('checkedInAt') or '00:00'}")
    if not starts:
        return False, None, ''
    start = max(starts)
    if (rec.get('leftAt') or '') >= start:
        return False, None, 'left'
    pool = next((x for x in data.get('pools', []) if x['id'] == rec.get('poolId')), None) or {}
    hours = rec.get('visitHours')               # what staff picked at this scan
    if hours is None:
        hours = pool.get('visit_hours', VISIT_HOURS)
    midnight = datetime.strptime(today, '%Y-%m-%d') + timedelta(days=1)
    until = min(midnight, datetime.strptime(start, '%Y-%m-%d %H:%M') + timedelta(hours=hours or 24))
    return (True, until, '') if datetime.now() < until else (False, None, 'time')

def checked_in(data, rec):
    return visit(data, rec)[0]

def find_pass(data, phone, surname):
    """The live pass for a phone number and surname, or None. Whole words only:
    a single letter must not pass for a surname."""
    words = set(name_words(surname))
    if not phone or not words:
        return None
    return next((x for x in data.get('passes', []) if x.get('active', True)
                 and phone_digits(x.get('phone')) == phone and words <= set(name_words(x.get('name')))), None)

# ── Notifications on guests' phones ────────────────────────────────────────
# Guests opt in from their pass. Messages wait here under each subscription; the
# push itself is an empty nudge (see webpush.py) and the phone then collects them.
PUSH_KEY = webpush.load_key(os.path.join(DATA_DIR, '.vapid'))
PUSH_CONTACT = 'https://' + (os.environ.get('PUBLIC_DOMAIN') or 'www.maralavitch.org')
PUSH_QUEUE = queue.Queue()
EVENT_NOTICE_MINUTES = 30

def tell_guests(data, pass_ids, title, text, tag, url=None):
    """Leave a message for these passes and queue the nudges. The caller saves
    `data`. Returns how many phones it goes to."""
    codes = {x['id']: x['code'] for x in data.get('passes', []) if x.get('active', True) and x['id'] in pass_ids}
    n = 0
    for s in data.get('push_subs', []):
        if s.get('passId') in codes:
            s['notices'] = (s.get('notices') or [])[-4:] + [{
                'title': title, 'text': text, 'tag': tag, 'at': int(time.time()),
                'url': url or '/pass?c=' + codes[s['passId']]}]
            PUSH_QUEUE.put(s['endpoint']); n += 1
    return n

def push_loop():
    while True:
        endpoint = PUSH_QUEUE.get()
        try:
            if os.environ.get('PUSH_DRY_RUN'):
                continue
            status = webpush.wake(endpoint, PUSH_KEY, PUSH_CONTACT)
            if status in (404, 410):     # they turned it off or removed the app
                with _DATA_LOCK:
                    d = load_data()
                    d['push_subs'] = [s for s in d['push_subs'] if s.get('endpoint') != endpoint]
                    save_data(d)
            elif not 200 <= status < 300:
                print(f'[push] {webpush.urlparse(endpoint).hostname} answered {status}', flush=True)
        except Exception:
            import traceback
            traceback.print_exc()

def announce_events(now=None):
    """Tell guests who are here about anything starting within the half hour."""
    now = now or datetime.now()
    with _DATA_LOCK:
        d = load_data(); told = False
        for e in d['events']:
            if e.get('told') or e.get('date') != now.strftime('%Y-%m-%d') or not e.get('start'):
                continue
            left = datetime.strptime(e['date'] + e['start'], '%Y-%m-%d%H:%M') - now
            if timedelta(0) <= left <= timedelta(minutes=EVENT_NOTICE_MINUTES):
                e['told'] = told = True
                h, m = map(int, e['start'].split(':'))
                at = f"{h % 12 or 12}:{m:02d} {'AM' if h < 12 else 'PM'}"
                here = {x['id'] for x in d['passes'] if x.get('poolId') == e.get('poolId') and checked_in(d, x)}
                tell_guests(d, here, e['title'], f"Starts at {at}" + (f", {e['place']}" if e.get('place') else ''), f"event-{e['id']}")
        if told:
            save_data(d)

def event_loop():
    while True:
        time.sleep(60)
        try:
            announce_events()
        except Exception:
            import traceback
            traceback.print_exc()

def is_day(s):
    try:
        return bool(re.fullmatch(r'\d{4}-\d{2}-\d{2}', s)) and bool(datetime.strptime(s, '%Y-%m-%d'))
    except (TypeError, ValueError):
        return False

def is_clock(s):
    return isinstance(s, str) and bool(re.fullmatch(r'([01]\d|2[0-3]):[0-5]\d', s))

def short_text(v, n):
    return str(v or '').strip()[:n]

def _guest_view(o):
    """The slice of an order its own guest may see — no staff names, no
    takings, no other tickets."""
    return {
        'id': o['id'], 'num': o.get('num'), 'status': o.get('status'),
        'kitchen': o.get('kitchen'), 'seatLabel': o.get('seatLabel', ''),
        'guestName': o.get('guestName', ''),
        'items': [{'name': li['name'], 'qty': li['qty'], 'price': li['price'], 'total': li['total'],
                   'note': li.get('note', '')} for li in o.get('items', [])],
        'subtotal': o.get('subtotal', 0), 'tax': o.get('tax', 0), 'total': o.get('total', 0),
        'payment': o.get('payment'), 'created': o.get('created', ''),
        'paidAt': o.get('paidAt'), 'pickup': bool(o.get('pickup')),
        'alcohol': bool(o.get('alcohol')),
        'due': waits.due_of(o) if o.get('status') != 'void' else None,
        'now': int(datetime.now().timestamp() * 1000),
    }

def blank_layout(pool_id):
    """An empty deck for a pool. Coordinates live in this 1000x700 design space and
    are scaled to whatever canvas the client draws on, so a layout looks the same
    on a phone and on a manager's desktop."""
    return {'poolId': pool_id, 'w': 1000, 'h': 700, 'zones': [], 'seats': []}

def migrate(data):
    """Bring older single-pool data forward to the multi-pool model. Idempotent —
    returns True only if something actually changed (so callers can persist once)."""
    changed = False
    pools = data.get('pools')
    if not pools:
        # Create a starter pool, inheriting the old global status if present
        starter = {
            'id': int(datetime.now().timestamp() * 1000),
            'name': 'Maralavitch Pool',
            'address': '',
            'status': data.get('pool_status', 'open'),
            'created': datetime.now().strftime('%Y-%m-%d'),
        }
        data['pools'] = [starter]
        pools = data['pools']
        changed = True
    default_pid = pools[0]['id']
    # Alerts written by older versions start with a picture; show just the words.
    for n in data.get('notifications', []):
        plain = re.sub('^[^\\w"\'(]+', '', n.get('title') or '')
        if plain and plain != n.get('title'):
            n['title'] = plain; changed = True
    layouts = data.setdefault('layouts', [])
    for pool in pools:
        if 'status' not in pool:
            pool['status'] = 'open'; changed = True
        if 'address' not in pool:
            pool['address'] = ''; changed = True
        if 'tax_rate' not in pool:
            pool['tax_rate'] = 0.0; changed = True
        # Every pool owns exactly one deck layout
        if not any(l.get('poolId') == pool['id'] for l in layouts):
            layouts.append(blank_layout(pool['id'])); changed = True
    # Employees get a list of assigned pools
    for e in data.get('employees', []):
        if not isinstance(e.get('poolIds'), list) or not e.get('poolIds'):
            e['poolIds'] = [default_pid]; changed = True
    # Tag any untagged pool-scoped records with the default pool
    for key in POOL_SCOPED:
        for item in data.get(key, []):
            if isinstance(item, dict) and not item.get('poolId'):
                item['poolId'] = default_pid; changed = True
    return changed

def load_data():
    if os.path.exists(DATA_FILE):
        with open(DATA_FILE) as f:
            data = json.load(f)
    else:
        data = default_data()
    # Ensure all expected top-level keys exist
    for k, v in default_data().items():
        if k not in data:
            data[k] = v
    if migrate(data):
        save_data(data)
    return data

def restore_problem(d, keeper=None):
    """Why this file can't replace the club, or '' if it can. `keeper` is the
    person loading it, whose own sign-in is carried over."""
    if not isinstance(d, dict) or not isinstance(d.get('employees'), list) \
       or not isinstance(d.get('pools'), list):
        return 'That is not a Mar A Lavitch backup file.'
    for k, v in default_data().items():
        if k in d and type(d[k]) is not type(v):
            return f'That backup is damaged ("{k}" is not readable).'
        if isinstance(v, list) and any(not isinstance(x, dict) for x in d.get(k, [])):
            return f'That backup is damaged ("{k}" is not readable).'
    if any('id' not in x for x in d['employees'] + d['pools']):
        return 'That backup is damaged (a record has no id).'
    if IS_PUBLIC and not ADMIN_PASSWORD and not (keeper or {}).get('password') and not any(
            e.get('password') and e.get('role') in MANAGEMENT_ROLES for e in d['employees']):
        return 'Nobody in that backup could sign in here: no manager in it has a password.'
    return ''


def save_data(data):
    os.makedirs(os.path.dirname(DATA_FILE), exist_ok=True)
    # Write to a temp file then atomically replace, so a concurrent reader never
    # sees a partially written file (which would make the app appear "offline").
    with _DATA_LOCK:
        tmp = DATA_FILE + '.tmp'
        with open(tmp, 'w') as f:
            json.dump(data, f, indent=2)
        os.replace(tmp, DATA_FILE)

MIMES = {
    '.js': 'application/javascript; charset=utf-8',
    '.css': 'text/css; charset=utf-8',
    '.json': 'application/json',
    '.svg': 'image/svg+xml',
    '.png': 'image/png',
    '.jpg': 'image/jpeg', '.jpeg': 'image/jpeg',
    '.ico': 'image/x-icon',
}

def guess_mime(path):
    return MIMES.get(os.path.splitext(path)[1].lower(), 'text/html; charset=utf-8')

# The only files the catch-all route will hand out. This used to be "anything in
# the app folder", which on a host without a volume included data.json, the
# backups and the key that signs sessions. Pages have their own routes.
STATIC_FILES = frozenset((
    'theme.css', 'logo.png', 'logo-line.png', 'pool-and-bar.png', 'icon-180.png', 'icon-512.png',
    'amount.js', 'app-url.js', 'install.js', 'jsQR.js', 'pos-shared.js', 'standalone.js', 'starter-data.js',
))


def serve_file(handler, path, mime=None):
    mime = mime or guess_mime(path)
    base = os.path.dirname(os.path.abspath(__file__))
    full = os.path.abspath(os.path.join(base, path.lstrip('/')))
    # Keep the catch-all GET route from walking out of the app directory via "../"
    if os.path.commonpath([base, full]) != base or not os.path.isfile(full):
        handler.send_response(404); handler.end_headers(); return
    with open(full, 'rb') as f:
        body = f.read()
    handler.send_response(200)
    handler.send_header('Content-Type', mime)
    handler.send_header('Content-Length', len(body))
    handler.end_headers()
    handler.wfile.write(body)

class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_): pass

    def cors(self):
        self.send_header('Access-Control-Allow-Origin', '*')
        self.send_header('Access-Control-Allow-Methods', 'GET,POST,OPTIONS')
        self.send_header('Access-Control-Allow-Headers', 'Content-Type')

    # ── Session helpers ────────────────────────────────────────────────────
    def session_token(self):
        for part in (self.headers.get('Cookie') or '').split(';'):
            name, _, value = part.strip().partition('=')
            if name == COOKIE_NAME and value:
                return value
        auth = self.headers.get('Authorization') or ''
        if auth.startswith('Bearer '):
            return auth[7:].strip()
        return None

    def device_token(self):
        """A kitchen screen's key, from the header it normally sends or the
        query string it was first opened with."""
        hdr = self.headers.get('X-Device-Token')
        if hdr:
            return hdr.strip()
        q = parse_qs(urlparse(self.path).query)
        return (q.get('device') or [None])[0]

    def may_time(self, pool_id, stations):
        """Can this screen or person change these times? Says why when not."""
        u = self.current_user()
        dev = None if u else self.kitchen_device()
        if dev:
            ok = dev.get('poolId') in (None, pool_id)
        elif u:
            ok = (u.get('role') in MANAGEMENT_ROLES or str(pool_id) in {str(x) for x in u.get('poolIds') or []}) \
                and ('bar' not in stations or u.get('role') in BAR_ROLES)
        else:
            ok = True
        if not ok:
            self.send_json({'ok': False, 'error': 'Only the team working there can change these times.'}, 403)
        return ok

    def kitchen_device(self):
        """The registered screen this request is coming from, or None. Also
        stamps last-seen so a manager can tell which screens are still alive."""
        tok = self.device_token()
        if not tok:
            return None
        data = load_data()
        for d in data.get('kds_devices', []):
            if hmac.compare_digest(tok, d.get('token', '')):
                today = datetime.now().strftime('%Y-%m-%d %H:%M')
                if d.get('lastSeen') != today:
                    # Re-read under the lock: this runs on a GET, and saving the
                    # copy read above would undo any order rung in meanwhile.
                    with _DATA_LOCK:
                        fresh = load_data()
                        for fd in fresh.get('kds_devices', []):
                            if fd.get('id') == d.get('id'):
                                fd['lastSeen'] = today
                        save_data(fresh)
                return d
        return None

    def base_url(self):
        """The address this visitor is really using, so links and QR codes follow
        a custom domain instead of the one the host assigned."""
        host = (self.headers.get('Host') or '').strip()
        if IS_PUBLIC and re.fullmatch(r'[A-Za-z0-9.-]+\.[A-Za-z]{2,}', host):
            return f'https://{host}'
        return get_base_url()

    def current_user(self):
        """The signed-in employee, or None. Cached per request."""
        if hasattr(self, '_user_cache'):
            return self._user_cache
        user = None
        token = self.session_token()
        emp_id = read_token(token) if token else None
        if emp_id == 'admin':
            user = {'id': 'admin', 'name': 'Administrator', 'role': 'Owner'}
        elif emp_id:
            user = next((e for e in load_data().get('employees', [])
                         if str(e['id']) == emp_id), None)
        self._user_cache = user
        return user

    def set_session_cookie(self, emp_id):
        token = make_token(emp_id)
        bits = [
            '{}={}'.format(COOKIE_NAME, token),
            'Path=/',
            'Max-Age={}'.format(SESSION_DAYS * 86400),
            'HttpOnly',            # keeps it out of reach of page scripts
            'SameSite=Lax',
        ]
        if IS_PUBLIC:
            bits.append('Secure')  # HTTPS-only once it's on the internet
        self.send_header('Set-Cookie', '; '.join(bits))

    def clear_session_cookie(self):
        self.send_header('Set-Cookie',
                         '{}=; Path=/; Max-Age=0; HttpOnly; SameSite=Lax'.format(COOKIE_NAME))

    def require_session(self, path):
        """True if the request may proceed. Writes the refusal itself if not."""
        if path in PUBLIC_API:
            return True
        # A fresh install on the LAN has no employees yet, so there is nobody
        # to sign in as and nothing to protect. Letting the first run through
        # is what stops the app bouncing between its own gate and a 401.
        # Never on a public host — there, ADMIN_PASSWORD is the way in.
        if not IS_PUBLIC and not load_data().get('employees'):
            return True
        # A public deploy with no ADMIN_PASSWORD and nobody enrolled has no way
        # in at all, which locks the owner out of their own club. Allow that
        # one case through so the club can be set up. It shuts itself the
        # moment the first employee exists, so finish setup straight away.
        if IS_PUBLIC and not ADMIN_PASSWORD and not load_data().get('employees'):
            return True
        user = self.current_user()
        if not user:
            # A kitchen screen carries no session, only its own scoped key.
            if path in KITCHEN_API and self.kitchen_device():
                return True
            self.send_json({'ok': False, 'error': 'Sign in required'}, 401)
            return False
        if path in BAR_API and user.get('role') not in BAR_ROLES:
            self.send_json({'ok': False, 'error': 'Bar access required'}, 403)
            return False
        if path in MANAGEMENT_API and user.get('role') not in MANAGEMENT_ROLES:
            self.send_json({'ok': False, 'error': 'Management access required'}, 403)
            return False
        return True

    def send_pkpass(self, code):
        """Build and sign an Apple Wallet pass for one guest code."""
        d = load_data()
        rec = next((x for x in d.get('passes', []) if x.get('code') == code), None)
        if not rec or not rec.get('active', True):
            self.send_json({'ok': False, 'error': 'This pass is not valid.'}, 404); return
        if not PKPASS_READY:
            # Say exactly what is missing rather than serving a file Wallet will
            # reject with no explanation.
            self.send_json({
                'ok': False,
                'error': 'Apple Wallet is not set up on this server yet.',
                'needs': ['PASS_TYPE_ID', 'PASS_TEAM_ID',
                          f'{WALLET_DIR}/pass-cert.pem', f'{WALLET_DIR}/pass-key.pem',
                          f'{WALLET_DIR}/wwdr.pem'],
            }, 501); return
        import hashlib, subprocess, tempfile, zipfile
        pool = next((x for x in d.get('pools', []) if x['id'] == rec.get('poolId')), None)
        pass_json = {
            'formatVersion': 1,
            'passTypeIdentifier': PASS_TYPE_ID,
            'teamIdentifier': PASS_TEAM_ID,
            'organizationName': (pool or {}).get('name', 'Pool'),
            'serialNumber': str(rec['id']),
            'description': f"{(pool or {}).get('name', 'Pool')} membership pass",
            'foregroundColor': 'rgb(255,255,255)',
            'backgroundColor': 'rgb(2,62,138)',
            'labelColor': 'rgb(190,220,245)',
            'logoText': (pool or {}).get('name', 'Pool'),
            # The barcode carries the same code the staff phone scans, so a
            # Wallet pass and the web page are interchangeable at the gate.
            'barcodes': [{'format': 'PKBarcodeFormatQR', 'message': rec['code'],
                          'messageEncoding': 'iso-8859-1', 'altText': rec['name']}],
            'generic': {
                'primaryFields': [{'key': 'name', 'label': 'MEMBER', 'value': rec['name']}],
                'secondaryFields': [
                    {'key': 'party', 'label': 'PARTY', 'value': str(rec.get('party', 1))},
                ] + ([{'key': 'member', 'label': 'MEMBER NO', 'value': rec['memberNo']}]
                     if rec.get('memberNo') else []),
                'backFields': [
                    {'key': 'how', 'label': 'At the pool',
                     'value': 'Show this pass to a staff member. They scan it to check you in and mark your chair.'},
                ],
            },
        }
        with tempfile.TemporaryDirectory() as tmp:
            files = {'pass.json': json.dumps(pass_json).encode()}
            # Wallet requires icon.png and logo.png; use whatever the club dropped in.
            for art in ('icon.png', 'icon@2x.png', 'logo.png', 'logo@2x.png'):
                src = _wallet_file(art)
                if os.path.exists(src):
                    with open(src, 'rb') as f:
                        files[art] = f.read()
            if 'icon.png' not in files:
                self.send_json({'ok': False,
                                'error': f'Wallet needs at least {WALLET_DIR}/icon.png (29x29 png).'}, 501); return
            manifest = {n: hashlib.sha1(b).hexdigest() for n, b in files.items()}
            files['manifest.json'] = json.dumps(manifest).encode()
            man_path = os.path.join(tmp, 'manifest.json')
            with open(man_path, 'wb') as f:
                f.write(files['manifest.json'])
            sig_path = os.path.join(tmp, 'signature')
            cmd = ['openssl', 'smime', '-binary', '-sign',
                   '-certfile', _wallet_file('wwdr.pem'),
                   '-signer', _wallet_file('pass-cert.pem'),
                   '-inkey', _wallet_file('pass-key.pem'),
                   '-in', man_path, '-out', sig_path, '-outform', 'DER']
            if PASS_KEY_PASSWORD:
                cmd += ['-passin', 'env:PASS_KEY_PASSWORD']
            try:
                subprocess.run(cmd, check=True, capture_output=True,
                               env={**os.environ, 'PASS_KEY_PASSWORD': PASS_KEY_PASSWORD})
            except (subprocess.CalledProcessError, FileNotFoundError) as e:
                detail = getattr(e, 'stderr', b'')
                print('pkpass signing failed:', detail[:400])
                self.send_json({'ok': False, 'error': 'Could not sign the pass — check the Wallet certificates.'}, 500)
                return
            with open(sig_path, 'rb') as f:
                files['signature'] = f.read()
            buf = os.path.join(tmp, 'pass.pkpass')
            with zipfile.ZipFile(buf, 'w', zipfile.ZIP_DEFLATED) as z:
                for n, b in files.items():
                    z.writestr(n, b)
            with open(buf, 'rb') as f:
                body = f.read()
        self.send_response(200)
        self.send_header('Content-Type', 'application/vnd.apple.pkpass')
        self.send_header('Content-Disposition', f'attachment; filename="{rec["name"].replace(" ", "-")}.pkpass"')
        self.send_header('Content-Length', len(body))
        self.end_headers()
        self.wfile.write(body)

    def client_key(self, kind):
        # The host's proxy appends the real caller last; anything before that is
        # whatever the caller typed.
        fwd = (self.headers.get('X-Forwarded-For') or '').split(',')[-1].strip() if IS_PUBLIC else ''
        return (kind, fwd or self.client_address[0])

    def send_json(self, data, status=200, session=None, end_session=False):
        # Every wrong password, claim code or guest lookup is refused from here.
        if getattr(self, '_guess_key', None) and status in (401, 404):
            note_fail(self._guess_key)
        self._guess_key = None
        body = json.dumps(data).encode()
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', len(body))
        if session is not None:
            self.set_session_cookie(session)
        if end_session:
            self.clear_session_cookie()
        self.cors()
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self):
        self.send_response(200); self.cors(); self.end_headers()

    def do_GET(self):
        try:
            self._handle_get()
        except Exception:
            import traceback
            traceback.print_exc()
            try:
                self.send_json({'ok': False, 'error': 'Server error — try again.'}, 500)
            except Exception:
                pass

    def _handle_get(self):
        p = urlparse(self.path).path

        # The pages themselves are just shells — they show a sign-in screen and
        # can't render anything until the API hands them data, so only the API
        # needs guarding here.
        if p.startswith('/api/') and not self.require_session(p):
            return

        if p == '/api/roster':
            # Deliberately thin: enough to draw the "who are you?" picker and
            # nothing more. No phones, no hours, no punches.
            d = load_data()
            self.send_json({
                'employees': [{'id': e['id'], 'name': e.get('name', ''),
                               'role': e.get('role', ''),
                               'has_password': bool(e.get('password'))}
                              for e in d.get('employees', [])],
                'signed_in': bool(self.current_user()),
                'requires_password': IS_PUBLIC,
                # Offering "Administrator" when no ADMIN_PASSWORD is configured
                # just hands back "Employee not found" to someone already locked out.
                'admin_available': bool(ADMIN_PASSWORD),
                'needs_claim': nobody_can_sign_in(d),
                # Nobody enrolled and no admin password configured: the club
                # still has to be created, so the dashboard opens unlocked.
                'setup_mode': not d.get('employees') and not ADMIN_PASSWORD,
                'storage_warning': STORAGE_WARNING,
            })
            return

        if p == '/api/guest/pools':
            d = load_data()
            self.send_json({'ok': True, 'pools': [{'id': x['id'], 'name': x.get('name', '')}
                                                   for x in d.get('pools', [])]})
            return

        if p == '/api/guest/seats':
            # Public schedule view: show only the chair names, capacities and
            # whether they are free for the requested window.
            d = load_data()
            q = parse_qs(urlparse(self.path).query)
            pool_id = _int_or_none((q.get('pool') or [None])[0])
            if pool_id is None and len(d.get('pools', [])) == 1:
                pool_id = d['pools'][0]['id']
            date_str = (q.get('date') or [''])[0]
            start, end = (q.get('start') or [''])[0], (q.get('end') or [''])[0]
            if not is_day(date_str) or not is_clock(start) or not is_clock(end) or to_minutes(start) >= to_minutes(end):
                self.send_json({'ok': False, 'error': 'Choose a date and a valid start and end time.'}, 400); return
            day = datetime.strptime(date_str, '%Y-%m-%d').date()
            today = datetime.now().date()
            if day < today or day > today + timedelta(days=60):
                self.send_json({'ok': False, 'error': 'Choose a date within the next 60 days.'}, 400); return
            if day == today and to_minutes(start) <= to_minutes(datetime.now().strftime('%H:%M')):
                self.send_json({'ok': False, 'error': 'Choose a start time that is still ahead.'}, 400); return
            pool = next((x for x in d.get('pools', []) if x['id'] == pool_id), None)
            if not pool:
                self.send_json({'ok': False, 'error': 'Unknown pool'}, 404); return
            layout = next((l for l in d.get('layouts', []) if l.get('poolId') == pool_id), None) or {}
            capacities = {'lounger': 1, 'chair': 1, 'daybed': 2, 'table': 4, 'cabana': 6}
            seats = []
            for seat in layout.get('seats') or []:
                if seat.get('bookable') is False or seat.get('type') not in BOOKABLE_TYPES or not seat.get('label'):
                    continue
                clash = reservation_clash(d, pool_id, date_str, [seat['id']], start, end)
                seats.append({'id': seat['id'], 'label': seat['label'],
                              'capacity': capacities.get(seat.get('type'), 1), 'available': clash is None})
            self.send_json({'ok': True, 'pool': {'id': pool_id, 'name': pool.get('name', '')},
                            'date': date_str, 'start': start, 'end': end, 'seats': seats})
            return

        if p == '/api/guest/menu':
            # Everything a phone at chair A7 needs to draw a menu, and nothing
            # else: no staff, no sales, no other guests' orders.
            q = parse_qs(urlparse(self.path).query)
            pool_id = _int_or_none((q.get('pool') or [None])[0])
            station = (q.get('station') or [None])[0]
            d = load_data()
            # A plain /bar link with no code in it still works at a one-pool club.
            if pool_id is None and len(d.get('pools', [])) == 1:
                pool_id = d['pools'][0]['id']
            pool = next((x for x in d.get('pools', []) if x['id'] == pool_id), None)
            if not pool:
                self.send_json({'ok': False, 'error': 'Unknown pool'}, 404); return
            layout = next((l for l in d.get('layouts', []) if l.get('poolId') == pool_id), None)
            seats = [{'id': s['id'], 'label': s.get('label', '')}
                     for s in ((layout or {}).get('seats') or [])
                     if (s.get('bookable') if s.get('bookable') is not None else s.get('type') in BOOKABLE_TYPES)
                     and s.get('label')]
            self.send_json({
                'ok': True,
                'pool': {'id': pool['id'], 'name': pool.get('name', ''),
                         'status': pool.get('status', 'open'), 'tax_rate': pool.get('tax_rate', 0),
                         'bar_open': bool(pool.get('bar_open')),
                         'food_open': pool.get('food_open') is not False,
                         'waits': {st: w['mins'] for st, w in waits_now(d, pool).items()}},
                # Anything left to bring to a chair from the snack menu?
                'has_kitchen': any(m.get('poolId') == pool_id and m.get('active') is not False
                                   and station_of(m) == 'kitchen' and not food_off(pool, m) for m in d.get('menu', [])),
                'has_bar': any(m.get('poolId') == pool_id and m.get('active') is not False
                               and station_of(m) == 'bar' for m in d.get('menu', [])),
                'seats': sorted(seats, key=lambda s: _label_key(s['label'])),
                'menu': [{'id': m['id'], 'name': m['name'], 'price': m['price'],
                          'category': m.get('category', 'General'), 'emoji': m.get('emoji', ''),
                          'desc': m.get('desc', ''), 'taxable': m.get('taxable', True),
                          'station': station_of(m), 'alcohol': bool(m.get('alcohol')),
                          'at': made_at(pool, m), 'noOrder': bool(m.get('noOrder')),
                          **dict(zip(('soldOut', 'options'), on_the_shelf(d, pool, m))),
                          **({'soldOut': True} if m.get('sold_out') else {})}
                         for m in d.get('menu', [])
                         if m.get('poolId') == pool_id and m.get('active') is not False
                         and not food_off(pool, m)
                         and (station not in STATIONS or station_of(m) == station)],
            })
            return

        if p == '/api/guest/ticket':
            # Order tracking. The id alone isn't enough — ids are guessable
            # timestamps, so the ticket only opens for the token we handed the
            # phone that placed it.
            q = parse_qs(urlparse(self.path).query)
            oid = _int_or_none((q.get('id') or [None])[0])
            token = (q.get('token') or [''])[0]
            d = load_data()
            o = next((x for x in d.get('orders', []) if x['id'] == oid), None)
            if not o or not token or not hmac.compare_digest(token, o.get('guestToken') or ''):
                self.send_json({'ok': False, 'error': 'Ticket not found'}, 404); return
            self.send_json({'ok': True, 'order': _guest_view(o)})
            return

        if p == '/api/me':
            u = self.current_user()
            self.send_json({'ok': True, 'id': u.get('id'), 'name': u.get('name', ''),
                            'role': u.get('role', '')})
            return

        if p in ('/order', '/guest', '/guest.html', '/drinks'):
            serve_file(self, 'guest.html')
        elif p in ('/book', '/reserve', '/booking', '/booking.html'):
            serve_file(self, 'booking.html')
        elif p in ('/bar', '/bar.html'):
            # Customers' own page. It only ever talks to /api/guest/*.
            serve_file(self, 'bar.html')
        elif p in ('/cabinet', '/cabinet.html'):
            serve_file(self, 'cabinet.html')
        elif p == '/api/inventory/scan':
            job = SCAN_JOBS.get((parse_qs(urlparse(self.path).query).get('job') or [''])[0])
            if not job:
                self.send_json({'ok': False, 'error': 'That scan stopped before it finished. Take the photo again.'}, 404); return
            self.send_json({'ok': True, **{k: v for k, v in job.items() if k != 'at'}})
        elif p in ('/receive', '/receive.html'):
            serve_file(self, 'receive.html')
        elif p == '/api/inventory/barcode':
            q = parse_qs(urlparse(self.path).query)
            pid, code = _int_or_none((q.get('poolId') or [None])[0]), barcode.tidy((q.get('code') or [''])[0])
            if not code:
                self.send_json({'ok': False, 'error': "That number doesn't look right. Scan it again, or check what you typed."}, 400); return
            item = next((i for i in load_data()['inventory'] if i.get('poolId') == pid and code in (i.get('codes') or {})), None)
            self.send_json({'ok': True, 'code': code, 'item': item, 'each': item['codes'][code] if item else None,
                            'guess': None if item else barcode.look_up(code)})
        elif p in ('/bar-stock', '/bar-stock.html'):
            serve_file(self, 'bar-stock.html')
        elif p == '/api/bar':
            d = load_data()
            pid = _int_or_none(parse_qs(urlparse(self.path).query).get('poolId', [None])[0])
            pool = next((x for x in d['pools'] if x['id'] == pid), d['pools'][0])
            pid = pool['id']
            u = self.current_user() or {}
            self.send_json({
                'ok': True, 'scan_ready': cabinet.ready(), 'manager': not u or u.get('role') in MANAGEMENT_ROLES, 'name': u.get('name', ''),
                'pool': {'id': pid, 'name': pool.get('name', ''), 'bar_open': bool(pool.get('bar_open')),
                         'food_open': pool.get('food_open') is not False, 'stock_menu': pool.get('stock_menu') is not False, 'in_stock': in_stock(d, pid)},
                'pools': [{'id': x['id'], 'name': x.get('name', '')} for x in d['pools']],
                'inventory': [{**i, 'pour': drinks.pour_of(i)} for i in d['inventory'] if i.get('poolId') == pid],
                'menu': [m for m in d['menu'] if m.get('poolId') == pid],
                'pours': drinks.POURS, 'kinds': sorted(set(cabinet.KINDS) | set(drinks.POURS)),
                'makes': {m['id']: can_make(d, pid, m) for m in d['menu'] if m.get('poolId') == pid and station_of(m) == 'bar'},
                'log': [x for x in d['inventory_log'] if x.get('poolId') == pid][:150],
            })
        elif p in ('/', '/index.html'):
            # The front page everybody lands on, guests and staff alike.
            serve_file(self, 'index.html')
        elif p in ('/pool-manager.html', '/maralavitchmanagement'):
            serve_file(self, 'pool-manager.html')
        elif p in ('/quicklog', '/quicklog.html'):
            # Redirect to merged staff portal
            self.send_response(302)
            self.send_header('Location', '/maralavitchstaff')
            self.end_headers()
        elif p in ('/worker', '/worker.html', '/maralavitchstaff'):
            serve_file(self, 'worker.html')
        elif p in ('/pool-service', '/pool-service.html'):
            serve_file(self, 'pool-service.html')
        elif re.fullmatch(r'/t/[A-Za-z0-9_-]{1,64}', p):
            # What an NFC tag opens. After the # so the token stays out of logs.
            self.send_response(302)
            self.send_header('Location', '/maralavitchstaff#tag=' + p[3:])
            self.send_header('Cache-Control', 'no-store')
            self.send_header('Content-Length', '0')
            self.end_headers()
        elif p in ('/mypass', '/mypass.html', '/mypool'):
            serve_file(self, 'mypass.html')
        elif p in ('/pass', '/pass.html'):
            # The guest's own page. No session: the code in the URL is the whole
            # credential, and it only ever renders a name and a QR.
            serve_file(self, 'pass.html')
        elif p.startswith('/pass/') and p.endswith('.pkpass'):
            self.send_pkpass(p[6:-7])
        elif p == '/api/pass/public':
            # What pass.html reads to draw itself. Deliberately thin: a name and
            # the pool, nothing about anyone else.
            code = parse_qs(urlparse(self.path).query).get('c', [''])[0]
            d = load_data()
            rec = next((x for x in d.get('passes', []) if x.get('code') == code), None)
            if not rec or not rec.get('active', True):
                self.send_json({'ok': False, 'error': 'This pass is not valid.'}, 404); return
            pool = next((x for x in d.get('pools', []) if x['id'] == rec.get('poolId')), None)
            res = pass_booking(d, rec)
            if not res:
                today_str = datetime.now().strftime('%Y-%m-%d')
                future = [r for r in d.get('reservations', [])
                          if r.get('passId') == rec.get('id') and r.get('date', '') >= today_str
                          and r.get('status') in ('reserved', 'active')]
                res = min(future, key=lambda r: (r.get('date', ''), r.get('start', '')), default=None)
            here, until, ended = visit(d, rec)
            self.send_json({'ok': True, 'name': rec['name'], 'code': rec['code'],
                            'kind': rec.get('kind', 'member'), 'memberNo': rec.get('memberNo', ''),
                            'party': rec.get('party', 1), 'phone': rec.get('phone', ''),
                            'poolId': rec.get('poolId'),
                            'poolName': (pool or {}).get('name', ''),
                            # seatId travels too, so the ordering page can skip
                            # asking a guest where they are sitting when a staff
                            # member has already scanned them into a chair.
                            'today': ({'seatId': res.get('seatId'), 'seatLabel': res.get('seatLabel', ''),
                                       'seatIds': reservation_seat_ids(res),
                                       'seatLabels': res.get('seatLabels') or [res.get('seatLabel', '')],
                                       'date': res.get('date', ''),
                                       'start': res.get('start', ''),
                                       'status': res.get('status')} if res else None),
                            'checkedIn': here, 'ended': ended,
                            'until': int(until.timestamp() * 1000) if until else None,
                            'wallet': PKPASS_READY})
        elif p == '/api/guest/welcome':
            # Which pool, if any, lets guests make their own pass.
            pool = next((x for x in load_data().get('pools', []) if x.get('self_pass')), None)
            self.send_json({'ok': True, 'selfPass': bool(pool)})
        elif p == '/api/guest/experience':
            # Opens only for a pass staff have scanned today.
            code = parse_qs(urlparse(self.path).query).get('c', [''])[0]
            d = load_data()
            rec = next((x for x in d.get('passes', []) if x.get('code') == code), None)
            if not rec or not rec.get('active', True):
                self.send_json({'ok': False, 'error': 'This pass is not valid.'}, 404); return
            if not checked_in(d, rec):
                self.send_json({'ok': False, 'error': 'Ask a member of staff to scan your pass first.'}, 403); return
            pid = rec.get('poolId')
            pool = next((x for x in d.get('pools', []) if x['id'] == pid), None) or {}
            info = pool.get('experience') or {}
            today_str = datetime.now().strftime('%Y-%m-%d')
            self.send_json({
                'ok': True, 'today': today_str, 'pushKey': webpush.public_key(PUSH_KEY),
                'pool': {'name': pool.get('name', ''), 'address': pool.get('address', ''),
                         'status': pool.get('status', 'open'), 'bar_open': bool(pool.get('bar_open'))},
                'info': {'notes': [], **info},
                'photos': [{'file': g['file'], 'caption': g.get('caption', '')}
                           for g in d.get('gallery', []) if g.get('poolId') == pid],
                'events': sorted([{k: e.get(k, '') for k in ('id', 'title', 'date', 'start', 'end', 'place', 'desc')}
                                  for e in d.get('events', [])
                                  if e.get('poolId') == pid and e.get('date', '') >= today_str],
                                 key=lambda e: (e['date'], e['start']))[:30],
            })
        elif p == '/api/guest/tab':
            # Show only charges on the pass holder's chair(s) for this visit.
            code = parse_qs(urlparse(self.path).query).get('c', [''])[0]
            data = load_data()
            rec = next((x for x in data.get('passes', []) if x.get('code') == code), None)
            if not rec or not rec.get('active', True):
                self.send_json({'ok': False, 'error': 'This pass is not valid.'}, 404); return
            if not checked_in(data, rec):
                self.send_json({'ok': False, 'error': 'Scan your pass to view your tab.'}, 403); return

            today_str = datetime.now().strftime('%Y-%m-%d')
            booking = pass_booking(data, rec)
            active_booking = booking if booking and booking.get('status') == 'active' else None
            starts = [rec.get('lastScan')] if (rec.get('lastScan') or '').startswith(today_str) else []
            if active_booking:
                starts.append(f"{today_str} {active_booking.get('checkedInAt') or '00:00'}")
            visit_start = max(starts) if starts else f"{today_str} 00:00"

            seat_ids, label_by_id = [], {}
            if active_booking:
                booking_ids = reservation_seat_ids(active_booking)
                booking_labels = active_booking.get('seatLabels') or []
                for i, seat_id in enumerate(booking_ids):
                    if seat_id is None:
                        continue
                    key = str(seat_id)
                    if key not in seat_ids:
                        seat_ids.append(key)
                    if i < len(booking_labels) and booking_labels[i]:
                        label_by_id[key] = str(booking_labels[i])
                if active_booking.get('seatId') is not None and active_booking.get('seatLabel'):
                    label_by_id[str(active_booking['seatId'])] = str(active_booking['seatLabel'])

            own_seat_orders = [
                o for o in data.get('orders', [])
                if str(o.get('poolId')) == str(rec.get('poolId'))
                and str(o.get('passId')) == str(rec.get('id'))
                and o.get('date') == today_str
                and o.get('status') == 'open'
                and (o.get('created') or '') >= visit_start
                and o.get('seatId') is not None
            ]
            if not seat_ids and own_seat_orders:
                latest = max(own_seat_orders, key=lambda o: (int(o.get('createdTs') or 0), o.get('created') or ''))
                seat_ids = [str(latest.get('seatId'))]
                if latest.get('seatLabel'):
                    label_by_id[seat_ids[0]] = str(latest['seatLabel'])

            layout = next((l for l in data.get('layouts', []) if str(l.get('poolId')) == str(rec.get('poolId'))), None) or {}
            seats_by_id = {str(s.get('id')): s for s in (layout.get('seats') or [])}
            seat_labels = []
            for seat_id in seat_ids:
                label = label_by_id.get(seat_id) or (seats_by_id.get(seat_id) or {}).get('label')
                if label:
                    seat_labels.append(str(label))

            seat_set = set(seat_ids)
            orders = [
                o for o in data.get('orders', [])
                if str(o.get('poolId')) == str(rec.get('poolId'))
                and str(o.get('seatId')) in seat_set
                and o.get('date') == today_str
                and (o.get('created') or '') >= visit_start
                and o.get('status') == 'open'
            ]
            orders.sort(key=lambda o: o.get('created') or '')
            public_orders = [{
                'num': o.get('num', ''),
                'created': o.get('created', ''),
                'status': o.get('status', ''),
                'items': [{
                    'name': str(item.get('name') or 'Item'),
                    'qty': item.get('qty', 1),
                    'total': item.get('total', 0),
                } for item in o.get('items', []) if isinstance(item, dict)],
                'subtotal': o.get('subtotal', 0),
                'tax': o.get('tax', 0),
                'tip': o.get('tip', 0),
                'total': o.get('total', 0),
            } for o in orders]
            self.send_json({
                'ok': True,
                'hasSeat': bool(seat_ids),
                'seatLabels': seat_labels,
                'orders': public_orders,
                'openTotal': sum(int(o.get('total') or 0) for o in orders if o.get('status') == 'open'),
                'refreshedAt': int(datetime.now().timestamp() * 1000),
            })
        elif p.startswith('/gallery/'):
            fname = p[9:]
            path = os.path.join(GALLERY_DIR, fname)
            if not re.fullmatch(r'[0-9a-f]{24}\.jpg', fname) or not os.path.isfile(path):
                self.send_response(404); self.send_header('Content-Length', '0'); self.end_headers(); return
            with open(path, 'rb') as f:
                body = f.read()
            self.send_response(200)
            self.send_header('Content-Type', 'image/jpeg')
            self.send_header('X-Content-Type-Options', 'nosniff')
            self.send_header('Cache-Control', 'public, max-age=604800')
            self.send_header('Content-Length', len(body))
            self.end_headers()
            self.wfile.write(body)
        elif p == '/api/backups':
            self.send_json({'ok': True, 'backups': list_backups()[:60],
                            'dir': BACKUP_DIR, 'ephemeral': bool(STORAGE_WARNING)})
        elif p == '/api/backup/download':
            # The filename is attacker-controlled in principle, so it is matched
            # against the exact pattern the writer uses rather than merely
            # cleaned — no traversal, no reading anything else off the volume.
            name = parse_qs(urlparse(self.path).query).get('name', [''])[0]
            if not BACKUP_NAME_RE.match(name):
                self.send_json({'ok': False, 'error': 'Unknown backup'}, 400); return
            full = os.path.join(BACKUP_DIR, name)
            if not os.path.exists(full):
                self.send_json({'ok': False, 'error': 'Unknown backup'}, 404); return
            with open(full, 'rb') as f:
                body = f.read()
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Disposition', f'attachment; filename="{name}"')
            self.send_header('Content-Length', len(body))
            self.end_headers()
            self.wfile.write(body)
        elif p in ('/kds', '/kds.html', '/kitchen'):
            serve_file(self, 'kds.html')
        elif p in ('/print-qr', '/print-qr.html'):
            serve_file(self, 'print-qr.html')
        elif p in ('/chair-qr', '/chair-qr.html'):
            serve_file(self, 'chair-qr.html')
        elif p in ('/tag-signs', '/tag-signs.html'):
            serve_file(self, 'tag-signs.html')
        elif p in ('/recover', '/recover.html', '/reset'):
            # Deliberately reachable without signing in — it exists precisely for
            # the case where a device won't let you sign in.
            serve_file(self, 'recover.html')
        elif p == '/manifest.json':
            serve_file(self, 'manifest.json', 'application/manifest+json')
        elif p == '/guest.webmanifest':
            # What a guest's phone saves. Separate from the staff app, and from a
            # pass page it opens straight to that pass.
            code = parse_qs(urlparse(self.path).query).get('c', [''])[0]
            start = '/pass?c=' + code if re.fullmatch(r'[\w-]{6,40}', code, re.ASCII) else '/'
            body = json.dumps({
                'id': '/guest', 'name': 'Mar A Lavitch', 'short_name': 'Mar A Lavitch',
                'start_url': start, 'scope': '/', 'display': 'standalone',
                'background_color': '#fff8ed', 'theme_color': '#fff8ed',
                'icons': [{'src': '/icon-180.png', 'sizes': '180x180', 'type': 'image/png'},
                          {'src': '/icon-512.png', 'sizes': '512x512', 'type': 'image/png'}]}).encode()
            self.send_response(200)
            self.send_header('Content-Type', 'application/manifest+json')
            self.send_header('Cache-Control', 'no-store')
            self.send_header('Content-Length', len(body))
            self.end_headers()
            self.wfile.write(body)
        elif p == '/sw.js':
            serve_file(self, 'sw.js', 'application/javascript')
        elif p == '/api/data':
            d = load_data()
            out = dict(d)
            out['employees'] = []
            for e in d.get('employees', []):
                se = {k: v for k, v in e.items() if k != 'password'}
                se['has_password'] = bool(e.get('password'))
                out['employees'].append(se)
            # A guest's ticket token is that guest's alone, and a screen's key
            # would let a guard pose as the kitchen.
            # The stock log is long and only the bar page reads it.
            out.pop('inventory_log', None)
            out.pop('stock_scans', None)
            out['waits'] = {x['id']: {st: w['mins'] for st, w in waits_now(d, x).items()} for x in d.get('pools', [])}
            # What each drink has left, so whoever takes the order knows first.
            out['makes'] = {m['id']: {**can_make(d, m.get('poolId'), m), 'options': on_the_shelf(d, {'id': m.get('poolId')}, m)[1]}
                            for m in d.get('menu', []) if m.get('active') is not False and (m.get('recipe') or m.get('options'))}
            # Where guests' phones are reached is nobody's business but the server's.
            out['push_count'] = len(out.pop('push_subs', []))
            out['orders'] = [{k: v for k, v in o.items() if k != 'guestToken'}
                             for o in d.get('orders', [])]
            user = self.current_user()
            role = user.get('role') if user else ''
            if not user or role not in MANAGEMENT_ROLES:
                out['kds_devices'] = []
                # Guards can see tag labels but not the links encoded on the chips.
                out['tags'] = [{k: t.get(k) for k in ('id', 'name', 'poolId', 'kind', 'intervalMinutes')} for t in d.get('tags', [])]
            # Everybody who walks the pool needs to know what is due, not just managers.
            seen = {}
            for c in d.get('service_checks', []):
                seen.setdefault(c.get('tagId'), {k: c.get(k) for k in ('by', 'createdAt', 'needsAttention')})
            out['tags'] = [{**t, 'last': seen.get(t['id'])} for t in out['tags']]
            if user and role not in BAR_ROLES:
                # Lifeguards look after the pool. The bar's stock, recipes and sales
                # stay off their phones; a chair still shows if its tab is open.
                out.update(inventory=[], menu=[], makes={}, waits={})
                out['orders'] = [{k: o.get(k) for k in ('id', 'poolId', 'seatId', 'status', 'subtotal', 'tax', 'date')}
                                 for o in d.get('orders', []) if o.get('status') == 'open']
            if not user or role not in ('Pool Owner', 'Owner', 'Manager'):
                # The pool-company link is a credential. Keep it and service reports
                # out of every staff response, including users with limited management access.
                out['pools'] = [{k: v for k, v in pool.items()
                                 if k not in ('serviceToken', 'serviceCompany')} for pool in d.get('pools', [])]
                out['service_checks'] = []
                out['service_reports'] = []
            out['pools'] = [{**pool, 'equipment': equipment_of(pool)} for pool in out['pools']]
            if not user or role not in MANAGEMENT_ROLES:
                out['equipment_checks'] = [c for c in (last_equipment_check(d, pool['id']) for pool in d.get('pools', [])) if c]
            self.send_json(out)
        elif p == '/api/checked-in':
            q = parse_qs(urlparse(self.path).query)
            pool_id = _int_or_none((q.get('poolId') or [None])[0])
            d = load_data()
            user = self.current_user() or {}
            if pool_id is None or (user.get('role') not in MANAGEMENT_ROLES
                                   and str(pool_id) not in {str(x) for x in (user.get('poolIds') or [])}):
                self.send_json({'ok': False, 'error': 'Choose a pool you are staffed at.'}, 403); return
            people = []
            for rec in d.get('passes', []):
                if rec.get('poolId') != pool_id or not rec.get('active', True) or not checked_in(d, rec):
                    continue
                booking = pass_booking(d, rec, pool_id)
                people.append({'id': rec['id'], 'name': rec.get('name', ''),
                               'seatId': booking.get('seatId') if booking else None,
                               'seatLabel': booking.get('seatLabel', '') if booking else ''})
            people.sort(key=lambda x: x['name'].casefold())
            self.send_json({'ok': True, 'people': people})
        elif p == '/api/orders':
            # Lightweight feed for the kitchen display and the waiters' status card.
            # Both poll it every few seconds, so it stays far smaller than /api/data.
            q = parse_qs(urlparse(self.path).query)
            pid = q.get('poolId', [None])[0]
            d = load_data()
            rows = d.get('orders', [])
            pools = d.get('pools', [])
            # A screen is bolted to one kitchen: it sees that pool's tickets and
            # can't widen its own view by asking for another pool or 'all'.
            dev = None if self.current_user() else self.kitchen_device()
            if dev and dev.get('poolId') is not None:
                pid = dev['poolId']
                pools = [x for x in pools if x['id'] == dev['poolId']]
            if pid not in (None, '', 'all'):
                rows = [o for o in rows if str(o.get('poolId')) == str(pid)]
            today_str = datetime.now().strftime('%Y-%m-%d')
            # Today's tickets, plus anything the kitchen still owes from before midnight
            rows = [o for o in rows
                    if o.get('date') == today_str
                    or (o.get('status') != 'void' and o.get('kitchen') in ('new', 'preparing', 'ready'))]
            # A guest's ticket token would let its holder re-open that guest's
            # order; a cook has no use for it, so it never leaves the server.
            rows = [{k: v for k, v in o.items() if k not in ('guestToken', 'guestContact')}
                    for o in rows]
            self.send_json({
                'orders': sorted(rows, key=lambda o: o.get('createdTs') or 0),
                'pools': [{'id': x['id'], 'name': x.get('name', ''), 'status': x.get('status', 'open'),
                           **({'waits': waits_now(d, x)} if pid in (None, '', 'all') or str(x['id']) == str(pid) else {})}
                          for x in pools],
                'now': int(datetime.now().timestamp() * 1000),
                'device': {'label': dev['label'], 'station': dev.get('station', '')} if dev else None,
            })
        elif p == '/api/ip':
            self.send_json({'ip': get_local_ip(), 'host': get_mdns_host(), 'port': PORT, 'base_url': self.base_url()})
        elif p.startswith('/photos/'):
            # Clock-out photos are staff records: signed-in people only, and only
            # names /api/photo writes, so "../" can't reach the rest of the disk.
            if not self.current_user():
                self.send_response(404); self.send_header('Content-Length', '0'); self.end_headers(); return
            fname = p[8:]
            if not re.fullmatch(r'photo_\d+\.jpg', fname):
                fname = 'none'
            photo_path = os.path.join(PHOTOS_DIR, fname)
            if os.path.exists(photo_path):
                with open(photo_path, 'rb') as f:
                    body = f.read()
                self.send_response(200)
                self.send_header('Content-Type', 'image/jpeg')
                self.send_header('Content-Length', len(body))
                self.end_headers()
                self.wfile.write(body)
            else:
                self.send_response(404); self.end_headers()
        elif p.lstrip('/') in STATIC_FILES:
            serve_file(self, p)
        else:
            self.send_response(404)
            self.send_header('Content-Length', '0')
            self.end_headers()

    def do_POST(self):
        # Hold the data lock across the whole read-modify-write so simultaneous
        # writes from multiple devices can't overwrite each other.
        try:
            with _DATA_LOCK:
                self._handle_post()
        except Exception:
            # Without this, an unexpected error mid-handler just drops the
            # connection: the waiter's button "does nothing", nothing is logged,
            # and the bug is invisible. Answer in JSON and leave a trace.
            import traceback
            traceback.print_exc()
            try:
                self.send_json({'ok': False, 'error': 'Server error — try again.'}, 500)
            except Exception:
                pass  # connection already gone; the log line is what matters

    def _handle_post(self):
        p = urlparse(self.path).path
        length = int(self.headers.get('Content-Length', 0))
        if length > MAX_BODY:
            self.close_connection = True
            self.send_json({'ok': False, 'error': 'That upload is too large.'}, 413); return
        try:
            body = json.loads(self.rfile.read(length)) if length else {}
        except ValueError:
            body = None
        if not isinstance(body, dict):
            self.send_json({'ok': False, 'error': 'Bad request'}, 400); return
        data = load_data()
        ts = lambda: int(datetime.now().timestamp() * 1000)

        if not self.require_session(p):
            return

        self._guess_key = None
        if p in ('/api/auth', '/api/guest/signin'):
            # The whole club shares one Wi-Fi address, so count per account:
            # one guard's typos must not lock out everybody else.
            key = self.client_key(p) + (str(body.get('empId', '')),)
            if too_many_fails(key, 30 if p == '/api/guest/signin' else FAIL_LIMIT):
                self.send_json({'ok': False, 'error': 'Too many wrong tries. Wait ten minutes, then try again.'}, 429); return
            self._guess_key = key

        # Guards punch themselves; only management may punch somebody else.
        if p in ('/api/pool-service/info', '/api/pool-service/report'):
            token = str(body.get('token') or '')
            pool = next((x for x in data['pools']
                         if isinstance(x.get('serviceToken'), str)
                         and hmac.compare_digest(x['serviceToken'].encode(), token.encode())), None)
            if not pool:
                self.send_json({'ok': False, 'error': 'This pool service link is no longer valid. Ask the pool manager for a new link.'}, 404); return
            if p.endswith('/info'):
                self.send_json({'ok': True, 'poolName': pool.get('name', 'Pool'), 'company': pool.get('serviceCompany', '')})
                return
            technician = str(body.get('technician') or '').strip()[:80]
            work = str(body.get('work') or '').strip()[:2000]
            extra = str(body.get('notes') or '').strip()[:1000]
            if not technician or not work:
                self.send_json({'ok': False, 'error': 'Enter your name and describe the service performed.'}, 400); return
            try:
                cl = float(body.get('cl'))
                ph = float(body.get('ph'))
                ccl_raw = body.get('ccl')
                ccl = float(ccl_raw) if ccl_raw not in (None, '') else None
            except (TypeError, ValueError):
                self.send_json({'ok': False, 'error': 'Enter valid chlorine and pH readings.'}, 400); return
            if not (0 <= cl <= 20 and 6 <= ph <= 9 and (ccl is None or 0 <= ccl <= 5)):
                self.send_json({'ok': False, 'error': 'Check the chemical values and try again.'}, 400); return
            cl_ok, ph_ok = 1 <= cl <= 3, 7.2 <= ph <= 7.8
            ccl_ok = ccl is None or ccl < 0.5
            status = 'pass' if cl_ok and ph_ok and ccl_ok else ('fail' if cl < 0.5 or ph < 7.0 or ph > 8.0 else 'warn')
            now = datetime.now()
            date, clock_time = now.strftime('%Y-%m-%d'), now.strftime('%H:%M')
            chem_id, report_id = ts(), ts()
            company = pool.get('serviceCompany') or 'Pool service company'
            chemical_notes = 'Pool service: ' + work + (('\n' + extra) if extra else '')
            chemical = {'id': chem_id, 'poolId': pool['id'], 'date': date, 'time': clock_time,
                        'type': 'service', 'cl': cl, 'ph': ph, 'ccl': ccl, 'by': technician,
                        'tag': company, 'notes': chemical_notes, 'status': status,
                        'serviceReportId': report_id}
            report = {'id': report_id, 'poolId': pool['id'], 'date': date, 'time': clock_time,
                      'company': company, 'technician': technician, 'work': work, 'notes': extra,
                      'cl': cl, 'ph': ph, 'ccl': ccl, 'status': status, 'chemicalId': chem_id}
            data.setdefault('chemicals', []).insert(0, chemical)
            data.setdefault('service_reports', []).insert(0, report)
            save_data(data)
            self.send_json({'ok': True, 'status': status})
            return

        if p.startswith('/api/punch'):
            user = self.current_user()
            if user and user.get('role') not in MANAGEMENT_ROLES \
               and str(body.get('empId')) != str(user.get('id')):
                self.send_json({'ok': False, 'error': 'You can only clock yourself in or out.'}, 403); return

        if p == '/api/chemical':
            body['id'] = ts()
            user = self.current_user()
            manager = not user or user.get('role') in MANAGEMENT_ROLES
            pool_id = _int_or_none(body.get('poolId'))
            if not any(x['id'] == pool_id for x in data['pools']):
                pool_id = data['pools'][0]['id']
            body['poolId'] = pool_id
            body.pop('tag', None)
            key = body.pop('tagPass', None)
            tag = use_tag_pass(key, user['id'], pool_id) if user and key else None
            if tag and tag.get('kind', 'water') != 'water':
                tag = None
            water_tags = [t for t in data['tags'] if t.get('poolId') == pool_id
                          and (t.get('kind') or 'water') == 'water']
            if not tag and not manager and water_tags:
                self.send_json({'ok': False, 'needs_tag': True, 'error':
                    'Tap the tag at the pool first, then save the water test. A tap lasts 15 minutes and covers one test.'}, 403); return
            if not manager:
                body['by'] = user.get('name', '')
                body.pop('status', None)
            if tag:
                # The tap proves who and when, so the phone doesn't get a say.
                body.update(tag=tag['name'], by=user.get('name', ''),
                            date=datetime.now().strftime('%Y-%m-%d'), time=datetime.now().strftime('%H:%M'))
            if not body.get('status'):
                cl = float(body.get('cl', 0))
                ph = float(body.get('ph', 0))
                ccl = body.get('ccl')
                cl_ok = 1 <= cl <= 3
                ph_ok = 7.2 <= ph <= 7.8
                ccl_ok = ccl is None or float(ccl) < 0.5
                body['status'] = 'pass' if (cl_ok and ph_ok and ccl_ok) else ('fail' if (cl < 0.5 or ph < 7.0 or ph > 8.0) else 'warn')
            data['chemicals'].insert(0, body)
            save_data(data)
            self.send_json({'ok': True, 'id': body['id']})

        elif p == '/api/tag':
            name = str(body.get('name') or '').strip()[:60]
            pool_id = _int_or_none(body.get('poolId'))
            kind = str(body.get('kind') or 'water')
            try:
                interval = int(body.get('intervalMinutes', 60))
            except (TypeError, ValueError):
                interval = 0
            if not name or not any(x['id'] == pool_id for x in data['pools']):
                self.send_json({'ok': False, 'error': 'Give the tag a name, like "Bathroom".'}, 400); return
            if kind not in ('water', 'service'):
                self.send_json({'ok': False, 'error': 'Choose a valid tag purpose.'}, 400); return
            if kind == 'service' and not 5 <= interval <= 720:
                self.send_json({'ok': False, 'error': 'Choose a service interval from 5 to 720 minutes.'}, 400); return
            tag = {'id': ts(), 'poolId': pool_id, 'name': name, 'kind': kind,
                   'intervalMinutes': interval if kind == 'service' else None,
                   'token': secrets.token_urlsafe(12), 'lastTap': ''}
            data['tags'].append(tag)
            save_data(data)
            self.send_json({'ok': True, 'tag': tag})

        elif p == '/api/tag/update':
            tag = next((t for t in data['tags'] if t.get('id') == body.get('id')), None)
            try:
                interval = int(body.get('intervalMinutes'))
            except (TypeError, ValueError):
                interval = 0
            if not tag or tag.get('kind') != 'service' or not 5 <= interval <= 720:
                self.send_json({'ok': False, 'error': 'Choose a service interval from 5 to 720 minutes.'}, 400); return
            tag['intervalMinutes'] = interval
            save_data(data)
            self.send_json({'ok': True})

        elif p == '/api/tag/delete':
            data['tags'] = [t for t in data['tags'] if t['id'] != body.get('id')]
            save_data(data)
            for k in [k for k, r in TAG_PASSES.items() if r['tagId'] == body.get('id')]:
                del TAG_PASSES[k]
            self.send_json({'ok': True})

        elif p == '/api/tag/tap':
            user = self.current_user()
            token = str(body.get('token') or '')
            tag = next((t for t in data['tags'] if hmac.compare_digest(t['token'].encode(), token.encode())), None)
            if not user or not tag:
                self.send_json({'ok': False, 'error': 'That tag is not set up for this club. Ask a manager.'}, 404); return
            now = time.time()
            for k in [k for k, r in TAG_PASSES.items() if r['exp'] < now or r['emp'] == str(user['id'])]:
                del TAG_PASSES[k]
            key = secrets.token_urlsafe(18)
            TAG_PASSES[key] = {'emp': str(user['id']), 'tagId': tag['id'], 'name': tag['name'],
                               'poolId': tag['poolId'], 'kind': tag.get('kind') or 'water',
                               'exp': now + TAG_PASS_SECONDS}
            tag['lastTap'] = datetime.now().strftime('%Y-%m-%d %H:%M') + ' · ' + user.get('name', '')
            save_data(data)
            self.send_json({'ok': True, 'tagPass': key, 'name': tag['name'], 'poolId': tag['poolId'],
                            'kind': tag.get('kind') or 'water',
                            'seconds': TAG_PASS_SECONDS})

        elif p == '/api/service/check':
            user = self.current_user()
            key = body.get('tagPass')
            pool_id = _int_or_none(body.get('poolId'))
            tag = use_tag_pass(key, user['id'], pool_id) if user and key else None
            if not tag or tag.get('kind') != 'service':
                self.send_json({'ok': False, 'error': 'Tap a service location tag before logging this stop.'}, 403); return
            today_str = datetime.now().strftime('%Y-%m-%d')
            open_punch = next((x for x in data.get('punches', [])
                               if str(x.get('empId')) == str(user['id']) and str(x.get('poolId')) == str(pool_id)
                               and x.get('date') == today_str and not x.get('out')), None)
            if not open_punch:
                self.send_json({'ok': False, 'error': 'Clock in before logging a service check.'}, 403); return
            if body.get('confirmed') is not True:
                self.send_json({'ok': False, 'error': 'Confirm that you completed the service check.'}, 400); return
            now = datetime.now()
            record = {'id': ts(), 'poolId': pool_id, 'tagId': tag['tagId'], 'location': tag['name'],
                      'empId': user['id'], 'by': user.get('name', ''),
                      'createdAt': int(now.timestamp() * 1000), 'date': now.strftime('%Y-%m-%d'),
                      'time': now.strftime('%H:%M'),
                      'notes': str(body.get('notes') or '').strip()[:1000],
                      'needsAttention': body.get('needsAttention') is True}
            data.setdefault('service_checks', []).insert(0, record)
            save_data(data)
            self.send_json({'ok': True, 'check': record})

        elif p == '/api/equipment':
            pool = next((x for x in data['pools'] if x['id'] == _int_or_none(body.get('poolId'))), None)
            name = str(body.get('name') or '').strip()[:60]
            items = list(equipment_of(pool)) if pool else []
            if not pool or not name:
                self.send_json({'ok': False, 'error': 'Give the equipment a name, like "Backboard".'}, 400); return
            if len(items) >= 40 or name.casefold() in {x['name'].casefold() for x in items}:
                self.send_json({'ok': False, 'error': 'That is already on the list.' if len(items) < 40 else 'The list is full.'}, 400); return
            pool['equipment'] = items + [{'id': ts(), 'name': name}]
            save_data(data)
            self.send_json({'ok': True, 'equipment': pool['equipment']})

        elif p == '/api/equipment/delete':
            pool = next((x for x in data['pools'] if x['id'] == _int_or_none(body.get('poolId'))), None)
            if not pool:
                self.send_json({'ok': False, 'error': 'Choose a pool.'}, 400); return
            pool['equipment'] = [x for x in equipment_of(pool) if x['id'] != body.get('id')]
            save_data(data)
            self.send_json({'ok': True, 'equipment': pool['equipment']})

        elif p == '/api/equipment/check':
            user = self.current_user() or {}
            manager = not user or user.get('role') in MANAGEMENT_ROLES
            pool = next((x for x in data['pools'] if x['id'] == _int_or_none(body.get('poolId'))), None)
            if not pool or (not manager and str(pool['id']) not in {str(x) for x in user.get('poolIds') or []}):
                self.send_json({'ok': False, 'error': 'Choose a pool you are staffed at.'}, 403); return
            now = datetime.now()
            if not manager and not any(
                    str(x.get('empId')) == str(user['id']) and str(x.get('poolId')) == str(pool['id'])
                    and x.get('date') == now.strftime('%Y-%m-%d') and not x.get('out') for x in data.get('punches', [])):
                self.send_json({'ok': False, 'error': 'Clock in before checking the equipment.'}, 403); return
            said = body.get('items') if isinstance(body.get('items'), dict) else {}
            items = [{'id': x['id'], 'name': x['name'], 'state': said.get(str(x['id']))} for x in equipment_of(pool)]
            if not items or any(x['state'] not in EQUIPMENT_STATES for x in items):
                self.send_json({'ok': False, 'error': 'Mark every item first. If the list just changed, open the check again.'}, 400); return
            before = {x['id']: x['state'] for x in (last_equipment_check(data, pool['id']) or {}).get('items', [])}
            record = {'id': ts(), 'poolId': pool['id'], 'empId': user.get('id'), 'by': user.get('name', ''),
                      'createdAt': int(now.timestamp() * 1000), 'date': now.strftime('%Y-%m-%d'),
                      'time': now.strftime('%H:%M'), 'items': items,
                      'notes': str(body.get('notes') or '').strip()[:1000]}
            checks = data.setdefault('equipment_checks', [])
            checks.insert(0, record)
            del checks[1000:]
            # Say it once, not on every check until it is fixed.
            fresh = [x for x in items if x['state'] != 'ok' and before.get(x['id']) != x['state']]
            if fresh:
                for e in data.get('employees', []):
                    if e.get('role') in MANAGEMENT_ROLES and str(pool['id']) in {str(x) for x in e.get('poolIds') or []}:
                        data.setdefault('notifications', []).insert(0, {
                            'id': ts() + len(data['notifications']) + 1, 'empId': str(e['id']), 'poolId': pool['id'],
                            'title': 'Pool equipment needs attention',
                            'message': ', '.join(x['name'] + (' is missing' if x['state'] == 'missing' else ' has a problem') for x in fresh)
                                       + ('. ' + record['notes'] if record['notes'] else ''),
                            'read': False, 'ts': now.strftime('%Y-%m-%d %H:%M')})
            save_data(data)
            self.send_json({'ok': True, 'check': record})

        elif p == '/api/pool-service/token':
            user = self.current_user()
            if not user or user.get('role') not in ('Pool Owner', 'Owner', 'Manager'):
                self.send_json({'ok': False, 'error': 'Only a pool manager can manage the pool-company link.'}, 403); return
            pool_id = _int_or_none(body.get('poolId'))
            pool = next((x for x in data.get('pools', []) if x.get('id') == pool_id), None)
            if not pool:
                self.send_json({'ok': False, 'error': 'Choose a valid pool.'}, 400); return
            company = str(body.get('company') or '').strip()[:100]
            if company:
                pool['serviceCompany'] = company
            if body.get('rotate') is True or not pool.get('serviceToken'):
                pool['serviceToken'] = secrets.token_urlsafe(32)
            save_data(data)
            self.send_json({'ok': True, 'token': pool['serviceToken'], 'company': pool.get('serviceCompany', '')})

        elif p == '/api/employee':
            body['id'] = ts()
            if not isinstance(body.get('poolIds'), list):
                body['poolIds'] = []
            # Once this account exists the setup door shuts. If it can't sign in
            # as management, the whole club is locked with nobody to fix it.
            first_way_in = IS_PUBLIC and not ADMIN_PASSWORD and not any(
                e.get('password') and e.get('role') in MANAGEMENT_ROLES for e in data['employees'])
            if first_way_in and (not body.get('password') or body.get('role') not in MANAGEMENT_ROLES):
                self.send_json({'ok': False, 'error':
                    'Add yourself first: choose the Owner or Manager role and set a password. '
                    'Otherwise everybody, including you, is locked out of this site.'}, 400)
                return
            was_setup = not data['employees'] and not self.current_user()
            if body.get('password'):
                body['password'] = hash_password(body['password'])
            data['employees'].append(body)
            save_data(data)
            safe = {k: v for k, v in body.items() if k != 'password'}
            # The person who just set the club up is signed in as that account,
            # rather than every click after this failing with "Sign in required".
            self.send_json({'ok': True, 'employee': safe},
                           session=str(body['id']) if was_setup and body.get('role') in MANAGEMENT_ROLES else None)

        elif p == '/api/employee/delete':
            if is_last_way_in(data, body.get('id')):
                self.send_json({'ok': False, 'error': LAST_WAY_IN}, 400); return
            data['employees'] = [e for e in data['employees'] if e['id'] != body['id']]
            save_data(data)
            self.send_json({'ok': True})

        elif p == '/api/employee/pools':
            # Set which pools an employee is staffed at
            emp_id = str(body.get('empId', ''))
            emp = next((e for e in data['employees'] if str(e['id']) == emp_id), None)
            if emp:
                ids = body.get('poolIds', [])
                emp['poolIds'] = ids if isinstance(ids, list) else []
                save_data(data)
                self.send_json({'ok': True})
            else:
                self.send_json({'ok': False, 'error': 'Not found'}, 404)

        elif p == '/api/pool':
            body['id'] = ts()
            body.setdefault('status', 'open')
            body.setdefault('address', '')
            body.setdefault('created', datetime.now().strftime('%Y-%m-%d'))
            body.setdefault('tax_rate', 0.0)
            data.setdefault('pools', []).append(body)
            data.setdefault('layouts', []).append(blank_layout(body['id']))
            save_data(data)
            self.send_json({'ok': True, 'pool': body})

        elif p == '/api/pool/update':
            pool = next((x for x in data.get('pools', []) if x['id'] == body.get('id')), None)
            if pool:
                for k in ('name', 'address', 'status'):
                    if k in body:
                        pool[k] = body[k]
                # Square's application id is a public identifier, not a secret —
                # it only names the app in the deep link. The credentials that
                # actually move money live inside Square Point of Sale on the
                # waiter's phone, and never come near this server.
                if 'square_app_id' in body:
                    pool['square_app_id'] = (body['square_app_id'] or '').strip()
                if 'tax_rate' in body:
                    try:
                        pool['tax_rate'] = max(0.0, min(30.0, float(body['tax_rate'])))
                    except (TypeError, ValueError):
                        pass
                save_data(data)
                self.send_json({'ok': True, 'pool': pool})
            else:
                self.send_json({'ok': False, 'error': 'Not found'}, 404)

        elif p == '/api/pool/delete':
            pid = body.get('id')
            pools = data.get('pools', [])
            if len(pools) <= 1:
                self.send_json({'ok': False, 'error': 'Cannot delete the last pool'}, 400)
            else:
                data['pools'] = [x for x in pools if x['id'] != pid]
                # Cascade-delete everything scoped to that pool
                for key in POOL_SCOPED:
                    data[key] = [it for it in data.get(key, []) if it.get('poolId') != pid]
                # Unassign employees from the removed pool
                for e in data.get('employees', []):
                    if isinstance(e.get('poolIds'), list):
                        e['poolIds'] = [x for x in e['poolIds'] if x != pid]
                save_data(data)
                self.send_json({'ok': True})

        elif p == '/api/employee/set-password':
            emp_id = str(body.get('empId', ''))
            emp = next((e for e in data['employees'] if str(e['id']) == emp_id), None)
            if emp:
                if body.get('password'):
                    emp['password'] = hash_password(body['password'])
                elif is_last_way_in(data, emp['id']):
                    self.send_json({'ok': False, 'error': LAST_WAY_IN}, 400); return
                elif 'password' in emp:
                    del emp['password']
                save_data(data)
                self.send_json({'ok': True})
            else:
                self.send_json({'ok': False, 'error': 'Not found'}, 404)

        elif p == '/api/auth':
            emp_id = str(body.get('empId', ''))
            password = body.get('password', '')

            # Works before anyone has a password — the way into a fresh public
            # deploy. Set ADMIN_PASSWORD in the environment to enable it.
            if ADMIN_PASSWORD and emp_id == 'admin':
                if hmac.compare_digest(password, ADMIN_PASSWORD):
                    self.send_json({'ok': True, 'role': 'Owner', 'name': 'Administrator'},
                                   session='admin')
                else:
                    self.send_json({'ok': False, 'error': 'Incorrect password'}, 401)
                return

            emp = next((e for e in data['employees'] if str(e['id']) == emp_id), None)
            if not emp:
                self.send_json({'ok': False, 'error': 'Employee not found'}, 404)
                return

            # Locked-out deploy: let the owner claim an account with the code
            # printed in the server log. Only available while nobody at all has
            # a password, so it shuts itself the instant the first one is set.
            if body.get('claim') and nobody_can_sign_in(data):
                if hmac.compare_digest(str(body.get('claim')).strip().upper(), claim_code()):
                    if not password:
                        self.send_json({'ok': False, 'error': 'Choose a password.'}, 400); return
                    emp['password'] = hash_password(password)
                    save_data(data)
                    self.send_json({'ok': True, 'role': emp.get('role', ''), 'name': emp.get('name', ''),
                                    'claimed': True}, session=str(emp['id']))
                else:
                    self.send_json({'ok': False, 'error': 'That code does not match the one in the server log.'}, 401)
                return

            stored = emp.get('password')
            if not stored:
                # On the LAN this is the long-standing convenience: pick your
                # name and you're in. Once the app is on the public internet a
                # blank password is not a credential, so it's refused there.
                if IS_PUBLIC and nobody_can_sign_in(data):
                    # The startup banner only helps if the lockout existed at
                    # boot. Printing here too means the code is in the log the
                    # moment somebody stands at the door — no restart needed.
                    print(f'\n  Sign-in is locked (no account has a password).'
                          f'\n  CLAIM CODE:  {claim_code()}\n', flush=True)
                    # Nobody can let anyone in, so point at the way out rather
                    # than repeating advice that cannot be followed.
                    self.send_json({'ok': False, 'needs_claim': True, 'error':
                        'Nobody on this club has a password yet, so there is no manager who can set one. '
                        'Open your hosting dashboard\'s log — the server prints a one-time claim code at '
                        'startup — then enter it here to set your own password.'}, 403)
                    return
                if IS_PUBLIC:
                    self.send_json({'ok': False, 'needs_password': True,
                                    'error': 'A manager must set your password before you can sign in.'}, 403)
                else:
                    self.send_json({'ok': True, 'role': emp.get('role', ''), 'name': emp.get('name', '')},
                                   session=emp_id)
                return

            if verify_password(password, stored):
                # Quietly upgrade the old plaintext entries as people sign in.
                if is_legacy_password(stored):
                    emp['password'] = hash_password(password)
                    save_data(data)
                self.send_json({'ok': True, 'role': emp.get('role', ''), 'name': emp.get('name', '')},
                               session=emp_id)
            else:
                self.send_json({'ok': False, 'error': 'Incorrect password'}, 401)

        elif p == '/api/logout':
            self.send_json({'ok': True}, end_session=True)

        elif p == '/api/shift':
            body['id'] = ts()
            data['shifts'].append(body)
            # Create notification for the scheduled employee
            emp_id = str(body.get('empId', ''))
            shift_date = body.get('date', '')
            shift_start = body.get('start', '')
            shift_end = body.get('end', '')
            shift_role = body.get('role', '')
            if emp_id:
                def _fmt(t):
                    if not t: return ''
                    try:
                        h, m = int(t[:2]), int(t[3:5])
                        return f"{h%12 or 12}:{m:02d} {'AM' if h<12 else 'PM'}"
                    except Exception:
                        return t
                try:
                    from datetime import datetime as _dt
                    date_lbl = _dt.strptime(shift_date, '%Y-%m-%d').strftime('%a %b %-d')
                except Exception:
                    date_lbl = shift_date
                notif = {
                    'id': ts() + 1,
                    'empId': emp_id,
                    'poolId': body.get('poolId'),
                    'title': 'New Shift Added',
                    'message': f"You've been scheduled: {date_lbl}, {_fmt(shift_start)} – {_fmt(shift_end)} ({shift_role})",
                    'read': False,
                    'ts': datetime.now().strftime('%Y-%m-%d %H:%M')
                }
                data.setdefault('notifications', []).insert(0, notif)
            save_data(data)
            self.send_json({'ok': True, 'shift': body})

        elif p == '/api/shifts/bulk':
            # Create many shifts at once (one person, multiple days), with a single
            # summary notification instead of one per shift.
            shifts = body.get('shifts', [])
            if not shifts:
                self.send_json({'ok': False, 'error': 'No shifts provided'}, 400)
            else:
                base = ts()
                created = []
                for i, s in enumerate(shifts):
                    s['id'] = base + i
                    data['shifts'].append(s)
                    created.append(s)
                emp_id = str(created[0].get('empId', ''))
                if emp_id:
                    def _fmtd(ds):
                        try:
                            return datetime.strptime(ds, '%Y-%m-%d').strftime('%b %-d')
                        except Exception:
                            return ds
                    dates = sorted(s.get('date', '') for s in created)
                    n = len(created)
                    span = _fmtd(dates[0]) if n == 1 else f"{_fmtd(dates[0])} – {_fmtd(dates[-1])}"
                    data.setdefault('notifications', []).insert(0, {
                        'id': base + len(created) + 1,
                        'empId': emp_id, 'poolId': created[0].get('poolId'),
                        'title': 'New Shifts Scheduled',
                        'message': f"You've been scheduled for {n} shift{'s' if n != 1 else ''} ({span}).",
                        'read': False, 'ts': datetime.now().strftime('%Y-%m-%d %H:%M'),
                    })
                save_data(data)
                self.send_json({'ok': True, 'count': len(created)})

        elif p == '/api/shift/delete':
            data['shifts'] = [s for s in data['shifts'] if s['id'] != body['id']]
            save_data(data)
            self.send_json({'ok': True})

        elif p == '/api/punch':
            # Legacy toggle endpoint (used by manager dashboard)
            emp_id = str(body['empId'])
            today_str = datetime.now().strftime('%Y-%m-%d')
            now_time = datetime.now().strftime('%H:%M')
            open_p = next((x for x in data['punches']
                           if str(x['empId']) == emp_id and x['date'] == today_str and not x.get('out')), None)
            if open_p:
                open_p['out'] = now_time
                a = datetime.strptime(open_p['date'] + 'T' + open_p['in'], '%Y-%m-%dT%H:%M')
                b = datetime.strptime(open_p['date'] + 'T' + open_p['out'], '%Y-%m-%dT%H:%M')
                open_p['hours'] = round((b - a).seconds / 3600, 2)
                save_data(data)
                self.send_json({'action': 'out', 'punch': open_p})
            else:
                punch = {'id': ts(), 'empId': emp_id, 'empName': body.get('empName', ''),
                         'poolId': body.get('poolId'),
                         'date': today_str, 'in': now_time, 'out': None, 'hours': None}
                data['punches'].append(punch)
                save_data(data)
                self.send_json({'action': 'in', 'punch': punch})

        elif p == '/api/punch/in':
            emp_id = str(body['empId'])
            today_str = datetime.now().strftime('%Y-%m-%d')
            now_time = datetime.now().strftime('%H:%M')
            already = next((x for x in data['punches']
                            if str(x['empId']) == emp_id and x['date'] == today_str and not x.get('out')), None)
            if already:
                self.send_json({'error': 'Already clocked in', 'punch': already})
            else:
                punch = {
                    'id': ts(), 'empId': emp_id, 'empName': body.get('empName', ''),
                    'poolId': body.get('poolId'),
                    'date': today_str, 'in': now_time, 'out': None, 'hours': None,
                    'checkin_answers': body.get('answers', {}),
                    'checkin_flags': body.get('flags', [])
                }
                data['punches'].append(punch)
                save_data(data)
                self.send_json({'action': 'in', 'punch': punch})

        elif p == '/api/punch/out':
            emp_id = str(body['empId'])
            today_str = datetime.now().strftime('%Y-%m-%d')
            now_time = datetime.now().strftime('%H:%M')
            open_p = next((x for x in data['punches']
                           if str(x['empId']) == emp_id and x['date'] == today_str and not x.get('out')), None)
            if not open_p:
                self.send_json({'error': 'Not clocked in'})
            else:
                open_p['out'] = now_time
                a = datetime.strptime(open_p['date'] + 'T' + open_p['in'], '%Y-%m-%dT%H:%M')
                b = datetime.strptime(open_p['date'] + 'T' + open_p['out'], '%Y-%m-%dT%H:%M')
                open_p['hours'] = round((b - a).seconds / 3600, 2)
                open_p['checkout_answers'] = body.get('answers', {})
                open_p['checkout_photo'] = body.get('photo', None)
                open_p['checkout_flags'] = body.get('flags', [])
                save_data(data)
                self.send_json({'action': 'out', 'punch': open_p})

        elif p == '/api/announcement':
            body['id'] = ts()
            body['posted'] = datetime.now().strftime('%Y-%m-%d %H:%M')
            data.setdefault('announcements', []).insert(0, body)
            save_data(data)
            self.send_json({'ok': True, 'announcement': body})

        elif p == '/api/announcement/delete':
            data['announcements'] = [a for a in data.get('announcements',[]) if a['id'] != body['id']]
            save_data(data)
            self.send_json({'ok': True})

        elif p == '/api/resource':
            body['id'] = ts()
            data.setdefault('resources', []).append(body)
            save_data(data)
            self.send_json({'ok': True, 'resource': body})

        elif p == '/api/resource/delete':
            data['resources'] = [r for r in data.get('resources',[]) if r['id'] != body['id']]
            save_data(data)
            self.send_json({'ok': True})

        elif p == '/api/pool_status':
            # Per-pool status; falls back to the global field if no pool given
            pid = body.get('poolId')
            pool = next((x for x in data.get('pools', []) if x['id'] == pid), None)
            if pool:
                pool['status'] = body.get('status', 'open')
            else:
                data['pool_status'] = body.get('status', 'open')
            save_data(data)
            self.send_json({'ok': True})

        elif p == '/api/shift-request':
            body['id'] = ts()
            body['submitted'] = datetime.now().strftime('%Y-%m-%d %H:%M')
            body['status'] = 'pending'
            data.setdefault('shift_requests', []).insert(0, body)
            save_data(data)
            self.send_json({'ok': True, 'request': body})

        elif p == '/api/shift-request/update':
            req_id = body.get('id')
            req = next((r for r in data.get('shift_requests', []) if r['id'] == req_id), None)
            if req:
                new_status = body.get('status', req['status'])
                req['status'] = new_status
                # Notify the employee when a request is approved or denied
                emp_id = str(req.get('empId', ''))
                if emp_id and new_status in ('approved', 'denied'):
                    req_type = req.get('type', 'shift')
                    req_date = req.get('date', '')
                    try:
                        date_lbl = datetime.strptime(req_date, '%Y-%m-%d').strftime('%a %b %-d')
                    except Exception:
                        date_lbl = req_date
                    if new_status == 'approved':
                        title = 'Shift Request Approved' if req_type == 'shift' else 'Day Off Approved'
                        msg   = f"Your shift request for {date_lbl} has been approved." if req_type == 'shift' else f"Your day off request for {date_lbl} was approved."
                    else:
                        title = 'Shift Request Denied' if req_type == 'shift' else 'Day Off Denied'
                        msg   = f"Your shift request for {date_lbl} was not approved." if req_type == 'shift' else f"Your day off request for {date_lbl} was not approved."
                    notif = {
                        'id': int(datetime.now().timestamp() * 1000) + 2,
                        'empId': emp_id,
                        'poolId': req.get('poolId'),
                        'title': title,
                        'message': msg,
                        'read': False,
                        'ts': datetime.now().strftime('%Y-%m-%d %H:%M')
                    }
                    data.setdefault('notifications', []).insert(0, notif)
                save_data(data)
                self.send_json({'ok': True})
            else:
                self.send_json({'ok': False, 'error': 'Not found'}, 404)

        elif p == '/api/shift-request/delete':
            data['shift_requests'] = [r for r in data.get('shift_requests', []) if r['id'] != body['id']]
            save_data(data)
            self.send_json({'ok': True})

        elif p == '/api/notification/read':
            emp_id = str(body.get('empId', ''))
            for n in data.get('notifications', []):
                if str(n.get('empId', '')) == emp_id:
                    n['read'] = True
            save_data(data)
            self.send_json({'ok': True})

        elif p == '/api/notification/send':
            # Management → staff. target = 'all' (everyone staffed at the pool) or an employee id
            pool_id = body.get('poolId')
            target = str(body.get('target', 'all'))
            title = (body.get('title') or 'Message from Management').strip()
            message = (body.get('message') or '').strip()
            if not message:
                self.send_json({'ok': False, 'error': 'Message is empty'}, 400)
            else:
                if target == 'all':
                    recipients = [e for e in data.get('employees', [])
                                  if pool_id is None or pool_id in (e.get('poolIds') or [])]
                else:
                    recipients = [e for e in data.get('employees', []) if str(e['id']) == target]
                base = int(datetime.now().timestamp() * 1000)
                stamp = datetime.now().strftime('%Y-%m-%d %H:%M')
                for i, e in enumerate(recipients):
                    data.setdefault('notifications', []).insert(0, {
                        'id': base + i,
                        'empId': str(e['id']),
                        'poolId': pool_id,
                        'title': title,
                        'message': message,
                        'read': False,
                        'ts': stamp,
                        'from_mgmt': True,
                    })
                save_data(data)
                self.send_json({'ok': True, 'sent': len(recipients)})

        elif p == '/api/shift/confirm':
            emp_id = str(body.get('empId', ''))
            shift_id = body.get('shiftId')
            note = body.get('note', '')
            key = f"{emp_id}_{shift_id}"
            data.setdefault('shift_confirmations', {})[key] = {
                'confirmed': True,
                'ts': datetime.now().strftime('%Y-%m-%d %H:%M'),
                'note': note
            }
            save_data(data)
            self.send_json({'ok': True})

        elif p == '/api/break':
            # Only managers and staffers may assign breaks
            assigner = next((e for e in data['employees'] if str(e['id']) == str(body.get('assignedBy', ''))), None)
            if not assigner or assigner.get('role') not in MANAGEMENT_ROLES:
                self.send_json({'ok': False, 'error': 'Only managers and staffers can assign breaks.'}, 403)
            else:
                body['id'] = ts()
                body['assignedByName'] = assigner.get('name', '')
                body.setdefault('status', 'scheduled')
                body.setdefault('startedAt', None)
                body.setdefault('endedAt', None)
                body.setdefault('actualMinutes', None)
                data.setdefault('breaks', []).append(body)
                # Notify the employee
                emp_id = str(body.get('empId', ''))
                if emp_id:
                    def _fmt(t):
                        if not t: return ''
                        try:
                            h, m = int(t[:2]), int(t[3:5])
                            return f"{h%12 or 12}:{m:02d} {'AM' if h<12 else 'PM'}"
                        except Exception:
                            return t
                    dur = body.get('duration', '')
                    when = body.get('start')
                    msg = f"You have a {dur}-minute break" + (f" at {_fmt(when)}" if when else "") + " today."
                    data.setdefault('notifications', []).insert(0, {
                        'id': ts() + 1, 'empId': emp_id, 'poolId': body.get('poolId'),
                        'title': 'Break Scheduled', 'message': msg, 'read': False,
                        'ts': datetime.now().strftime('%Y-%m-%d %H:%M'),
                    })
                save_data(data)
                self.send_json({'ok': True, 'break': body})

        elif p == '/api/break/start':
            br = next((b for b in data.get('breaks', []) if b['id'] == body.get('id')), None)
            if br:
                br['status'] = 'active'
                br['startedAt'] = datetime.now().strftime('%H:%M')
                save_data(data)
                self.send_json({'ok': True, 'break': br})
            else:
                self.send_json({'ok': False, 'error': 'Not found'}, 404)

        elif p == '/api/break/end':
            br = next((b for b in data.get('breaks', []) if b['id'] == body.get('id')), None)
            if br:
                br['status'] = 'completed'
                br['endedAt'] = datetime.now().strftime('%H:%M')
                if br.get('startedAt'):
                    try:
                        a = datetime.strptime(br['startedAt'], '%H:%M')
                        z = datetime.strptime(br['endedAt'], '%H:%M')
                        br['actualMinutes'] = max(0, round((z - a).seconds / 60))
                    except Exception:
                        pass
                save_data(data)
                self.send_json({'ok': True, 'break': br})
            else:
                self.send_json({'ok': False, 'error': 'Not found'}, 404)

        elif p == '/api/break/delete':
            data['breaks'] = [b for b in data.get('breaks', []) if b['id'] != body['id']]
            save_data(data)
            self.send_json({'ok': True})

        # ── Menu ────────────────────────────────────────────────────────────
        elif p == '/api/menu':
            body['id'] = ts()
            body['name'] = (body.get('name') or '').strip()
            if not body['name']:
                self.send_json({'ok': False, 'error': 'Item needs a name'}, 400); return
            body['price'] = to_cents(body.get('price'))
            body.setdefault('category', 'General')
            body.setdefault('emoji', '')
            body.setdefault('desc', '')
            body.setdefault('taxable', True)
            body.setdefault('active', True)
            body['station'] = station_of(body)
            body['alcohol'] = bool(body.get('alcohol'))
            body['noOrder'] = bool(body.get('noOrder'))
            body.pop('options', None)           # only the printed drinks come with choices
            body['recipe'] = clean_recipe(data, body.get('poolId'), body.get('recipe'))
            data.setdefault('menu', []).append(body)
            save_data(data)
            self.send_json({'ok': True, 'item': body})

        elif p == '/api/menu/update':
            item = next((m for m in data.get('menu', []) if m['id'] == body.get('id')), None)
            if not item:
                self.send_json({'ok': False, 'error': 'Not found'}, 404); return
            for k in ('name', 'category', 'emoji', 'desc'):
                if k in body:
                    item[k] = (body[k] or '').strip()
            if 'price' in body:
                item['price'] = to_cents(body['price'])
            for k in ('taxable', 'active', 'alcohol', 'noOrder'):
                if k in body:
                    item[k] = bool(body[k])
            if 'station' in body:
                item['station'] = station_of(body)
            if 'recipe' in body:
                item['recipe'] = clean_recipe(data, item.get('poolId'), body['recipe'])
            save_data(data)
            self.send_json({'ok': True, 'item': item})

        elif p == '/api/menu/sold-out':
            # A switch for whoever sells the item. It stays put until somebody turns it back.
            item = next((m for m in data.get('menu', []) if m['id'] == body.get('id')), None)
            if not item:
                self.send_json({'ok': False, 'error': 'That item is no longer on the menu. Refresh the page.'}, 404); return
            u = self.current_user() or {}
            if u and u.get('role') not in MANAGEMENT_ROLES and str(item.get('poolId')) not in {str(x) for x in u.get('poolIds') or []}:
                self.send_json({'ok': False, 'error': 'Choose a pool you are staffed at.'}, 403); return
            if u and station_of(item) == 'bar' and u.get('role') not in BAR_ROLES:
                self.send_json({'ok': False, 'error': 'Only the bar team can change bar drinks.'}, 403); return
            on, now = body.get('on') is True, datetime.now().strftime('%Y-%m-%d %H:%M')
            if on != bool(item.get('sold_out')):
                item['sold_out'] = {'by': u.get('name', ''), 'ts': now} if on else None
                data.setdefault('inventory_log', []).insert(0, {'id': ts(), 'poolId': item.get('poolId'), 'invId': None,
                    'name': item['name'], 'unit': '', 'delta': 0, 'qty': 0, 'reason': 'soldout' if on else 'backon',
                    'by': u.get('name', ''), 'note': '', 'ts': now})
                save_data(data)
            self.send_json({'ok': True, 'item': item})

        elif p == '/api/menu/delete':
            data['menu'] = [m for m in data.get('menu', []) if m['id'] != body['id']]
            save_data(data)
            self.send_json({'ok': True})

        elif p == '/api/menu/bulk':
            # Seed a starter menu in one shot (used by the "load starter menu" button)
            pool_id = body.get('poolId')
            base = ts()
            added = []
            for i, it in enumerate(body.get('items', [])):
                name = (it.get('name') or '').strip()
                if not name:
                    continue
                added.append({
                    'id': base + i, 'poolId': pool_id, 'name': name,
                    'price': to_cents(it.get('price')), 'category': it.get('category') or 'General',
                    'emoji': it.get('emoji', ''), 'desc': it.get('desc', ''),
                    'taxable': bool(it.get('taxable', True)), 'active': True,
                    'station': station_of(it), 'alcohol': bool(it.get('alcohol')),
                    'noOrder': bool(it.get('noOrder')), 'recipe': [],
                })
            data.setdefault('menu', []).extend(added)
            save_data(data)
            self.send_json({'ok': True, 'count': len(added)})

        # ── Bar stock ───────────────────────────────────────────────────────
        elif p == '/api/inventory':
            name = (body.get('name') or '').strip()[:60]
            low, cost = to_amount(body.get('low') or 0), to_cents(body.get('cost'))
            if not name:
                self.send_json({'ok': False, 'error': 'Give it a name.'}, 400); return
            if low is None or low < 0:
                self.send_json({'ok': False, 'error': 'The low-stock number is not a number.'}, 400); return
            fields = {'name': name, 'unit': (body.get('unit') or 'each').strip()[:20],
                      'low': low, 'cost': cost}
            if 'category' in body:
                fields['category'] = str(body['category'] or '').strip()[:30]
            if 'size' in body:
                size = to_amount(body['size'] or 0)
                if size is None or size and not 20 <= size <= 20000:
                    self.send_json({'ok': False, 'error': 'The bottle size should be in ml, such as 750.'}, 400); return
                fields['size'] = int(size) or None
            item = next((i for i in data['inventory'] if i['id'] == body.get('id')), None)
            if item:
                item.update(fields)          # the count only ever moves through /adjust
            else:
                qty = to_amount(body.get('qty') or 0)
                if qty is None or qty < 0:
                    self.send_json({'ok': False, 'error': 'How many are there? That is not a number.'}, 400); return
                if not any(x['id'] == body.get('poolId') for x in data['pools']):
                    self.send_json({'ok': False, 'error': 'Unknown pool'}, 400); return
                item = {'id': max([ts()] + [i['id'] + 1 for i in data['inventory']]),
                        'poolId': body['poolId'], 'qty': 0, **fields}
                data['inventory'].append(item)
                if qty:
                    move_stock(data, item, qty, 'count', (self.current_user() or {}).get('name', ''), 'Starting count')
            save_data(data)
            self.send_json({'ok': True, 'item': item})

        elif p == '/api/inventory/adjust':
            item = next((i for i in data['inventory'] if i['id'] == body.get('id')), None)
            amount, mode = to_amount(body.get('amount')), body.get('mode')
            if not item:
                self.send_json({'ok': False, 'error': 'That stock item is gone. Refresh the page.'}, 404); return
            if amount is None or amount < 0 or mode not in ('receive', 'waste', 'count') or (mode != 'count' and not amount):
                self.send_json({'ok': False, 'error': 'Enter a number.'}, 400); return
            delta = {'receive': amount, 'waste': -amount, 'count': amount - item.get('qty', 0)}[mode]
            move_stock(data, item, delta, mode, (self.current_user() or {}).get('name', ''),
                       (body.get('note') or '').strip()[:120])
            save_data(data)
            self.send_json({'ok': True, 'item': item})

        elif p == '/api/inventory/scan':
            pool = next((x for x in data['pools'] if x['id'] == body.get('poolId')), None)
            if not pool:
                self.send_json({'ok': False, 'error': 'Unknown pool'}, 404); return
            photos = []
            for x in (body.get('photos') if isinstance(body.get('photos'), list) else []):
                raw = str(x or '').split(',')[-1]
                try:
                    img = base64.b64decode(raw, validate=True)
                except ValueError:
                    img = b''
                if not img.startswith(b'\xff\xd8\xff') or len(img) > 4 * 1024 * 1024:
                    self.send_json({'ok': False, 'error': 'That picture could not be used. Try another one.'}, 400); return
                photos.append(raw)
            if not photos or len(photos) > SCAN_PHOTOS:
                self.send_json({'ok': False, 'error': f'Use 1 to {SCAN_PHOTOS} photos in one scan.'}, 400); return
            if not cabinet.ready():
                self.send_json({'ok': False, 'setup': True, 'error': "Photo reading isn't switched on yet. A manager needs to add the key first."}, 503); return
            now = time.time()
            SCAN_TIMES[:] = [t for t in SCAN_TIMES if now - t < 86400]
            if len(SCAN_TIMES) >= SCANS_A_DAY:
                self.send_json({'ok': False, 'error': 'That is a lot of scans for one day. Try again tomorrow, or count by hand.'}, 429); return
            SCAN_TIMES.append(now)
            for k in [k for k, j in SCAN_JOBS.items() if now - j['at'] > 3600]:
                del SCAN_JOBS[k]
            job = secrets.token_hex(12)
            SCAN_JOBS[job] = {'state': 'reading', 'at': now}
            # Reading takes a while and this handler holds the data lock, so it
            # happens on its own thread while the rest of the club carries on.
            threading.Thread(target=run_scan, daemon=True, args=(
                job, pool['id'], photos, (self.current_user() or {}).get('name', ''), body.get('scanId'))).start()
            self.send_json({'ok': True, 'job': job})

        elif p in ('/api/inventory/scan/fix', '/api/inventory/scan/undo'):
            scan = next((x for x in data.get('stock_scans', []) if x['id'] == body.get('scanId')), None)
            if not scan:
                self.send_json({'ok': False, 'error': 'That scan is gone. Change it in the stock list.'}, 404); return
            by = (self.current_user() or {}).get('name', '')
            if p.endswith('/undo'):
                undo_scan(data, scan, by)
                save_data(data)
                self.send_json({'ok': True}); return
            row = next((r for r in scan['rows'] if r['invId'] == body.get('invId')), None)
            item = row and next((i for i in data['inventory'] if i['id'] == row['invId']), None)
            if not item:
                self.send_json({'ok': False, 'error': 'That bottle is no longer in stock.'}, 404); return
            if body.get('remove') is True:
                drop_scan_row(data, scan, row, by)
            else:
                if 'name' in body:
                    name = ' '.join(str(body['name']).split())[:60]
                    if not name:
                        self.send_json({'ok': False, 'error': 'Give it a name.'}, 400); return
                    item['name'] = name
                if 'qty' in body:
                    qty = to_amount(body['qty'])
                    if qty is None or qty < 0:
                        self.send_json({'ok': False, 'error': 'Enter a number.'}, 400); return
                    move_stock(data, item, qty - item['qty'], 'count', by, 'Corrected after a photo scan')
                    row['after'] = item['qty']
                row['fixed'], row['sure'] = True, True
            save_data(data)
            self.send_json({'ok': True, 'scan': scan_view(data, scan)})

        elif p == '/api/inventory/barcode':
            code, pid = barcode.tidy(body.get('code')), body.get('poolId')
            each, cases = body.get('each'), body.get('cases')
            if not code or not any(x['id'] == pid for x in data['pools']):
                self.send_json({'ok': False, 'error': 'Scan the barcode again.'}, 400); return
            if type(each) is not int or type(cases) is not int or not 1 <= each <= 500 or not 1 <= cases <= 100:
                self.send_json({'ok': False, 'error': 'Use whole numbers, up to 500 in a case and 100 cases at a time.'}, 400); return
            u = self.current_user() or {}
            item = next((i for i in data['inventory'] if i['id'] == body.get('invId') and i.get('poolId') == pid), None)
            if body.get('invId') and not item:
                self.send_json({'ok': False, 'error': 'That stock item is gone. Scan it again.'}, 404); return
            if not item:
                name = ' '.join(str(body.get('name') or '').split())[:60]
                if not name:
                    self.send_json({'ok': False, 'error': 'Give it a name.'}, 400); return
                item = next((i for i in data['inventory'] if i.get('poolId') == pid and i['name'].lower() == name.lower()), None)
            if not item:
                item = {'id': max([ts()] + [i['id'] + 1 for i in data['inventory']]), 'poolId': pid, 'qty': 0, 'name': name,
                        'unit': body['unit'] if body.get('unit') in ('can', 'bottle', 'carton', 'each') else 'can',
                        'category': body['kind'] if body.get('kind') in cabinet.KINDS else 'Mixer', 'low': 0, 'cost': 0}
                data['inventory'].append(item)
            for i in data['inventory']:                # one barcode means one thing
                if i.get('poolId') == pid and i is not item:
                    (i.get('codes') or {}).pop(code, None)
            item.setdefault('codes', {})[code] = each
            # Selling it lowers the count, once a manager says which menu item it is.
            sold = next((m for m in data['menu'] if m['id'] == body.get('menuId') and m.get('poolId') == pid and not m.get('recipe')), None)
            if sold and (not u or u.get('role') in MANAGEMENT_ROLES):
                sold['recipe'] = [{'invId': item['id'], 'amount': 1}]
            move_stock(data, item, each * cases, 'receive', u.get('name', ''), 'Barcode scanned')
            save_data(data)
            self.send_json({'ok': True, 'item': item, 'added': each * cases})

        elif p == '/api/inventory/delete':
            data['inventory'] = [i for i in data['inventory'] if i['id'] != body.get('id')]
            for m in data['menu']:
                if m.get('recipe'):
                    m['recipe'] = [x for x in m['recipe'] if 'pour' in x or x['invId'] != body.get('id')]
            save_data(data)
            self.send_json({'ok': True})

        elif p == '/api/bar/open':
            pool = next((x for x in data['pools'] if x['id'] == body.get('poolId')), None)
            if not pool:
                self.send_json({'ok': False, 'error': 'Unknown pool'}, 404); return
            pool['bar_open'] = bool(body.get('open'))
            save_data(data)
            self.send_json({'ok': True, 'bar_open': pool['bar_open']})

        elif p == '/api/stock/override':
            # Anyone who works the bar: whoever is holding the bottle knows best.
            pool, u = next((x for x in data['pools'] if x['id'] == body.get('poolId')), None), self.current_user() or {}
            if not pool or (u and u.get('role') not in MANAGEMENT_ROLES and str(pool['id']) not in {str(x) for x in u.get('poolIds') or []}):
                self.send_json({'ok': False, 'error': 'Choose a pool you are staffed at.'}, 403); return
            key = str(body.get('key') or '')
            item = next((i for i in data['inventory'] if str(i['id']) == key and i.get('poolId') == pool['id']), None)
            if key not in drinks.POURS and not item:
                self.send_json({'ok': False, 'error': 'That is no longer in stock. Refresh the page.'}, 404); return
            marks, on, now = pool.setdefault('in_stock', {}), body.get('on') is True, datetime.now()
            if on != (key in marks):
                name = item['name'] if item else key
                if on:
                    marks[key] = {'name': name, 'by': u.get('name', ''), 'ts': now.strftime('%Y-%m-%d %H:%M')}
                else:
                    del marks[key]
                data.setdefault('inventory_log', []).insert(0, {'id': ts(), 'poolId': pool['id'], 'invId': item and item['id'],
                    'name': name, 'unit': '', 'delta': 0, 'qty': 0, 'reason': 'marked' if on else 'unmarked',
                    'by': u.get('name', ''), 'note': '', 'ts': now.strftime('%Y-%m-%d %H:%M')})
                save_data(data)
            self.send_json({'ok': True, 'in_stock': marks})

        elif p == '/api/bar/follow-stock':
            pool = next((x for x in data['pools'] if x['id'] == body.get('poolId')), None)
            if not pool:
                self.send_json({'ok': False, 'error': 'Unknown pool'}, 404); return
            pool['stock_menu'] = bool(body.get('on'))
            save_data(data)
            self.send_json({'ok': True, 'stock_menu': pool['stock_menu']})

        elif p == '/api/food/open':
            pool = next((x for x in data['pools'] if x['id'] == body.get('poolId')), None)
            if not pool:
                self.send_json({'ok': False, 'error': 'Unknown pool'}, 404); return
            pool['food_open'] = bool(body.get('open'))
            save_data(data)
            self.send_json({'ok': True, 'food_open': pool['food_open'],
                            'food': [m['name'] for m in data.get('menu', []) if m.get('poolId') == pool['id']
                                     and m.get('active') is not False and is_food(m)]})

        # ── Deck layout ─────────────────────────────────────────────────────
        elif p == '/api/layout':
            pool_id = body.get('poolId')
            if pool_id is None:
                self.send_json({'ok': False, 'error': 'Missing poolId'}, 400); return
            layouts = data.setdefault('layouts', [])
            layout = next((l for l in layouts if l.get('poolId') == pool_id), None)
            if not layout:
                layout = blank_layout(pool_id)
                layouts.append(layout)
            seats = []
            for s in body.get('seats', []):
                stype = s.get('type', 'lounger')
                seats.append({
                    'id': s.get('id') or ts() + len(seats),
                    'label': (s.get('label') or '').strip(),
                    'type': stype,
                    'x': clamp_num(s.get('x'), 0, layout.get('w', 1000)),
                    'y': clamp_num(s.get('y'), 0, layout.get('h', 700)),
                    'rot': clamp_num(s.get('rot'), 0, 359),
                    'cap': max(1, int(s.get('cap') or 1)),
                    'bookable': bool(s.get('bookable', stype in BOOKABLE_TYPES)),
                })
            zones = []
            for z in body.get('zones', []):
                zones.append({
                    'id': z.get('id') or ts() + 500 + len(zones),
                    'name': (z.get('name') or '').strip(),
                    'x': clamp_num(z.get('x'), 0, layout.get('w', 1000)),
                    'y': clamp_num(z.get('y'), 0, layout.get('h', 700)),
                    'w': clamp_num(z.get('w'), 20, layout.get('w', 1000)),
                    'h': clamp_num(z.get('h'), 20, layout.get('h', 700)),
                    'color': z.get('color') or '#38bdf8',
                    'shape': z.get('shape') or 'rect',
                })
            layout['seats'] = seats
            layout['zones'] = zones
            save_data(data)
            self.send_json({'ok': True, 'layout': layout})

        # ── Chair reservations ──────────────────────────────────────────────
        elif p == '/api/guest/signin':
            # A guest signing in to see their own pass. Deliberately not a
            # password: a household will not remember one, and there is nothing
            # here worth protecting with one — the pass itself is the credential
            # and this only hands back the one already posted to them.
            #
            # Matching needs both the phone and the surname so a wrong number
            # typed by a stranger cannot walk into someone else's pass, and the
            # refusal is identical either way so it can't be used to probe which
            # numbers belong to members.
            phone = phone_digits(body.get('phone'))
            if not phone or not name_words(body.get('surname')):
                self.send_json({'ok': False, 'error': 'Enter the phone number and surname on your membership.'}, 400); return
            hit = find_pass(data, phone, body.get('surname'))
            if not hit:
                self.send_json({'ok': False, 'error': "We couldn't match that. Check with the front desk — they can send your pass again."}, 404); return
            self.send_json({'ok': True, 'code': hit['code'], 'name': hit['name']})

        elif p == '/api/guest/reservation':
            # Customers can reserve chairs without an account. Keep this write
            # narrow: a named party, a real pool and published chairs only.
            phone = phone_digits(body.get('phone'))
            guest_name = short_text(body.get('guestName'), 60)
            email = short_text(body.get('email'), 254).strip().lower()
            sms_opt_in = body.get('smsOptIn') is True
            pool_id = _int_or_none(body.get('poolId'))
            date_str = body.get('date') or ''
            start, end = body.get('start') or '', body.get('end') or ''
            try: party = int(body.get('party') or 1)
            except (TypeError, ValueError): party = 0
            if not guest_name or not phone or not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]{2,}", email):
                self.send_json({'ok': False, 'error': 'Enter your name, a valid email address and a phone number with area code.'}, 400); return
            client_ip = self.client_key('booking')      # the guest, not the host's proxy
            if too_many_bookings(client_ip):
                self.send_json({'ok': False, 'error': 'Too many reservations from this connection in the last hour. Please try again later.'}, 429); return
            if not is_day(date_str) or not is_clock(start) or not is_clock(end) or to_minutes(start) >= to_minutes(end):
                self.send_json({'ok': False, 'error': 'Choose a valid date and time window.'}, 400); return
            day, today = datetime.strptime(date_str, '%Y-%m-%d').date(), datetime.now().date()
            if day < today or day > today + timedelta(days=60):
                self.send_json({'ok': False, 'error': 'Choose a date within the next 60 days.'}, 400); return
            if day == today and to_minutes(start) <= to_minutes(datetime.now().strftime('%H:%M')):
                self.send_json({'ok': False, 'error': 'Choose a start time that is still ahead.'}, 400); return
            if party < 1 or party > 30:
                self.send_json({'ok': False, 'error': 'Party size must be between 1 and 30.'}, 400); return
            pool = next((x for x in data.get('pools', []) if x['id'] == pool_id), None)
            if not pool:
                self.send_json({'ok': False, 'error': 'Unknown pool'}, 404); return
            layout = next((l for l in data.get('layouts', []) if l.get('poolId') == pool_id), None) or {}
            seats_by_id = {str(s['id']): s for s in (layout.get('seats') or [])
                           if s.get('bookable') is not False and s.get('type') in BOOKABLE_TYPES and s.get('label')}
            raw_ids = body.get('seatIds')
            if not isinstance(raw_ids, list) or not raw_ids or len(raw_ids) > 10:
                self.send_json({'ok': False, 'error': 'Choose one or more available chairs.'}, 400); return
            seat_ids = list(dict.fromkeys(str(x) for x in raw_ids))
            if any(x not in seats_by_id for x in seat_ids):
                self.send_json({'ok': False, 'error': 'One of those chairs is no longer available.'}, 409); return
            caps = {'lounger': 1, 'chair': 1, 'daybed': 2, 'table': 4, 'cabana': 6}
            if sum(caps.get(seats_by_id[x].get('type'), 1) for x in seat_ids) < party:
                self.send_json({'ok': False, 'error': 'Choose enough chairs for everyone in your party.'}, 400); return
            clash = reservation_clash(data, pool_id, date_str, seat_ids, start, end)
            if clash:
                self.send_json({'ok': False, 'error': f"{clash.get('seatLabel') or 'A chair'} was just reserved. Refresh availability and try again."}, 409); return
            seats = [seats_by_id[x] for x in seat_ids]
            labels = [str(s.get('label') or '') for s in seats]
            linked = next((x for x in data.get('passes', []) if x.get('active', True)
                           and x.get('poolId') == pool_id and phone_digits(x.get('phone')) == phone
                           and name_words(x.get('name')) == name_words(guest_name)), None)
            if linked:
                linked['email'] = email
                pass_rec = linked
            else:
                pass_rec = {
                    'id': ts(), 'poolId': pool_id, 'code': secrets.token_urlsafe(9),
                    'name': guest_name, 'kind': 'guest', 'memberNo': '', 'party': party,
                    'phone': phone, 'email': email, 'active': True, 'reservationPass': True,
                    'created': datetime.now().strftime('%Y-%m-%d %H:%M'), 'lastScan': None,
                }
                data.setdefault('passes', []).append(pass_rec)
            res = {
                'id': ts(), 'poolId': pool_id, 'seatId': seats[0]['id'],
                'seatIds': [s['id'] for s in seats], 'seatLabel': labels[0], 'seatLabels': labels,
                'guestName': guest_name, 'party': party, 'phone': phone, 'note': '',
                'date': date_str, 'start': start, 'end': end, 'status': 'reserved',
                'empId': '', 'empName': 'Customer booking',
                'created': datetime.now().strftime('%Y-%m-%d %H:%M'), 'checkedInAt': None,
                'checkedOutAt': None, 'source': 'guest', 'passId': pass_rec['id'], 'email': email,
            }
            data.setdefault('reservations', []).insert(0, res)
            note_booking(client_ip)
            save_data(data)
            pass_url = self.base_url() + '/pass?c=' + urllib.parse.quote(pass_rec['code'], safe='')
            email_sent = send_booking_email(email, guest_name, pool.get('name', 'Pool'), date_str,
                                            start, end, labels, party, pass_url)
            sms_sent = send_booking_sms(phone, pool.get('name', 'Pool'), date_str,
                                        start, end, labels, pass_url) if sms_opt_in else False
            self.send_json({'ok': True, 'reservation': {'guestName': guest_name, 'date': date_str,
                            'start': start, 'end': end, 'seatLabels': labels, 'party': party},
                            'passUrl': pass_url, 'emailSent': email_sent, 'smsSent': sms_sent})

        elif p == '/api/guest/pass':
            # A guest making their own pass. Off until a manager turns it on, and
            # it gets nobody in by itself: staff still scan it at the gate.
            pool = next((x for x in data.get('pools', []) if x.get('self_pass')), None)
            if not pool:
                self.send_json({'ok': False, 'error': 'Please ask the front desk for a pass.'}, 403); return
            first, last = short_text(body.get('first'), 40), short_text(body.get('surname'), 40)
            phone = phone_digits(body.get('phone'))
            if not name_words(first) or not name_words(last) or not phone:
                self.send_json({'ok': False, 'error': 'Enter your first name, surname and phone number with area code.'}, 400); return
            # Already have one? Same answer as signing in, so nobody ends up with two.
            # Anyone else's number simply gets a separate pass, which gives nothing away.
            rec = find_pass(data, phone, last)
            if not rec:
                # The whole pool shares one Wi-Fi address, so this is generous.
                key = self.client_key(p)
                if too_many_fails(key, 60):
                    self.send_json({'ok': False, 'error': 'Too many new passes just now. Wait ten minutes, or ask the front desk.'}, 429); return
                note_fail(key)
                rec = {'id': ts(), 'poolId': pool['id'], 'code': secrets.token_urlsafe(9),
                       'name': f'{first} {last}', 'kind': 'guest', 'memberNo': '',
                       'party': max(1, min(12, _int_or_none(body.get('party')) or 1)),
                       'phone': short_text(body.get('phone'), 30), 'active': True, 'selfMade': True,
                       'created': datetime.now().strftime('%Y-%m-%d %H:%M'), 'lastScan': None}
                data.setdefault('passes', []).append(rec)
                save_data(data)
            self.send_json({'ok': True, 'code': rec['code']})

        elif p == '/api/guest/push':
            rec = next((x for x in data.get('passes', []) if x.get('code') == body.get('code') and x.get('active', True)), None)
            end = body.get('endpoint')
            if not rec:
                self.send_json({'ok': False, 'error': 'This pass is not valid.'}, 404); return
            if not webpush.good_endpoint(end):
                self.send_json({'ok': False, 'error': "Notifications don't work in this browser."}, 400); return
            subs = [s for s in data['push_subs'] if s.get('endpoint') != end]
            mine = [s for s in subs if s.get('passId') == rec['id']][-4:]      # five phones to a pass
            data['push_subs'] = [s for s in subs if s.get('passId') != rec['id']] + mine + [
                {'id': ts(), 'poolId': rec.get('poolId'), 'passId': rec['id'], 'endpoint': end, 'notices': []}]
            save_data(data)
            self.send_json({'ok': True})

        elif p == '/api/guest/push/off':
            data['push_subs'] = [s for s in data['push_subs'] if s.get('endpoint') != body.get('endpoint')]
            save_data(data)
            self.send_json({'ok': True})

        elif p == '/api/guest/notices':
            # The address a push service gave the phone is long and secret, so
            # knowing it is proof enough. A repeat ask gets the last message
            # again, because a phone that shows nothing loses the right to ask.
            s = next((s for s in data['push_subs'] if body.get('endpoint') and s.get('endpoint') == body['endpoint']), None)
            if not s:
                self.send_json({'ok': False, 'error': 'Not found'}, 404); return
            every = [n for n in s.get('notices') or [] if time.time() - n['at'] < 12 * 3600]
            fresh = [n for n in every if not n.get('seen')] or every[-1:]
            out = [{k: n[k] for k in ('title', 'text', 'tag', 'url')} for n in fresh]
            for n in every: n['seen'] = True
            s['notices'] = every
            save_data(data)
            self.send_json({'ok': True, 'notices': out})

        elif p == '/api/guest-message':
            title, text = short_text(body.get('title'), 60), short_text(body.get('text'), 180)
            if not title or not text:
                self.send_json({'ok': False, 'error': 'Write a title and a message.'}, 400); return
            to = {x['id'] for x in data['passes'] if x.get('poolId') == body.get('poolId')
                  and (body.get('to') == 'all' or checked_in(data, x))}
            n = tell_guests(data, to, title, text, f'note-{ts()}')
            save_data(data)
            self.send_json({'ok': True, 'phones': n})

        # ── What guests see once they are in ───────────────────────────────
        elif p == '/api/guest/leave':
            rec = next((x for x in data.get('passes', []) if body.get('code') and x.get('code') == body['code']), None)
            if not rec or not rec.get('active', True):
                self.send_json({'ok': False, 'error': 'This pass is not valid.'}, 404); return
            rec['leftAt'] = datetime.now().strftime('%Y-%m-%d %H:%M')
            save_data(data)
            self.send_json({'ok': True})

        elif p == '/api/experience':
            pool = next((x for x in data.get('pools', []) if x['id'] == body.get('poolId')), None)
            if not pool:
                self.send_json({'ok': False, 'error': 'Unknown pool'}, 404); return
            if 'selfPass' in body:
                # One front door, so one pool at a time takes self-made passes.
                for x in data['pools']:
                    x['self_pass'] = x is pool and body['selfPass'] is True
            if type(body.get('visitHours')) is int and body['visitHours'] in VISIT_CHOICES:
                pool['visit_hours'] = body['visitHours']
            if isinstance(body.get('info'), dict):
                i = body['info']
                notes = i.get('notes') if isinstance(i.get('notes'), list) else []
                pool['experience'] = {
                    'about': short_text(i.get('about'), 2000), 'hours': short_text(i.get('hours'), 600),
                    'phone': short_text(i.get('phone'), 40),
                    'notes': [{'title': short_text(n.get('title'), 80), 'text': short_text(n.get('text'), 1000)}
                              for n in notes[:20] if isinstance(n, dict) and short_text(n.get('title'), 80)]}
            save_data(data)
            self.send_json({'ok': True, 'pool': pool})

        elif p == '/api/event':
            title, day = short_text(body.get('title'), 100), body.get('date')
            if not title or not is_day(day):
                self.send_json({'ok': False, 'error': 'An event needs a name and a date.'}, 400); return
            if not any(x['id'] == body.get('poolId') for x in data['pools']):
                self.send_json({'ok': False, 'error': 'Unknown pool'}, 404); return
            rec = next((e for e in data['events'] if e['id'] == body.get('id')), None)
            if not rec:
                rec = {'id': ts()}
                data['events'].append(rec)
            if (rec.get('date'), rec.get('start')) != (day, body.get('start') or ''):
                rec['told'] = False      # moved, so it is worth announcing again
            rec.update(poolId=body['poolId'], title=title, date=day,
                       start=body['start'] if is_clock(body.get('start')) else '',
                       end=body['end'] if is_clock(body.get('end')) else '',
                       place=short_text(body.get('place'), 80), desc=short_text(body.get('desc'), 1000))
            save_data(data)
            self.send_json({'ok': True, 'event': rec})

        elif p == '/api/event/delete':
            data['events'] = [e for e in data['events'] if e['id'] != body.get('id')]
            save_data(data)
            self.send_json({'ok': True})

        elif p == '/api/gallery':
            if not any(x['id'] == body.get('poolId') for x in data['pools']):
                self.send_json({'ok': False, 'error': 'Unknown pool'}, 404); return
            if sum(g.get('poolId') == body['poolId'] for g in data['gallery']) >= 40:
                self.send_json({'ok': False, 'error': 'That is 40 photos. Remove one first.'}, 400); return
            try:
                img = base64.b64decode(str(body.get('data') or '').split(',')[-1], validate=True)
            except ValueError:
                img = b''
            if not img.startswith(b'\xff\xd8\xff') or len(img) > 4 * 1024 * 1024:
                self.send_json({'ok': False, 'error': 'That picture could not be used. Try another one.'}, 400); return
            os.makedirs(GALLERY_DIR, exist_ok=True)
            rec = {'id': ts(), 'poolId': body['poolId'], 'file': secrets.token_hex(12) + '.jpg',
                   'caption': short_text(body.get('caption'), 120)}
            with open(os.path.join(GALLERY_DIR, rec['file']), 'wb') as f:
                f.write(img)
            data['gallery'].append(rec)
            save_data(data)
            self.send_json({'ok': True, 'photo': rec})

        elif p == '/api/gallery/delete':
            rec = next((g for g in data['gallery'] if g['id'] == body.get('id')), None)
            if rec:
                data['gallery'].remove(rec)
                save_data(data)
                if re.fullmatch(r'[0-9a-f]{24}\.jpg', str(rec.get('file'))):
                    try: os.remove(os.path.join(GALLERY_DIR, rec['file']))
                    except OSError: pass
            self.send_json({'ok': True})

        # ── Guest passes (QR at the gate) ──────────────────────────────────
        elif p == '/api/pass':
            # One durable pass per household. The code is the whole credential,
            # so it is long and random rather than a member number someone
            # could guess their way into.
            name = (body.get('name') or '').strip()
            if not name:
                self.send_json({'ok': False, 'error': 'Whose pass is this?'}, 400); return
            phone = (body.get('phone') or '').strip()
            if phone and not phone_digits(phone):
                self.send_json({'ok': False, 'error': 'That phone number is too short. Include the area code.'}, 400); return
            existing = next((x for x in data.get('passes', []) if x['id'] == body.get('id')), None)
            if existing:
                existing['name'] = name
                existing['kind'] = body.get('kind') or existing.get('kind', 'member')
                existing['party'] = max(1, int(body.get('party') or existing.get('party') or 1))
                if 'phone' in body:
                    existing['phone'] = phone
                if 'memberNo' in body:
                    existing['memberNo'] = (body.get('memberNo') or '').strip()
                existing['active'] = bool(body.get('active', existing.get('active', True)))
                save_data(data)
                self.send_json({'ok': True, 'pass': existing}); return
            rec = {
                'id': ts(), 'poolId': body.get('poolId'),
                'code': secrets.token_urlsafe(9),
                'name': name,
                'kind': body.get('kind') or 'member',      # member | guest
                'memberNo': (body.get('memberNo') or '').strip(),
                'party': max(1, int(body.get('party') or 1)),
                'phone': phone,
                'active': True,
                'created': datetime.now().strftime('%Y-%m-%d %H:%M'),
                'lastScan': None,
            }
            data.setdefault('passes', []).append(rec)
            save_data(data)
            self.send_json({'ok': True, 'pass': rec})

        elif p == '/api/backup':
            name = make_backup(force=True)
            self.send_json({'ok': True, 'name': name, 'backups': list_backups()[:20]})

        elif p == '/api/restore':
            # Bring a whole club in from a backup file: how the real staff and
            # menu get from the office computer onto the website, and the way
            # back after a bad day.
            incoming = body.get('data')
            problem = restore_problem(incoming, self.current_user())
            if problem:
                self.send_json({'ok': False, 'error': problem}, 400); return
            make_backup(force=True)      # so a wrong file can itself be undone
            club = default_data()
            club.update({k: v for k, v in incoming.items() if k in club})
            if 'tags' not in incoming:
                # A backup from before tags must not kill the ones on the wall.
                club['tags'] = [t for t in data['tags'] if any(x['id'] == t['poolId'] for x in club['pools'])]
            for k in ('events', 'gallery', 'push_subs'):
                if k not in incoming:
                    club[k] = [x for x in data[k] if any(q['id'] == x['poolId'] for q in club['pools'])]
            for e in club['employees']:
                if is_legacy_password(e.get('password')):
                    e['password'] = hash_password(e['password'])
            # Whoever loads the file keeps their own sign-in and role. An old
            # backup must not demote them or bring back an old password. Their
            # record in the file keeps its id, so past hours stay attached.
            me = self.current_user()
            mine = None
            if me and me['id'] != 'admin':
                name = (me.get('name') or '').strip().lower()
                same = [e for e in club['employees'] if (e.get('name') or '').strip().lower() == name]
                mine = next((e for e in club['employees'] if str(e['id']) == str(me['id'])), None) \
                    or (same[0] if len(same) == 1 else None)
                if mine:
                    mine.update(role=me.get('role'), password=me.get('password'))
                else:
                    mine = dict(me, poolIds=[p['id'] for p in club['pools']])
                    club['employees'].append(mine)
            migrate(club)
            save_data(club)
            self.send_json({'ok': True, 'employees': len(club['employees']),
                            'pools': len(club['pools']), 'menu': len(club['menu'])},
                           session=mine['id'] if mine else None)

        elif p == '/api/pass/delete':
            data['passes'] = [x for x in data.get('passes', []) if x['id'] != body.get('id')]
            data['push_subs'] = [s for s in data['push_subs'] if s.get('passId') != body.get('id')]
            save_data(data)
            self.send_json({'ok': True})

        elif p == '/api/scan':
            # What the staff phone asks the moment a QR is read. Answers the only
            # two questions that matter at the gate: who is this, and do they
            # have a chair yet? A code with no booking is not an error — it is a
            # walk-in, and the answer says so instead of failing.
            code = (body.get('code') or '').strip()
            # Tolerate a full pass URL, since a scanner may hand back the whole thing
            if '/pass' in code and 'c=' in code:
                code = code.split('c=', 1)[1].split('&')[0]
            pool_id = body.get('poolId')
            today_str = datetime.now().strftime('%Y-%m-%d')
            rec = next((x for x in data.get('passes', []) if x.get('code') == code), None)
            if not rec:
                self.send_json({'ok': False, 'error': 'That code is not one of ours.', 'unknown': True}, 404); return
            if not rec.get('active', True):
                self.send_json({'ok': False, 'error': f"{rec['name']}'s pass has been switched off."}, 403); return
            rec['lastScan'] = datetime.now().strftime('%Y-%m-%d %H:%M')
            rec.pop('leftAt', None)
            rec.pop('visitHours', None)
            # Today's booking for this pass, if any
            res = pass_booking(data, rec, pool_id)
            layout = next((l for l in data.get('layouts', []) if l.get('poolId') == pool_id), None)
            taken = {str(seat_id) for r in data.get('reservations', [])
                     if r.get('poolId') == pool_id and r.get('date') == today_str and r.get('status') in ('reserved', 'active')
                     for seat_id in reservation_seat_ids(r)}
            free = [{'id': s['id'], 'label': s.get('label', ''), 'type': s.get('type', '')}
                    for s in ((layout or {}).get('seats') or [])
                    if s.get('type') in BOOKABLE_TYPES and str(s['id']) not in taken]
            save_data(data)
            self.send_json({
                'ok': True, 'pass': rec, 'reservation': res,
                'visitHours': next((x.get('visit_hours', VISIT_HOURS) for x in data['pools'] if x['id'] == rec.get('poolId')), VISIT_HOURS),
                'walkIn': res is None,
                'freeSeats': free,
                'hasSeats': any(s.get('type') in BOOKABLE_TYPES for s in ((layout or {}).get('seats') or [])),
            })

        elif p == '/api/scan/visit':
            # Staff saying how long this one guest is staying.
            rec = next((x for x in data.get('passes', []) if x['id'] == body.get('passId')), None)
            if not rec or type(body.get('hours')) is not int or body['hours'] not in VISIT_CHOICES:
                self.send_json({'ok': False, 'error': 'Pick how long they are staying.'}, 400); return
            rec['visitHours'] = body['hours']
            save_data(data)
            self.send_json({'ok': True})

        elif p == '/api/scan/seat':
            # Mark the chair. Either attaches to the booking they already had or
            # writes the walk-in down as one, so the deck map tells one story.
            pass_id = body.get('passId')
            rec = next((x for x in data.get('passes', []) if x['id'] == pass_id), None)
            if not rec:
                self.send_json({'ok': False, 'error': 'Unknown pass'}, 404); return
            today_str = datetime.now().strftime('%Y-%m-%d')
            seat_id = body.get('seatId')
            res = pass_booking(data, rec, body.get('poolId'))
            now_hm = datetime.now().strftime('%H:%M')
            clash = reservation_clash(data, body.get('poolId'), today_str,
                                      [seat_id] if seat_id is not None else [], now_hm, '',
                                      ignore_id=(res or {}).get('id'))
            # No seat is fine: they are checked in and simply have no chair.
            if clash and seat_id is not None:
                self.send_json({'ok': False, 'error': f"That chair is already {clash.get('guestName') or 'taken'}."}, 409); return
            if res:
                res['passId'] = pass_id
                if seat_id is not None:
                    prior_ids = reservation_seat_ids(res)
                    prior_labels = list(res.get('seatLabels') or ([res.get('seatLabel', '')] if prior_ids else []))
                    if any(str(x) == str(seat_id) for x in prior_ids):
                        pairs = [(x, prior_labels[i] if i < len(prior_labels) else '') for i, x in enumerate(prior_ids)]
                        pairs.sort(key=lambda pair: str(pair[0]) != str(seat_id))
                        res['seatIds'] = [x for x, _ in pairs]
                        res['seatLabels'] = [label for _, label in pairs]
                    else:
                        res['seatIds'] = [seat_id]
                        res['seatLabels'] = [body.get('seatLabel', '')]
                    res['seatId'] = seat_id
                    res['seatLabel'] = body.get('seatLabel', '')
                else:
                    res['seatId'] = None
                    res['seatLabel'] = ''
                    res['seatIds'] = []
                    res['seatLabels'] = []
                res['status'] = 'active'
                res['checkedInAt'] = res.get('checkedInAt') or now_hm
            else:
                res = {
                    'id': ts(), 'poolId': body.get('poolId'), 'passId': pass_id,
                    'seatId': seat_id, 'seatLabel': body.get('seatLabel', ''),
                    'seatIds': [seat_id] if seat_id is not None else [],
                    'seatLabels': [body.get('seatLabel', '')] if seat_id is not None else [],
                    'guestName': rec['name'], 'party': rec.get('party', 1),
                    'phone': rec.get('phone', ''), 'note': 'Walk-in, scanned at the gate',
                    'date': today_str, 'start': now_hm, 'end': '',
                    'status': 'active',
                    'empId': str(body.get('empId', '')), 'empName': body.get('empName', ''),
                    'created': datetime.now().strftime('%Y-%m-%d %H:%M'),
                    'checkedInAt': now_hm, 'checkedOutAt': None,
                    'walkIn': True,
                }
                data.setdefault('reservations', []).insert(0, res)
            save_data(data)
            self.send_json({'ok': True, 'reservation': res})

        elif p == '/api/reservation':
            seat_id = body.get('seatId')
            date_str = body.get('date') or datetime.now().strftime('%Y-%m-%d')
            seat_ids = body.get('seatIds') if isinstance(body.get('seatIds'), list) else [seat_id]
            seat_ids = list(dict.fromkeys(x for x in seat_ids if x is not None))
            if seat_id is not None and all(str(x) != str(seat_id) for x in seat_ids):
                seat_ids.insert(0, seat_id)
            layout = next((l for l in data.get('layouts', []) if l.get('poolId') == body.get('poolId')), None) or {}
            seats_by_id = {str(s['id']): s for s in (layout.get('seats') or [])
                           if s.get('bookable') is not False and s.get('type') in BOOKABLE_TYPES}
            if not seat_ids or any(str(x) not in seats_by_id for x in seat_ids):
                self.send_json({'ok': False, 'error': 'Choose one or more chairs from the deck.'}, 400); return
            clash = reservation_clash(data, body.get('poolId'), date_str, seat_ids,
                                      body.get('start') or datetime.now().strftime('%H:%M'), body.get('end') or '')
            if clash:
                self.send_json({'ok': False, 'error': f"That chair is already booked for {clash.get('guestName') or 'a guest'} at that time."}, 409)
                return
            labels = [str(seats_by_id[str(x)].get('label') or '') for x in seat_ids]
            res = {
                'id': ts(),
                'poolId': body.get('poolId'),
                'seatId': seat_ids[0], 'seatIds': seat_ids,
                'seatLabel': labels[0] or body.get('seatLabel', ''), 'seatLabels': labels,
                'guestName': (body.get('guestName') or '').strip() or 'Guest',
                'party': max(1, int(body.get('party') or 1)),
                'phone': (body.get('phone') or '').strip(),
                'note': (body.get('note') or '').strip(),
                'date': date_str,
                'start': body.get('start') or datetime.now().strftime('%H:%M'),
                'end': body.get('end') or '',
                'status': 'active' if body.get('seatNow') else 'reserved',
                'empId': str(body.get('empId', '')),
                'empName': body.get('empName', ''),
                'created': datetime.now().strftime('%Y-%m-%d %H:%M'),
                'checkedInAt': datetime.now().strftime('%H:%M') if body.get('seatNow') else None,
                'checkedOutAt': None,
            }
            data.setdefault('reservations', []).insert(0, res)
            save_data(data)
            self.send_json({'ok': True, 'reservation': res})

        elif p == '/api/reservation/update':
            res = next((r for r in data.get('reservations', []) if r['id'] == body.get('id')), None)
            if not res:
                self.send_json({'ok': False, 'error': 'Not found'}, 404); return
            action = body.get('action')
            if action == 'checkin':
                res['status'] = 'active'
                res['checkedInAt'] = datetime.now().strftime('%H:%M')
            elif action == 'checkout':
                linked_guests = [guest for guest in data.get('passes', [])
                                 if guest.get('active', True) and (guest.get('id') == res.get('passId')
                                 or pass_booking(data, guest, res.get('poolId')) is res)]
                res['status'] = 'done'
                res['checkedOutAt'] = datetime.now().strftime('%H:%M')
                left_at = datetime.now().strftime('%Y-%m-%d %H:%M')
                for guest in linked_guests:
                    guest['leftAt'] = left_at
            elif action == 'cancel':
                res['status'] = 'cancelled'
            for k in ('guestName', 'party', 'phone', 'note', 'start', 'end'):
                if k in body:
                    res[k] = body[k]
            if 'party' in body:
                res['party'] = max(1, int(body.get('party') or 1))
            if 'seatIds' in body:
                layout = next((l for l in data.get('layouts', []) if l.get('poolId') == res.get('poolId')), None) or {}
                seats_by_id = {str(s['id']): s for s in (layout.get('seats') or [])
                               if s.get('bookable') is not False and s.get('type') in BOOKABLE_TYPES}
                seat_ids = list(dict.fromkeys(body.get('seatIds') or []))
                if not seat_ids or any(str(x) not in seats_by_id for x in seat_ids):
                    self.send_json({'ok': False, 'error': 'Choose one or more chairs from the deck.'}, 400); return
                clash = reservation_clash(data, res.get('poolId'), res.get('date'), seat_ids,
                                          body.get('start', res.get('start')), body.get('end', res.get('end')),
                                          ignore_id=res.get('id'))
                if clash:
                    self.send_json({'ok': False, 'error': f"That chair is already booked for {clash.get('guestName') or 'a guest'} at that time."}, 409); return
                labels = [str(seats_by_id[str(x)].get('label') or '') for x in seat_ids]
                res.update(seatId=seat_ids[0], seatIds=seat_ids,
                           seatLabel=labels[0], seatLabels=labels)
            save_data(data)
            self.send_json({'ok': True, 'reservation': res})

        elif p == '/api/reservation/delete':
            data['reservations'] = [r for r in data.get('reservations', []) if r['id'] != body['id']]
            save_data(data)
            self.send_json({'ok': True})

        # ── Waitlist ────────────────────────────────────────────────────────
        elif p == '/api/waitlist':
            entry = {
                'id': ts(),
                'poolId': body.get('poolId'),
                'name': (body.get('name') or '').strip() or 'Guest',
                'party': max(1, int(body.get('party') or 1)),
                'phone': (body.get('phone') or '').strip(),
                'note': (body.get('note') or '').strip(),
                'date': body.get('date') or datetime.now().strftime('%Y-%m-%d'),
                'added': datetime.now().strftime('%H:%M'),
                'status': 'waiting',
                'seatedSeatId': None,
            }
            data.setdefault('waitlist', []).append(entry)
            save_data(data)
            self.send_json({'ok': True, 'entry': entry})

        elif p == '/api/waitlist/update':
            entry = next((w for w in data.get('waitlist', []) if w['id'] == body.get('id')), None)
            if not entry:
                self.send_json({'ok': False, 'error': 'Not found'}, 404); return
            action = body.get('action')
            if action == 'seat':
                # Seating a waiting party creates their reservation in the same write
                seat_id = body.get('seatId')
                date_str = entry['date']
                clash = next((r for r in data.get('reservations', [])
                              if r.get('seatId') == seat_id and r.get('date') == date_str
                              and r.get('status') in ('reserved', 'active')), None)
                if clash:
                    self.send_json({'ok': False, 'error': 'That chair is already taken.'}, 409); return
                res = {
                    'id': ts(), 'poolId': entry['poolId'], 'seatId': seat_id,
                    'seatLabel': body.get('seatLabel', ''), 'guestName': entry['name'],
                    'party': entry['party'], 'phone': entry.get('phone', ''), 'note': entry.get('note', ''),
                    'date': date_str, 'start': datetime.now().strftime('%H:%M'), 'end': body.get('end') or '',
                    'status': 'active', 'empId': str(body.get('empId', '')), 'empName': body.get('empName', ''),
                    'created': datetime.now().strftime('%Y-%m-%d %H:%M'),
                    'checkedInAt': datetime.now().strftime('%H:%M'), 'checkedOutAt': None,
                }
                data.setdefault('reservations', []).insert(0, res)
                entry['status'] = 'seated'
                entry['seatedSeatId'] = seat_id
                save_data(data)
                self.send_json({'ok': True, 'reservation': res}); return
            elif action == 'remove':
                entry['status'] = 'left'
            for k in ('name', 'party', 'phone', 'note'):
                if k in body:
                    entry[k] = body[k]
            save_data(data)
            self.send_json({'ok': True, 'entry': entry})

        elif p == '/api/waitlist/delete':
            data['waitlist'] = [w for w in data.get('waitlist', []) if w['id'] != body['id']]
            save_data(data)
            self.send_json({'ok': True})

        # ── Point of sale ───────────────────────────────────────────────────
        elif p == '/api/order':
            pool = next((x for x in data.get('pools', []) if x['id'] == body.get('poolId')), None)
            tax_rate = float((pool or {}).get('tax_rate') or 0.0)
            guest_pass = None
            if body.get('passId') is not None:
                guest_pass = next((x for x in data.get('passes', [])
                                   if str(x.get('id')) == str(body.get('passId'))
                                   and x.get('poolId') == body.get('poolId')
                                   and x.get('active', True)), None)
                if not guest_pass or not checked_in(data, guest_pass):
                    self.send_json({'ok': False, 'error': 'That guest is no longer checked in. Refresh the guest list.'}, 409); return
            menu_by_id = {m['id']: m for m in data.get('menu', [])}
            lines, wanted, alcohol, subtotal, taxable_base = [], [], False, 0, 0
            for li in body.get('items', []):
                qty = max(1, int(li.get('qty') or 1))
                src = menu_by_id.get(li.get('menuId'))
                # Trust the menu's own price whenever the item still exists, so a
                # stale tablet can't ring up yesterday's prices.
                if src:
                    name, price, taxable = src['name'], src['price'], bool(src.get('taxable', True))
                else:
                    name = (li.get('name') or 'Item').strip()
                    price = to_cents(li.get('price'))
                    taxable = bool(li.get('taxable', True))
                line_total = price * qty
                subtotal += line_total
                if taxable:
                    taxable_base += line_total
                # Tap-selected customisations ("No ice", "Well done"). Kept as a
                # list rather than folded into the note so the kitchen can show
                # them as chips and sales can count them later.
                mods = [str(m).strip()[:40] for m in (li.get('mods') or []) if str(m).strip()][:8]
                if src:
                    how, strong = drinks.picked(src, li.get('choices'))
                    alcohol = alcohol or strong
                    mods = [x for x in how.split(', ') if x] + mods
                    wanted.append((src, li.get('choices'), qty))
                lines.append({'menuId': li.get('menuId'), 'name': name, 'price': price,
                              'qty': qty, 'note': (li.get('note') or '').strip(),
                              'mods': mods, 'total': line_total,
                              'station': made_at(pool, src, staff=True)})
            if not lines:
                self.send_json({'ok': False, 'error': 'Order is empty'}, 400); return
            tax = int(round(taxable_base * tax_rate / 100.0))
            tip = to_cents(body.get('tip'))
            payment = body.get('payment') or 'cash'
            comped = payment == 'comp'
            total = 0 if comped else subtotal + tax + tip
            status = 'open' if body.get('holdOpen') else 'paid'
            tendered = to_cents(body.get('cashTendered')) if payment == 'cash' else 0
            order = {
                'id': ts(),
                'poolId': body.get('poolId'),
                'seatId': body.get('seatId'),
                'seatLabel': body.get('seatLabel', ''),
                'guestName': (guest_pass.get('name') if guest_pass else (body.get('guestName') or '').strip()),
                'passId': guest_pass.get('id') if guest_pass else None,
                'items': lines,
                'subtotal': subtotal, 'taxRate': tax_rate, 'tax': tax, 'tip': tip, 'total': total,
                'payment': payment,
                'account': (body.get('account') or '').strip() if payment == 'account' else '',
                'compReason': (body.get('compReason') or '').strip() if comped else '',
                'cashTendered': tendered,
                'changeDue': max(0, tendered - total) if payment == 'cash' and status == 'paid' else 0,
                # Account charges are collected later — everything else settles on the spot
                'settled': not (payment == 'account' and status == 'paid'),
                'status': status,
                'empId': str(body.get('empId', '')),
                'empName': body.get('empName', ''),
                'created': datetime.now().strftime('%Y-%m-%d %H:%M'),
                'date': datetime.now().strftime('%Y-%m-%d'),
                'paidAt': datetime.now().strftime('%H:%M') if status == 'paid' else None,
                # ── Kitchen side ──
                # Ticket numbers restart at 1 each day, per pool: "order 12" has to
                # mean one thing on the pass at any given moment.
                'num': next_ticket_num(data, body.get('poolId')),
                'kitchen': 'new',
                'createdTs': int(datetime.now().timestamp() * 1000),
                'startedTs': None, 'readyTs': None, 'servedTs': None,
                'kitchenNote': (body.get('kitchenNote') or '').strip(),
                'prep': start_prep(lines),
                'alcohol': alcohol,
            }
            if not order['prep']:
                order['kitchen'] = 'served'          # nothing to make, so no screen should wait on it
            waits.promise(data, order, today_text())
            take_stock(data, order, wanted, order['empName'])
            data.setdefault('orders', []).insert(0, order)
            save_data(data)
            self.send_json({'ok': True, 'order': order})

        elif p == '/api/guest/order':
            # A guest ordering from their lounger. Lands as an unpaid open tab
            # plus a kitchen ticket, exactly like one a waiter rang in — the
            # runner takes payment at the chair and closes it out in the POS.
            pool_id = _int_or_none(body.get('poolId'))
            pool = next((x for x in data.get('pools', []) if x['id'] == pool_id), None)
            if not pool:
                self.send_json({'ok': False, 'error': 'Unknown pool'}, 404); return
            if pool.get('status') == 'closed':
                self.send_json({'ok': False, 'error': 'The pool is closed right now — no orders please.'}, 409); return

            layout = next((l for l in data.get('layouts', []) if l.get('poolId') == pool_id), None)
            seat = next((s for s in ((layout or {}).get('seats') or [])
                         if str(s['id']) == str(body.get('seatId'))), None)
            # Collected from the bar, so it needs a name to call instead of a chair.
            pickup = bool(body.get('pickup'))
            if pickup:
                seat = {'id': None, 'label': ''}
                if not (body.get('guestName') or '').strip():
                    self.send_json({'ok': False, 'error': 'Add your name so we can call it out.'}, 400); return
            if not seat:
                self.send_json({'ok': False, 'error': 'Pick which chair you\'re at so we know where to bring it.'}, 400); return

            # Prices come from the menu, never from the phone — the guest's
            # device is the last thing that should be setting what a drink costs.
            menu_by_id = {m['id']: m for m in data.get('menu', [])
                          if m.get('poolId') == pool_id and m.get('active') is not False}
            lines, wanted, subtotal, taxable_base, alcohol = [], [], 0, 0, False
            from_bar, only_bar = False, True
            for li in body.get('items', [])[:40]:
                src = menu_by_id.get(li.get('menuId'))
                if not src:
                    continue                      # off-menu or hidden: silently dropped
                if food_off(pool, src):           # switched off after this phone loaded the menu
                    self.send_json({'ok': False, 'foodOff': True, 'error': "We're not serving food right now, so we took it off your order."}, 409); return
                if src.get('sold_out'):           # staff switched it off by hand
                    self.send_json({'ok': False, 'soldOut': True, 'error': f"Sorry, {src['name']} just sold out."}, 409); return
                if src.get('noOrder'):            # listed to read, sold in person only
                    self.send_json({'ok': False, 'error': f"{src['name']} can't be ordered online. Please ask in person."}, 409); return
                qty = max(1, min(20, int(li.get('qty') or 1)))
                line_total = src['price'] * qty
                subtotal += line_total
                if src.get('taxable', True):
                    taxable_base += line_total
                how, strong = drinks.picked(src, li.get('choices'))
                alcohol = alcohol or strong
                wanted.append((src, li.get('choices'), qty))
                lines.append({'menuId': src['id'], 'name': src['name'], 'price': src['price'],
                              'qty': qty, 'note': ', '.join(x for x in (how, (li.get('note') or '').strip()[:120]) if x),
                              'total': line_total, 'station': made_at(pool, src)})
                from_bar = from_bar or station_of(src) == 'bar'
                only_bar = only_bar and station_of(src) == 'bar'
            if not lines:
                self.send_json({'ok': False, 'error': 'Your order is empty.'}, 400); return
            if from_bar and not pool.get('bar_open'):
                self.send_json({'ok': False, 'error': 'The bar is closed right now.'}, 409); return
            if pickup and not only_bar:
                self.send_json({'ok': False, 'error': 'Only bar items can be picked up at the bar.'}, 400); return
            if alcohol and body.get('is21') is not True:
                self.send_json({'ok': False, 'error': 'You must be 21 or older to order alcohol.'}, 403); return
            short = plan_stock(data, pool_id, wanted)[1] if pool.get('stock_menu') is not False else {}
            if short:
                gone = [name for _, names in short.values() for name in names]
                self.send_json({'ok': False, 'soldOut': True, 'error':
                    f"Sorry, we don't have enough left for: {', '.join(dict.fromkeys(gone))}."}, 409); return

            tax = int(round(taxable_base * float(pool.get('tax_rate') or 0) / 100.0))

            order = {
                'id': ts(),
                'poolId': pool_id,
                'seatId': seat['id'], 'seatLabel': seat.get('label', ''),
                'guestName': (body.get('guestName') or '').strip()[:60] or 'Chair ' + seat.get('label', ''),
                'pickup': pickup, 'alcohol': alcohol, 'prep': start_prep(lines),
                'items': lines,
                'subtotal': subtotal, 'taxRate': float(pool.get('tax_rate') or 0),
                'tax': tax, 'tip': 0, 'total': subtotal + tax,
                # Online ordering never takes or records payment. Staff close
                # the tab from the staff app, whatever the request says.
                'payment': '', 'account': '',
                'compReason': '', 'cashTendered': 0, 'changeDue': 0,
                'settled': False,
                'status': 'open',
                'empId': '', 'empName': 'Guest order',
                'created': datetime.now().strftime('%Y-%m-%d %H:%M'),
                'date': datetime.now().strftime('%Y-%m-%d'),
                'paidAt': None,
                'num': next_ticket_num(data, pool_id),
                'kitchen': 'new',
                'createdTs': int(datetime.now().timestamp() * 1000),
                'startedTs': None, 'readyTs': None, 'servedTs': None,
                'kitchenNote': (body.get('note') or '').strip()[:200],
                # Marks it on the kitchen screen and lets the guest re-open
                # their own ticket without being able to read anyone else's.
                'source': 'guest',
                'passId': next((x['id'] for x in data.get('passes', []) if body.get('passCode') and x.get('code') == body['passCode'] and x.get('active', True)), None),
                'guestToken': secrets.token_urlsafe(16),
                'guestContact': (body.get('contact') or '').strip()[:120],
            }
            waits.promise(data, order, today_text())
            take_stock(data, order, wanted, 'Guest order')
            data.setdefault('orders', []).insert(0, order)

            # Tell whoever takes orders that a chair just ordered — nobody is watching the pass.
            for e in data.get('employees', []):
                if pool_id in (e.get('poolIds') or []) and e.get('role') in MANAGEMENT_ROLES + ('Cashier', 'Bartender'):
                    data.setdefault('notifications', []).insert(0, {
                        'id': ts() + len(data.get('notifications', [])) + 1,
                        'empId': str(e['id']), 'poolId': pool_id,
                        'title': (f"{order['guestName']} ordered at the bar" if pickup
                                  else f"Chair {order['seatLabel']} ordered"),
                        'message': ', '.join(f"{li['qty']}× {li['name']}" for li in lines) + f" · {money_str(order['total'])}",
                        'read': False, 'ts': datetime.now().strftime('%Y-%m-%d %H:%M'),
                    })
            save_data(data)
            self.send_json({'ok': True, 'order': _guest_view(order), 'token': order['guestToken']})

        elif p == '/api/kds-token':
            # Register a kitchen screen. Rotating one revokes the old key, so a
            # tablet that walks off the property stops working the moment a
            # manager presses the button.
            label = (body.get('label') or 'Kitchen screen').strip()[:40]
            pool_id = _int_or_none(body.get('poolId'))
            devices = data.setdefault('kds_devices', [])
            dev = next((d for d in devices if d.get('id') == body.get('id')), None)
            if dev:
                dev['token'] = secrets.token_urlsafe(24)   # rotate in place
                dev['label'] = label
                if body.get('station') in ('',) + tuple(STATIONS):
                    dev['station'] = body['station']
                dev['rotated'] = datetime.now().strftime('%Y-%m-%d %H:%M')
            else:
                dev = {
                    'id': ts(), 'label': label, 'poolId': pool_id,
                    'station': body['station'] if body.get('station') in STATIONS else '',
                    'token': secrets.token_urlsafe(24),
                    'created': datetime.now().strftime('%Y-%m-%d %H:%M'),
                    'lastSeen': None, 'rotated': None,
                }
                devices.append(dev)
            save_data(data)
            self.send_json({'ok': True, 'device': dev})

        elif p == '/api/kds-token/revoke':
            before = len(data.get('kds_devices', []))
            data['kds_devices'] = [d for d in data.get('kds_devices', []) if d.get('id') != body.get('id')]
            save_data(data)
            self.send_json({'ok': True, 'removed': before - len(data['kds_devices'])})

        elif p == '/api/order/pay':
            # Close out a tab that was left open
            order = next((o for o in data.get('orders', []) if o['id'] == body.get('id')), None)
            if not order:
                self.send_json({'ok': False, 'error': 'Not found'}, 404); return
            payment = body.get('payment') or 'cash'
            comped = payment == 'comp'
            tip = to_cents(body.get('tip'))
            total = 0 if comped else order['subtotal'] + order['tax'] + tip
            tendered = to_cents(body.get('cashTendered')) if payment == 'cash' else 0
            order.update({
                'payment': payment, 'tip': tip, 'total': total,
                'account': (body.get('account') or '').strip() if payment == 'account' else '',
                'compReason': (body.get('compReason') or '').strip() if comped else '',
                'cashTendered': tendered,
                'changeDue': max(0, tendered - total) if payment == 'cash' else 0,
                'settled': payment != 'account',
                'status': 'paid',
                'paidAt': datetime.now().strftime('%H:%M'),
            })
            # Receipt trail back to Square. Stored so a disputed charge can be
            # matched to the tab that produced it without guessing by timestamp.
            for src, dest in (('squareTransactionId', 'squareTransactionId'),
                              ('squareClientTransactionId', 'squareClientTransactionId')):
                if body.get(src):
                    order[dest] = str(body[src])[:80]
            save_data(data)
            self.send_json({'ok': True, 'order': order})

        elif p == '/api/order/kitchen':
            # The cook bumping a ticket along. Deliberately separate from
            # /api/order/pay — the food and the money settle independently.
            order = next((o for o in data.get('orders', []) if o['id'] == body.get('id')), None)
            state = body.get('kitchen')
            if not order:
                self.send_json({'ok': False, 'error': 'Not found'}, 404); return
            if state not in KITCHEN_FLOW:
                self.send_json({'ok': False, 'error': f'Unknown kitchen state: {state}'}, 400); return
            prev = order.get('kitchen')
            # One station moving its half along must not call the other half
            # ready. The ticket as a whole is only as far as its slowest part.
            prep = order.get('prep') or {}
            waits.stamp(order, [body['station']] if body.get('station') in prep else list(prep), state, int(datetime.now().timestamp() * 1000))
            if body.get('station') in prep:
                prep[body['station']] = state
                state = min(prep.values(), key=KITCHEN_FLOW.index)
            else:
                for st in prep:
                    prep[st] = state
            order['kitchen'] = state
            stamp = KITCHEN_STAMPS.get(state)
            if stamp and state != prev:
                order[stamp] = int(datetime.now().timestamp() * 1000)
            order['bumpedBy'] = body.get('byName', '')
            # And tell the guest, if they asked to be told.
            if state == 'ready' and prev != 'ready' and order.get('passId') and not order.get('guestTold'):
                order['guestTold'] = True
                pick = order.get('pickup')
                tell_guests(data, {order['passId']}, 'Your order is ready' if pick else 'Your order is on the way',
                            'Pick it up at the bar.' if pick else f"We're bringing it to chair {order.get('seatLabel') or 'you'}.",
                            f"order-{order['id']}")
            # Tell the waiter their food is up — they're out on the deck, not
            # standing at the pass watching for it.
            if state == 'ready' and prev != 'ready' and order.get('empId'):
                where = order.get('seatLabel') or order.get('guestName') or 'the deck'
                data.setdefault('notifications', []).insert(0, {
                    'id': ts() + 1, 'empId': str(order['empId']), 'poolId': order.get('poolId'),
                    'title': f"Order #{order.get('num')} is ready",
                    'message': f"Pick up for {where} — {sum(i['qty'] for i in order.get('items', []))} item(s) on the pass.",
                    'read': False, 'ts': datetime.now().strftime('%Y-%m-%d %H:%M'),
                })
            save_data(data)
            self.send_json({'ok': True, 'order': order})

        elif p == '/api/order/eta':
            # Somebody at the screen knows better than the average does.
            order = next((o for o in data.get('orders', []) if o['id'] == body.get('id')), None)
            add = _int_or_none(body.get('add'))
            if not order:
                self.send_json({'ok': False, 'error': 'That order is gone. Refresh the screen.'}, 404); return
            if not add or abs(add) > 60:
                self.send_json({'ok': False, 'error': 'Change it by up to 60 minutes at a time.'}, 400); return
            prep = order.get('prep') or {}
            at = [body['station']] if body.get('station') in prep else list(prep)
            if not self.may_time(order.get('poolId'), at):
                return
            if order.get('status') == 'void' or not waits.change(order, at, add, int(datetime.now().timestamp() * 1000), (self.current_user() or {}).get('name', '')):
                self.send_json({'ok': False, 'error': 'That order is already finished.'}, 409); return
            save_data(data)
            self.send_json({'ok': True, 'order': {k: v for k, v in order.items() if k not in ('guestToken', 'guestContact')}})

        elif p == '/api/wait':
            # What new orders are told. No minutes means go back to working it out.
            pool = next((x for x in data.get('pools', []) if x['id'] == _int_or_none(body.get('poolId'))), None)
            st, mins = body.get('station'), body.get('mins')
            if not pool or st not in STATIONS:
                self.send_json({'ok': False, 'error': 'Choose a pool, and food or drinks.'}, 400); return
            if not self.may_time(pool['id'], [st]):
                return
            if mins is None:
                (pool.get('wait_set') or {}).pop(st, None)
            else:
                mins = _int_or_none(mins)
                if not mins or not 1 <= mins <= waits.LONGEST:
                    self.send_json({'ok': False, 'error': 'Pick between 1 and 120 minutes.'}, 400); return
                pool.setdefault('wait_set', {})[st] = {'mins': mins, 'date': today_text(), 'by': (self.current_user() or {}).get('name', '')}
            save_data(data)
            self.send_json({'ok': True, 'waits': waits_now(data, pool)})

        elif p == '/api/order/settle':
            # Mark an outstanding house-account charge as collected
            order = next((o for o in data.get('orders', []) if o['id'] == body.get('id')), None)
            if not order:
                self.send_json({'ok': False, 'error': 'Not found'}, 404); return
            order['settled'] = bool(body.get('settled', True))
            order['settledAt'] = datetime.now().strftime('%Y-%m-%d %H:%M') if order['settled'] else None
            save_data(data)
            self.send_json({'ok': True, 'order': order})

        elif p == '/api/order/void':
            order = next((o for o in data.get('orders', []) if o['id'] == body.get('id')), None)
            if not order:
                self.send_json({'ok': False, 'error': 'Not found'}, 404); return
            if order.get('status') != 'void':
                return_stock(data, order, (self.current_user() or {}).get('name', ''))
            order['status'] = 'void'
            order['voidReason'] = (body.get('reason') or '').strip()
            order['settled'] = True
            save_data(data)
            self.send_json({'ok': True})

        elif p == '/api/order/delete':
            data['orders'] = [o for o in data.get('orders', []) if o['id'] != body['id']]
            save_data(data)
            self.send_json({'ok': True})

        elif p == '/api/photo':
            photo_dir = PHOTOS_DIR
            os.makedirs(photo_dir, exist_ok=True)
            data_url = body.get('data', '')
            if ',' in data_url:
                img_bytes = base64.b64decode(data_url.split(',')[1])
                fname = f"photo_{ts()}.jpg"
                with open(os.path.join(photo_dir, fname), 'wb') as f:
                    f.write(img_bytes)
                self.send_json({'ok': True, 'filename': fname})
            else:
                self.send_json({'error': 'Invalid photo data'}, 400)

        else:
            self.send_json({'error': 'not found'}, 404)

if __name__ == '__main__':
    try:
        first = make_backup()
        print(f'[backup] startup snapshot: {first or "already current"}', flush=True)
    except Exception:
        pass
    try:
        _club = load_data()
        if drinks.add_printed_menu(_club, int(datetime.now().timestamp() * 1000)) + drinks.add_printed_recipes(_club):
            save_data(_club)
    except Exception as e:                      # never a reason not to open
        print(f'[menu] printed drinks not added: {e!r}', flush=True)
    for loop in (backup_loop, push_loop, event_loop):
        threading.Thread(target=loop, daemon=True).start()
    if STORAGE_WARNING:
        print('=' * 72)
        print('!!  DATA WILL NOT SURVIVE THE NEXT DEPLOY')
        print('!!  ' + STORAGE_WARNING)
        print('!!  Railway: add a Volume mounted at /data, the app finds it by itself')
        print('=' * 72, flush=True)
    ip = get_local_ip()
    print(f"Pool Manager → http://localhost:{PORT}", flush=True)
    print(f'Guard QR URL → http://{ip}:{PORT}/quicklog')
    print(f'Data directory → {DATA_DIR}'
          f'{"" if STORAGE_IS_PERSISTENT else "  (not a mounted volume)"}', flush=True)
    # Loud on purpose: if this prints, nobody can currently sign in, and this
    # code is the only way back in short of an ADMIN_PASSWORD.
    if nobody_can_sign_in(load_data()):
        # flush=True because a hosting platform pipes stdout: without it this
        # banner can sit in a buffer for ages, which is useless to someone
        # standing outside their own locked club reading the log.
        print('\n  ' + '=' * 58, flush=True)
        print('  NOBODY ON THIS CLUB HAS A PASSWORD — sign-in is refusing everyone.', flush=True)
        print('  Claim your account on the sign-in screen with this code:', flush=True)
        print(f'\n        CLAIM CODE:  {claim_code()}\n', flush=True)
        print('  It stops working the moment the first password is set.', flush=True)
        print('  ' + '=' * 58 + '\n', flush=True)
    # Threaded server: handle many devices at once so the app never appears
    # "offline" just because another request is in flight.
    server = ThreadingHTTPServer(('0.0.0.0', PORT), Handler)
    server.daemon_threads = True
    server.serve_forever()
