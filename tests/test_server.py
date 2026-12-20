#!/usr/bin/env python3
"""End-to-end check of the live rules, run against a throwaway server as a public host.

    python3 tests/test_server.py
"""
import json, os, shutil, socket, subprocess, sys, tempfile, threading, time, urllib.error, urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
VOL = tempfile.mkdtemp()
with socket.socket() as s:
    s.bind(('127.0.0.1', 0)); PORT = s.getsockname()[1]
fails = []

def start(**extra):
    env = {k: v for k, v in os.environ.items() if k not in ('ADMIN_PASSWORD', 'SECRET_KEY', 'DATA_DIR', 'TZ')}
    env.update(PORT=str(PORT), RAILWAY_PUBLIC_DOMAIN='pool.test', RAILWAY_VOLUME_MOUNT_PATH=VOL, PUSH_DRY_RUN='1', **extra)
    p = subprocess.Popen([sys.executable, os.path.join(ROOT, 'server.py')], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    for _ in range(80):
        try: call('/api/roster'); return p
        except OSError: time.sleep(.1)
    p.kill(); raise SystemExit(p.stderr.read().decode())

def call(path, body=None, cookie=None, ip='9.9.9.9'):
    req = urllib.request.Request(f'http://127.0.0.1:{PORT}{path}', None if body is None else json.dumps(body).encode(),
                                 {'Content-Type': 'application/json', 'X-Forwarded-For': ip, **({'Cookie': cookie} if cookie else {})})
    try: r = urllib.request.urlopen(req, timeout=10)
    except urllib.error.HTTPError as e: r = e
    raw = r.read()
    try: out = json.loads(raw)
    except ValueError: out = raw
    return r.status, out, (r.headers.get('Set-Cookie') or '').split(';')[0]

def ok(name, cond, got=''):
    print(('ok    ' if cond else 'FAIL  ') + name + ('' if cond else f'  -> {str(got)[:300]}'))
    if not cond: fails.append(name)

class Reader(BaseHTTPRequestHandler):
    """Stands in for Claude: answers with whatever the test put in `shelf`."""
    shelf, asked, wait = {}, [], 0
    def log_message(self, *a): pass
    def do_GET(self):                        # and for the product list, when a barcode is looked up
        Reader.asked.append(self.path)
        out = json.dumps({'product': {'product_name': 'Cola Classic', 'brands': 'Acme,Other', 'quantity': '12 x 12 fl oz cans', 'categories_tags': ['en:sodas']} if '049000028904' in self.path else None}).encode()
        self.send_response(200); self.send_header('Content-Length', str(len(out))); self.end_headers(); self.wfile.write(out)
    def do_POST(self):
        Reader.asked.append(json.loads(self.rfile.read(int(self.headers['Content-Length'])))); time.sleep(Reader.wait)
        out = json.dumps({'id': 'msg_1', 'type': 'message', 'role': 'assistant', 'model': 'claude-opus-5-5', 'stop_reason': 'end_turn', 'stop_sequence': None,
                          'usage': {'input_tokens': 1, 'output_tokens': 1}, 'content': [{'type': 'text', 'text': json.dumps(Reader.shelf)}]}).encode()
        self.send_response(200); self.send_header('Content-Type', 'application/json'); self.send_header('Content-Length', str(len(out))); self.end_headers(); self.wfile.write(out)
reader = ThreadingHTTPServer(('127.0.0.1', 0), Reader); threading.Thread(target=reader.serve_forever, daemon=True).start()

srv = start(ANTHROPIC_API_KEY='test', ANTHROPIC_BASE_URL=f'http://127.0.0.1:{reader.server_port}', PRODUCT_LOOKUP_URL=f'http://127.0.0.1:{reader.server_port}/')
try:
    _, r, _ = call('/api/roster'); ok('volume is found without DATA_DIR', r['storage_warning'] == '', r)
    s, r, _ = call('/api/employee', {'name': 'Guard', 'role': 'Lifeguard', 'password': 'x'}); ok('first account must be a manager', s == 400, r)
    s, r, boss = call('/api/employee', {'name': 'Boss', 'role': 'Manager', 'password': 'bosspw'})
    ok('first manager is signed in', s == 200 and boss and 'password' not in r['employee'], r); boss_id = r['employee']['id']
    for f in ('data.json', '.secret', '.vapid', 'webpush.py', 'server.py', 'backups/x.json', '.git/config', 'README.md', '../data.json', 'photos/../data.json'):
        ok(f'private file refused: {f}', call('/' + f, cookie=boss)[0] == 404)
    ok('front page is the home screen, not management', b'id="cards"' in call('/')[1])
    ok('management has its own address', b'page-title' in call('/maralavitchmanagement')[1])
    for f in ('', 'bar', 'bar-stock', 'cabinet', 'receive', 'amount.js', 'order', 'maralavitchstaff', 'kds', 'tag-signs', 'pos-shared.js', 'jsQR.js', 'standalone.js', 'sw.js', 'manifest.json'):
        ok(f'page served: /{f}', call('/' + f)[0] == 200)
    req = urllib.request.Request(f'http://127.0.0.1:{PORT}/api/ip', headers={'Host': 'club.example.com', 'Cookie': boss})
    ok('links follow the address being used', json.loads(urllib.request.urlopen(req, timeout=10).read())['base_url'] == 'https://club.example.com')
    ok('data needs sign-in', call('/api/data')[0] == 401); ok('bar stock needs sign-in', call('/api/bar')[0] == 401)
    ok('last manager cannot be deleted', call('/api/employee/delete', {'id': boss_id}, boss)[0] == 400)
    time.sleep(.01); _, r, _ = call('/api/employee', {'name': 'Guard', 'role': 'Lifeguard', 'password': 'gpw'}, boss); gid = r['employee']['id']
    _, _, guard = call('/api/auth', {'empId': gid, 'password': 'gpw'})
    ok('guard cannot approve shifts', call('/api/shift-request/update', {'id': 1, 'status': 'approved'}, guard)[0] == 403)
    ok('guard cannot clock others in', call('/api/punch/in', {'empId': boss_id}, guard)[0] == 403)
    ok('guard can clock in', call('/api/punch/in', {'empId': gid}, guard)[0] == 200)
    ok('guard cannot touch bar stock', call('/api/inventory/adjust', {'id': 1, 'mode': 'count', 'amount': 1}, guard)[0] == 403)
    from datetime import datetime, timezone, timedelta
    _, r, _ = call('/api/data', cookie=boss); pid = r['pools'][0]['id']
    local = r['punches'][0]['in']; utc = datetime.now(timezone.utc)
    ok('clock is US Eastern', any((utc + timedelta(hours=h, minutes=m)).strftime('%H:%M') == local for h in (-4, -5) for m in (0, -1)), local)

    water = lambda who, **k: call('/api/chemical', {'poolId': pid, 'cl': 2, 'ph': 7.4, 'date': '2020-01-01', 'by': 'Someone else', **k}, who)
    ok('no tags yet: guard can log water', water(guard)[0] == 200)
    ok('guard cannot add a tag', call('/api/tag', {'poolId': pid, 'name': 'X'}, guard)[0] == 403)
    ok('tag needs a name', call('/api/tag', {'poolId': pid, 'name': ' '}, boss)[0] == 400)
    tag = call('/api/tag', {'poolId': pid, 'name': 'Pump room'}, boss)[1]['tag']
    s, r, _ = water(guard); ok('with a tag, no tap means no water test', s == 403 and r['needs_tag'], r)
    ok('odd pool ids do not get round the tag', all(water(guard, poolId=x)[0] == 403 for x in (str(pid), None, 1)) and water(guard, tag='Pump room')[0] == 403)
    ok('manager can still log without a tap', water(boss)[0] == 200)
    ok('guard cannot see the tag link', tag['token'] not in json.dumps(call('/api/data', cookie=guard)[1]) and tag['token'] in json.dumps(call('/api/data', cookie=boss)[1]))
    ok('tap needs sign-in', call('/api/tag/tap', {'token': tag['token']})[0] == 401); ok('wrong tag refused', call('/api/tag/tap', {'token': 'nope'}, guard)[0] == 404)
    tap = lambda who: call('/api/tag/tap', {'token': tag['token']}, who)[1]['tagPass']
    ok("cannot use someone else's tap", water(guard, tagPass=tap(boss))[0] == 403)
    key = tap(guard); s, r, _ = water(guard, tagPass=key, status='fail'); row = call('/api/data', cookie=boss)[1]['chemicals'][0]
    ok('a tap saves one test, stamped by the server', s == 200 and row['tag'] == 'Pump room' and row['by'] == 'Guard' and row['date'] != '2020-01-01' and row['status'] == 'pass' and 'tagPass' not in row, row)
    ok('the same tap cannot be used twice', water(guard, tagPass=key)[0] == 403)
    class Stay(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *a): return None
    try: urllib.request.build_opener(Stay).open(f"http://127.0.0.1:{PORT}/t/{tag['token']}"); loc = ''
    except urllib.error.HTTPError as e: loc = e.headers.get('Location')
    ok('tag link opens the staff app', loc == '/maralavitchstaff#tag=' + tag['token'], loc)
    ok('guard cannot change pool status', call('/api/pool_status', {'poolId': pid, 'status': 'closed'}, guard)[0] == 403)
    old = json.load(open(os.path.join(VOL, 'data.json'))); old.pop('tags'); boss = call('/api/restore', {'data': old}, boss)[2] or boss
    ok('a backup from before tags keeps them', len(call('/api/data', cookie=boss)[1]['tags']) == 1)
    call('/api/tag/delete', {'id': tag['id']}, boss); ok('removing the last tag lifts the rule', water(guard)[0] == 200)

    mk = lambda **k: (time.sleep(.01), call('/api/pass', {'poolId': pid, **k}, boss))[1]
    sign = lambda ph, sn: call('/api/guest/signin', {'phone': ph, 'surname': sn})
    scan = lambda c: call('/api/scan', {'code': c, 'poolId': pid}, guard)[1]
    sit = lambda p, seat, label='': call('/api/scan/seat', {'passId': p['id'], 'seatId': seat, 'seatLabel': label, 'poolId': pid}, guard)
    book = lambda seat, label, name, phone='': (time.sleep(.01), call('/api/reservation', {'poolId': pid, 'seatId': seat, 'seatLabel': label, 'guestName': name, 'phone': phone}, guard))[1]
    ok('guard cannot issue a pass', call('/api/pass', {'poolId': pid, 'name': 'X'}, guard)[0] == 403)
    ok('short phone refused', mk(name='Short', phone='555')[0] == 400)
    ob = mk(name="The O'Brien family", phone='(301) 555-0134', party=4)[1]['pass']
    s, r, _ = sign('+1 301-555-0134', 'O\u2019Brien'); ok('guest signs in with phone and surname', s == 200 and r['code'] == ob['code'], r)
    ok('wrong or partial surname refused', all(sign('3015550134', x)[0] == 404 for x in ('b', 'Ruiz')))
    late = mk(name='Ruiz')[1]['pass']; ok('no phone, no sign-in', sign('2025550199', 'Ruiz')[0] == 404)
    mk(id=late['id'], name='Ruiz', phone='2025550199'); ok('adding a phone later lets them in on the same pass', sign('2025550199', 'ruiz')[1].get('code') == late['code'])
    ok('scan needs staff', call('/api/scan', {'code': ob['code'], 'poolId': pid})[0] == 401)
    r = scan(ob['code']); ok('scan finds a walk-in', r['ok'] and r['walkIn'] and not r['hasSeats'], r)
    ok('check in with no chairs on the deck', sit(ob, None)[0] == 200 and sit(late, None)[0] == 200)
    ok('pass shows them here', call('/api/pass/public?c=' + ob['code'])[1]['today']['status'] == 'active')
    sit(ob, 11, 'A1'); r = scan(ob['code'])['reservation']; ok('then give them a chair', r['seatLabel'] == 'A1', r)
    ok('chair is not given twice', sit(late, 11, 'A1')[0] == 409)
    call('/api/layout', {'poolId': pid, 'seats': [{'id': 11, 'label': 'A1', 'type': 'lounger'}, {'id': 12, 'label': 'A2', 'type': 'lounger'}]}, boss)
    kim = mk(name='Kim', phone='2025550111')[1]['pass']; book(12, 'A2', 'J Kim', '202 555 0111')
    r = scan(kim['code']); ok('deck booking is matched by phone', not r['walkIn'] and r['reservation']['seatLabel'] == 'A2', r)
    soon = (datetime.now() + timedelta(days=3)).strftime('%Y-%m-%d'); rsv = lambda **k: call('/api/guest/reservation', {'poolId': pid, 'seatIds': [11, 12], 'date': soon, 'start': '10:00', 'end': '12:00', 'party': 2, 'guestName': 'Web Guest', 'email': 'guest@example.test', 'phone': '2025550177', **k})
    free = lambda: [x['available'] for x in call(f'/api/guest/seats?pool={pid}&date={soon}&start=11:00&end=13:00')[1]['seats']]
    ok('too many people for the chairs', rsv(party=3)[0] == 400 and free() == [True, True])
    s, r, _ = rsv(); ok('a guest books chairs online and gets a pass', s == 200 and '/pass?c=' in r['passUrl'] and r['reservation']['seatLabels'] == ['A1', 'A2'] and free() == [False, False], r)
    ok('nobody else gets them', rsv(guestName='Second', phone='2025550178')[0] == 409)
    s, r, _ = sit(kim, 12, 'A2'); ok('booked guest takes their own chair', s == 200 and r['reservation']['status'] == 'active', r)
    kim2 = mk(name='Kim', phone='2025550112')[1]['pass']; book(13, 'A3', 'Kim', '2025550113')
    ok('same name, different phone is not the same guest', scan(kim2['code'])['walkIn'])
    call('/api/pass/delete', {'id': ob['id']}, boss); ok('revoked pass stops working', call('/api/pass/public?c=' + ob['code'])[0] == 404 and not scan(ob['code'])['ok'] and sign('3015550134', "O'Brien")[0] == 404)

    # Guests making their own pass, and what opens after the scan
    own = lambda **k: (time.sleep(.01), call('/api/guest/pass', {'first': 'Ana', 'surname': 'Lopez', 'phone': '202 555 0177', 'party': 3, **k}))[1]
    flip = lambda on, who=None: call('/api/experience', {'poolId': pid, 'selfPass': on}, who or boss)
    ok('own passes are off at first', own()[0] == 403 and call('/api/guest/welcome')[1]['selfPass'] is False)
    ok('guard cannot turn them on', flip(True, guard)[0] == 403)
    flip(True); ok('manager turns them on', call('/api/guest/welcome')[1]['selfPass'] is True)
    ok('own pass needs real details', own(phone='12')[0] == 400 and own(first='  ')[0] == 400)
    s, r, _ = own(); mine = r['code']; ok('guest makes a pass', s == 200 and mine, r)
    ok('asking twice gives the same pass', own()[1]['code'] == mine); ok('someone else on that number gets their own', own(surname='Reed')[1]['code'] != mine)
    big = own(first='Big', surname='Group', phone='2025550178', party=900)[1]['code']
    ok('a silly party size is capped', call('/api/pass/public?c=' + big)[1]['party'] == 12)
    exp = lambda: call('/api/guest/experience?c=' + mine)
    jpg = 'data:image/jpeg;base64,' + __import__('base64').b64encode(b'\xff\xd8\xff' + b'0' * 50).decode()
    ok('guard cannot add photos or events', call('/api/gallery', {'poolId': pid, 'data': jpg}, guard)[0] == 403 and call('/api/event', {'poolId': pid, 'title': 'X', 'date': '2099-01-01'}, guard)[0] == 403)
    s, r, _ = call('/api/gallery', {'poolId': pid, 'data': jpg, 'caption': 'Deck'}, boss); pic = r['photo']
    ok('photo opens', call('/gallery/' + pic['file'])[0] == 200); ok('gallery cannot reach other files', all(call('/gallery/' + x)[0] == 404 for x in ('../data.json', 'x.jpg', '')))
    ok('only pictures accepted', call('/api/gallery', {'poolId': pid, 'data': 'data:image/jpeg;base64,PGh0bWw+'}, boss)[0] == 400)
    for t, day in (('Past', '2020-01-01'), ('Later', '2099-02-01'), ('Sooner', '2099-01-01')): time.sleep(.01); call('/api/event', {'poolId': pid, 'title': t, 'date': day, 'start': '18:00'}, boss)
    ok('bad event date refused', call('/api/event', {'poolId': pid, 'title': 'X', 'date': '2099-13-40'}, boss)[0] == 400)
    call('/api/experience', {'poolId': pid, 'info': {'about': 'Hello', 'notes': [{'title': 'Wi-Fi', 'text': 'Ask'}, {'title': ''}]}}, boss)
    ok('saving information leaves the switch alone', call('/api/guest/welcome')[1]['selfPass'] is True)
    ok('nothing opens before the scan', exp()[0] == 403 and call('/api/pass/public?c=' + mine)[1]['checkedIn'] is False)
    scan(mine); s, r, _ = exp()
    until = call('/api/pass/public?c=' + mine)[1]['until']; ok('for four hours', 14000 < until / 1000 - time.time() <= 14400 or datetime.now().hour >= 20, until)
    ok('the scan opens it', s == 200 and call('/api/pass/public?c=' + mine)[1]['checkedIn'] is True and [e['title'] for e in r['events']] == ['Sooner', 'Later'] and r['photos'][0]['caption'] == 'Deck' and r['info']['about'] == 'Hello' and len(r['info']['notes']) == 1, r)
    look = lambda: call('/api/pass/public?c=' + mine)[1]; me = next(x['id'] for x in call('/api/data', cookie=boss)[1]['passes'] if x['code'] == mine)
    stay = lambda h, c=guard: call('/api/scan/visit', {'passId': me, 'hours': h}, c)[0]
    day_end = (datetime.now().replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)).timestamp() * 1000
    ok('only staff choose how long', stay(0, None) == 401 and stay(99) == 400 and stay(True) == 400)
    ok('all day ends with the day', stay(0) == 200 and look()['checkedIn'] and look()['until'] == int(day_end), look())
    ok('leaving closes the page', call('/api/guest/leave', {'code': mine})[0] == 200 and look()['checkedIn'] is False and look()['ended'] == 'left' and exp()[0] == 403, look())
    ok('leaving needs a real pass', call('/api/guest/leave', {'code': 'nope'})[0] == 404 and call('/api/guest/leave', {})[0] == 404)
    scan(mine); ok('a new scan opens it again with the usual time', look()['checkedIn'] and look()['until'] <= (time.time() + 4 * 3600) * 1000, look())
    vis = subprocess.run([sys.executable, '-c', '''import server
from datetime import datetime, timedelta
class D(datetime):
    @classmethod
    def now(cls, tz=None): return cls(2026, 7, 4, 15, 0)
server.datetime = D
go = lambda scan, **k: server.visit({'pools': [{'id': 1, 'visit_hours': 4}], 'reservations': []}, {'id': 9, 'poolId': 1, 'name': 'A B', 'lastScan': scan, **k})
assert go('2026-07-04 11:01')[0] and go('2026-07-04 11:00')[::2] == (False, 'time')
assert go('2026-07-04 08:00', visitHours=0)[0] and not go('2026-07-03 23:59', visitHours=0)[0]
'''], cwd=ROOT, env={**os.environ, 'DATA_DIR': tempfile.mkdtemp()}, capture_output=True, text=True)
    ok('time runs out, and yesterday never counts', vis.returncode == 0, vis.stderr[-400:])
    old = json.load(open(os.path.join(VOL, 'data.json'))); old.pop('events'); old.pop('gallery'); boss = call('/api/restore', {'data': old}, boss)[2] or boss
    r = exp()[1]; ok('an older backup keeps photos and events', len(r['photos']) == 1 and len(r['events']) == 2, r)
    call('/api/gallery/delete', {'id': pic['id']}, boss); ok('removed photo is gone', call('/gallery/' + pic['file'])[0] == 404)
    flip(False); ok('turning it off stops new passes but not old ones', own(surname='New')[0] == 403 and exp()[0] == 200)

    # Alerts on guests' phones
    phone = 'https://web.push.apple.com/abc123'; sub = lambda e=phone, c=None: call('/api/guest/push', {'code': c or mine, 'endpoint': e})[0]
    ok('only real push services accepted', all(sub(e) == 400 for e in ('http://web.push.apple.com/x', 'https://127.0.0.1/x', 'https://evil.com/.push.apple.com', 'https://fcm.googleapis.com@evil.com/x', 'https://fcm.googleapis.com:8080/x', None)))
    ok('alerts need a real pass', sub(c='nope') == 404 and sub() == 200 and sub() == 200)
    notes = lambda: call('/api/guest/notices', {'endpoint': phone})[1].get('notices')
    r = call('/api/data', cookie=boss)[1]; ok('phone addresses stay on the server', r['push_count'] == 1 and phone not in json.dumps(r))
    ok('guard cannot message guests', call('/api/guest-message', {'poolId': pid, 'title': 'a', 'text': 'b'}, guard)[0] == 403)
    r = call('/api/guest-message', {'poolId': pid, 'title': 'Closing', 'text': 'At 4', 'to': 'here'}, boss)[1]; n = notes()
    ok('manager message arrives', r['phones'] == 1 and n[0]['title'] == 'Closing' and n[0]['url'] == '/pass?c=' + mine, (r, n))
    ok('asking again repeats the last one', len(notes()) == 1); ok('a stranger gets nothing', call('/api/guest/notices', {})[0] == 404)
    time.sleep(.01); chip = call('/api/menu', {'poolId': pid, 'name': 'Chips', 'price': 3}, boss)[1]['item']['id']
    call('/api/layout', {'poolId': pid, 'seats': [{'id': 77, 'type': 'lounger', 'label': 'Z1', 'x': 9, 'y': 9}]}, boss); seat = call(f'/api/guest/menu?pool={pid}')[1]['seats'][0]['id']
    o = call('/api/guest/order', {'poolId': pid, 'seatId': seat, 'passCode': mine, 'items': [{'menuId': chip, 'qty': 1}]})[1]['order']
    for st in ('preparing', 'ready', 'preparing', 'ready'): call('/api/order/kitchen', {'id': o['id'], 'kitchen': st}, boss)
    n = notes(); ok('told once when the order is ready', [x['title'] for x in n] == ['Your order is on the way'] and 'Z1' in n[0]['text'], n)
    saved = json.load(open(os.path.join(VOL, 'data.json'))); now = datetime.now(); tmp = tempfile.mkdtemp()
    saved['events'] = [{'id': 1, 'poolId': pid, 'title': t, 'date': now.strftime('%Y-%m-%d'), 'start': s} for t, s in (('Soon', '12:20'), ('Much later', '18:00'), ('Over', '11:00'))]
    for x in saved['pools']: x['visit_hours'] = 0
    for x in saved['passes']: x['lastScan'] = now.strftime('%Y-%m-%d 09:00')
    json.dump(saved, open(os.path.join(tmp, 'data.json'), 'w'))
    prog = '''import server, webpush, json, subprocess, os
from datetime import datetime
t = datetime.now().replace(hour=12, minute=0); server.announce_events(t); server.announce_events(t)
print([n['title'] for n in server.load_data()['push_subs'][0]['notices'] if n['tag'].startswith('event')])
k = 0xC9AFA9D845BA75166B5C215767B1D6934E50C3DB36E89B127B8A622B120F6721
print(webpush.sign(k, b'sample').hex())
print(oct(os.stat(os.path.join(server.DATA_DIR, '.vapid')).st_mode & 0o777))'''
    out = subprocess.run([sys.executable, '-c', prog], cwd=ROOT, env={**os.environ, 'DATA_DIR': tmp, 'PUSH_DRY_RUN': '1'}, capture_output=True, text=True); L = out.stdout.strip().split('\n')[-3:]; shutil.rmtree(tmp)
    ok('event about to start is announced once', L[0] == "['Soon']", out.stdout + out.stderr)
    ok('push signature matches the published test (RFC 6979)', L[1:2] == ['efd48b2aacb6a8fd1140dd9cd45e81d69d2c877b56aaf991c34d0ea84eaf3716f7cb1c942d657c41d436c7a1b6e29f65f3e900dbb9aff4064dc4ab2f843acda8'], L); ok('push key is private', L[2:] == ['0o600'], L)
    call('/api/guest/push/off', {'endpoint': phone}); ok('turning alerts off works', call('/api/guest/notices', {'endpoint': phone})[0] == 404)

    web = lambda q='': call('/guest.webmanifest' + q)[1]['start_url']
    ok('saved app opens the pass it was saved from', web('?c=' + mine) == '/pass?c=' + mine and web() == '/' and web('?c=//evil.com/x') == '/')
    ok('install script is served', call('/install.js')[0] == 200)

    inv = lambda **k: call('/api/inventory', {'poolId': pid, **k}, boss)[1]['item']['id']
    vodka, can = inv(name='Vodka', unit='oz', qty=10, low=5), inv(name='Cola', unit='can', qty=3)
    menu = lambda **k: (time.sleep(.01), call('/api/menu', {'poolId': pid, **k}, boss))[1][1]['item']['id']
    mix = menu(name='Vodka Cola', price='9.50', station='bar', alcohol=True, recipe=[{'invId': vodka, 'amount': 2}, {'invId': can, 'amount': 1}])
    cola = menu(name='Cola', price=2, station='bar', recipe=[{'invId': can, 'amount': 1}]); burger = menu(name='Burger', price=8)
    stock = lambda: {i['name']: i['qty'] for i in call(f'/api/bar?poolId={pid}', cookie=boss)[1]['inventory']}
    order = lambda items, **k: call('/api/guest/order', {'poolId': pid, 'pickup': True, 'guestName': 'Ann', 'items': [{'menuId': a, 'qty': b} for a, b in items], **k})
    ok('no orders while bar is closed', order([(cola, 1)])[0] == 409)
    call('/api/bar/open', {'poolId': pid, 'open': True}, boss)
    s, r, _ = call('/api/guest/menu?station=bar'); ok('customer menu is bar only, no stock counts', {m['name'] for m in r['menu']} == {'Vodka Cola', 'Cola'} and 'recipe' not in json.dumps(r), r)
    ok('alcohol needs 21+', order([(mix, 1)])[0] == 403); ok('name required', order([(cola, 1)], guestName='')[0] == 400)
    ok('kitchen food cannot be bar pickup', order([(burger, 1)])[0] == 400)
    coke = menu(name='Coke', price=0, category='Drinks'); food = lambda on, who=boss: call('/api/food/open', {'poolId': pid, 'open': on}, who)
    seen = lambda q='': {m['name'] for m in call(f'/api/guest/menu?pool={pid}{q}')[1]['menu']}
    ok('food is on until a manager says otherwise', {'Burger', 'Coke'} <= seen()); ok('only managers switch food', food(False, guard)[0] == 403 and food(False, None)[0] == 401 and 'Burger' in seen())
    r = food(False)[1]; ok('food off hides food, keeps drinks', 'Burger' in r['food'] and 'Coke' not in r['food'] and 'Burger' not in seen() and {'Coke', 'Cola'} <= seen(), r)
    s, r, _ = order([(burger, 1)]); ok('food cannot be ordered from an old screen', s == 409 and r['foodOff'], r)
    food(True); ok('food comes back', 'Burger' in seen())
    s, r, _ = order([(mix, 2)], is21=True, payment='account', account='Berg'); first = r
    ok('online orders never record payment', r['order'].get('payment', '') == '' and r['order']['status'] == 'open', r)
    ok('order placed at menu price', s == 200 and r['order']['total'] == 1900, r); ok('sale lowers stock', stock() == {'Vodka': 6, 'Cola': 1}, stock())
    s, r, _ = order([(mix, 1), (cola, 1)], is21=True); ok('combined shortage refused', s == 409 and r['soldOut'] and stock()['Cola'] == 1, r)
    s, r, _ = order([(cola, 1)]); second = r['order']['id']; _, r, _ = call('/api/guest/menu?station=bar'); ok('shows sold out', all(m['soldOut'] for m in r['menu']), r)
    call('/api/order/void', {'id': second}, boss); ok('void before making returns stock', stock()['Cola'] == 1, stock())
    call('/api/order/void', {'id': second}, boss); ok('second void does nothing', stock()['Cola'] == 1, stock())
    fid, tok = first['order']['id'], first['token']
    ok("cannot read someone else's ticket", call(f'/api/guest/ticket?id={fid}&token=nope')[0] == 404)
    call('/api/order/kitchen', {'id': fid, 'kitchen': 'ready', 'station': 'bar'}, boss)
    ok('customer sees ready', call(f'/api/guest/ticket?id={fid}&token={tok}')[1]['order']['kitchen'] == 'ready')
    call('/api/order/void', {'id': fid}, boss); ok('void after making keeps stock gone', stock()['Vodka'] == 6, stock())
    s, r, _ = call('/api/order', {'poolId': pid, 'items': [{'menuId': cola, 'qty': 1}, {'menuId': burger, 'qty': 1}], 'holdOpen': True, 'empName': 'Boss'}, boss); oid = r['order']['id']
    r = call('/api/order/kitchen', {'id': oid, 'kitchen': 'ready', 'station': 'bar'}, boss)[1]['order']
    call('/api/menu/bulk', {'poolId': pid, 'items': [{'name': 'Mudslide', 'category': 'Frozen', 'price': 0, 'station': 'bar', 'alcohol': True, 'noOrder': True}]}, boss)
    mud = next(m for m in call(f'/api/guest/menu?pool={pid}&station=bar')[1]['menu'] if m['name'] == 'Mudslide')
    ok('a drink with no price is there to read', mud['noOrder'] and mud['alcohol'] and mud['station'] == 'bar', mud)
    s, x, _ = order([(mud['id'], 1)], is21=True); ok('but cannot be ordered for free', s == 409 and "can't be ordered online" in x['error'], x)
    call('/api/menu/update', {'id': mud['id'], 'price': '12', 'noOrder': False}, boss)
    s, x, _ = order([(mud['id'], 1)], is21=True); ok('it can once a manager prices it', s == 200 and x['order']['subtotal'] == 1200, x)
    ok('drink ready does not finish the burger', r['kitchen'] == 'new' and r['prep'] == {'kitchen': 'new', 'bar': 'ready'}, r)
    call('/api/inventory/adjust', {'id': can, 'mode': 'receive', 'amount': 24}, boss); call('/api/inventory/adjust', {'id': vodka, 'mode': 'count', 'amount': 25.4}, boss)
    ok('receive and count', stock() == {'Vodka': 25.4, 'Cola': 24}, stock())
    jpg = '/9j/4AAQ'; before = stock()
    bot = lambda name, *levels, **k: {'match_id': None, 'name': name, 'kind': 'Vodka', 'container': 'bottle', 'size_ml': 750, 'levels': list(levels), 'level_seen': True, 'sure': True, **k}
    def photo(*items, problem=None, who=boss, **k):
        Reader.shelf = {'items': list(items), 'problem': problem}
        s, r, _ = call('/api/inventory/scan', {'poolId': pid, 'photos': [jpg], **k}, who)
        if s != 200: return s, r
        job = r['job']
        for _ in range(100):
            r = call('/api/inventory/scan?job=' + job, cookie=who)[1]
            if r['state'] != 'reading': return s, r
            time.sleep(.05)
    ok('scanning needs bar staff', photo(who=None)[0] == 401 and photo(who=guard)[0] == 403)
    ok('only photos are read', photo(photos=['aGVsbG8='])[0] == 400 and photo(photos=[])[0] == 400 and photo(photos=[jpg] * 11)[0] == 400)
    s, r = photo(bot("Tito's", 1, 0.4), bot('Vodka', 1, 0.5, match_id=vodka), bot('Odd one', 5, -2, sure=False, match_id=999)); sc = r['scan']
    ok('a photo fills in stock by itself', stock()["Tito's"] == 1.4 and stock()['Odd one'] == 1 and len(sc['rows']) == 3, (r, stock()))
    ok('a bottle counted in ounces stays in ounces', stock()['Vodka'] == 38, stock())
    ok('names already in stock go along, nothing else does', '"Vodka"' in json.dumps(Reader.asked[-1]).replace('\\\\"', '"').replace('\\"', '"') and 'Boss' not in json.dumps(Reader.asked[-1]))
    ok('it says what it did not see', any(m['name'] == 'Cola' for m in sc['missing']), sc['missing'])
    tito = next(x['invId'] for x in sc['rows'] if x['name'] == "Tito's")
    fix = lambda inv, **k: call('/api/inventory/scan/fix', {'scanId': sc['id'], 'invId': inv, **k}, boss)
    s, r, _ = fix(tito, qty=3, name="Tito's Handmade"); ok('a count can be corrected', s == 200 and stock()["Tito's Handmade"] == 3, r)
    ok('a bad count is refused', fix(tito, qty='nan')[0] == 400 and fix(vodka, name=' ')[0] == 400)
    n = len(stock()); s, r = photo(bot("Tito's", 1, match_id=tito), bot('Vodka', 1, match_id=vodka), bot('Campari', 1), scanId=sc['id'])
    ok('another photo updates the same scan, and keeps corrections', stock()["Tito's Handmade"] == 3 and stock()['Vodka'] == 25.4 and len(stock()) == n + 1 and r['scan']['id'] == sc['id'], (r, stock()))
    call('/api/inventory/scan/undo', {'scanId': sc['id']}, boss); ok('undo puts stock back', stock() == before, (before, stock()))
    photo(bot('Aperol', 1)); s, r = photo(bot('aperol', .5), bot('Aperol', 1, size_ml=1000))
    ok('the same bottle is never listed twice, a bigger one is its own', len(stock()) == len(before) + 1 and sorted(i['qty'] for i in call(f'/api/bar?poolId={pid}', cookie=boss)[1]['inventory'] if i['name'].lower() == 'aperol') == [.5, 1], stock())
    for i in call(f'/api/bar?poolId={pid}', cookie=boss)[1]['inventory']:
        if i['name'].lower() == 'aperol': call('/api/inventory/delete', {'id': i['id']}, boss)
    s, r = photo(problem='Too dark.'); ok('an empty photo changes nothing', r['scan']['problem'] == 'Too dark.' and not r['scan']['rows'] and stock() == before, r)
    Reader.wait = 1.5; s, r, _ = call('/api/inventory/scan', {'poolId': pid, 'photos': [jpg]}, boss); t0 = time.time(); call('/api/guest/leave', {'code': 'x'}); ok('the club carries on while a photo is read', time.time() - t0 < 1); Reader.wait = 0
    # Cases in by barcode
    upc = '049000028904'; look = lambda c=upc, who=boss: call(f'/api/inventory/barcode?poolId={pid}&code={c}', cookie=who)
    ok('barcodes need bar staff', look(who=None)[0] == 401 and look(who=guard)[0] == 403)
    ok('a misread barcode is refused', look('049000028905')[0] == 400)
    s, r, _ = look(); ok('a new barcode is looked up', r['guess'] == {'name': 'Acme Cola Classic', 'each': 12, 'unit': 'can', 'kind': 'Mixer'} and not r['item'], r)
    ok('only the number goes out', Reader.asked[-1].startswith('/049000028904.json?fields='), Reader.asked[-1])
    ok('an unknown one is not guessed', look('012345678905')[1]['guess'] is None)
    take = lambda who=boss, **k: call('/api/inventory/barcode', {'poolId': pid, 'code': upc, 'each': 12, 'cases': 2, **k}, who)
    soda = menu(name='Canned soda', price=1, category='Drinks')
    s, r, _ = take(name='Acme Cola Classic', unit='can', kind='Mixer', menuId=soda); acme = r['item']['id']
    ok('two cases go in', r['added'] == 24 and stock()['Acme Cola Classic'] == 24, r)
    n = len(Reader.asked); r = look('0' + upc)[1]; ok('next time it is known, however the scanner spells it', r['item']['id'] == acme and r['each'] == 12 and len(Reader.asked) == n, r)
    take(invId=acme, cases=1); ok('another case adds to it', stock()['Acme Cola Classic'] == 36)
    ok('silly numbers are refused', take(invId=acme, each=0)[0] == 400 and take(invId=acme, cases=1.5)[0] == 400 and take(invId=5)[0] == 404)
    call('/api/inventory/adjust', {'id': acme, 'mode': 'count', 'amount': 0}, boss)
    ok('a soda out of stock is sold out on the menu', next(m for m in call(f'/api/guest/menu?pool={pid}')[1]['menu'] if m['id'] == soda)['soldOut'])
    call('/api/inventory/delete', {'id': acme}, boss); call('/api/menu/delete', {'id': soda}, boss)
    ok('nan refused', call('/api/inventory/adjust', {'id': can, 'mode': 'count', 'amount': 'nan'}, boss)[0] == 400)

    srv.kill(); srv.wait(); srv = start()
    ok('everything is still there after a restart', stock() == {'Vodka': 25.4, 'Cola': 24} and len(call('/api/roster')[1]['employees']) == 2, stock())
    bar = {m['name']: m for m in call(f'/api/guest/menu?pool={pid}&station=bar')[1]['menu']}; lem, marg = bar['House Lemonade'], bar['Margarita']
    ok('the printed menu is there to order', sum(1 for m in bar.values() if m['options'] or m['name'] in ('Mudslide', 'Gin & Tonic', "Bee's Knees")) == 16, list(bar))
    call('/api/bar/open', {'poolId': pid, 'open': True}, boss)
    drink = lambda items, **k: call('/api/guest/order', {'poolId': pid, 'pickup': True, 'guestName': 'Ann', 'items': items, **k})
    s, x, _ = drink([{'menuId': lem['id'], 'qty': 1, 'choices': [1, 0]}]); ok('plain sparkling lemonade needs no ID', s == 200 and x['order']['items'][0]['note'] == 'Sparkling, No alcohol' and not x['order']['alcohol'], x)
    s, x, _ = drink([{'menuId': lem['id'], 'qty': 1, 'choices': [1, 1]}]); ok('vodka in it does', s == 403, x)
    s, x, _ = drink([{'menuId': marg['id'], 'qty': 2, 'choices': [0, 1]}]); ok('an alcohol-free margarita does not', s == 200 and 'Alcohol-free' in x['order']['items'][0]['note'], x)
    ok('odd choices count as the default', drink([{'menuId': marg['id'], 'qty': 1, 'choices': [0, 99]}])[0] == 403 and drink([{'menuId': marg['id'], 'qty': 1, 'choices': 'x'}])[0] == 403)
    # The menu follows the shelf. So far the only spirit in stock is vodka, 25.4 oz.
    def now(): return {m['name']: m for m in call(f'/api/guest/menu?pool={pid}&station=bar')[1]['menu']}
    alc = lambda m: next(o for o in m['options'] if o['name'] == 'Alcohol')['choices']
    m = now(); ok('no gin, no gin and tonic', m['Gin & Tonic']['soldOut'] and m["Bee's Knees"]['soldOut'] and not m['Vodka Soda']['soldOut'], m['Gin & Tonic'])
    ok('a margarita can still be alcohol-free', not m['Margarita']['soldOut'] and [bool(c.get('out')) for c in alc(m['Margarita'])] == [True, False], m['Margarita'])
    ok('lemonade can have vodka but not rum', [bool(c.get('out')) for c in alc(m['House Lemonade'])] == [False, False, True] and not m['House Lemonade']['soldOut'], alc(m['House Lemonade']))
    add = lambda name, **k: call('/api/inventory', {'poolId': pid, 'name': name, 'unit': 'bottle', 'qty': 1, **k}, boss)[1]['item']['id']
    teq, sec = add('Patrón Silver', category='Tequila', size=750), add('Cointreau', category='Liqueur', size=750)
    m = now(); ok('tequila and triple sec bring the margarita back', not alc(m['Margarita'])[0].get('out') and not m['Cucumber Margarita']['soldOut'], m['Margarita'])
    s, x, _ = drink([{'menuId': marg['id'], 'qty': 2, 'choices': [0, 0]}], is21=True)
    ok('a sale pours from the bottles', s == 200 and abs(stock()['Patrón Silver'] - (1 - 4 / 25.36)) < .01 and abs(stock()['Cointreau'] - (1 - 2 / 25.36)) < .01, stock())
    call('/api/order/void', {'id': x['order']['id']}, boss); ok('and a cancelled one pours back', stock()['Patrón Silver'] == 1, stock())
    s, x, _ = drink([{'menuId': marg['id'], 'qty': 1, 'choices': [0, 1]}]); ok('alcohol-free pours nothing', s == 200 and stock()['Patrón Silver'] == 1)
    call('/api/inventory/adjust', {'id': teq, 'mode': 'count', 'amount': .2}, boss); two = add('Espolon tequila', qty=.1)
    s, x, _ = drink([{'menuId': marg['id'], 'qty': 3, 'choices': [0, 0]}], is21=True); ok('one bottle runs into the next', s == 200 and stock()['Patrón Silver'] + stock()['Espolon tequila'] < .07, stock())
    s, x, _ = drink([{'menuId': marg['id'], 'qty': 1, 'choices': [0, 0]}], is21=True); ok('then it is sold out', s == 409 and x['soldOut'] and 'Margarita' in x['error'], x)
    r = call(f'/api/bar?poolId={pid}', cookie=boss)[1]; ok('the bar sees why', r['makes'][str(marg['id'])] == {'out': ['Tequila'], 'keys': ['Tequila'], 'left': 0, 'dry': True} and r['makes'][str(m['Vodka Soda']['id'])]['left'] == 16, r['makes'])
    ring = lambda item, choices: call('/api/order', {'poolId': pid, 'items': [{'menuId': item, 'qty': 1, 'choices': choices}], 'holdOpen': True, 'empName': 'Boss'}, boss)[1]['order']
    v = stock()['Vodka']; x = ring(lem['id'], [0, 1]); ok('vodka in a lemonade staff ring up comes off the shelf', stock()['Vodka'] == v - 1.5 and x['alcohol'] and 'Add vodka' in x['items'][0]['mods'], x)
    v = stock()['Vodka']; x = ring(marg['id'], [0, 1]); ok('and an alcohol-free one pours nothing', not x['alcohol'] and not x['stock'], x)
    call('/api/inventory/adjust', {'id': vodka, 'mode': 'count', 'amount': 25.4}, boss)
    d = call('/api/data', cookie=boss)[1]; ok('staff taking orders see what is left', d['makes'][str(marg['id'])]['dry'] and d['makes'][str(marg['id'])]['options'][1]['choices'][0]['out'] and 'stock_scans' not in d, d['makes'][str(marg['id'])])
    time.sleep(.01); _, r, _ = call('/api/employee', {'name': 'Pour', 'role': 'Bartender', 'password': 'ppw', 'poolIds': [pid]}, boss); _, _, pour = call('/api/auth', {'empId': r['employee']['id'], 'password': 'ppw'})
    have = lambda key, on=True, who=pour: call('/api/stock/override', {'poolId': pid, 'key': key, 'on': on}, who)
    ok('saying "we have it" needs staff and a real ingredient', have('Gin', who=None)[0] == 401 and have('Moonshine')[0] == 404)
    ok('lifeguards do not work the bar', have('Gin', who=guard)[0] == 403)
    s, r, _ = have('Gin'); ok('a bartender can say the gin is there, and guests can order it', s == 200 and r['in_stock']['Gin']['by'] == 'Pour' and not now()['Gin & Tonic']['soldOut'] and drink([{'menuId': m['Gin & Tonic']['id'], 'qty': 1}], is21=True)[0] == 200, r)
    ok('nothing else is let through', now()['Mudslide']['soldOut'])
    log = call(f'/api/bar?poolId={pid}', cookie=boss)[1]['log']; ok('it is written down', any(x['reason'] == 'marked' and x['by'] == 'Pour' for x in log), log[:2])
    rum = lambda: [c for c in now()['House Lemonade']['options'][1]['choices'] if c['name'] == 'Add rum'][0]; r0 = rum()
    for k, _ in r0.get('short', []): have(k)
    ok('a sold-out extra can be put back the same way', r0.get('out') and r0['short'] and not rum().get('out'), r0)
    for k, _ in r0.get('short', []): have(k, False)
    have('Gin', False); ok('and can be taken back', now()['Gin & Tonic']['soldOut'])
    have('Gin'); gin = add('Beefeater', category='Gin', qty=1); call('/api/inventory/adjust', {'id': gin, 'mode': 'count', 'amount': 0}, boss)
    ok('counting it puts the real number back in charge', now()['Gin & Tonic']['soldOut'] and 'Gin' not in call(f'/api/bar?poolId={pid}', cookie=boss)[1]['pool']['in_stock']); call('/api/inventory/delete', {'id': gin}, boss)
    sold = lambda item, on=True, who=pour: call('/api/menu/sold-out', {'id': item, 'on': on}, who)[0]
    lid = m['House Lemonade']['id']
    ok('the sold out switch needs staff, and the bar team for bar drinks', sold(lid, who=None) == 401 and sold(lid, who=guard) == 403 and sold(1) == 404)
    ok('staff can switch a drink to sold out', sold(lid) == 200 and now()['House Lemonade']['soldOut'])
    s, r, _ = drink([{'menuId': lid, 'qty': 1}]); ok('and guests cannot order it', s == 409 and r['soldOut'], r)
    call('/api/menu/update', {'id': lid, 'desc': 'Fresh'}, boss); ok('editing it leaves the switch alone', now()['House Lemonade']['soldOut'])
    ok('it goes back on sale', sold(lid, False) == 200 and not now()['House Lemonade']['soldOut'] and drink([{'menuId': lid, 'qty': 1}])[0] == 200)
    log = call(f'/api/bar?poolId={pid}', cookie=boss)[1]['log']; ok('both are in the history', [x['reason'] for x in log if x['reason'] in ('soldout', 'backon')][:2] == ['backon', 'soldout'])
    _, r, _ = call('/api/menu', {'poolId': pid, 'name': 'Test Pretzel', 'price': 5, 'category': 'Snacks'}, boss); sid = r['item']['id']
    ok('lifeguards can switch snacks', sold(sid, who=guard) == 200); call('/api/menu/delete', {'id': sid}, boss)
    pour_id = next(e['id'] for e in call('/api/data', cookie=boss)[1]['employees'] if e['name'] == 'Pour'); call('/api/employee/delete', {'id': pour_id}, boss)
    # Wait times, and the screen that shows only food
    tickets = lambda who=boss: call(f'/api/orders?poolId={pid}', cookie=who)[1]
    call('/api/bar/open', {'poolId': pid, 'open': True}, boss)
    made = [call('/api/menu', {'poolId': pid, 'name': n, 'price': 5, 'category': c}, boss)[1]['item']['id'] for n, c in (('Hot Dog', 'Grill'), ('Cola Can', 'Drinks'), ('Day Pass', 'Passes')) if not time.sleep(.01)]
    dog, can, dp = made
    ringup = lambda *ids: call('/api/order', {'poolId': pid, 'items': [{'menuId': i, 'qty': 1} for i in ids], 'holdOpen': True, 'empName': 'Boss'}, boss)[1]['order']
    o = ringup(dog, can); ok('food goes to the food screen, soda to the drinks one', [li['station'] for li in o['items']] == ['kitchen', 'bar'] and set(o['prep']) == {'kitchen', 'bar'}, o)
    ok('a pass leaves nothing to make', ringup(dp)['kitchen'] == 'served')
    call('/api/bar/open', {'poolId': pid, 'open': False}, boss); ok('with the bar closed, soda is not lost', ringup(can)['items'][0]['station'] == 'kitchen'); call('/api/bar/open', {'poolId': pid, 'open': True}, boss)
    mins = lambda o, st: round((o['eta'][st]['due'] - o['createdTs']) / 60000)
    ok('each side gets its own time', mins(o, 'kitchen') >= 15 and mins(o, 'bar') >= 5 and o['eta']['bar']['load'] > 1, o['eta'])
    setw = lambda st, n, who=boss: call('/api/wait', {'poolId': pid, 'station': st, 'mins': n}, who)
    ok('staff set the wait for new orders', setw('kitchen', 35)[1]['waits']['kitchen']['mins'] == 35 and mins(ringup(dog), 'kitchen') == 35 and call(f'/api/guest/menu?pool={pid}')[1]['pool']['waits']['kitchen'] == 35)
    ok('silly waits are refused', setw('kitchen', 0)[0] == 400 and setw('kitchen', 500)[0] == 400 and setw('roof', 5)[0] == 400)
    ok('and can go back to automatic', setw('kitchen', None)[1]['waits']['kitchen']['set'] is False)
    ok('lifeguards do not set drink times', setw('bar', 9, guard)[0] == 403 and call('/api/wait', {'poolId': pid, 'station': 'bar', 'mins': 9})[0] == 401)
    nudge = lambda o, add, st=None, who=boss: call('/api/order/eta', {'id': o['id'], 'add': add, 'station': st}, who)
    s, r, _ = nudge(o, 5, 'kitchen'); ok('staff move one order later', s == 200 and mins(r['order'], 'kitchen') == mins(o, 'kitchen') + 5 and r['order']['eta']['kitchen']['first'] == o['eta']['kitchen']['first'] and mins(r['order'], 'bar') == mins(o, 'bar'), r)
    r = nudge(o, -60, 'kitchen')[1]['order']; ok('but never into the past', r['eta']['kitchen']['due'] > time.time() * 1000, r['eta'])
    s, r, _ = drink([{'menuId': lid, 'qty': 1}]); g, tok = r['order'], r['token']; nudge(g, 10)
    v = call(f"/api/guest/ticket?id={g['id']}&token={tok}")[1]['order']; ok('the guest sees the new time', g['due'] and v['due'] - g['due'] == 600000, (g['due'], v['due']))
    for st in ('preparing', 'ready'): call('/api/order/kitchen', {'id': g['id'], 'kitchen': st, 'station': 'bar'}, boss)
    ok('a finished order has no wait left', call(f"/api/guest/ticket?id={g['id']}&token={tok}")[1]['order']['due'] is None and nudge(g, 5)[0] == 409)
    dev = call('/api/kds-token', {'label': 'Grill', 'poolId': pid, 'station': 'kitchen'}, boss)[1]['device']
    def keyed(path, body=None):
        q = urllib.request.Request(f'http://127.0.0.1:{PORT}{path}', json.dumps(body).encode() if body else None, {'X-Device-Token': dev['token'], 'Content-Type': 'application/json'})
        with urllib.request.urlopen(q) as x: return json.load(x)
    ok('a paired food screen knows what it is, and can change times', keyed(f'/api/orders?poolId={pid}')['device']['station'] == 'kitchen' and keyed('/api/order/eta', {'id': o['id'], 'add': 5, 'station': 'kitchen'})['ok'] and keyed('/api/wait', {'poolId': pid, 'station': 'kitchen', 'mins': 20})['ok'])
    setw('kitchen', None); call('/api/kds-token/revoke', {'id': dev['id']}, boss)
    for i in made: call('/api/menu/delete', {'id': i}, boss)
    w = subprocess.run([sys.executable, '-c', '''import waits
M = 60000; now = 10**9
def o(took, load=1, **k): return {'poolId': 1, 'status': 'open', 'createdTs': now - 10**8, 'prep': {'bar': 'ready'}, 'times': {'bar': {'readyTs': now - 10**8 + int(took * M)}}, 'eta': {'bar': {'load': load}}, **k}
assert waits.learned([o(9)] * 4, 1, 'bar')[0] == 5                      # too few to trust
assert waits.learned([o(9)] * 5, 1, 'bar')[0] == 9
assert waits.learned([o(18, 2)] * 5, 1, 'bar')[0] == 9                  # slow because it was busy
assert waits.learned([o(.1)] * 9 + [o(500)] * 9, 1, 'bar') == (5, 0)    # tapped through, or forgotten
assert waits.learned([o(9, status='void')] * 9, 1, 'bar')[1] == 0
q = lambda age: {'poolId': 1, 'createdTs': now - age * M, 'prep': {'bar': 'new'}}
assert waits.ahead([q(1), q(5), q(200)], 1, 'bar', now) == 2
p = {'id': 1, 'wait_set': {'bar': {'mins': 25, 'date': 'mon'}}}
assert waits.current({'orders': []}, p, 'bar', now, 'mon')['mins'] == 25 and waits.current({'orders': []}, p, 'bar', now, 'tue')['mins'] == 5
'''], cwd=ROOT, capture_output=True, text=True); ok('waits learn from real orders and forget yesterday', w.returncode == 0, w.stderr[-400:])
    g = call('/api/data', cookie=guard)[1]; b = call('/api/data', cookie=boss)[1]
    ok('lifeguards are not sent the bar', g['inventory'] == g['menu'] == [] and g['makes'] == g['waits'] == {} and b['inventory'] and b['menu'] and not any('items' in o for o in g['orders']), list(g))
    gear = next(p for p in g['pools'] if p['id'] == pid)['equipment']; ok('there is equipment to check from the start', 'Life ring' in [x['name'] for x in gear], gear)
    look_over = lambda states, who=guard, **k: call('/api/equipment/check', {'poolId': pid, 'items': states, **k}, who)
    alerts = lambda: [n for n in call('/api/data', cookie=boss)[1]['notifications'] if n['title'] == 'Pool equipment needs attention']
    good = {str(x['id']): 'ok' for x in gear}; ring = str(gear[0]['id'])
    ok('an equipment check needs sign-in and an answer for everything', look_over(good, None)[0] == 401 and look_over({ring: 'ok'})[0] == 400 and look_over({**good, ring: 'fine'})[0] == 400 and look_over(None)[0] == 400)
    ok('all good raises nothing', look_over(good)[0] == 200 and not alerts())
    s, r, _ = look_over({**good, ring: 'missing'}, notes='Gone since lunch'); ok('something missing tells the manager once', s == 200 and look_over({**good, ring: 'missing'})[0] == 200 and len(alerts()) == 1 and 'Life ring is missing' in alerts()[0]['message'], alerts())
    ok('managers see every check, lifeguards the latest', len(call('/api/data', cookie=boss)[1]['equipment_checks']) == 3 and len(call('/api/data', cookie=guard)[1]['equipment_checks']) == 1)
    ok('only managers change the list', call('/api/equipment', {'poolId': pid, 'name': 'X'}, guard)[0] == 403 and call('/api/equipment/delete', {'poolId': pid, 'id': gear[0]['id']}, guard)[0] == 403)
    s, r, _ = call('/api/equipment', {'poolId': pid, 'name': 'Backboard'}, boss); ok('a manager can add equipment', s == 200 and r['equipment'][-1]['name'] == 'Backboard' and len(r['equipment']) == len(gear) + 1 and call('/api/equipment', {'poolId': pid, 'name': 'backboard'}, boss)[0] == 400, r)
    ok('a new item has to be answered too', look_over(good)[0] == 400)
    s, r, _ = call('/api/equipment/delete', {'poolId': pid, 'id': r['equipment'][-1]['id']}, boss); ok('and take it off again', s == 200 and r['equipment'] == gear, r)
    follow = lambda on, who=boss: call('/api/bar/follow-stock', {'poolId': pid, 'on': on}, who)[0]
    ok('only managers stop the menu following stock', follow(False, guard) == 403 and follow(False) == 200 and not now()['Gin & Tonic']['soldOut'] and drink([{'menuId': marg['id'], 'qty': 1}], is21=True)[0] == 200); follow(True)
    call('/api/menu/update', {'id': marg['id'], 'recipe': [{'pour': 'Vodka', 'amount': 1}, {'pour': 'Moonshine', 'amount': 1}, {'invId': sec, 'amount': .1}]}, boss)
    ok('a recipe can mix kinds and exact bottles', call(f'/api/bar?poolId={pid}', cookie=boss)[1]['makes'][str(marg['id'])]['left'] > 0)
    for i in call(f'/api/bar?poolId={pid}', cookie=boss)[1]['inventory']: call('/api/inventory/delete', {'id': i['id']}, boss)
    ok('before anything is counted, everything can be ordered', not any(x['soldOut'] for x in now().values()))
    call('/api/menu/delete', {'id': marg['id']}, boss); srv.kill(); srv.wait(); srv = start()
    ok('a drink the manager removes stays removed', 'Margarita' not in [m['name'] for m in call(f'/api/guest/menu?pool={pid}&station=bar')[1]['menu']])
    ok('still signed in after a restart', call('/api/me', cookie=boss)[0] == 200)
    snap = json.load(open(os.path.join(VOL, 'data.json')))
    ok('junk restore refused', call('/api/restore', {'data': {'a': 1}}, boss)[0] == 400); ok('guard cannot restore', call('/api/restore', {'data': snap}, guard)[0] == 403)
    call('/api/employee/delete', {'id': gid}, boss); s, r, _ = call('/api/restore', {'data': snap}, boss); ok('restore brings people back', s == 200 and r['employees'] == 2, r)
    old = json.loads(json.dumps(snap)); b = next(e for e in old['employees'] if e['id'] == boss_id); b.update(id=555, role='Lifeguard', password='leaked')
    s, r, boss = call('/api/restore', {'data': old}, boss); now = {e['id']: e for e in json.load(open(os.path.join(VOL, 'data.json')))['employees']}
    ok('old backup cannot demote whoever loads it', s == 200 and 555 in now and boss_id not in now and now[555]['role'] == 'Manager', r)
    ok('they stay signed in with their new password', call('/api/me', cookie=boss)[0] == 200 and call('/api/auth', {'empId': 555, 'password': 'bosspw'})[0] == 200 and call('/api/auth', {'empId': 555, 'password': 'leaked'})[0] == 401)
    stranger = json.loads(json.dumps(snap)); stranger['employees'] = [e for e in stranger['employees'] if e['id'] != boss_id]
    s, r, boss = call('/api/restore', {'data': stranger}, boss); ok('someone missing from the file is kept', s == 200 and r['employees'] == 2 and call('/api/me', cookie=boss)[0] == 200, r); boss_id = 555
    s, r, gone = call('/api/logout', {}, boss); ok('signing out ends the session on that device', s == 200 and call('/api/data', cookie=gone or '')[0] == 401, (r, gone))
    for i in range(10): call('/api/auth', {'empId': boss_id, 'password': 'bad'}, ip='6.6.6.6')
    ok('guessing is stopped', call('/api/auth', {'empId': boss_id, 'password': 'bosspw'}, ip='6.6.6.6')[0] == 429)
    ok('others on the same wifi still get in', call('/api/auth', {'empId': gid, 'password': 'gpw'}, ip='6.6.6.6')[0] == 200)
finally:
    srv.kill(); err = srv.stderr.read().decode(); shutil.rmtree(VOL, ignore_errors=True)
ok('no server errors', 'Traceback' not in err, err[-900:])
print(f'\n{len(fails)} failed'); sys.exit(bool(fails))
