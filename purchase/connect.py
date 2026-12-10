"""Manual navigation only. No account-linking claim, no credentials or cookies."""
from urllib.parse import urlsplit

VINTED_URL = 'https://www.vinted.fr/'
HOSTS = frozenset({'www.vinted.fr','vinted.fr','www.vinted.be','vinted.be','www.vinted.es','vinted.es','www.vinted.it','vinted.it','www.vinted.de','vinted.de','www.vinted.nl','vinted.nl','www.vinted.pt','vinted.pt','www.vinted.co.uk','vinted.co.uk'})


def item_link(value):
    if not isinstance(value, str) or len(value) > 2048 or any(ord(c) < 33 or c == '\\' for c in value):
        raise ValueError('invalid_item_url')
    p = urlsplit(value)
    if p.scheme != 'https' or p.netloc not in HOSTS or not p.path.startswith('/items/'):
        raise ValueError('invalid_item_url')
    return p._replace(query='', fragment='').geturl()


def status(client_id=None):
    return {'status': 'manual_only', 'linked': False, 'url': VINTED_URL,
            'message': 'Ouvrez Vinted et connectez-vous directement. Aucun compte externe lié.'}
