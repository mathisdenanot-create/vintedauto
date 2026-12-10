"""Legacy automatic enqueue disabled. Keep rule matching for offline analysis."""
from decimal import Decimal, InvalidOperation


def rule_matches_item(rule, item):
    if rule.get('active') != 1:
        return False
    def norm(s): return str(s or '').strip().casefold()
    if rule.get('keywords') and not any(k.strip() in norm(item.get('title'))+' '+norm(item.get('brand')) for k in norm(rule['keywords']).split(',') if k.strip()):
        return False
    for k in ('brand','condition','category'):
        if rule.get(k) and norm(rule[k]) not in norm(item.get(k)): return False
    for k in ('size','seller_country'):
        if rule.get(k) and norm(rule[k]) != norm(item.get(k)): return False
    try:
        p = Decimal(str(item.get('price'))); m = Decimal(str(rule.get('max_price_eur')))
        if not p.is_finite() or not m.is_finite() or p <= 0 or p > m: return False
        if rule.get('min_seller_rating') is not None:
            rating = Decimal(str(item.get('seller_rating')))
            if not rating.is_finite() or rating < Decimal(str(rule['min_seller_rating'])): return False
        return int(rule.get('purchased_quantity') or 0) < int(rule.get('max_quantity') or 0)
    except (InvalidOperation, ValueError, TypeError): return False


def enqueue_matching_rules(con, log, *, client_id, item):
    return []


def on_new_item(con, log, item, client_id=None):
    return []
