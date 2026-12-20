"""How long food and drinks take: learned from past orders, changeable by staff.

Times are in minutes. An order keeps, for each station it needs, when that
station was promised to be done ('due', in ms) and what the first promise was,
so a manager can see how often the promise was kept.
"""
from statistics import median

START = {'bar': 5, 'kitchen': 15}      # until there are enough real orders to go on
ENOUGH, RECENT = 5, 40                 # orders needed before trusting them, and how many to look at
LONGEST = 120
WORKING = ('new', 'preparing')


def load_of(qty, ahead):
    """How heavy an order is next to a single quick one with nobody in front."""
    return 1 + .5 * min(ahead, 8) + .1 * max(0, min(qty, 20) - 2)


def _qty(order, station):
    return sum(li.get('qty') or 1 for li in order.get('items', []) if (li.get('station') or 'kitchen') == station)


def _prep(order):
    return order.get('prep') or ({'kitchen': order['kitchen']} if order.get('kitchen') else {})


def took(order, station):
    """Minutes from ordering to ready, or None when nobody really timed it."""
    if order.get('status') == 'void' or station not in _prep(order):
        return None
    done = ((order.get('times') or {}).get(station) or {}).get('readyTs')
    if not done and len(_prep(order)) == 1:
        done = order.get('readyTs')
    if not done or not order.get('createdTs'):
        return None
    mins = (done - order['createdTs']) / 60000
    # Tapped through in seconds, or forgotten on the screen: neither says anything.
    return mins if .5 <= mins <= 90 else None


def learned(orders, pool_id, station):
    """(minutes a single quick order takes, how many orders that rests on)"""
    seen = []
    for o in orders:                                    # newest first
        if o.get('poolId') != pool_id:
            continue
        m = took(o, station)
        if m is not None:
            seen.append(m / (((o.get('eta') or {}).get(station) or {}).get('load') or 1))
            if len(seen) == RECENT:
                break
    return (median(seen) if len(seen) >= ENOUGH else START[station]), len(seen)


def ahead(orders, pool_id, station, now):
    """Tickets still being worked on. Ones older than 90 minutes were forgotten, not queued."""
    return sum(1 for o in orders if o.get('poolId') == pool_id and o.get('status') != 'void'
               and _prep(o).get(station) in WORKING and now - (o.get('createdTs') or 0) < 90 * 60000)


def set_by_staff(pool, station, today):
    """A wait staff typed in for today. It is gone tomorrow, so a rush can't linger."""
    w = (pool.get('wait_set') or {}).get(station)
    return w if w and w.get('date') == today else None


def current(data, pool, station, now, today, qty=1):
    """What somebody ordering right now should be told."""
    mine = set_by_staff(pool, station, today)
    orders = data.get('orders', [])
    load = load_of(qty, ahead(orders, pool['id'], station, now))
    unit, n = learned(orders, pool['id'], station)
    auto = max(1, min(LONGEST, round(unit * load)))
    return {'mins': mine['mins'] if mine else auto, 'auto': auto, 'set': bool(mine),
            'by': mine.get('by', '') if mine else '', 'learned': n >= ENOUGH, 'load': round(load, 2)}


def promise(data, order, today):
    """Give a new order its times. Call before it joins data['orders']."""
    pool = next((p for p in data.get('pools', []) if p['id'] == order.get('poolId')), None)
    if not pool:
        return
    order['eta'] = {}
    for st in order.get('prep') or {}:
        w = current(data, pool, st, order['createdTs'], today, _qty(order, st))
        due = order['createdTs'] + w['mins'] * 60000
        order['eta'][st] = {'due': due, 'first': due, 'load': w['load']}


def change(order, stations, add, now, by):
    """Staff moving an order's time. Later than now always, and from now if it was already late."""
    moved = False
    for st in stations:
        if _prep(order).get(st) not in WORKING:
            continue
        e = order.setdefault('eta', {}).setdefault(st, {})
        was = e.get('due') or now
        due = max(was, now) + add * 60000 if add > 0 else was + add * 60000
        e['due'] = int(min(max(due, now + 60000), now + LONGEST * 60000))
        e.setdefault('first', e['due'])
        e['by'] = by
        moved = True
    return moved


def stamp(order, stations, state, now):
    """Note when each station started and finished. A recalled ticket keeps its first finish."""
    for st in stations:
        t = order.setdefault('times', {}).setdefault(st, {})
        if state in WORKING:
            t.pop('readyTs', None)
            if state == 'preparing':
                t.setdefault('startedTs', now)
        elif state in ('ready', 'served'):
            t.setdefault('readyTs', now)


def due_of(order):
    """When the whole order should be ready, or None once it is (or was never timed)."""
    prep = _prep(order)
    left = [(order.get('eta') or {}).get(st, {}).get('due') for st, s in prep.items() if s in WORKING]
    return max((d for d in left if d), default=None)
