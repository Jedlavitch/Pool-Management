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
    env.update(PORT=str(PORT), RAILWAY_PUBLIC_DOMAIN='pool.test', RAILWAY_VOLUME_MOUNT_PATH=VOL, **extra)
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
    for f in ('data.json', '.secret', 'server.py', 'backups/x.json', '.git/config', 'README.md', '../data.json', 'photos/../data.json'):
        ok(f'private file refused: {f}', call('/' + f, cookie=boss)[0] == 404)
    for f in ('', 'bar', 'bar-stock', 'order', 'maralavitchstaff', 'kds', 'pos-shared.js', 'jsQR.js', 'standalone.js', 'sw.js', 'manifest.json'):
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
    ok('drink ready does not finish the burger', r['kitchen'] == 'new' and r['prep'] == {'kitchen': 'new', 'bar': 'ready'}, r)
    call('/api/inventory/adjust', {'id': can, 'mode': 'receive', 'amount': 24}, boss); call('/api/inventory/adjust', {'id': vodka, 'mode': 'count', 'amount': 25.4}, boss)
    ok('receive and count', stock() == {'Vodka': 25.4, 'Cola': 24}, stock())
    ok('nan refused', call('/api/inventory/adjust', {'id': can, 'mode': 'count', 'amount': 'nan'}, boss)[0] == 400)

    srv.kill(); srv.wait(); srv = start()
    ok('everything is still there after a restart', stock() == {'Vodka': 25.4, 'Cola': 24} and len(call('/api/roster')[1]['employees']) == 2, stock())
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
