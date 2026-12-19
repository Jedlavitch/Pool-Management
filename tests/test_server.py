#!/usr/bin/env python3
"""End-to-end check of the live rules, run against a throwaway server as a public host.

    python3 tests/test_server.py
"""
import json, os, shutil, socket, subprocess, sys, tempfile, time, urllib.error, urllib.request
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

srv = start()
try:
    _, r, _ = call('/api/roster'); ok('volume is found without DATA_DIR', r['storage_warning'] == '', r)
    s, r, _ = call('/api/employee', {'name': 'Guard', 'role': 'Lifeguard', 'password': 'x'}); ok('first account must be a manager', s == 400, r)
    s, r, boss = call('/api/employee', {'name': 'Boss', 'role': 'Manager', 'password': 'bosspw'})
    ok('first manager is signed in', s == 200 and boss and 'password' not in r['employee'], r); boss_id = r['employee']['id']
    for f in ('data.json', '.secret', '.vapid', 'webpush.py', 'server.py', 'backups/x.json', '.git/config', 'README.md', '../data.json', 'photos/../data.json'):
        ok(f'private file refused: {f}', call('/' + f, cookie=boss)[0] == 404)
    ok('front page is the home screen, not management', b'id="cards"' in call('/')[1])
    ok('management has its own address', b'page-title' in call('/maralavitchmanagement')[1])
    for f in ('', 'bar', 'bar-stock', 'order', 'maralavitchstaff', 'kds', 'tag-signs', 'pos-shared.js', 'jsQR.js', 'standalone.js', 'sw.js', 'manifest.json'):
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
