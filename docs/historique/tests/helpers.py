"""Outils communs aux tests : base et config temporaires, faux Vinted, état du flux remis à zéro."""
import copy
import os
import shutil
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import tracker as T  # noqa: E402
import live as L  # noqa: E402

INITIAL_STATE = copy.deepcopy(L.STATE)


class TempEnv:
    """Redirige tracker.db / config.json vers un dossier temporaire (jamais les données réelles)."""

    def __init__(self, **cfg):
        self.dir = tempfile.mkdtemp(prefix="vt-test-")
        self.saved = (T.DB_PATH, T.CONFIG_PATH, T.REPORT_PATH, T.log)
        T.DB_PATH = os.path.join(self.dir, "tracker.db")
        T.CONFIG_PATH = os.path.join(self.dir, "config.json")
        T.REPORT_PATH = os.path.join(self.dir, "rapport.html")
        self.saved_diag = T.DIAG_DIR
        T.DIAG_DIR = os.path.join(self.dir, "diag")
        self.logs = []
        T.log = self.logs.append
        T.save_config(cfg)
        L.STATE.clear()
        L.STATE.update(copy.deepcopy(INITIAL_STATE))
        L._est_cache.clear()

    def close(self):
        T.DB_PATH, T.CONFIG_PATH, T.REPORT_PATH, T.log = self.saved
        T.DIAG_DIR = self.saved_diag
        shutil.rmtree(self.dir, ignore_errors=True)


def add_tracker(con, name, url, live=1):
    con.execute("INSERT INTO trackers (name, url, created_at, live) VALUES (?,?,?,?)",
                (name, url, "2026-12-01T00:00:00Z", live))
    con.commit()


def item(i, price=20, brand="Carhartt", title=None):
    return {"id": i, "title": title or f"Article {i}", "price": {"amount": str(price), "currency_code": "EUR"},
            "brand_title": brand, "url": f"/items/{i}-article", "user": {"id": 1, "login": "x"}}


class Resp:
    def __init__(self, status=200, items=None, raise_json=False):
        self.status_code = status
        self._items = items or []
        self._raise = raise_json

    def json(self):
        if self._raise:
            raise ValueError("JSON invalide")
        return {"items": self._items}


class FakeVinted:
    """Faux client : `catalog[query]` = liste d'identifiants (du plus récent au plus ancien),
    `script` = réponses forcées (codes HTTP ou exceptions) consommées avant le catalogue."""

    instances = []

    def __init__(self, domain, cfg, catalog, script=None):
        self.base = "https://" + domain
        self.cfg = cfg
        self.delay = 0.0
        self.catalog = catalog
        self.script = script if script is not None else []
        self.calls = []
        FakeVinted.instances.append(self)

    def search(self, params):
        self.calls.append(dict(params))
        if self.script:
            nxt = self.script.pop(0)
            if isinstance(nxt, Exception):
                raise nxt
            if isinstance(nxt, int):
                return Resp(nxt)
        ids = self.catalog.get(params.get("search_text", ""), [])
        page, per = int(params.get("page", 1)), int(params.get("per_page", 96))
        return Resp(200, [item(i) for i in ids[(page - 1) * per: page * per]])


class Clock:
    def __init__(self, t=1_000_000.0):
        self.t = t

    def __call__(self):
        return self.t

    def advance(self, s):
        self.t += s


def op_data(html):
    """Marques affichées par la page Opportunités (données des cartes)."""
    import json as _json
    import re as _re
    m = _re.search(r"window.OP_DATA=(.*?);</script>", html, _re.S)
    return _json.loads(m.group(1).replace("<\\/", "</")) if m else []
