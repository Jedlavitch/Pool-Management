"""The printed pool bar menu, and the choices a guest can make on each drink.

The printed menu has no prices, so drinks start at $0 until a manager sets one.
A choice can change whether a drink counts as alcohol: 'adds' puts some in,
'free' takes it out. The server goes by that when it asks for 21 or older.

What a drink pours is named by kind ("Tequila"), not by bottle, so it works with
whichever brand is on the shelf today.
"""
import re

# What a drink can ask for. The first four are told by the name on the bottle.
NAMED = {'Coconut rum': r'malibu|coconut rum|parrot bay',
         'Triple sec': r'triple sec|cointreau|grand marnier|cura[cç]ao|orange liqueur',
         'Coffee liqueur': r'kahl[uú]a|coffee liqueur|mr\.? black|tia maria',
         'Irish cream': r"bailey|irish cream"}
SPIRITS = {'Vodka': 'vodka', 'Gin': 'gin', 'Rum': 'rum', 'Tequila': 'tequila', 'Mezcal': 'mezcal',
           'Whiskey': 'whiske?y|bourbon|scotch|rye', 'Brandy': 'brandy|cognac', 'Vermouth': 'vermouth'}
POURS = tuple(SPIRITS) + tuple(NAMED)
SPIKE_OZ, OZ = 1.5, 29.5735

# Ounces in one of each printed drink, until a manager changes them.
RECIPES = {
    'Margarita': {'Tequila': 2, 'Triple sec': 1}, 'Cucumber Margarita': {'Tequila': 2},
    'Hard Lemonade': {'Vodka': 1.5}, 'Pool Party Punch': {'Coconut rum': 2}, "Bee's Knees": {'Gin': 2},
    'Gin & Tonic': {'Gin': 1.5}, 'Vodka Soda': {'Vodka': 1.5}, 'Piña Colada': {'Rum': 2},
    'Mudslide': {'Vodka': 1, 'Coffee liqueur': 1, 'Irish cream': 1},
}

RIM = {'name': 'Rim', 'choices': [{'name': 'Salt rim'}, {'name': 'Tajín rim'}, {'name': 'No rim'}]}
SALT = {'name': 'Rim', 'choices': [{'name': 'Salt rim'}, {'name': 'No rim'}]}
FIZZ = {'name': 'Style', 'choices': [{'name': 'Still'}, {'name': 'Sparkling'}]}
MADE = {'name': 'Alcohol', 'choices': [{'name': 'With alcohol'}, {'name': 'Alcohol-free', 'free': True}]}
SPIKE = {'name': 'Alcohol', 'choices': [{'name': 'No alcohol'}, {'name': 'Add vodka', 'adds': True},
                                        {'name': 'Add rum', 'adds': True}]}
SPLASH = {'name': 'Splash', 'choices': [{'name': 'No splash'}, {'name': 'Cranberry'}, {'name': 'Grapefruit'}]}
FLAVOR = {'name': 'Flavor', 'choices': [{'name': 'Classic'}, {'name': 'Strawberry'}]}

C, F, L = 'Cocktails', 'Frozen', 'Lemonades & Mocktails'
# section, alcohol, name, description, choices
DRINKS = [
    (C, True, 'Margarita', 'Blanco tequila, fresh lime, triple sec and agave. Salt rim.', [SALT, MADE]),
    (C, True, 'Cucumber Margarita', 'Tequila with fresh cucumber, lime and agave. Salt or Tajín rim.', [RIM, MADE]),
    (C, True, 'Hard Lemonade', 'Vodka and our house lemonade, still or sparkling.', [FIZZ]),
    (C, True, 'Pool Party Punch', 'Coconut rum, pineapple and orange with a grenadine sunset.', [MADE]),
    (C, True, "Bee's Knees", 'Gin, fresh lemon and honey, shaken and served up.', []),
    (C, True, 'Gin & Tonic', 'Gin, tonic and a squeeze of fresh lime.', []),
    (C, True, 'Vodka Soda', 'Vodka, soda water and fresh lime. Add a splash of cranberry or grapefruit.', [SPLASH]),
    (F, True, 'Piña Colada', 'Rum, pineapple and cream of coconut. Ask for it virgin or with strawberry.', [FLAVOR, MADE]),
    (F, True, 'Mudslide', 'Vodka, coffee liqueur and Irish cream blended with vanilla ice cream.', []),
    (F, False, 'Strawberry Watermelon Slush', 'Frozen watermelon, strawberry and lime. Add vodka or rum for grown-ups.', [SPIKE]),
    (L, False, 'House Lemonade', 'Fresh lemon, still or sparkling.', [FIZZ, SPIKE]),
    (L, False, 'House Limeade', 'Fresh lime, still or sparkling.', [FIZZ, SPIKE]),
    (L, False, 'Strawberry Lemonade', 'Muddled strawberries and fresh lemon.', [SPIKE]),
    (L, False, 'Raspberry Lemonade', 'Muddled raspberries and fresh lemon.', [SPIKE]),
    (L, False, 'Watermelon Lemonade', 'Fresh watermelon juice, lemon and mint.', [SPIKE]),
    (L, False, 'Virgin Margarita', 'Lime and agave topped with seltzer. Salt rim.', [SALT]),
]


def pour_of(stock):
    """Which of POURS a stock item is, or ''. What a manager set wins."""
    kind, name = stock.get('category') or '', (stock.get('name') or '').lower()
    if kind in NAMED:
        return kind
    for pour, words in NAMED.items():
        if re.search(words, name):
            return pour
    if kind:
        return kind if kind in SPIRITS else ''
    return next((p for p, words in SPIRITS.items() if re.search(rf'\b(?:{words})\b', name)), '')


def ounces(stock):
    """Ounces in one of whatever it is counted in. 0 if it can't be poured by the ounce."""
    unit = (stock.get('unit') or '').strip().lower()
    if unit in ('oz', 'ounce', 'ounces'):
        return 1
    if unit in ('ml',):
        return 1 / OZ
    if unit in ('l', 'liter', 'litre', 'liters', 'litres'):
        return 1000 / OZ
    return (stock.get('size') or 750) / OZ if unit in ('bottle', 'bottles', 'each', '') else 0


def uses(item, choices, stock):
    """What one drink takes, made the way the guest wants it: [{'invId' or 'pour', 'amount'}]."""
    rows = [r for r in item.get('recipe') or [] if r.get('pour') or r.get('invId') in stock]
    chosen = made(item, choices)
    if any(c.get('free') for c in chosen):
        rows = [r for r in rows if r.get('invId') in stock and not pour_of(stock[r['invId']])]
    for c in chosen:
        if c.get('adds'):
            pour = next((p for p in SPIRITS if p.lower() in c['name'].lower()), None)
            if pour:
                rows = rows + [{'pour': pour, 'amount': SPIKE_OZ}]
    return rows


def made(item, choices):
    """The choice picked for each option. Missing or out of range means the first."""
    out = []
    for i, opt in enumerate(item.get('options') or []):
        n = choices[i] if isinstance(choices, list) and i < len(choices) else 0
        out.append(opt['choices'][n if type(n) is int and 0 <= n < len(opt['choices']) else 0])
    return out


def picked(item, choices):
    """(note for the bar, is it alcohol) for one drink as the guest wants it.
    Anything missing or out of range falls back to the first choice."""
    alcohol, chosen = bool(item.get('alcohol')), made(item, choices)
    if any(c.get('free') for c in chosen):
        alcohol = False
    if any(c.get('adds') for c in chosen):
        alcohol = True
    return ', '.join(c['name'] for c in chosen), alcohol


def add_printed_menu(data, new_id):
    """Put the printed drinks on the club's bar menu, once. After that the menu
    is the manager's, so one they delete stays deleted."""
    pool = next((p for p in data.get('pools', []) if 'lavitch' in (p.get('name') or '').lower()
                 and any(m.get('poolId') == p['id'] for m in data.get('menu', []))), None)
    if not pool or data.get('printed_menu_added'):
        return 0
    have = {(m.get('name') or '').strip().lower() for m in data['menu']
            if m.get('poolId') == pool['id'] and m.get('station') == 'bar'}
    new = [{'id': new_id + i, 'poolId': pool['id'], 'name': name, 'price': 0, 'category': section,
            'emoji': '', 'desc': desc, 'taxable': True, 'active': True, 'station': 'bar',
            'alcohol': alcohol, 'noOrder': False, 'recipe': [], 'options': options}
           for i, (section, alcohol, name, desc, options) in enumerate(DRINKS) if name.lower() not in have]
    data['menu'].extend(new)
    data['printed_menu_added'] = True
    return len(new)


def add_printed_recipes(data):
    """Say what the printed drinks pour, once. A drink somebody already linked to
    stock is left alone, and later changes are the manager's."""
    if data.get('printed_recipes_added') or not data.get('printed_menu_added'):
        return 0
    n = 0
    for m in data['menu']:
        pours = RECIPES.get((m.get('name') or '').strip())
        if pours and m.get('station') == 'bar' and not m.get('recipe'):
            m['recipe'] = [{'pour': p, 'amount': oz} for p, oz in pours.items()]
            n += 1
    data['printed_recipes_added'] = True
    return n
