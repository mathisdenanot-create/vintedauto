"""
Pépites : marques peu connues à forte demande.

Une pépite coche trois cases, mesurées et non supposées :
  1. Peu connue    : entre `pepite_offre_min` et `pepite_offre_max` annonces de la marque sur Vinted
                     (pagination.total_entries d'une recherche par marque). Au-dessus, ou dans `marques_grand_public` :
                     grand public, exclue (Nike, Carhartt, Zara…). En dessous : trop confidentielle (trop peu
                     d'annonces pour acheter régulièrement), re-mesurée tous les `pepite_remesure_jours`.
  2. Forte demande : on suit un échantillon de ses annonces récentes et on vérifie leur page : part vendue
                     en moins de 7 jours, délai médian de vente, favoris par annonce.
  3. Prix fiable   : prix de vente affiché seulement avec assez de ventes observées (`pepite_ventes_prix`) ;
                     sinon « prix non fiable ».
  4. Rentable      : prix médian d'au moins `opportunite_prix_min` (25 €). Une marque dont les annonces
                     s'affichent en dessous n'est même pas suivie (« trop bon marché », re-mesurée plus tard).

Fonctionnement : une seule action par tour, espacée de `pepite_pause_s`, en rotation continue :
vérifier quelques annonces suivies, mesurer une marque, ou chercher de nouvelles marques. La recherche est
adaptative : chaque recherche (types de produits, puis catégories des marques prometteuses, ajoutées
automatiquement) est notée selon ce qu'elle rapporte ; les plus productives repassent plus souvent, les
autres restent essayées (UCB), et chaque passage lit la page suivante (jusqu'à `pepite_pages_max`), là où
apparaissent les marques moins fréquentes. Session Vinted propre : un 429 ici ne ralentit ni le flux
direct ni l'analyse. Les données vivent dans leurs propres tables : elles ne faussent pas tes filtres.
"""
import json
import math
import random
import re
import statistics
import time
from datetime import timedelta
from urllib.parse import urlencode

import tracker as T

DOMAIN = "www.vinted.fr"
# Marques grand public exclues d'office (en plus du seuil d'offre). Modifiable dans config.json.
GRAND_PUBLIC = (
    "nike", "adidas", "jordan", "puma", "reebok", "new balance", "asics", "converse", "vans", "fila", "kappa",
    "carhartt", "carhartt wip", "dickies", "the north face", "patagonia", "columbia", "levi's", "lee", "wrangler",
    "ralph lauren", "polo ralph lauren", "lacoste", "tommy hilfiger", "calvin klein", "hugo boss", "boss",
    "zara", "h&m", "mango", "bershka", "pull & bear", "pull&bear", "stradivarius", "primark", "shein", "kiabi",
    "decathlon", "uniqlo", "asos", "jules", "celio", "promod", "camaïeu", "c&a", "gap", "esprit", "vero moda",
    "jack & jones", "only", "sézane", "the kooples", "zadig & voltaire", "sandro", "maje", "ba&sh",
    "stone island", "moncler", "burberry", "gucci", "louis vuitton", "dior", "chanel", "prada",
    "timberland", "dr. martens", "ugg", "superdry", "napapijri", "champion", "fred perry", "guess",
    "michael kors", "longchamp", "ellesse", "umbro", "le coq sportif", "salomon", "quechua", "disney",
    "lauren ralph lauren", "polo by ralph lauren", "tommy jeans", "levis", "barbour", "schott", "schott nyc",
    "armor lux", "petit bateau", "aigle", "k-way", "eastpak", "kickers", "clarks", "birkenstock", "veja",
    # chaînes et enseignes à bas prix : énormément d'offre, aucune marge
    "gémo", "gemo", "jennyfer", "pimkie", "okaïdi", "okaidi", "obaïdi", "sergent major", "tape à l'œil",
    "tape à l'oeil", "tao", "orchestra", "chaps", "cache cache", "bonobo", "naf naf", "etam", "undiz",
    "kaporal", "pepe jeans", "jacadi", "du pareil au même", "dpam", "vertbaudet", "cyrillus", "monoprix",
    "tex", "in extenso", "la redoute", "grain de malice", "morgan", "breal", "devred", "brice", "springfield",
    "new look", "forever 21", "lefties", "springfield", "s.oliver", "tom tailor", "benetton", "united colors of benetton",
    "ikks", "desigual", "vila", "pieces", "jdy", "object", "noisy may", "name it", "lc waikiki", "defacto",
)
STATE = {"next_at": 0, "requests": 0, "errors": 0, "last_action": None, "last_error": None, "tick": 0}

SCHEMA = """
CREATE TABLE IF NOT EXISTS pep_brands (
    key TEXT PRIMARY KEY,            -- nom normalisé
    name TEXT NOT NULL,
    brand_id INTEGER,                -- identifiant Vinted (filtre strict) si connu
    market_count INTEGER DEFAULT 0,  -- annonces vues dans la collecte et l'exploration
    supply INTEGER,                  -- annonces de la marque sur Vinted (total_entries)
    supply_exact INTEGER DEFAULT 1,  -- 0 = recherche texte (approximation)
    supply_at TEXT,
    sample_at TEXT,
    status TEXT DEFAULT 'candidat',  -- candidat | observation | grand_public | confidentielle | trop_bon_marche | introuvable
    first_seen TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS pep_items (
    id INTEGER PRIMARY KEY,
    brand_key TEXT NOT NULL,
    title TEXT, price REAL, favs INTEGER, url TEXT,
    first_seen TEXT NOT NULL,        -- première fois que l'outil voit l'annonce
    status TEXT DEFAULT 'active',    -- active | sold | gone | reserved
    sold_at TEXT, checked_at TEXT
);
CREATE TABLE IF NOT EXISTS pep_queries (     -- recherches de découverte, notées selon ce qu'elles rapportent
    key TEXT PRIMARY KEY,
    kind TEXT NOT NULL,              -- base | categorie | type
    label TEXT NOT NULL,
    params TEXT NOT NULL,            -- paramètres d'URL Vinted (JSON)
    page INTEGER DEFAULT 1,          -- prochaine page à lire (1 → pepite_pages_max, puis on recommence)
    runs INTEGER DEFAULT 0,
    brands_new INTEGER DEFAULT 0,    -- marques jamais vues trouvées par cette recherche
    last_run TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_pep_items_brand ON pep_items(brand_key);
CREATE INDEX IF NOT EXISTS idx_pep_items_check ON pep_items(status, checked_at);
"""


def norm(name):
    return re.sub(r"\s+", " ", str(name or "").strip().lower())


SATURATION = 960   # Vinted plafonne total_entries (10 pages de 96) : au-delà, le total ne dit plus rien


def saturated(total, pg):
    """Le total renvoyé est le plafond de pagination de Vinted, pas l'offre réelle."""
    try:
        total = int(total)
    except (TypeError, ValueError):
        return False
    per = int(pg.get("per_page") or 96)
    return total == SATURATION or (total >= per * 10 and int(pg.get("total_pages") or 0) == 10 and total == per * 10)


def listed_at(it):
    """Date de mise en ligne (secondes) : horodatage de la photo principale, faute d'autre champ."""
    for v in (it.get("created_at_ts"), ((it.get("photo") or {}).get("high_resolution") or {}).get("timestamp")):
        try:
            if v:
                return float(v)
        except (TypeError, ValueError):
            pass
    return None


def flow_estimate(items, life_days=60):
    """Offre estimée par le rythme de mise en ligne : n annonces récentes publiées en `span` jours
    → n/span par jour, une annonce restant en ligne ~60 jours. None si les dates manquent."""
    ts = sorted(t for t in (listed_at(it) for it in items) if t)
    if len(ts) < 20:
        return None
    span = max((ts[-1] - ts[0]) / 86400, 1 / 24)
    return int(len(ts) / span * life_days)


def ensure(con):
    con.executescript(SCHEMA)
    for table, col, typ in (("pep_brands", "source_query", "TEXT"), ("pep_items", "catalog_id", "INTEGER")):
        cols = {r[1] for r in con.execute(f"PRAGMA table_info({table})")}
        if col not in cols:
            con.execute(f"ALTER TABLE {table} ADD COLUMN {col} {typ}")
    # Offres mesurées avant la détection du plafond de Vinted (960) : à re-mesurer. Lecture d'abord,
    # pour ne pas prendre de verrou en écriture à chaque affichage de page.
    cap = f"supply={SATURATION} AND status!='grand_public'"
    if con.execute(f"SELECT 1 FROM pep_brands WHERE {cap} LIMIT 1").fetchone():
        con.execute(f"UPDATE pep_brands SET status='candidat', supply=NULL, supply_at=NULL WHERE {cap}")
        con.commit()


def mainstream(cfg):
    extra = cfg.get("marques_grand_public")
    names = list(GRAND_PUBLIC) + (extra if isinstance(extra, list) else [])   # la config ajoute, ne remplace pas
    return {norm(n) for n in names}


# ---------------------------------------------------------------- 1. repérer les marques (sans requête)

def sync_brands(con, cfg):
    """Marques vues dans la collecte et l'exploration → candidates. Aucune requête Vinted."""
    ensure(con)
    rows = con.execute("""SELECT brand, MAX(brand_id) AS bid, COUNT(DISTINCT id) AS n FROM items
                          WHERE brand IS NOT NULL AND TRIM(brand) != '' AND LOWER(brand) != 'sans marque'
                          GROUP BY LOWER(TRIM(brand))""").fetchall()
    big = mainstream(cfg)
    stamp = T.iso(T.now())
    for r in rows:
        key = norm(r["brand"])
        if len(key) < 2:
            continue
        con.execute("""INSERT INTO pep_brands (key, name, brand_id, market_count, status, first_seen)
                       VALUES (?,?,?,?,?,?)
                       ON CONFLICT(key) DO UPDATE SET market_count=excluded.market_count,
                       brand_id=COALESCE(pep_brands.brand_id, excluded.brand_id)""",
                    (key, r["brand"].strip(), r["bid"], r["n"], "grand_public" if key in big else "candidat", stamp))
    if big:
        con.execute(f"UPDATE pep_brands SET status='grand_public' WHERE key IN ({','.join('?' * len(big))})", tuple(big))
    con.commit()


# ---------------------------------------------------------------- 2. mesurer et échantillonner (requêtes)

def brand_params(row):
    """Paramètres API d'une recherche par marque : identifiant strict si connu, sinon texte."""
    if row["brand_id"]:
        _, p = T.url_to_params(f"https://{DOMAIN}/catalog?brand_ids[]={int(row['brand_id'])}")
        return dict(p, order="newest_first", per_page=96, page=1), True
    return {"search_text": row["name"], "order": "newest_first", "per_page": 96, "page": 1}, False


def prix_min(cfg):
    return float(cfg.get("opportunite_prix_min", 25))


def cheap(cfg, prices, min_n=5):
    """Prix affichés trop bas pour revendre avec bénéfice (médiane sous le seuil, sur assez d'annonces)."""
    prices = [p for p in prices if p is not None]
    return len(prices) >= min_n and statistics.median(prices) < prix_min(cfg)


def measure(con, cfg, v, row):
    """Une requête : offre totale de la marque + échantillon de ses annonces les plus récentes."""
    params, exact = brand_params(row)
    r = v.search(params)
    STATE["requests"] += 1
    if r.status_code != 200:
        raise RuntimeError(f"HTTP {r.status_code}", T.retry_after(r))
    js = r.json() or {}
    items = [it for it in js.get("items") or [] if not it.get("promoted")]
    stamp = T.iso(T.now())
    pg = js.get("pagination") or {}
    total = pg.get("total_entries")
    parsed = []
    for it in items:
        try:
            d = T.parse_item(it, v.base)
        except (KeyError, TypeError, ValueError):
            continue
        if not exact and norm(d["brand"]) != row["key"]:
            continue                      # recherche texte : on ne garde que les annonces de la marque
        parsed.append(d)
    if total is None:                     # API sans total : approximation par ce qu'on voit
        total, exact = len(parsed), False
    elif saturated(total, pg):
        # Plafond de Vinted atteint : on estime l'offre par le rythme de mise en ligne des annonces récentes.
        est = flow_estimate(items)
        total, exact = (est, False) if est is not None else (int(cfg.get("pepite_offre_max", 15000)) + 1, False)
    status = row["status"]
    if not parsed and total == 0:
        status = "introuvable"
    elif int(total) > int(cfg.get("pepite_offre_max", 15000)):
        status = "grand_public"
    elif cheap(cfg, [d["price"] for d in parsed]):
        # Les annonces de la marque s'affichent trop bas : même vendue vite, pas de bénéfice possible.
        status = "trop_bon_marche"
    elif int(total) < int(cfg.get("pepite_offre_min", 300)) and exact:
        # Trop confidentielle : trop peu d'annonces pour acheter régulièrement. Re-mesurée plus tard (elle peut grandir).
        status = "confidentielle"
    elif status in ("candidat", "observation", "confidentielle", "trop_bon_marche"):
        status = "observation"
    con.execute("""UPDATE pep_brands SET supply=?, supply_exact=?, supply_at=?, sample_at=?, status=?,
                   brand_id=COALESCE(brand_id, ?) WHERE key=?""",
                (int(total), 1 if exact else 0, stamp, stamp, status,
                 next((d["brand_id"] for d in parsed if d.get("brand_id")), None), row["key"]))
    added = 0
    if status == "observation":
        for d in parsed:
            cur = con.execute("""INSERT OR IGNORE INTO pep_items (id, brand_key, title, price, favs, url, first_seen, catalog_id)
                                 VALUES (?,?,?,?,?,?,?,?)""",
                              (d["id"], row["key"], d["title"], d["price"], d["favs"], d["url"], stamp, d.get("catalog_id")))
            added += cur.rowcount
            con.execute("UPDATE pep_items SET favs=? WHERE id=? AND ? IS NOT NULL", (d["favs"], d["id"], d["favs"]))
    if status == "observation":
        derive_queries(con, row["key"])
    con.commit()
    return {"action": "mesure", "brand": row["name"], "supply": int(total), "status": status, "added": added}


def check_items(con, cfg, v, limit):
    """Vérifie la page des annonces suivies : vendue, retirée ou toujours en vente."""
    due = T.iso(T.now() - timedelta(hours=float(cfg.get("pepite_verif_heures", 8))))
    rows = con.execute("""SELECT id FROM pep_items WHERE status IN ('active','reserved')
                          AND first_seen <= ? AND COALESCE(checked_at,'') <= ?
                          ORDER BY COALESCE(checked_at,''), first_seen LIMIT ?""", (due, due, limit)).fetchall()
    out = {}
    for row in rows:
        st = T.check_one(v, row["id"])
        STATE["requests"] += 1
        if v.last_status == 429:
            raise RuntimeError("HTTP 429", None)
        stamp = T.iso(T.now())
        if st is None:
            con.execute("UPDATE pep_items SET checked_at=? WHERE id=?", (stamp, row["id"]))
            continue
        out[st] = out.get(st, 0) + 1
        if st == "sold":
            con.execute("UPDATE pep_items SET status='sold', sold_at=?, checked_at=? WHERE id=? AND status!='sold'",
                        (stamp, stamp, row["id"]))
        else:
            con.execute("UPDATE pep_items SET status=?, checked_at=? WHERE id=?", (st, stamp, row["id"]))
        con.commit()
    return {"action": "verification", "checked": sum(out.values()), "result": out} if rows else None


def next_brand(con, cfg):
    """Marque à mesurer (jamais mesurée, la plus vue d'abord) ou à rafraîchir (échantillon ancien)."""
    row = con.execute("""SELECT * FROM pep_brands WHERE status='candidat' AND supply IS NULL
                         AND market_count >= ? ORDER BY market_count DESC, first_seen LIMIT 1""",
                      (int(cfg.get("pepite_vues_min", 3)),)).fetchone()
    if row:
        return row
    due = T.iso(T.now() - timedelta(hours=float(cfg.get("pepite_rafraichir_heures", 12))))
    row = con.execute("""SELECT * FROM pep_brands WHERE status='observation' AND COALESCE(sample_at,'') <= ?
                         ORDER BY COALESCE(sample_at,'') LIMIT 1""", (due,)).fetchone()
    if row:
        return row
    later = T.iso(T.now() - timedelta(days=float(cfg.get("pepite_remesure_jours", 14))))
    return con.execute("""SELECT * FROM pep_brands WHERE status IN ('confidentielle','trop_bon_marche')
                          AND COALESCE(supply_at,'') <= ?
                          ORDER BY COALESCE(supply_at,'') LIMIT 1""", (later,)).fetchone()


# ---------------------------------------------------------------- 4. chercher de nouvelles marques, en continu

BASE_QUERIES = (
    # tous les types de vêtements et accessoires
    "manteau", "doudoune", "veste", "blouson", "parka", "trench", "gilet", "pull", "cardigan", "sweat", "hoodie",
    "chemise", "surchemise", "polo", "t-shirt", "jean", "pantalon", "cargo", "short", "jogging", "robe", "jupe",
    "combinaison", "blazer", "sac", "sac à dos", "casquette", "bonnet", "écharpe", "ceinture", "lunettes", "bijoux",
    "montre", "baskets", "bottes", "boots", "mocassins", "derbies",
    # styles où sortent les marques pointues
    "streetwear", "skate", "techwear", "gorpcore", "outdoor", "workwear", "vintage", "archive", "y2k", "minimaliste",
    "made in italy", "made in france", "made in japan", "japonais", "scandinave", "créateur", "upcycling",
    "marque indépendante", "petite marque", "édition limitée")


def _qkey(kind, params):
    return kind + ":" + "&".join(f"{k}={v}" for k, v in sorted(params.items()))


def add_query(con, kind, label, params):
    ensure(con)
    con.execute("""INSERT OR IGNORE INTO pep_queries (key, kind, label, params, created_at) VALUES (?,?,?,?,?)""",
                (_qkey(kind, params), kind, label, json.dumps(params, ensure_ascii=False), T.iso(T.now())))


def seed_queries(con):
    ensure(con)
    for q in BASE_QUERIES:
        add_query(con, "base", q, {"search_text": q})


def derive_queries(con, brand_key):
    """Une marque prometteuse → ses catégories Vinted deviennent des recherches : les marques voisines
    d'une pépite se trouvent souvent dans la même catégorie."""
    labels = {}
    try:
        labels = {r[0]: r[1] for r in con.execute("SELECT vid, name FROM ref_labels WHERE kind='catalog'")}
    except Exception:
        pass
    for r in con.execute("""SELECT catalog_id, COUNT(*) n FROM pep_items WHERE brand_key=? AND catalog_id IS NOT NULL
                            GROUP BY catalog_id ORDER BY n DESC LIMIT 2""", (brand_key,)):
        cid = int(r["catalog_id"])
        add_query(con, "categorie", f"catégorie {labels.get(str(cid), '#' + str(cid))}", {"catalog[]": str(cid)})


def query_value(con, q, total_runs, cfg):
    """Note d'une recherche (UCB) : ce qu'elle a rapporté par passage + bonus aux recherches peu essayées.
    Rapporte : nouvelle marque (0,2), marque en observation (1), pépite classée (3)."""
    obs = con.execute("SELECT COUNT(*) FROM pep_brands WHERE source_query=? AND status='observation'",
                      (q["key"],)).fetchone()[0]
    reward = 0.2 * q["brands_new"] + obs + 3 * len(_RANKED_SOURCES.get(q["key"], ()))
    runs = q["runs"] or 0
    mean = reward / runs if runs else 0
    explore = float(cfg.get("pepite_exploration", 1.0)) * math.sqrt(math.log(total_runs + 2) / (runs + 1))
    return mean + explore


_RANKED_SOURCES = {}   # recherche -> marques classées pépites (mis à jour par ranking())


def pick_query(con, cfg):
    seed_queries(con)
    cooldown = T.iso(T.now() - timedelta(hours=float(cfg.get("pepite_requete_pause_h", 3))))
    rows = con.execute("SELECT * FROM pep_queries WHERE COALESCE(last_run,'') <= ?", (cooldown,)).fetchall()
    if not rows:
        return None
    total = con.execute("SELECT COALESCE(SUM(runs),0) FROM pep_queries").fetchone()[0]
    # À égalité (au démarrage, toutes à zéro), ordre au hasard : pas toujours « doudoune » en premier.
    rng = random.Random()
    return max(rows, key=lambda q: (round(query_value(con, q, total, cfg), 9), -(q["runs"] or 0), rng.random()))


def discover(con, cfg, v):
    """Une page d'une recherche choisie intelligemment ; chaque marque inconnue devient candidate."""
    q = pick_query(con, cfg)
    if q is None:
        return None
    params = json.loads(q["params"])
    page = int(q["page"] or 1)
    url = f"https://{DOMAIN}/catalog?" + urlencode(params)
    _, api = T.url_to_params(url)
    r = v.search(dict(api, per_page=96, page=page))
    STATE["requests"] += 1
    if r.status_code != 200:
        raise RuntimeError(f"HTTP {r.status_code}", T.retry_after(r))
    items = [it for it in (r.json() or {}).get("items") or [] if not it.get("promoted")]
    big = mainstream(cfg)
    stamp = T.iso(T.now())
    new_brands = []
    for it in items:
        try:
            d = T.parse_item(it, v.base)
        except (KeyError, TypeError, ValueError):
            continue
        key = norm(d["brand"])
        if len(key) < 2 or key == "sans marque" or key in big:
            continue
        cur = con.execute("""INSERT OR IGNORE INTO pep_brands (key, name, brand_id, market_count, status, first_seen,
                             source_query) VALUES (?,?,?,1,'candidat',?,?)""",
                          (key, d["brand"].strip(), d.get("brand_id"), stamp, q["key"]))
        if cur.rowcount:
            new_brands.append(d["brand"].strip())
        else:
            con.execute("""UPDATE pep_brands SET market_count=market_count+1, brand_id=COALESCE(brand_id, ?)
                           WHERE key=?""", (d.get("brand_id"), key))
    max_pages = int(cfg.get("pepite_pages_max", 5))
    nxt = 1 if (page >= max_pages or len(items) < 90) else page + 1
    con.execute("""UPDATE pep_queries SET runs=runs+1, brands_new=brands_new+?, last_run=?, page=? WHERE key=?""",
                (len(new_brands), stamp, nxt, q["key"]))
    con.commit()
    return {"action": "decouverte", "query": q["label"], "page": page, "new": len(new_brands),
            "brands": new_brands[:5]}


_clients = {}


def client(cfg, factory=None):
    v = _clients.get(DOMAIN)
    if v is None:
        v = (factory or T.Vinted)(DOMAIN, cfg)
        v.inline_retry = False            # l'attente est gérée ici (cooldown), sans bloquer
        _clients[DOMAIN] = v
    return v


def run_once(con, cfg, factory=None, force=False):
    """Une action par tour, en alternant vérifications et mesures pour avancer sur les deux fronts."""
    ensure(con)
    now = time.time()
    if not force and now < STATE["next_at"]:
        return {"ran": False, "reason": "pause"}
    pause = float(cfg.get("pepite_pause_s", 45))
    STATE["tick"] += 1
    sync_brands(con, cfg)
    v = client(cfg, factory)
    try:
        # Rotation : vérifier les ventes, mesurer une marque, chercher de nouvelles marques. Si l'action du tour
        # n'a rien à faire, on passe à la suivante : la découverte ne s'arrête jamais.
        limit = int(cfg.get("pepite_verifs_par_tour", 3))
        actions = (lambda: check_items(con, cfg, v, limit),
                   lambda: (lambda row: measure(con, cfg, v, row) if row is not None else None)(next_brand(con, cfg)),
                   lambda: discover(con, cfg, v))
        res = None
        for k in range(3):
            res = actions[(STATE["tick"] + k) % 3]()
            if res is not None:
                break
        STATE.update(next_at=time.time() + pause, last_action=res, last_error=None)
        return {"ran": res is not None, **(res or {"reason": "rien à faire"})}
    except Exception as e:
        STATE["errors"] += 1
        wait = e.args[1] if len(e.args) > 1 and e.args[1] else 0
        STATE.update(next_at=time.time() + max(pause, 120, min(wait or 0, 900)), last_error=str(e.args[0])[:120])
        if not str(e.args[0]).startswith("HTTP"):
            _clients.pop(DOMAIN, None)    # erreur réseau : nouvelle session au prochain tour
        return {"ran": True, "error": str(e.args[0])}


# ---------------------------------------------------------------- 3. classer

def _pct(xs, q):
    xs = sorted(xs)
    if not xs:
        return None
    k = (len(xs) - 1) * q
    lo, hi = math.floor(k), math.ceil(k)
    return xs[lo] + (xs[hi] - xs[lo]) * (k - lo)


def brand_metrics(con, cfg, row, now=None):
    now = now or T.now()
    items = con.execute("SELECT * FROM pep_items WHERE brand_key=?", (row["key"],)).fetchall()
    horizon = timedelta(days=7)
    sold7, resolved, days, sold_prices = 0, 0, [], []
    for it in items:
        first = T.parse_iso(it["first_seen"])
        if it["status"] == "sold" and it["sold_at"]:
            d = (T.parse_iso(it["sold_at"]) - first).total_seconds() / 86400
            days.append(d)
            if it["price"] is not None:
                sold_prices.append(it["price"])
            resolved += 1
            if d <= 7:
                sold7 += 1
        elif it["status"] == "gone" or now - first >= horizon:
            resolved += 1                # retirée, ou toujours en vente après 7 jours : pas une vente rapide
    favs = [it["favs"] for it in items if it["favs"] is not None]
    listed = [it["price"] for it in items if it["price"] is not None]
    rate = (sold7 + 1) / (resolved + 2) if resolved else None      # lissé : 2/2 n'écrase pas 30/40
    n_price = int(cfg.get("pepite_ventes_prix", 8))
    reliable = len(sold_prices) >= n_price
    return {"name": row["name"], "key": row["key"], "brand_id": row["brand_id"], "supply": row["supply"],
            "supply_exact": bool(row["supply_exact"]), "tracked": len(items), "resolved": resolved, "sold": len(days),
            "sold7": sold7, "rate": rate, "days": statistics.median(days) if days else None,
            "favs": statistics.mean(favs) if favs else 0.0,
            "price": statistics.median(sold_prices) if reliable else None,
            "price_low": _pct(sold_prices, 0.25) if reliable else None,
            "price_high": _pct(sold_prices, 0.75) if reliable else None,
            "price_reliable": reliable, "listed": statistics.median(listed) if listed else None, "confidence": min(100, round(100 * resolved / 30)),
            "since": row["first_seen"], "sample_at": row["sample_at"]}


def score(m, cfg, fav_ref):
    """Demande (vente rapide, vitesse, favoris) × rareté. 0–100, explicable."""
    offre_max = float(cfg.get("pepite_offre_max", 15000))
    speed = 1 / (1 + (m["days"] if m["days"] is not None else 7) / 3)
    favs = min(1.0, m["favs"] / (2 * fav_ref)) if fav_ref else 0
    demand = 0.6 * (m["rate"] or 0) + 0.25 * speed + 0.15 * favs
    rarity = 1 - math.log1p(m["supply"] or 0) / math.log1p(offre_max)
    return round(100 * demand * (0.75 + 0.25 * max(0.0, rarity)))


def top_queries(con, cfg, limit=6):
    """Recherches les plus productives (pour montrer comment l'outil cherche)."""
    ensure(con)
    rows = con.execute("SELECT * FROM pep_queries WHERE runs > 0").fetchall()
    out = []
    for q in rows:
        obs = con.execute("SELECT COUNT(*) FROM pep_brands WHERE source_query=? AND status='observation'",
                          (q["key"],)).fetchone()[0]
        out.append({"label": q["label"], "kind": q["kind"], "runs": q["runs"], "brands_new": q["brands_new"],
                    "observation": obs, "pepites": len(_RANKED_SOURCES.get(q["key"], ())), "page": q["page"]})
    out.sort(key=lambda x: (x["pepites"], x["observation"], x["brands_new"]), reverse=True)
    return out[:limit]


def ranking(con, cfg, limit=20):
    """(pépites classées, marques en observation, compteurs). Classées seulement avec assez d'annonces résolues."""
    ensure(con)
    rows = con.execute("SELECT * FROM pep_brands WHERE status='observation'").fetchall()
    ms = [brand_metrics(con, cfg, r) for r in rows]
    favs_all = [m["favs"] for m in ms if m["tracked"]]
    fav_ref = statistics.median(favs_all) if favs_all else 0
    min_res = int(cfg.get("pepite_resolues_min", 10))
    ranked, watching = [], []
    pmin = prix_min(cfg)
    for m in ms:
        if (m["price_reliable"] and m["price"] < pmin) or (not m["price_reliable"] and m["listed"] is not None
                                                           and m["listed"] < pmin):
            continue  # trop bon marché : pas de bénéfice possible, quelle que soit la demande
        if m["resolved"] >= min_res and m["rate"] is not None:
            m["score"] = score(m, cfg, fav_ref)
            m["fav_ratio"] = (m["favs"] / fav_ref) if fav_ref else None
            ranked.append(m)
        else:
            m["needed"] = max(0, min_res - m["resolved"])
            watching.append(m)
    ranked.sort(key=lambda m: (m["score"], m["sold7"]), reverse=True)
    _RANKED_SOURCES.clear()
    for m in ranked:
        src = con.execute("SELECT source_query FROM pep_brands WHERE key=?", (m["key"],)).fetchone()[0]
        if src:
            _RANKED_SOURCES.setdefault(src, set()).add(m["key"])
    watching.sort(key=lambda m: (m["resolved"], m["tracked"]), reverse=True)
    counts = {r["status"]: r["n"] for r in con.execute("SELECT status, COUNT(*) n FROM pep_brands GROUP BY status")}
    counts["annonces"] = con.execute("SELECT COUNT(*) FROM pep_items").fetchone()[0]
    counts["verifiees"] = con.execute("SELECT COUNT(*) FROM pep_items WHERE checked_at IS NOT NULL").fetchone()[0]
    counts["recherches"] = con.execute("SELECT COUNT(*) FROM pep_queries").fetchone()[0]
    counts["passages"] = con.execute("SELECT COALESCE(SUM(runs),0) FROM pep_queries").fetchone()[0]
    return ranked[:limit], watching[:limit], counts
