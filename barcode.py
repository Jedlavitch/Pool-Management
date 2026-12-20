"""Barcodes on cases and bottles: tidy the number, and look up what it is.

Only the number goes out, to Open Food Facts, a free public product list. The club
remembers every barcode once somebody has received it, so each is looked up once.
"""
import json, os, re, urllib.request

LOOKUP = os.environ.get('PRODUCT_LOOKUP_URL', 'https://world.openfoodfacts.org/api/v2/product/')


def tidy(code):
    """One spelling per barcode, or None if it was misread. UPC-A, EAN and case
    codes end in a check digit; store and distributor labels can be anything."""
    code = re.sub(r'\s', '', str(code or '')).upper()
    if code.isdigit() and len(code) in (12, 13, 14):
        code = code.zfill(14)
        total = sum(int(d) * (3 if n % 2 == 0 else 1) for n, d in enumerate(code[:13]))
        return code if (10 - total % 10) % 10 == int(code[13]) else None
    return code if re.fullmatch(r'[0-9A-Z.\-]{4,40}', code) else None


def look_up(code):
    """{'name', 'unit', 'each', 'kind'} as a first guess, or None."""
    if not code.isdigit():
        return None
    short = code.lstrip('0').zfill(8 if len(code) == 8 else 12)
    try:
        req = urllib.request.Request(f'{LOOKUP}{short}.json?fields=product_name,brands,quantity,categories_tags',
                                     headers={'User-Agent': 'StockLookup/1.0'})
        with urllib.request.urlopen(req, timeout=6) as r:
            p = json.loads(r.read(200000)).get('product') or {}
        name, brand = (' '.join(str(p.get(k) or '').split()) for k in ('product_name', 'brands'))
        brand = brand.split(',')[0].strip()
        if not name and not brand:
            return None
        if brand and brand.lower() not in name.lower():
            name = f'{brand} {name}'.strip()
        size, tags = str(p.get('quantity') or '').lower(), ' '.join(map(str, p.get('categories_tags') or []))
        pack = re.search(r'\b(\d{1,3})\s*(?:x|×|\*|-?\s*(?:pack|pk|ct|count|cans?|bottles?)\b)', size)
        each = int(pack.group(1)) if pack else 1
        return {'name': name[:60], 'each': each if 1 <= each <= 500 else 1,
                'unit': 'bottle' if 'bottle' in size else 'can',
                'kind': 'Beer' if re.search(r'\ben:beers\b', tags) else 'Wine' if re.search(r'\ben:wines\b', tags) else 'Mixer'}
    except (OSError, ValueError, AttributeError, TypeError):
        return None
