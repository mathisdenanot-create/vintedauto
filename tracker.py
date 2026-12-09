#!/usr/bin/env python3
"""
Vinted Tracker perso
--------------------
Surveille des filtres de recherche Vinted, détecte les annonces qui se vendent
et génère un rapport HTML : taux de vente, prix médian vendu, délai de vente,
meilleures marques, flux des dernières ventes.

Usage rapide :
    python3 tracker.py add "Carhartt homme" "https://www.vinted.fr/catalog?search_text=carhartt&..."
    python3 tracker.py run          # boucle : collecte + vérification + rapport
    python3 tracker.py report       # régénère rapport.html
"""
import argparse
import html
import json
import math
import os
import random
import re
import sqlite3
import statistics
import sys
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlparse

try:
    from curl_cffi import requests as http  # imite l'empreinte TLS de Chrome
    HAS_CFFI = True
except ImportError:  # repli, mais bien plus souvent bloqué
    import requests as http
    HAS_CFFI = False

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(BASE_DIR, "tracker.db")
REPORT_PATH = os.path.join(BASE_DIR, "rapport.html")
CONFIG_PATH = os.path.join(BASE_DIR, "config.json")
DIAG_DIR = os.path.join(BASE_DIR, "diag")

DEFAULT_CONFIG = {
    "pages_max": 10,                 # pages de 96 annonces relues par tracker et par cycle
    "intervalle_cycle_minutes": 5,   # fréquence des analyses
    "intervalle_verif_heures": 12,   # contrôle de fond des annonces hors des pages relues
    "max_verifs_par_cycle": 300,     # plafond de pages d'annonces ouvertes par cycle
    "duree_suivi_jours": 30,         # au-delà : annonce classée « invendue »
    "pause_min_s": 0.8,              # rythme le plus rapide entre deux requêtes
    "pause_max_s": 30,               # rythme le plus lent (après des 429)
    "min_annonces_marque": 5,        # seuil pour afficher une marque dans le classement
    "direct_pause_s": 0.5,           # flux direct : pause minimale (ralentit seule si Vinted freine)
    "direct_intervalle_filtre_s": 0,  # flux direct : écart minimal par filtre en s (0 = au plus vite)
    "direct_pages_rattrapage": 2,    # flux direct : pages en plus si toute une page est nouvelle
    "alerte_marge_min_eur": 15,      # bonne affaire si marge >= ce montant…
    "alerte_marge_min_pct": 25,      # … et >= ce % du prix payé
    "notif_mac": "toutes",           # toutes | affaires | aucune
    "notifications": True,           # interrupteur général (bouton du flux direct)
    "notif_max_par_passage": 5,      # notifications macOS au plus par lecture d'un filtre
    "mac_secours": "aucun",          # aucune ouverture automatique ; le clic sur la notification ouvre l'annonce
    "direct_backoff_max_s": 120,     # attente maximale après des erreurs répétées
    "direct_retry_after_max_s": 600, # Retry-After de Vinted respecté jusqu'à cette durée
    "direct_reprise_max_min": 30,    # après une interruption plus courte : rattrapage sans perte
    "direct_pages_reprise": 5,       # pages relues au plus lors de ce rattrapage
    "diag_au_demarrage": True,       # écrit diag/ au lancement (réponses brutes de Vinted)
    "reco_ventes_min": 5,            # ventes détectées minimum avant de recommander un prix max
    "reco_ecart_min_eur": 3,         # écart minimal (ou 5 %) pour proposer de changer le prix max
    "frais_protection_pct": 5,       # frais de protection acheteur estimés : % du prix…
    "frais_protection_fixe": 0.7,    # … + montant fixe (€)
    "niche_marge_cible_pct": 0.25,   # marge cible minimale pour le prix d'achat conseillé
    "niche_risque_invendu_pct": 0.10,# réserve pour les pièces qui ne partent pas
    "niche_couts_pct": 0.05,         # coûts opérationnels estimés
    "exploration_pause_s": 20,       # exploration publique hors filtres : une recherche à la fois
    "purchase_enabled": False,
    "purchase_poll_seconds": 2,
    "purchase_global_kill_switch": False,
}

UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36")


# ---------------------------------------------------------------- utilitaires

def now():
    return datetime.now(timezone.utc)


def iso(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(s):
    return datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)


_cfg_warned = [0]


def load_config():
    """Valeurs par défaut + config.json. Un config.json illisible n'arrête rien : les défauts s'appliquent."""
    cfg = dict(DEFAULT_CONFIG)
    if os.path.exists(CONFIG_PATH):
        try:
            with open(CONFIG_PATH, encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                cfg.update(data)
        except (OSError, ValueError) as e:
            if time.time() - _cfg_warned[0] > 300:
                log(f"config.json illisible ({e}) : réglages par défaut utilisés")
                _cfg_warned[0] = time.time()
    else:
        save_config({})
    return cfg


def save_config(updates):
    """Écrit des réglages sans perdre les clés déjà présentes dans config.json (écriture atomique)."""
    data = dict(DEFAULT_CONFIG)
    if os.path.exists(CONFIG_PATH):
        try:
            with open(CONFIG_PATH, encoding="utf-8") as f:
                data.update(json.load(f))
        except (OSError, ValueError):
            pass
    data.update(updates)
    tmp = CONFIG_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
    os.replace(tmp, CONFIG_PATH)
    return data


def log(msg):
    print(f"[{datetime.now().strftime('%H:%M:%S')}] {msg}", flush=True)


# ---------------------------------------------------------------- base SQLite

SCHEMA = """
CREATE TABLE IF NOT EXISTS trackers (
    name TEXT PRIMARY KEY,
    url TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS items (
    id INTEGER NOT NULL,
    tracker TEXT NOT NULL,
    domain TEXT NOT NULL,
    title TEXT,
    brand TEXT,
    size TEXT,
    condition TEXT,
    price REAL,
    currency TEXT,
    url TEXT,
    photo TEXT,
    photos TEXT,
    favs INTEGER,
    seller_id INTEGER,
    seller_login TEXT,
    first_seen TEXT NOT NULL,
    last_checked TEXT,
    status TEXT NOT NULL DEFAULT 'active',  -- active | reserved | sold | gone | hidden | unsold
    sold_at TEXT,
    PRIMARY KEY (id, tracker)
);
CREATE INDEX IF NOT EXISTS idx_items_status ON items(status, last_checked);
"""


_db_lock = __import__("threading").Lock()


def db():
    with _db_lock:
        return _db()


def _db():
    con = sqlite3.connect(DB_PATH, timeout=30)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")  # lectures et écritures en parallèle
    con.executescript(SCHEMA)
    cols = {r[1] for r in con.execute("PRAGMA table_info(items)")}
    for col, typ in (("photos", "TEXT"), ("favs", "INTEGER"), ("last_seen", "TEXT"), ("missing", "INTEGER DEFAULT 0"),
                     ("total", "REAL"), ("live_seen", "INTEGER DEFAULT 0")):
        if col not in cols:
            try:
                con.execute(f"ALTER TABLE items ADD COLUMN {col} {typ}")
            except sqlite3.OperationalError:  # ajoutée entre-temps par un autre fil
                pass
    tcols = {r[1] for r in con.execute("PRAGMA table_info(trackers)")}
    if "live" not in tcols:
        try:
            con.execute("ALTER TABLE trackers ADD COLUMN live INTEGER DEFAULT 1")
        except sqlite3.OperationalError:
            pass
    if "live_seq" not in cols:
        # Ordre d'apparition dans le flux direct (indépendant du rowid : une annonce déjà collectée par
        # l'analyse de fond doit quand même arriver après les précédentes dans le navigateur).
        try:
            con.execute("ALTER TABLE items ADD COLUMN live_seq INTEGER")
            con.execute("ALTER TABLE items ADD COLUMN live_at TEXT")
            con.execute("UPDATE items SET live_seq=rowid, live_at=first_seen WHERE live_seen=1")
            con.commit()
        except sqlite3.OperationalError:
            pass
    con.execute("CREATE INDEX IF NOT EXISTS idx_items_live ON items(live_seen)")
    con.execute("CREATE INDEX IF NOT EXISTS idx_items_live_seq ON items(live_seq)")
    migrate_filters(con, cols, tcols)
    try:
        from purchase.db import migrate_purchase
        migrate_purchase(con)
    except Exception as e:
        log(f"Migration achat auto: {e}")
    return con


FILTER_SCHEMA = """
CREATE TABLE IF NOT EXISTS bot_hits (          -- annonces remontées par un bot (V-Tools, Kops…)
    bot TEXT NOT NULL, tracker TEXT NOT NULL, item_id INTEGER NOT NULL,
    url TEXT, title TEXT, brand TEXT, price REAL, seen_at TEXT NOT NULL,
    PRIMARY KEY (bot, tracker, item_id)
);
CREATE INDEX IF NOT EXISTS idx_bot_hits_seen ON bot_hits(tracker, seen_at);
CREATE TABLE IF NOT EXISTS bot_sync (          -- dernière révision d'un filtre confirmée par un bot
    bot TEXT NOT NULL, tracker TEXT NOT NULL, rev INTEGER, status TEXT, error TEXT, at TEXT,
    PRIMARY KEY (bot, tracker)
);
CREATE TABLE IF NOT EXISTS bot_state (         -- dernier signe de vie d'un connecteur
    bot TEXT PRIMARY KEY, last_seen TEXT, version TEXT, last_error TEXT, error_at TEXT
);
CREATE TABLE IF NOT EXISTS import_batches (    -- imports annulables
    id TEXT PRIMARY KEY, at TEXT NOT NULL, source TEXT, names TEXT NOT NULL, undone INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS ref_labels (        -- identifiants Vinted ↔ libellés appris (marques, tailles…)
    kind TEXT NOT NULL, vid TEXT NOT NULL, name TEXT NOT NULL, n INTEGER DEFAULT 1,
    PRIMARY KEY (kind, vid)
);
"""


def migrate_filters(con, cols, tcols):
    """Colonnes « filtres d'achat » : ajoutées sans toucher aux données existantes (valeurs par défaut neutres)."""
    for col, typ in (("brand_id", "INTEGER"), ("size_id", "INTEGER"), ("catalog_id", "INTEGER")):
        if col not in cols:
            try:
                con.execute(f"ALTER TABLE items ADD COLUMN {col} {typ}")
            except sqlite3.OperationalError:
                pass
    for col, typ in (("folder", "TEXT DEFAULT ''"), ("active", "INTEGER DEFAULT 1"),
                     ("bot_vtools", "INTEGER DEFAULT 0"), ("bot_kops", "INTEGER DEFAULT 0"),
                     ("meta", "TEXT DEFAULT '{}'"), ("rev", "INTEGER DEFAULT 1"), ("updated_at", "TEXT"),
                     ("import_batch", "TEXT"), ("live_hwm", "INTEGER"), ("live_hwm_at", "TEXT")):
        if col not in tcols:
            try:
                con.execute(f"ALTER TABLE trackers ADD COLUMN {col} {typ}")
            except sqlite3.OperationalError:
                pass
    con.executescript(FILTER_SCHEMA)


# ---------------------------------------------------------------- client Vinted

class Vinted:
    """Session anonyme : récupère les cookies de www.vinted.xx puis appelle api.vinted.xx (API de sept. 2026)."""

    def __init__(self, domain, cfg):
        self.domain = domain                       # ex. www.vinted.fr
        self.base = f"https://{domain}"            # site public (pages d'annonces)
        root = domain[4:] if domain.startswith("www.") else domain
        self.api = f"https://api.{root}"           # passerelle JSON (recherche)
        self.cfg = cfg
        if HAS_CFFI:
            self.s = http.Session(impersonate="chrome")
        else:
            self.s = http.Session()
            self.s.headers.update({"User-Agent": UA})
        self.s.headers.update({"Accept-Language": "fr-FR,fr;q=0.9,en;q=0.8"})
        self.ready = False
        self.csrf = None
        self.last_status = None
        # True : réessaie lui-même après 401/403/429 (analyse de fond). Le flux direct le met à False :
        # il gère l'attente (Retry-After, backoff) et l'affiche dans son état de santé.
        self.inline_retry = True
        # Le mode direct peut démarrer rapidement ; le ralentissement reste
        # automatique dès que Vinted répond lentement ou avec un 429.
        self.delay = max(cfg["pause_min_s"], 0.3)  # s'ajuste tout seul

    def cookie(self, name):
        try:
            for c in self.s.cookies.jar:
                if c.name == name:
                    return c.value
        except AttributeError:
            pass
        try:
            return self.s.cookies.get(name)
        except Exception:
            return None

    def _warmup(self):
        r = self.s.get(self.base + "/", timeout=30)
        self.ready = True
        if r.status_code != 200:
            log(f"  ! page d'accueil {self.base} → HTTP {r.status_code}")
        m = re.search(r'csrf[-_]token\\?"?\s*(?:content=|:)\s*\\?"([^"\\]+)', r.text or "", re.I)
        self.csrf = m.group(1) if m else None
        if not self.cookie("access_token_web"):
            log("  ! jeton anonyme Vinted (access_token_web) introuvable")

    def _pause(self):
        time.sleep(self.delay * random.uniform(0.8, 1.25))

    def _api_headers(self):
        h = {"Accept": "application/json, text/plain, */*",
             "Origin": self.base, "Referer": self.base + "/",
             # Le flux direct doit recevoir la réponse actuelle, jamais une
             # réponse conservée par un proxy ou le cache HTTP.
             "Cache-Control": "no-cache, no-store, max-age=0",
             "Pragma": "no-cache"}
        tok = self.cookie("access_token_web")
        if tok:
            h["Authorization"] = f"Bearer {tok}"
        anon = self.cookie("anon_id")
        if anon:
            h["X-Anon-Id"] = anon
        if self.csrf:
            h["X-Csrf-Token"] = self.csrf
        return h

    def _request(self, url, params=None, api=False, _retry=True):
        if not self.ready:
            self._warmup()
        self._pause()
        headers = self._api_headers() if api else {"Accept": "text/html,application/xhtml+xml,*/*;q=0.8"}
        r = self.s.get(url, params=params, headers=headers, timeout=30)
        self.last_status = r.status_code
        if r.status_code == 200:
            # tout va bien : on accélère doucement
            self.delay = max(self.cfg["pause_min_s"], self.delay * 0.93)
        if r.status_code in (401, 403):
            # jeton expiré ou bloqué : on repart d'une session neuve
            self.s.cookies.clear()
            self.ready = False
            if _retry and self.inline_retry:
                time.sleep(5)
                return self._request(url, params, api, _retry=False)
        if r.status_code == 429:
            # Vinted freine : on ralentit franchement, puis on réessaie une fois
            self.delay = min(self.cfg["pause_max_s"], max(self.delay * 2.5, 5))
            if _retry and self.inline_retry:
                wait = self.delay * 3
                log(f"  ! Vinted freine (429) : rythme ralenti à {self.delay:.1f} s, reprise dans {wait:.0f} s")
                time.sleep(wait)
                return self._request(url, params, api, _retry=False)
        return r

    def search(self, params):
        return self._request(self.api + "/svc-catalogue/items", params=params, api=True)

    def page(self, path):
        return self._request(self.base + path)


_clients = {}


def client(domain, cfg):
    if domain not in _clients:
        _clients[domain] = Vinted(domain, cfg)
    return _clients[domain]


# ---------------------------------------------------------------- filtres → API

SKIP_PARAMS = {"time", "search_id", "disabled_personalization", "page", "order", "search_by_image_uuid",
               "new_since", "search_type", "per_page", "global_search_session_id"}
NOT_SUPPORTED = {"country_ids", "city_ids", "disposal"}  # plus acceptés par la nouvelle API


def url_to_params(url):
    """Convertit l'URL d'une recherche Vinted en paramètres de la nouvelle API catalogue."""
    url = url.strip().strip('"').strip("'")
    if not url.lower().startswith("http"):
        url = "https://" + url.lstrip("/")
    u = urlparse(url)
    netloc = u.netloc.lower()
    if netloc.startswith("vinted."):
        netloc = "www." + netloc
    if not re.fullmatch(r"(www\.)?vinted\.[a-z.]{2,6}", netloc):
        raise ValueError("L'URL doit être une recherche Vinted (ex. https://www.vinted.fr/catalog?...)")
    if re.match(r"/(items|member|inbox|settings|checkout)\b", u.path):
        raise ValueError("Cette page Vinted n'est pas une recherche : ouvre une page de résultats (/catalog?...) et copie son URL")
    q = parse_qs(u.query)
    attrs, params = {}, {}
    for key, vals in q.items():
        vals = [v for v in vals if v.strip()]
        if key in SKIP_PARAMS or not vals:
            continue
        if key.endswith("[]"):
            base = key[:-2]
            if base in NOT_SUPPORTED:
                continue
            name = base[:-4] if base.endswith("_ids") else base  # brand_ids → brand, catalog → catalog
            attrs.setdefault(name, []).extend(vals)
        else:
            params[key] = vals[0]
    m = re.match(r"/catalog/(\d+)", u.path)  # ex. /catalog/1904-women
    if m:
        attrs.setdefault("catalog", [m.group(1)])
    m = re.match(r"/brand/(\d+)", u.path)  # ex. /brand/362-carhartt
    if m:
        attrs.setdefault("brand", [m.group(1)])
    for name, vals in attrs.items():
        params[f"attribute_ids[{name}]"] = ",".join(dict.fromkeys(vals))
    params["order"] = "newest_first"
    params["per_page"] = 96
    return netloc, params


VINTED_HOST = re.compile(r"(www\.)?vinted\.[a-z.]{2,6}")


def item_url(base, item_id, raw=None):
    """Lien exact de l'annonce : https://<site Vinted>/items/<id>[-slug], sans paramètres de suivi.
    Tout autre lien (autre site, autre annonce, schéma douteux) est remplacé par le lien canonique."""
    item_id = int(item_id)
    canonical = f"{base.rstrip('/')}/items/{item_id}"
    raw = str(raw or "").strip()
    if not raw:
        return canonical
    u = urlparse(raw if not raw.startswith("/") else base.rstrip("/") + raw)
    if u.scheme != "https" or not VINTED_HOST.fullmatch(u.netloc.lower()):
        return canonical
    m = re.fullmatch(r"/items/(\d+)(-[\w-]*)?/?", u.path)
    if not m or int(m.group(1)) != item_id:
        return canonical
    return f"https://{u.netloc.lower()}{u.path.rstrip('/')}"


def retry_after(r, now=None):
    """Secondes demandées par l'en-tête Retry-After (nombre ou date HTTP), sinon None."""
    try:
        raw = (getattr(r, "headers", None) or {}).get("Retry-After")
    except Exception:
        return None
    if not raw:
        return None
    raw = str(raw).strip()
    if raw.isdigit():
        return int(raw)
    try:
        from email.utils import parsedate_to_datetime
        when = parsedate_to_datetime(raw)
        return max(0, int((when - (now or datetime.now(timezone.utc))).total_seconds()))
    except (TypeError, ValueError, IndexError):
        return None


CONDITIONS = ("neuf", "très bon", "tres bon", "bon état", "satisfaisant", "new", "very good", "good", "satisfactory")


def parse_item(it, base):
    price = it.get("price")
    currency = it.get("currency")
    if isinstance(price, dict):
        currency = price.get("currency_code", currency)
        price = price.get("amount")
    try:
        price = float(str(price).replace(",", ".")) if price not in (None, "") else None
    except (TypeError, ValueError):
        price = None
    total = it.get("total_item_price")
    if isinstance(total, dict):
        total = total.get("amount")
    try:
        total = float(str(total).replace(",", ".")) if total not in (None, "") else None
    except (TypeError, ValueError):
        total = None
    box = it.get("item_box") or {}
    brand = it.get("brand_title")
    if not brand and isinstance(it.get("brand"), dict):
        brand = it["brand"].get("title")
    if not brand and box.get("first_line") and box.get("first_line") != it.get("title"):
        brand = box.get("first_line")
    size, condition = it.get("size_title"), it.get("status")
    if box.get("second_line"):
        for part in [x.strip() for x in str(box["second_line"]).split("·")]:
            if any(c in part.lower() for c in CONDITIONS):
                condition = condition or part
            elif part:
                size = size or part
    user = it.get("user") or {}
    photo = it.get("photo")
    photo = photo.get("url") if isinstance(photo, dict) else None
    photos = [p.get("url") for p in (it.get("photos") or []) if isinstance(p, dict) and p.get("url")][:3]
    if not photos and photo:
        photos = [photo]
    def _id(*vals):
        for v in vals:
            try:
                if v not in (None, "", 0):
                    return int(v)
            except (TypeError, ValueError):
                pass
        return None
    brand_id = _id(it.get("brand_id"), (it.get("brand") or {}).get("id") if isinstance(it.get("brand"), dict) else None)
    size_id = _id(it.get("size_id"), (it.get("size") or {}).get("id") if isinstance(it.get("size"), dict) else None)
    catalog_id = _id(it.get("catalog_id"))
    url = item_url(base, it["id"], it.get("url") or it.get("path"))
    return {
        "id": int(it["id"]),
        "title": it.get("title"),
        "brand": (brand or "Sans marque").strip(),
        "size": size,
        "condition": condition,
        "price": price,
        "currency": currency or "EUR",
        "url": url,
        "photo": photo or (photos[0] if photos else None),
        "photos": json.dumps(photos),
        "favs": it.get("favourite_count"),
        "total": total,
        "seller_id": user.get("id"),
        "seller_login": user.get("login"),
        "brand_id": brand_id, "size_id": size_id, "catalog_id": catalog_id,
    }


# ---------------------------------------------------------------- collecte

def insert_item(con, tracker, domain, d, stamp, live=False):
    """Ajoute une annonce si elle est inconnue pour ce tracker. Renvoie True si elle est nouvelle."""
    cur = con.execute(
        """INSERT OR IGNORE INTO items
           (id, tracker, domain, title, brand, size, condition, price, currency, url, photo, photos,
            favs, total, seller_id, seller_login, first_seen, last_seen, live_seen)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,0)""",
        (d["id"], tracker, domain, d["title"], d["brand"], d["size"], d["condition"], d["price"],
         d["currency"], d["url"], d["photo"], d["photos"], d["favs"], d.get("total"), d["seller_id"],
         d["seller_login"], stamp, stamp))
    if cur.rowcount == 1 and (d.get("brand_id") or d.get("size_id") or d.get("catalog_id")):
        con.execute("UPDATE items SET brand_id=?, size_id=?, catalog_id=? WHERE id=? AND tracker=?",
                    (d.get("brand_id"), d.get("size_id"), d.get("catalog_id"), d["id"], tracker))
        learn_labels(con, d)
    if live and cur.rowcount == 1:
        mark_live(con, d["id"], tracker)
    return cur.rowcount == 1


def learn_labels(con, d):
    """Associe identifiant Vinted et libellé (ex. marque 362 = Carhartt) pour les suggestions du formulaire."""
    for kind, vid, name in (("brand", d.get("brand_id"), d.get("brand")), ("size", d.get("size_id"), d.get("size"))):
        if vid and name and name != "Sans marque":
            con.execute("""INSERT INTO ref_labels (kind, vid, name) VALUES (?,?,?)
                           ON CONFLICT(kind, vid) DO UPDATE SET n=n+1, name=excluded.name""", (kind, str(vid), name))


def mark_live(con, item_id, tracker):
    """Publie l'annonce dans le flux direct (numéro d'ordre croissant)."""
    con.execute("""UPDATE items SET live_seen=1, live_at=?,
                   live_seq=(SELECT COALESCE(MAX(live_seq), 0) + 1 FROM items)
                   WHERE id=? AND tracker=?""", (iso(now()), item_id, tracker))


def collect(con, cfg):
    """Relit chaque recherche : nouvelles annonces + annonces encore en ligne + annonces disparues."""
    trackers = con.execute("SELECT * FROM trackers WHERE COALESCE(active,1)=1").fetchall()
    if not trackers:
        log("Aucun filtre actif. Ajoute-en un ou réactive-en un depuis le site.")
        return
    for t in trackers:
        domain, params = url_to_params(t["url"])
        v = client(domain, cfg)
        stamp = iso(now())
        seen, organic, new, complete, ok = set(), [], 0, False, True
        for page in range(1, cfg["pages_max"] + 1):
            params["page"] = page
            r = v.search(params)
            if r.status_code != 200:
                log(f"  ! {t['name']} : HTTP {r.status_code} sur la recherche (page {page})")
                ok = page > 1
                break
            js = r.json() or {}
            items = js.get("items") or []
            if not items:  # page vide : on a tout relu
                complete = True
                break
            for it in items:
                try:
                    d = parse_item(it, v.base)
                except (KeyError, TypeError, ValueError):
                    continue
                seen.add(d["id"])
                if not it.get("promoted"):
                    organic.append(d["id"])
                new += insert_item(con, t["name"], domain, d, stamp)
            con.commit()
            pg = js.get("pagination") or {}
            if pg.get("total_pages") and pg.get("current_page", page) >= pg["total_pages"]:
                complete = True
                break
        if not ok or not seen:
            continue
        # Toujours dans la recherche = toujours en vente
        con.executemany(
            """UPDATE items SET last_seen=?, missing=0, status='active'
               WHERE tracker=? AND id=? AND status IN ('active','reserved','hidden')""",
            [(stamp, t["name"], i) for i in seen])
        # Disparues des pages relues : à contrôler en priorité (vendues, réservées ou supprimées)
        # Les identifiants Vinted croissent avec la date de mise en ligne : tout ce qui est plus récent
        # que la dernière annonce relue aurait dû apparaître.
        floor = None if complete else (min(organic) if organic else min(seen))
        rows = con.execute(
            "SELECT id FROM items WHERE tracker=? AND status IN ('active','reserved','hidden')",
            (t["name"],)).fetchall()
        missing = [r["id"] for r in rows if r["id"] not in seen and (floor is None or r["id"] > floor)]
        con.executemany("UPDATE items SET missing=1 WHERE tracker=? AND id=?",
                        [(t["name"], i) for i in missing])
        con.commit()
        log(f"Recherche « {t['name']} » : {new} nouvelle(s), {len(seen) - new} toujours en ligne, "
            f"{len(missing)} disparue(s) à contrôler")


# ---------------------------------------------------------------- vérification

SOLD_MARKERS = [re.compile(p) for p in (
    r'\\?"is_closed\\?"\s*:\s*true',
    r'\\?"is_sold\\?"\s*:\s*true',
    r'item_closing_action\\?"\s*:\s*\\?"sold',
    r'"availability"\s*:\s*"(?:https?://schema\.org/)?(?:SoldOut|OutOfStock)"',
)]
ACTIVE_MARKERS = [re.compile(p) for p in (
    r'\\?"is_closed\\?"\s*:\s*false',
    r'"availability"\s*:\s*"(?:https?://schema\.org/)?InStock"',
)]


def page_status(html_text):
    if any(m.search(html_text) for m in SOLD_MARKERS):
        return "sold"
    if re.search(r'\\?"is_reserved\\?"\s*:\s*true', html_text):
        return "reserved"
    if any(m.search(html_text) for m in ACTIVE_MARKERS):
        return "active"
    return None


def check_one(v, item_id):
    """Statut d'une annonce via sa page publique : sold | active | gone | None (indéterminé)."""
    r = v.page(f"/items/{item_id}")
    if r.status_code in (404, 410):
        return "gone"
    if r.status_code != 200:
        return None
    if "/items/" not in str(getattr(r, "url", "/items/")):  # redirigé ailleurs : annonce retirée
        return "gone"
    return page_status(r.text or "")


def diag(cfg, url=None):
    """Enregistre des réponses brutes dans diag/ pour ajuster l'outil si Vinted change encore."""
    out = DIAG_DIR
    os.makedirs(out, exist_ok=True)
    url = url or "https://www.vinted.fr/catalog?search_text=jean"
    domain, params = url_to_params(url)
    v = Vinted(domain, cfg)
    lines = [f"date: {datetime.now()}", f"curl_cffi: {HAS_CFFI}", f"url: {url}", f"params: {params}"]
    r = v.search(params)
    lines += [f"cookies: {sorted({c.name for c in v.s.cookies.jar}) if hasattr(v.s.cookies, 'jar') else '?'}",
              f"csrf trouvé: {bool(v.csrf)}", f"recherche HTTP: {r.status_code}"]
    with open(os.path.join(out, "catalogue.txt"), "w", encoding="utf-8") as f:
        f.write(r.text or "")
    items = []
    try:
        items = r.json().get("items") or []
    except Exception:
        pass
    lines.append(f"annonces reçues: {len(items)}")
    try:
        lines.append(f"pagination: {r.json().get('pagination')}")
    except Exception:
        pass
    if items:
        lines.append(f"clés d'une annonce: {sorted(items[0].keys())}")
        d = parse_item(items[0], v.base)
        lines.append(f"annonce analysée: {d}")
        p = v.page(f"/items/{items[0]['id']}")
        lines.append(f"page annonce HTTP: {p.status_code} url finale: {getattr(p, 'url', '?')}")
        txt = p.text or ""
        with open(os.path.join(out, "annonce.html"), "w", encoding="utf-8") as f:
            f.write(txt)
        lines.append(f"statut lu sur la page: {page_status(txt)}")
        for kw in ("is_closed", "is_sold", "closing_action", "SoldOut", "InStock", "is_reserved", "Vendu"):
            i = txt.find(kw)
            lines.append(f"  {kw}: " + (repr(txt[max(0, i-80):i+80]) if i >= 0 else "absent"))
    with open(os.path.join(out, "resume.txt"), "w", encoding="utf-8") as f:
        f.write("\n".join(lines))
    log("Diagnostic : " + " | ".join(lines[5:8]))
    return lines


def check(con, cfg):
    t_now = now()
    # 1. Annonces suivies trop longtemps sans vente → invendues
    cutoff = iso(t_now - timedelta(days=cfg["duree_suivi_jours"]))
    n = con.execute(
        "UPDATE items SET status='unsold' WHERE status IN ('active','reserved','hidden') AND first_seen < ?",
        (cutoff,)).rowcount
    if n:
        log(f"{n} annonce(s) passée(s) en « invendue » (suivi > {cfg['duree_suivi_jours']} j)")
    # 2. D'abord les annonces disparues de la recherche, puis un contrôle de fond de celles
    #    qui ne sont plus dans les pages relues depuis longtemps
    due = iso(t_now - timedelta(hours=cfg["intervalle_verif_heures"]))
    rows = con.execute(
        """SELECT id, domain, MAX(missing) AS m FROM items
           WHERE status IN ('active','reserved','hidden')
             AND (missing=1 OR (COALESCE(last_seen, first_seen) < ? AND COALESCE(last_checked, '') < ?))
           GROUP BY id
           ORDER BY m DESC, COALESCE(last_checked, '')
           LIMIT ?""", (due, due, cfg["max_verifs_par_cycle"])).fetchall()
    if not rows:
        log("Vérification : rien à vérifier pour l'instant")
        return
    counts = {}
    limited = 0
    for i, row in enumerate(rows, 1):
        v = client(row["domain"], cfg)
        try:
            st = check_one(v, row["id"])
        except Exception as e:  # réseau, JSON invalide…
            log(f"  ! annonce {row['id']} : {e}")
            st = None
        if v.last_status == 429:
            limited += 1
            if limited >= 2:
                log("  ! Vinted limite toujours : on arrête les vérifications jusqu'au prochain cycle")
                break
        stamp = iso(now())
        if st is None:
            counts["indéterminé"] = counts.get("indéterminé", 0) + 1
            continue
        counts[st] = counts.get(st, 0) + 1
        if st == "sold":
            con.execute("UPDATE items SET status='sold', sold_at=?, last_checked=?, missing=0 WHERE id=? AND status!='sold'",
                        (stamp, stamp, row["id"]))
        else:
            con.execute("UPDATE items SET status=?, last_checked=?, missing=0 WHERE id=?", (st, stamp, row["id"]))
        con.commit()  # verrou relâché tout de suite : le site reste utilisable
        if i % 25 == 0:
            log(f"  … {i}/{len(rows)} vérifiées")
    log("Vérification : " + ", ".join(f"{k} {v}" for k, v in sorted(counts.items())))


# ---------------------------------------------------------------- statistiques

def median(xs):
    xs = [x for x in xs if x is not None]
    return statistics.median(xs) if xs else None


def tracker_stats(rows, min_brand):
    sold = [r for r in rows if r["status"] == "sold"]
    closed = [r for r in rows if r["status"] in ("sold", "unsold")]
    days = []
    for r in sold:
        if r["sold_at"]:
            days.append((parse_iso(r["sold_at"]) - parse_iso(r["first_seen"])).total_seconds() / 86400)
    brands = {}
    for r in rows:
        b = brands.setdefault(r["brand"], {"total": 0, "sold": 0, "prices": [], "days": []})
        b["total"] += 1
        if r["status"] == "sold":
            b["sold"] += 1
            b["prices"].append(r["price"])
            if r["sold_at"]:
                b["days"].append((parse_iso(r["sold_at"]) - parse_iso(r["first_seen"])).total_seconds() / 86400)
    brand_rows = []
    for name, b in brands.items():
        if b["total"] < min_brand:
            continue
        rate = b["sold"] / b["total"]
        # Score : taux de vente pondéré par le volume (évite qu'1 vente sur 1 passe en tête)
        score = round(100 * rate * min(1, math.log1p(b["sold"]) / math.log1p(20)))
        brand_rows.append({
            "brand": name, "total": b["total"], "sold": b["sold"], "rate": rate,
            "median_price": median(b["prices"]), "median_days": median(b["days"]), "score": score,
        })
    brand_rows.sort(key=lambda x: (x["score"], x["sold"]), reverse=True)
    return {
        "total": len(rows),
        "sold": len(sold),
        "unsold": sum(1 for r in rows if r["status"] == "unsold"),
        "gone": sum(1 for r in rows if r["status"] == "gone"),
        "active": sum(1 for r in rows if r["status"] in ("active", "reserved", "hidden")),
        "rate": len(sold) / len(rows) if rows else 0,
        "rate_closed": (len(sold) / len(closed)) if closed else None,
        "median_price": median([r["price"] for r in sold]),
        "median_price_all": median([r["price"] for r in rows]),
        "median_days": median(days),
        "brands": brand_rows,
        "recent": sorted(sold, key=lambda r: r["sold_at"] or "", reverse=True)[:40],
    }


# ---------------------------------------------------------------- rapport HTML

def fmt_eur(x):
    return "—" if x is None else f"{x:,.2f} €".replace(",", " ").replace(".", ",")


def fmt_pct(x):
    return "—" if x is None else f"{x*100:.0f} %"


def fmt_days(x):
    if x is None:
        return "—"
    return f"{x*24:.0f} h" if x < 1 else f"{x:.1f} j".replace(".", ",")


def esc(x):
    return html.escape(str(x)) if x is not None else ""


CSS = """:root { --bg:#f6f5f2; --card:#fff; --ink:#1d1d1b; --mute:#6b6b66; --line:#e4e2dc; --acc:#0f7b6c; }
@media (prefers-color-scheme: dark) { :root { --bg:#141413; --card:#1e1e1c; --ink:#ecebe6; --mute:#9a9a93; --line:#2e2e2b; --acc:#3fb8a4; } }
* { box-sizing:border-box; }
body { margin:0; font:15px/1.5 -apple-system, BlinkMacSystemFont, "Segoe UI", Inter, sans-serif; background:var(--bg); color:var(--ink); }
header { padding:28px 32px 8px; }
header h1 { margin:0; font-size:22px; }
header p { margin:4px 0 0; color:var(--mute); }
nav { display:flex; flex-wrap:wrap; gap:8px; padding:12px 32px; position:sticky; top:0; background:var(--bg); border-bottom:1px solid var(--line); z-index:2; }
nav a { text-decoration:none; color:var(--ink); background:var(--card); border:1px solid var(--line); padding:6px 12px; border-radius:999px; font-size:13px; }
nav a span { color:var(--acc); font-weight:600; margin-left:4px; }
main { padding:16px 32px 48px; max-width:1200px; }
section { background:var(--card); border:1px solid var(--line); border-radius:14px; padding:22px 24px; margin:18px 0; }
h2 { margin:0; font-size:19px; }
h3 { margin:26px 0 8px; font-size:14px; text-transform:uppercase; letter-spacing:.04em; color:var(--mute); }
.url { margin:2px 0 14px; font-size:13px; } .url a, td a { color:var(--acc); }
.kpis { display:grid; grid-template-columns:repeat(auto-fit, minmax(150px,1fr)); gap:10px; }
.kpis div { border:1px solid var(--line); border-radius:10px; padding:12px 14px; }
.kpis b { display:block; font-size:21px; font-variant-numeric:tabular-nums; }
.kpis span { font-size:12px; color:var(--mute); }
.sub { font-size:12px; color:var(--mute); margin:10px 0 0; }
.warn { background:color-mix(in srgb, #d98e04 14%, transparent); border-radius:8px; padding:8px 12px; font-size:13px; margin:0 0 12px; }
table { width:100%; border-collapse:collapse; font-size:13.5px; }
th, td { text-align:left; padding:7px 8px; border-bottom:1px solid var(--line); vertical-align:top; }
th { font-weight:600; color:var(--mute); font-size:12px; }
.n { text-align:right; font-variant-numeric:tabular-nums; white-space:nowrap; }
.empty { color:var(--mute); text-align:center; padding:18px; }
.score { display:inline-block; min-width:38px; text-align:center; padding:1px 6px; border-radius:6px; font-weight:600;
  background:color-mix(in srgb, var(--acc) calc(var(--s) * 0.6%), transparent); }
"""


def render_sections(con, cfg, actions=None):
    """Renvoie (nav_html, sections_html). `actions(name)` ajoute du HTML sous le titre d'un tracker."""
    trackers = con.execute("SELECT * FROM trackers ORDER BY name").fetchall()
    sections, nav = [], []
    for idx, t in enumerate(trackers):
        rows = con.execute("SELECT * FROM items WHERE tracker=?", (t["name"],)).fetchall()
        s = tracker_stats(rows, cfg["min_annonces_marque"])
        anchor = f"t{idx}"
        nav.append(f'<a href="#{anchor}">{esc(t["name"])} <span>{s["sold"]}</span></a>')
        if s["total"] == 0:
            warn = '<p class="warn">Première collecte en cours : les annonces arrivent dans quelques minutes.</p>'
        elif s["sold"] < 10:
            warn = '<p class="warn">Moins de 10 ventes détectées : chiffres encore peu fiables, laisse tourner quelques jours.</p>'
        else:
            warn = ""
        kpis = f"""
        <div class="kpis">
          <div><b>{s['total']}</b><span>annonces suivies</span></div>
          <div><b>{s['sold']}</b><span>ventes détectées</span></div>
          <div><b>{fmt_pct(s['rate'])}</b><span>taux de vente</span></div>
          <div><b>{fmt_eur(s['median_price'])}</b><span>prix médian vendu</span></div>
          <div><b>{fmt_eur(s['median_price_all'])}</b><span>prix médian affiché</span></div>
          <div><b>{fmt_days(s['median_days'])}</b><span>délai de vente médian</span></div>
        </div>
        <p class="sub">En cours : {s['active']} · Invendues (&gt; {cfg['duree_suivi_jours']} j) : {s['unsold']}
        · Disparues (supprimées ou vendues, non comptées) : {s['gone']}</p>"""
        brand_html = "".join(
            f"<tr><td>{esc(b['brand'])}</td><td class='n'><span class='score' style='--s:{b['score']}'>{b['score']}</span></td>"
            f"<td class='n'>{b['sold']} / {b['total']}</td><td class='n'>{fmt_pct(b['rate'])}</td>"
            f"<td class='n'>{fmt_eur(b['median_price'])}</td><td class='n'>{fmt_days(b['median_days'])}</td></tr>"
            for b in s["brands"]) or f"<tr><td colspan='6' class='empty'>Pas encore de marque avec au moins {cfg['min_annonces_marque']} annonces.</td></tr>"
        recent_html = "".join(
            f"<tr><td><a href='{esc(r['url'])}' target='_blank' rel='noopener'>{esc(r['title'])}</a></td>"
            f"<td>{esc(r['brand'])}</td><td>{esc(r['size'] or '')}</td><td>{esc(r['condition'] or '')}</td>"
            f"<td class='n'>{fmt_eur(r['price'])}</td>"
            f"<td class='n'>{fmt_days((parse_iso(r['sold_at']) - parse_iso(r['first_seen'])).total_seconds()/86400) if r['sold_at'] else '—'}</td></tr>"
            for r in s["recent"]) or "<tr><td colspan='6' class='empty'>Aucune vente détectée pour l'instant.</td></tr>"
        extra = actions(t["name"]) if actions else ""
        sections.append(f"""
        <section id="{anchor}">
          <div class="head"><h2>{esc(t['name'])}</h2>{extra}</div>
          <p class="url"><a href="{esc(t['url'])}" target="_blank" rel="noopener">Ouvrir le filtre sur Vinted</a> · suivi depuis le {esc(t['created_at'][:10])}</p>
          {warn}{kpis}
          <h3>Marques qui se vendent</h3>
          <table><thead><tr><th>Marque</th><th class='n'>Score</th><th class='n'>Vendues / suivies</th>
          <th class='n'>Taux</th><th class='n'>Prix médian vendu</th><th class='n'>Délai médian</th></tr></thead>
          <tbody>{brand_html}</tbody></table>
          <h3>Dernières ventes</h3>
          <table><thead><tr><th>Annonce</th><th>Marque</th><th>Taille</th><th>État</th>
          <th class='n'>Prix</th><th class='n'>Vendu en</th></tr></thead>
          <tbody>{recent_html}</tbody></table>
        </section>""")
    return "".join(nav), "".join(sections)


FOOTNOTE = """<p class="sub">Taux de vente = ventes détectées / annonces suivies. Les annonces « disparues » (supprimées par le vendeur ou introuvables)
ne comptent pas comme vendues. Le délai de vente est mesuré depuis la première détection de l'annonce, à quelques heures près.
Score marque (0-100) = taux de vente pondéré par le nombre de ventes.</p>"""


def report(con, cfg):
    nav, sections = render_sections(con, cfg)
    page = f"""<!DOCTYPE html>
<html lang="fr"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="refresh" content="300">
<title>Vinted Tracker — rapport</title>
<style>{CSS}</style></head><body>
<header><h1>Vinted Tracker</h1><p>Rapport généré le {datetime.now().strftime('%d/%m/%Y à %H:%M')}</p></header>
<nav>{nav or '<span>Aucun tracker</span>'}</nav>
<main>{sections or '<section><p>Ajoute un tracker pour commencer.</p></section>'}{FOOTNOTE}</main></body></html>"""
    with open(REPORT_PATH, "w", encoding="utf-8") as f:
        f.write(page)
    log(f"Rapport écrit : {REPORT_PATH}")


# ---------------------------------------------------------------- commandes

def cmd_add(con, args):
    try:
        url_to_params(args.url)  # valide l'URL
    except ValueError as e:
        print(e)
        sys.exit(1)
    if con.execute("SELECT 1 FROM trackers WHERE name=? COLLATE NOCASE", (args.name,)).fetchone():
        print(f"Un tracker « {args.name} » existe déjà (supprime-le d'abord pour le remplacer).")
        sys.exit(1)
    con.execute("INSERT INTO trackers (name, url, created_at) VALUES (?,?,?)",
                (args.name, args.url.strip(), iso(now())))
    con.commit()
    log(f"Tracker « {args.name} » ajouté")


def cmd_list(con, args):
    rows = con.execute(
        """SELECT t.name, t.url, COUNT(i.id) AS n, SUM(i.status='sold') AS s
           FROM trackers t LEFT JOIN items i ON i.tracker=t.name GROUP BY t.name ORDER BY t.name""").fetchall()
    if not rows:
        print("Aucun tracker.")
    for r in rows:
        print(f"- {r['name']} : {r['n']} annonces suivies, {r['s'] or 0} ventes\n  {r['url']}")


def cmd_remove(con, args):
    con.execute("DELETE FROM trackers WHERE name=?", (args.name,))
    if args.purge:
        con.execute("DELETE FROM items WHERE tracker=?", (args.name,))
    con.commit()
    log(f"Tracker « {args.name} » retiré" + (" (données effacées)" if args.purge else ""))


def cmd_test(con, args, cfg):
    """Vérifie que l'accès à Vinted fonctionne et écrit diag/resume.txt."""
    print("\n".join(diag(cfg, args.url)))


def main():
    p = argparse.ArgumentParser(description="Tracker de niches Vinted perso")
    sub = p.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("add", help="ajouter un tracker")
    a.add_argument("name")
    a.add_argument("url")
    sub.add_parser("list", help="lister les trackers")
    r = sub.add_parser("remove", help="retirer un tracker")
    r.add_argument("name")
    r.add_argument("--purge", action="store_true", help="efface aussi les annonces collectées")
    t = sub.add_parser("test", help="tester l'accès Vinted sur une URL")
    t.add_argument("url")
    sub.add_parser("collect", help="collecter les nouvelles annonces")
    sub.add_parser("check", help="vérifier quelles annonces se sont vendues")
    sub.add_parser("report", help="générer rapport.html")
    run = sub.add_parser("run", help="boucle : collecte + vérification + rapport")
    run.add_argument("--once", action="store_true", help="un seul cycle puis arrêt")
    args = p.parse_args()

    cfg = load_config()
    con = db()
    if args.cmd == "add":
        cmd_add(con, args)
    elif args.cmd == "list":
        cmd_list(con, args)
    elif args.cmd == "remove":
        cmd_remove(con, args)
    elif args.cmd == "test":
        cmd_test(con, args, cfg)
    elif args.cmd == "collect":
        collect(con, cfg)
    elif args.cmd == "check":
        check(con, cfg)
    elif args.cmd == "report":
        report(con, cfg)
    elif args.cmd == "run":
        if not HAS_CFFI:
            log("Attention : curl_cffi absent, Vinted risque de bloquer. Installe-le : pip install curl_cffi")
        while True:
            start = time.time()
            try:
                collect(con, cfg)
                check(con, cfg)
                report(con, cfg)
            except KeyboardInterrupt:
                raise
            except Exception as e:
                log(f"Erreur de cycle : {e}")
            if args.once:
                break
            wait = max(60, cfg["intervalle_cycle_minutes"] * 60 - (time.time() - start))
            log(f"Prochain cycle dans {wait/60:.0f} min (Ctrl+C pour arrêter)")
            time.sleep(wait)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nArrêt.")
