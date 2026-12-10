"""Exploration publique indépendante des filtres utilisateur.

Cette couche ne contourne pas Vinted et n'utilise pas de proxy d'évasion : elle
échantillonne une recherche publique à la fois, avec le même client anonyme que
le tracker. Ses annonces sont marquées ``__exploration__`` afin de ne pas
fausser les statistiques d'un filtre personnel. Une annonce active observée ici
ne devient jamais automatiquement une vente confirmée.
"""
import random
import time

import tracker as T

TRACKER = "__exploration__"
# Tous les types de vêtements et accessoires, plus des recherches de style où sortent les marques pointues.
# Rotation : la recherche la moins récemment faite passe en premier (reprise après redémarrage).
QUERIES = tuple((q, q) for q in (
    "manteau", "doudoune", "veste", "blouson", "parka", "trench", "gilet", "pull", "cardigan", "sweat",
    "hoodie", "chemise", "surchemise", "polo", "t-shirt", "débardeur", "jean", "pantalon", "cargo", "chino",
    "short", "jogging", "survêtement", "robe", "jupe", "combinaison", "salopette", "costume", "blazer",
    "sac", "sac à dos", "sac banane", "casquette", "bonnet", "écharpe", "ceinture", "lunettes", "bijoux",
    "baskets", "bottes", "boots", "mocassins", "derbies", "sandales",
    "streetwear", "skate", "techwear", "gorpcore", "outdoor", "workwear", "vintage", "archive", "y2k",
    "made in italy", "made in france", "made in japan", "japonais", "scandinave", "créateur", "upcycling",
))
STATE = {"index": 0, "last_run": None, "last_query": None, "last_new": 0,
         "requests": 0, "errors": 0, "next_at": 0}
_clients = {}


def _ensure(con):
    con.execute("""CREATE TABLE IF NOT EXISTS discovery_runs (
        id INTEGER PRIMARY KEY AUTOINCREMENT, query TEXT NOT NULL,
        started_at TEXT NOT NULL, finished_at TEXT, status TEXT, new_items INTEGER DEFAULT 0,
        received INTEGER DEFAULT 0
    )""")
    con.execute("CREATE INDEX IF NOT EXISTS idx_discovery_runs_at ON discovery_runs(started_at)")
    con.commit()


def coverage(con):
    """Retourne des métriques honnêtes sur la couverture réellement explorée."""
    _ensure(con)
    row = con.execute("""SELECT COUNT(*) AS runs, COUNT(DISTINCT query) AS queries,
                        MAX(finished_at) AS last_finished,
                        COALESCE(SUM(received),0) AS received,
                        COALESCE(SUM(new_items),0) AS new_items
                        FROM discovery_runs WHERE status='ok'""").fetchone()
    cats = con.execute("""SELECT GROUP_CONCAT(query, ', ') FROM
                         (SELECT query, MAX(started_at) AS at FROM discovery_runs
                          WHERE status='ok' GROUP BY query ORDER BY at DESC)""").fetchone()[0] or "—"
    items = con.execute("""SELECT COUNT(*) AS n, COUNT(DISTINCT brand) AS brands,
                          MIN(first_seen) AS oldest, MAX(first_seen) AS newest
                          FROM items WHERE tracker=?""", (TRACKER,)).fetchone()
    return {"runs": row["runs"], "queries": row["queries"], "last_finished": row["last_finished"],
            "received": row["received"], "new_items": row["new_items"], "items": items["n"],
            "brands": items["brands"], "oldest": items["oldest"], "newest": items["newest"],
            "next_query": next_query(con), "categories": cats}


def next_query(con):
    """Recherche jamais faite d'abord (au hasard), sinon la moins récemment faite."""
    _ensure(con)
    last = {r[0]: r[1] for r in con.execute("SELECT query, MAX(started_at) FROM discovery_runs GROUP BY query")}
    fresh = [q for q, _ in QUERIES if q not in last]
    if fresh:
        return random.Random(len(last)).choice(fresh)
    return min((q for q, _ in QUERIES), key=lambda q: last[q])


def run_once(con, cfg, force=False):
    """Explore une seule requête, puis laisse le flux direct prioritaire.

    La cadence par défaut est volontairement espacée pour éviter de transformer
    l'exploration en rafale et pour rester compatible avec les limites du site.
    """
    _ensure(con)
    now = time.time()
    pause = float(cfg.get("exploration_pause_s", 20))
    if not force and now < STATE["next_at"]:
        return {"ran": False, "reason": "cooldown"}
    label = next_query(con)
    text = dict(QUERIES)[label]
    STATE["index"] += 1
    STATE["last_query"] = label
    stamp = T.iso(T.now())
    run_id = con.execute("INSERT INTO discovery_runs(query,started_at,status) VALUES (?,?,?)",
                         (label, stamp, "running")).lastrowid
    con.commit()
    try:
        domain = "www.vinted.fr"
        # Session distincte : un 429 de l'exploration ne doit pas modifier le
        # délai adaptatif ni les cookies utilisés par le flux direct.
        v = _clients.get(domain)
        if v is None:
            v = T.Vinted(domain, cfg)
            v.inline_retry = False
            _clients[domain] = v
        params = {"search_text": text, "order": "newest_first", "per_page": 96, "page": 1}
        r = v.search(params)
        STATE["requests"] += 1
        if r.status_code != 200:
            raise RuntimeError(f"HTTP {r.status_code}")
        payload = r.json() or {}
        raw = payload.get("items") or []
        new = 0
        for item in raw:
            try:
                d = T.parse_item(item, v.base)
                new += T.insert_item(con, TRACKER, domain, d, stamp, live=False)
            except (KeyError, TypeError, ValueError):
                continue
        con.execute("UPDATE discovery_runs SET finished_at=?, status='ok', new_items=?, received=? WHERE id=?",
                    (T.iso(T.now()), new, len(raw), run_id))
        con.commit()
        STATE.update(last_run=time.time(), last_new=new, next_at=time.time() + pause)
        return {"ran": True, "query": label, "received": len(raw), "new": new}
    except Exception as exc:
        STATE["errors"] += 1
        con.execute("UPDATE discovery_runs SET finished_at=?, status=? WHERE id=?",
                    (T.iso(T.now()), f"error: {exc}"[:180], run_id))
        con.commit()
        STATE["next_at"] = time.time() + max(pause, 60)
        return {"ran": True, "query": label, "error": str(exc)}
