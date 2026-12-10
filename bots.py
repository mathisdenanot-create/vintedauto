"""
Connecteurs des bots d'achat (V-Tools, Kops).

Aucun de ces services ne publie aujourd'hui d'API de synchronisation de filtres utilisable ici. L'outil ne
simule donc aucune connexion : il expose un **pont local** que l'extension navigateur du bot (ou un petit
script compagnon) doit appeler. Tant que rien ne l'appelle, le connecteur est « non connecté ».

Protocole du pont (HTTP sur http://localhost:8765, en-tête `X-VT-Token: <jeton>` obligatoire) :

    POST /api/bots/<bot>/hello   {"version": "1.2.0"}                     -> signe de vie (connecté 90 s)
    GET  /api/bots/<bot>/filters                                            -> filtres à surveiller (+ révision)
    POST /api/bots/<bot>/ack     {"name": "...", "rev": 3, "ok": true, "error": null}
    POST /api/bots/<bot>/hits    {"hits": [{"filter": "...", "id": 123, "url": "...", "title": "...",
                                            "price": 25.0, "brand": "...", "seen_at": "2026-12-08T20:00:00Z"}]}

Le jeton est créé au premier lancement (config.json, clé `bot_token`) et affiché sur la page Filtres.
Ajouter un bot = une entrée dans ADAPTERS ; un adaptateur peut aussi remplacer le pont par une vraie API.
"""
import json
import secrets
from datetime import timedelta

import filtres as F
import tracker as T

HEARTBEAT_S = 90


class BridgeAdapter:
    """Connecteur par pont local : l'extension tire les filtres (pull) et pousse ses retours."""

    kind = "pont local (extension)"

    def __init__(self, bot_id, label, short, column):
        self.id, self.label, self.short, self.column = bot_id, label, short, column

    # -- état ---------------------------------------------------------------------
    def status(self, con, now=None):
        now = now or T.now()
        row = con.execute("SELECT * FROM bot_state WHERE bot=?", (self.id,)).fetchone()
        if not row or not row["last_seen"]:
            return {"id": self.id, "label": self.label, "state": "absent", "connected": False,
                    "text": "Non connecté · extension jamais détectée", "kind": self.kind}
        age = (now - T.parse_iso(row["last_seen"])).total_seconds()
        err = None
        if row["last_error"] and row["error_at"] and row["error_at"] >= row["last_seen"]:
            err = row["last_error"]
        if age > HEARTBEAT_S:
            mins = int(age // 60)
            return {"id": self.id, "label": self.label, "state": "deconnecte", "connected": False, "error": err,
                    "text": f"Non connecté · dernier signal il y a {mins} min" if mins else "Non connecté",
                    "version": row["version"], "kind": self.kind}
        state = "erreur" if err else "connecte"
        return {"id": self.id, "label": self.label, "state": state, "connected": True, "error": err,
                "text": (f"Connecté · erreur : {err}" if err else "Connecté") + (f" · v{row['version']}" if row["version"] else ""),
                "version": row["version"], "kind": self.kind}

    # -- protocole ------------------------------------------------------------------
    def hello(self, con, payload):
        con.execute("""INSERT INTO bot_state (bot, last_seen, version) VALUES (?,?,?)
                       ON CONFLICT(bot) DO UPDATE SET last_seen=excluded.last_seen,
                       version=COALESCE(excluded.version, bot_state.version)""",
                    (self.id, T.iso(T.now()), str(payload.get("version") or "")[:20] or None))
        con.commit()

    def filters(self, con):
        """Filtres que ce bot doit surveiller : actifs globalement et activés pour ce bot."""
        rows = con.execute(f"""SELECT * FROM trackers WHERE COALESCE(active,1)=1 AND COALESCE({self.column},0)=1
                               ORDER BY name""").fetchall()
        out = []
        for r in rows:
            c = F.criteria_from_url(r["url"])
            out.append({"name": r["name"], "rev": r["rev"] or 1, "url": r["url"], "folder": r["folder"] or "",
                        "price_max": c.get("price_to"), "api_params": T.url_to_params(r["url"])[1]})
        # La lecture des filtres ne constitue pas un heartbeat :
        # seul POST /hello doit rafraîchir last_seen.
        return {"bot": self.id, "filters": out}

    def ack(self, con, payload):
        name = str(payload.get("name") or "")
        if not F.get(con, name):
            raise ValueError(f"Filtre inconnu : {name}")
        ok = bool(payload.get("ok", True))
        err = None if ok else str(payload.get("error") or "erreur non précisée")[:200]
        stamp = T.iso(T.now())
        con.execute("""INSERT INTO bot_sync (bot, tracker, rev, status, error, at) VALUES (?,?,?,?,?,?)
                       ON CONFLICT(bot, tracker) DO UPDATE SET rev=excluded.rev, status=excluded.status,
                       error=excluded.error, at=excluded.at""",
                    (self.id, name, int(payload.get("rev") or 0), "ok" if ok else "erreur", err, stamp))
        if err:
            con.execute("UPDATE bot_state SET last_error=?, error_at=? WHERE bot=?", (f"{name} : {err}", stamp, self.id))
        con.commit()

    def hits(self, con, payload):
        hits = payload.get("hits")
        if not isinstance(hits, list):
            raise ValueError("« hits » doit être une liste.")
        saved, rejected = 0, 0
        for h in hits[:2000]:
            try:
                name, item_id = str(h["filter"]), int(h["id"])
            except (KeyError, TypeError, ValueError):
                rejected += 1
                continue
            row = F.get(con, name)
            if not row:
                rejected += 1
                continue
            seen = str(h.get("seen_at") or T.iso(T.now()))
            try:
                T.parse_iso(seen)
            except ValueError:
                seen = T.iso(T.now())
            try:
                price = float(h["price"]) if h.get("price") is not None else None
            except (TypeError, ValueError):
                price = None
            # Lien exact sur le site Vinted du filtre : un lien vers un autre site ou une autre annonce
            # est remplacé par le lien canonique (pas de redirection possible via une extension).
            domain = T.url_to_params(row["url"])[0]
            url = T.item_url("https://" + domain, item_id, h.get("url"))
            cur = con.execute("""INSERT OR IGNORE INTO bot_hits (bot, tracker, item_id, url, title, brand, price, seen_at)
                                 VALUES (?,?,?,?,?,?,?,?)""",
                              (self.id, name, item_id, url, str(h.get("title") or "")[:200],
                               str(h.get("brand") or "")[:80] or None, price, seen))
            saved += cur.rowcount
        con.commit()
        return {"saved": saved, "rejected": rejected}

    # -- synchronisation d'un filtre --------------------------------------------------
    def sync_state(self, con, row, status=None):
        """Où en est ce filtre côté bot : off | attente (pas connecté) | en_cours | ok | erreur."""
        if not row[self.column]:
            return {"state": "off", "text": f"{self.label} désactivé pour ce filtre"}
        status = status or self.status(con)
        s = con.execute("SELECT * FROM bot_sync WHERE bot=? AND tracker=?", (self.id, row["name"])).fetchone()
        rev = row["rev"] or 1
        if s and s["status"] == "erreur" and s["rev"] == rev:
            return {"state": "erreur", "text": f"{self.label} : {s['error']}"}
        if s and s["status"] == "ok" and (s["rev"] or 0) >= rev:
            return {"state": "ok", "text": f"{self.label} : à jour (révision {rev})"}
        if not status["connected"]:
            return {"state": "attente", "text": f"{self.label} non connecté : la révision {rev} sera envoyée "
                                                f"dès que l'extension se connectera"}
        return {"state": "en_cours", "text": f"{self.label} : révision {rev} disponible, en attente de confirmation"}


ADAPTERS = {
    "vtools": BridgeAdapter("vtools", "V-Tools", "V", "bot_vtools"),
    "kops": BridgeAdapter("kops", "Kops", "K", "bot_kops"),
}


def token(cfg=None):
    """Jeton du pont local (créé une fois, stocké dans config.json)."""
    cfg = cfg or T.load_config()
    if cfg.get("bot_token"):
        return cfg["bot_token"]
    tok = secrets.token_urlsafe(18)
    T.save_config({"bot_token": tok})
    return tok


def check_token(given):
    return bool(given) and secrets.compare_digest(str(given), token())


def statuses(con):
    return {k: a.status(con) for k, a in ADAPTERS.items()}


def prune_hits(con, days=30):
    con.execute("DELETE FROM bot_hits WHERE seen_at < ?", (T.iso(T.now() - timedelta(days=days)),))
    con.commit()


def dumps(obj):
    return json.dumps(obj, ensure_ascii=False, default=str).encode("utf-8")
