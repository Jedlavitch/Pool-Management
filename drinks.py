"""The printed pool bar menu, and the choices a guest can make on each drink.

The printed menu has no prices, so drinks start at $0 until a manager sets one.
A choice can change whether a drink counts as alcohol: 'adds' puts some in,
'free' takes it out. The server goes by that when it asks for 21 or older.
"""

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


def picked(item, choices):
    """(note for the bar, is it alcohol) for one drink as the guest wants it.
    Anything missing or out of range falls back to the first choice."""
    names, alcohol = [], bool(item.get('alcohol'))
    options = item.get('options') or []
    chosen = []
    for i, opt in enumerate(options):
        n = choices[i] if isinstance(choices, list) and i < len(choices) else 0
        if type(n) is not int or not 0 <= n < len(opt['choices']):
            n = 0
        chosen.append(opt['choices'][n])
        names.append(opt['choices'][n]['name'])
    if any(c.get('free') for c in chosen):
        alcohol = False
    if any(c.get('adds') for c in chosen):
        alcohol = True
    return ', '.join(names), alcohol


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
