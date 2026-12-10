"""
Filtres d'achat : modèle, critères, validation, import/export, compteurs et recommandation de prix.

Source de vérité d'un filtre = son URL de recherche Vinted (ce que l'API reçoit réellement).
Les critères structurés (catégories, marques, états, tailles, couleurs, pays, prix) sont lus depuis cette
URL pour l'affichage et la modification, puis réécrits dans l'URL. Les paramètres inconnus de l'outil sont
conservés tels quels : modifier un filtre ne perd jamais un critère importé.
"""
import json
import re
import secrets
from datetime import timedelta
from urllib.parse import parse_qsl, urlencode, urlparse

import tracker as T

# ---------------------------------------------------------------- référentiels

GENRES = (("1904", "Femmes"), ("5", "Hommes"), ("1193", "Enfants"), ("1918", "Maison"))
ETATS = (("6", "Neuf avec étiquette"), ("1", "Neuf sans étiquette"), ("2", "Très bon état"),
         ("3", "Bon état"), ("4", "Satisfaisant"))
COULEURS = (("1", "Noir"), ("3", "Gris"), ("12", "Blanc"), ("4", "Beige"), ("2", "Marron"), ("9", "Bleu"),
            ("10", "Vert"), ("7", "Rouge"), ("5", "Rose"), ("6", "Violet"), ("8", "Jaune"), ("11", "Orange"),
            ("15", "Multicolore"))
# Pays = site Vinted interrogé (chaque domaine a son propre catalogue). Le filtre « pays du vendeur »
# (country_ids) n'est plus accepté par l'API : on ne le propose pas pour ne pas promettre un faux filtrage.
PAYS = (("www.vinted.fr", "France"), ("www.vinted.be", "Belgique"), ("www.vinted.de", "Allemagne"),
        ("www.vinted.es", "Espagne"), ("www.vinted.it", "Italie"), ("www.vinted.nl", "Pays-Bas"),
        ("www.vinted.pt", "Portugal"), ("www.vinted.pl", "Pologne"), ("www.vinted.at", "Autriche"),
        ("www.vinted.lu", "Luxembourg"), ("www.vinted.co.uk", "Royaume-Uni"))
STATIC_LABELS = {"catalog": dict(GENRES), "status": dict(ETATS), "color": dict(COULEURS)}

# Paramètres d'URL Vinted pilotés par le formulaire ; tout le reste est conservé dans `extra`.
LIST_KEYS = {"catalog": "catalog[]", "brand": "brand_ids[]", "status": "status_ids[]", "size": "size_ids[]",
             "color": "color_ids[]"}
SKIP = {"order", "page", "time", "search_id", "per_page", "global_search_session_id", "disabled_personalization"}
BOTS = ("vtools", "kops")
NEW_BADGE_HOURS = 48


# ---------------------------------------------------------------- URL <-> critères

def _num(x):
    try:
        v = float(str(x).replace(",", ".").replace("€", "").strip())
    except (TypeError, ValueError):
        return None
    return v if v >= 0 else None


def criteria_from_url(url):
    """Critères structurés d'une URL Vinted (lève ValueError si ce n'est pas une recherche Vinted)."""
    T.url_to_params(url)  # validation : domaine Vinted, page de recherche
    if not url.lower().startswith("http"):
        url = "https://" + url.lstrip("/")
    u = urlparse(url)
    host = u.netloc.lower()
    host = host if host.startswith("www.") else "www." + host
    c = {"domain": host, "search_text": "", "price_from": None, "price_to": None, "extra": []}
    for k in LIST_KEYS:
        c[k] = []
    rev = {v: k for k, v in LIST_KEYS.items()}
    rev["catalog_ids[]"] = "catalog"
    for k, v in parse_qsl(u.query):
        if k in SKIP or not v.strip():
            continue
        if k in rev:
            if v not in c[rev[k]]:
                c[rev[k]].append(v)
        elif k == "search_text":
            c["search_text"] = v.strip()
        elif k in ("price_from", "price_to"):
            c[k] = _num(v)
        else:
            c["extra"].append([k, v])
    m = re.match(r"/(catalog|brand)/(\d+)", u.path)
    if m:
        key = "catalog" if m.group(1) == "catalog" else "brand"
        if m.group(2) not in c[key]:
            c[key].append(m.group(2))
    return c


def url_from_criteria(c):
    params = []
    if c.get("search_text"):
        params.append(("search_text", c["search_text"]))
    for k, name in LIST_KEYS.items():
        for v in c.get(k) or []:
            params.append((name, str(v)))
    for k in ("price_from", "price_to"):
        if c.get(k) is not None:
            params.append((k, f"{c[k]:g}"))
    params += [(k, v) for k, v in c.get("extra") or []]
    params.append(("order", "newest_first"))
    return f"https://{c.get('domain') or 'www.vinted.fr'}/catalog?" + urlencode(params)


# ---------------------------------------------------------------- libellés

def labels(con, kind):
    """{identifiant: libellé} connus pour un type de critère (référentiel fixe + appris des annonces)."""
    out = dict(STATIC_LABELS.get(kind, {}))
    for r in con.execute("SELECT vid, name FROM ref_labels WHERE kind=? ORDER BY n DESC", (kind,)):
        out.setdefault(r["vid"], r["name"])
    return out


def suggestions(con, kind, limit=400):
    """[(identifiant, libellé)] triés par fréquence, pour les listes de suggestions du formulaire."""
    if kind in STATIC_LABELS and kind != "catalog":
        return list(STATIC_LABELS[kind].items())
    rows = con.execute("SELECT vid, name FROM ref_labels WHERE kind=? ORDER BY n DESC, name LIMIT ?",
                       (kind, limit)).fetchall()
    out = [(r["vid"], r["name"]) for r in rows]
    if kind == "catalog":
        out = list(GENRES) + [x for x in out if x[0] not in dict(GENRES)]
    return out


def remember_labels(con, kind, mapping):
    for vid, name in (mapping or {}).items():
        if vid and name:
            con.execute("""INSERT INTO ref_labels (kind, vid, name) VALUES (?,?,?)
                           ON CONFLICT(kind, vid) DO UPDATE SET name=excluded.name""", (kind, str(vid), str(name)))


def pills(con, c, meta=None):
    """Critères en pastilles lisibles. Un identifiant sans libellé connu est affiché comme tel (#id)."""
    meta_labels = (meta or {}).get("labels", {})
    out = []
    if c.get("search_text"):
        out.append(("texte", f"« {c['search_text']} »"))
    names = {"catalog": "Catégorie", "brand": "Marque", "status": "État", "size": "Taille", "color": "Couleur"}
    for k in ("catalog", "brand", "size", "status", "color"):
        ids = c.get(k) or []
        if not ids:
            continue
        known = labels(con, k)
        known.update(meta_labels.get(k, {}))
        vals = [known.get(str(i), f"#{i}") for i in ids]
        shown = ", ".join(vals[:3]) + (f" +{len(vals) - 3}" if len(vals) > 3 else "")
        out.append((k, f"{names[k]} : {shown}"))
    if c.get("price_from") is not None:
        out.append(("prix", f"dès {c['price_from']:g} €"))
    country = dict(PAYS).get(c.get("domain"))
    if country and c.get("domain") != "www.vinted.fr":
        out.append(("pays", country))
    if c.get("extra"):
        out.append(("extra", f"+{len(c['extra'])} critère(s) Vinted"))
    return out


# ---------------------------------------------------------------- lecture

def meta_of(row):
    try:
        m = json.loads(row["meta"] or "{}")
        return m if isinstance(m, dict) else {}
    except (ValueError, TypeError, IndexError, KeyError):
        return {}


def get(con, name):
    return con.execute("SELECT * FROM trackers WHERE name=?", (name,)).fetchone()


def folders(con):
    return [r[0] for r in con.execute(
        "SELECT DISTINCT COALESCE(folder,'') FROM trackers WHERE COALESCE(folder,'')!='' ORDER BY 1 COLLATE NOCASE")]


# ---------------------------------------------------------------- statistiques par filtre

def resale(con, name):
    """Revente du filtre : médiane et moyenne des prix vendus détectés, nombre de ventes."""
    prices = sorted(r[0] for r in con.execute(
        "SELECT price FROM items WHERE tracker=? AND status='sold' AND price IS NOT NULL", (name,)))
    if not prices:
        return {"n": 0, "median": None, "mean": None}
    n = len(prices)
    mid = prices[n // 2] if n % 2 else (prices[n // 2 - 1] + prices[n // 2]) / 2
    return {"n": n, "median": mid, "mean": sum(prices) / n}


def fallen_7d(con, row, now=None):
    """Annonces tombées sur 7 jours = détections locales (après le remplissage initial du filtre)
    ∪ retours des bots. Une annonce vue par plusieurs sources compte une fois ; la provenance reste visible."""
    now = now or T.now()
    since = T.iso(now - timedelta(days=7))
    created = row["created_at"]
    # Le premier relevé d'un filtre enregistre les annonces déjà en ligne : ce ne sont pas des nouveautés.
    backfill_end = T.iso(T.parse_iso(created) + timedelta(minutes=30)) if created else since
    floor = max(since, backfill_end)
    local = {r[0] for r in con.execute(
        "SELECT id FROM items WHERE tracker=? AND (first_seen>=? OR (live_seen=1 AND COALESCE(live_at, first_seen)>=?))",
        (row["name"], floor, since))}
    by_bot = {}
    for r in con.execute("SELECT bot, item_id FROM bot_hits WHERE tracker=? AND seen_at>=?", (row["name"], since)):
        by_bot.setdefault(r["bot"], set()).add(r["item_id"])
    allids = set(local)
    for s in by_bot.values():
        allids |= s
    bots_only = allids - local
    return {"total": len(allids), "local": len(local), "bots": {b: len(s) for b, s in by_bot.items()},
            "bots_only": len(bots_only)}


def recommend(con, cfg, row):
    """« Tu peux monter à X € » : prix d'achat maximal qui garde la marge visée après frais de protection.

    total payé = prix × (1 + frais %) + frais fixe ; on veut revente − total ≥ max(marge €, total × marge %).
    """
    r = resale(con, row["name"])
    c = criteria_from_url(row["url"])
    current = c.get("price_to")
    min_sales = int(cfg.get("reco_ventes_min", 5))
    if r["n"] < min_sales:
        return {"ok": False, "reason": f"{r['n']} vente(s) détectée(s) : il en faut {min_sales} pour recommander un prix.",
                "resale": r, "current": current}
    m_eur = float(cfg.get("alerte_marge_min_eur", 15))
    m_pct = float(cfg.get("alerte_marge_min_pct", 25)) / 100
    fee_pct = float(cfg.get("frais_protection_pct", 5)) / 100
    fee_fix = float(cfg.get("frais_protection_fixe", 0.7))
    sale = r["median"]
    total_max = min(sale - m_eur, sale / (1 + m_pct))
    price_max = int((total_max - fee_fix) / (1 + fee_pct))  # arrondi à l'euro inférieur
    if price_max <= 0:
        return {"ok": False, "reason": f"Revente médiane {sale:.0f} € : trop basse pour la marge visée.",
                "resale": r, "current": current}
    # En dessous de ce seuil, changer le prix max n'apporte rien (bruit d'arrondi, quelques ventes de plus).
    tol = max(float(cfg.get("reco_ecart_min_eur", 3)), (current or 0) * 0.05)
    if current is None:
        action = "set"
    elif abs(price_max - current) < tol:
        action = "keep"
    elif price_max > current:
        action = "raise"
    elif price_max < current:
        action = "lower"
    else:
        action = "keep"
    why = (f"Revente médiane {sale:.0f} € sur {r['n']} ventes − marge visée (≥ {m_eur:.0f} € et ≥ {m_pct * 100:.0f} %) "
           f"− frais de protection acheteur estimés ({fee_pct * 100:.0f} % + {fee_fix:.2f} €)").replace(".", ",")
    return {"ok": True, "price": price_max, "action": action, "current": current, "why": why, "resale": r}


# ---------------------------------------------------------------- écriture

def validate(con, data, editing=None):
    """Erreurs (liste) pour un filtre à créer ou modifier. `editing` = nom actuel en cas de modification."""
    errors = []
    name = (data.get("name") or "").strip()
    if not name:
        errors.append("Donne un nom au filtre.")
    elif len(name) > 60:
        errors.append("Nom trop long (60 caractères max).")
    else:
        dup = con.execute("SELECT name FROM trackers WHERE name=? COLLATE NOCASE", (name,)).fetchone()
        if dup and (editing is None or dup["name"].lower() != editing.lower()):
            errors.append(f"Un filtre « {dup['name']} » existe déjà : choisis un autre nom.")
    if len((data.get("folder") or "").strip()) > 40:
        errors.append("Nom de dossier trop long (40 caractères max).")
    c = data.get("criteria") or {}
    if c.get("domain") and c["domain"] not in dict(PAYS):
        errors.append("Pays non pris en charge.")
    lo, hi = c.get("price_from"), c.get("price_to")
    if lo is not None and hi is not None and lo > hi:
        errors.append("Le prix minimum dépasse le prix maximum.")
    if not (c.get("search_text") or any(c.get(k) for k in LIST_KEYS) or c.get("extra")):
        errors.append("Filtre trop large : ajoute au moins un mot-clé, une marque, une catégorie, un état, une taille "
                      "ou une URL Vinted.")
    return errors


def save(con, data, editing=None, batch=None):
    """Crée ou met à jour un filtre (data validé). Renommage : les annonces et retours bots suivent."""
    name = data["name"].strip()
    url = url_from_criteria(data["criteria"])
    stamp = T.iso(T.now())
    meta = data.get("meta") or {}
    for kind, mapping in (meta.get("labels") or {}).items():
        remember_labels(con, kind, mapping)
    fields = (url, (data.get("folder") or "").strip(), 1 if data.get("active", True) else 0,
              1 if data.get("bot_vtools") else 0, 1 if data.get("bot_kops") else 0,
              1 if data.get("live", True) else 0, json.dumps(meta, ensure_ascii=False))
    if editing:
        old = get(con, editing)
        changed = old is None or old["url"] != url or bool(old["active"]) != bool(fields[2]) \
            or old["bot_vtools"] != fields[3] or old["bot_kops"] != fields[4]
        con.execute("""UPDATE trackers SET name=?, url=?, folder=?, active=?, bot_vtools=?, bot_kops=?, live=?, meta=?,
                       updated_at=?, rev=COALESCE(rev,1)+? WHERE name=?""",
                    (name, *fields, stamp, 1 if changed else 0, editing))
        if name != editing:
            for table, col in (("items", "tracker"), ("bot_hits", "tracker"), ("bot_sync", "tracker")):
                con.execute(f"UPDATE {table} SET {col}=? WHERE {col}=?", (name, editing))
    else:
        con.execute("""INSERT INTO trackers (name, url, folder, active, bot_vtools, bot_kops, live, meta, created_at,
                       updated_at, rev, import_batch) VALUES (?,?,?,?,?,?,?,?,?,?,1,?)""",
                    (name, *fields, stamp, stamp, batch))
    con.commit()
    return name


def set_price_max(con, name, price):
    row = get(con, name)
    c = criteria_from_url(row["url"])
    c["price_to"] = float(price)
    con.execute("UPDATE trackers SET url=?, rev=COALESCE(rev,1)+1, updated_at=? WHERE name=?",
                (url_from_criteria(c), T.iso(T.now()), name))
    con.commit()


def toggle(con, name, field):
    if field not in ("active", "live", "bot_vtools", "bot_kops"):
        raise ValueError(field)
    con.execute(f"UPDATE trackers SET {field}=1-COALESCE({field}, 0), rev=COALESCE(rev,1)+1, updated_at=? WHERE name=?",
                (T.iso(T.now()), name))
    con.commit()


def delete(con, name):
    for table, col in (("trackers", "name"), ("items", "tracker"), ("bot_hits", "tracker"), ("bot_sync", "tracker")):
        con.execute(f"DELETE FROM {table} WHERE {col}=?", (name,))
    con.commit()


# ---------------------------------------------------------------- export / import

EXPORT_VERSION = 1


def export_filter(con, row):
    meta = meta_of(row)
    c = criteria_from_url(row["url"])
    lab = {}
    for k in ("brand", "size", "catalog"):
        known = labels(con, k)
        known.update((meta.get("labels") or {}).get(k, {}))
        got = {str(i): known[str(i)] for i in c.get(k) or [] if str(i) in known}
        if got:
            lab[k] = got
    return {"name": row["name"], "folder": row["folder"] or "", "url": row["url"], "active": bool(row["active"]),
            "live": bool(row["live"] if row["live"] is not None else 1),
            "bots": {"vtools": bool(row["bot_vtools"]), "kops": bool(row["bot_kops"])}, "labels": lab}


def export_all(con, names=None):
    rows = con.execute("SELECT * FROM trackers ORDER BY COALESCE(folder,''), name COLLATE NOCASE").fetchall()
    if names is not None:
        rows = [r for r in rows if r["name"] in names]
    return {"format": "vinted-tracker/filtres", "version": EXPORT_VERSION, "exported_at": T.iso(T.now()),
            "filters": [export_filter(con, r) for r in rows]}


def parse_import(text):
    """Entrées d'import depuis un export JSON, une liste JSON ou des URL Vinted (une par ligne)."""
    text = (text or "").strip()
    if not text:
        raise ValueError("Rien à importer.")
    if text[0] in "[{":
        try:
            data = json.loads(text)
        except ValueError as e:
            raise ValueError(f"JSON invalide : {e}")
        items = data.get("filters") if isinstance(data, dict) else data
        if not isinstance(items, list):
            raise ValueError("JSON attendu : un export de filtres ({\"filters\": [...]}) ou une liste.")
        return [x for x in items if isinstance(x, dict)]
    out = []
    for line in text.splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            out.append({"url": line})
    return out


def _free_name(con, base, taken):
    name, i = base, 2
    while name.lower() in taken or con.execute("SELECT 1 FROM trackers WHERE name=? COLLATE NOCASE", (name,)).fetchone():
        name = f"{base} ({i})"
        i += 1
    return name


def default_name(c):
    if c.get("search_text"):
        return c["search_text"][:40].strip().capitalize()
    return "Recherche Vinted"


def run_import(con, entries, on_conflict="rename", folder=None, source="import"):
    """Importe des filtres. Doublons de nom : `rename` (suffixe « (2) ») ou `skip`.
    Renvoie un rapport ; l'import est annulable tant qu'il n'a pas été annulé (undo_import)."""
    batch = "imp-" + secrets.token_hex(4)
    created, skipped, errors, taken = [], [], [], set()
    for n, e in enumerate(entries, 1):
        try:
            c = criteria_from_url(str(e.get("url") or ""))
        except ValueError as err:
            errors.append(f"Ligne {n} : {err}")
            continue
        name = (str(e.get("name") or "").strip() or default_name(c))[:60]
        exists = name.lower() in taken or con.execute(
            "SELECT 1 FROM trackers WHERE name=? COLLATE NOCASE", (name,)).fetchone()
        if exists:
            if on_conflict == "skip":
                skipped.append(name)
                continue
            name = _free_name(con, name, taken)
        bots = e.get("bots") or {}
        data = {"name": name, "folder": folder if folder is not None else str(e.get("folder") or "")[:40],
                "criteria": c, "active": e.get("active", True), "live": e.get("live", True),
                "bot_vtools": bool(bots.get("vtools")), "bot_kops": bool(bots.get("kops")),
                "meta": {"labels": e.get("labels") or {}, "source": source}}
        errs = validate(con, data)
        if errs:
            errors.append(f"« {name} » : {errs[0]}")
            continue
        save(con, data, batch=batch)
        taken.add(name.lower())
        created.append(name)
    if created:
        con.execute("INSERT INTO import_batches (id, at, source, names) VALUES (?,?,?,?)",
                    (batch, T.iso(T.now()), source, json.dumps(created, ensure_ascii=False)))
        con.commit()
    return {"batch": batch if created else None, "created": created, "skipped": skipped, "errors": errors}


def last_import(con):
    return con.execute("SELECT * FROM import_batches WHERE undone=0 ORDER BY at DESC LIMIT 1").fetchone()


def undo_import(con, batch):
    """Annule un import : supprime les filtres créés par ce lot (et seulement eux)."""
    row = con.execute("SELECT * FROM import_batches WHERE id=? AND undone=0", (batch,)).fetchone()
    if not row:
        raise ValueError("Import introuvable ou déjà annulé.")
    names = [r[0] for r in con.execute("SELECT name FROM trackers WHERE import_batch=?", (batch,))]
    for n in names:
        delete(con, n)
    con.execute("UPDATE import_batches SET undone=1 WHERE id=?", (batch,))
    con.commit()
    return names


# ---------------------------------------------------------------- formulaire -> données

def from_form(con, f, multi, base_url=None):
    """Données d'un filtre à partir du formulaire. Les marques/tailles sans identifiant Vinted connu ne sont
    pas transformées en faux filtre : les marques vont dans la recherche texte (signalé), les tailles inconnues
    sont refusées."""
    warnings, errors = [], []
    url = (f.get("url") or base_url or "").strip()
    if url:
        try:
            c = criteria_from_url(url)
        except ValueError as e:
            errors.append(str(e))
            c = criteria_from_url("https://www.vinted.fr/catalog")
    else:
        c = criteria_from_url("https://www.vinted.fr/catalog")
    if "domain" in f and f.get("domain"):
        c["domain"] = f["domain"]
    if "search_text" in f:
        c["search_text"] = f.get("search_text", "").strip()
    for k in ("catalog", "status", "color"):
        if f.get(f"has_{k}") == "1":
            c[k] = [v for v in multi.get(k, []) if v]
    meta_labels = {}
    if f.get("has_brand") == "1":
        known = {v.lower(): k for k, v in labels(con, "brand").items()}
        c["brand"], free = [], []
        for token in multi.get("brand", []):
            token = token.strip()
            m = re.fullmatch(r"(.+?)\s*#(\d+)", token)
            if m:  # « Carhartt #362 » : identifiant fourni (ex. issu des suggestions)
                c["brand"].append(m.group(2))
                meta_labels.setdefault("brand", {})[m.group(2)] = m.group(1)
            elif token.isdigit():
                c["brand"].append(token)
            elif token.lower() in known:
                c["brand"].append(known[token.lower()])
            elif token:
                free.append(token)
        if free:
            words = c["search_text"].split()
            c["search_text"] = " ".join(dict.fromkeys(words + " ".join(free).split()))
            warnings.append("Marque(s) sans identifiant Vinted connu, cherchée(s) dans le texte : " + ", ".join(free)
                            + ". Pour un filtre strict, importe une URL Vinted où la marque est sélectionnée.")
    if f.get("has_size") == "1":
        known = {v.lower(): k for k, v in labels(con, "size").items()}
        c["size"] = []
        for token in multi.get("size", []):
            token = token.strip()
            m = re.fullmatch(r"(.+?)\s*#(\d+)", token)
            if m:
                c["size"].append(m.group(2))
                meta_labels.setdefault("size", {})[m.group(2)] = m.group(1)
            elif token.isdigit():
                c["size"].append(token)
            elif token.lower() in known:
                c["size"].append(known[token.lower()])
            elif token:
                errors.append(f"Taille « {token} » inconnue : Vinted filtre les tailles par identifiant. Choisis-la "
                              "dans les suggestions ou importe une URL où elle est sélectionnée.")
    for key in ("price_from", "price_to"):
        if key in f:
            raw = (f.get(key) or "").strip()
            if raw and _num(raw) is None:
                errors.append(("Prix maximum" if key == "price_to" else "Prix minimum") + " : nombre positif attendu.")
            c[key] = _num(raw) if raw else None
    data = {"name": (f.get("name") or "").strip(), "folder": (f.get("folder") or "").strip(), "criteria": c,
            "active": f.get("active") == "1", "live": f.get("live", "1") == "1",
            "bot_vtools": f.get("bot_vtools") == "1", "bot_kops": f.get("bot_kops") == "1",
            "meta": {"labels": meta_labels}}
    return data, errors, warnings


def niche_preview(con, cfg, c, name=None):
    """Aperçu des ventes de la niche : données du filtre s'il existe, sinon annonces locales qui correspondent
    (marques et prix) parmi tous les filtres suivis. Toujours accompagné de sa source."""
    if name and get(con, name):
        rows = con.execute("SELECT price, status, first_seen, sold_at FROM items WHERE tracker=?", (name,)).fetchall()
        source = "annonces suivies par ce filtre"
    else:
        where, args = ["price IS NOT NULL"], []
        if c.get("brand"):
            where.append(f"brand_id IN ({','.join('?' * len(c['brand']))})")
            args += [int(x) for x in c["brand"]]
        elif c.get("search_text"):
            for w in c["search_text"].split()[:4]:
                where.append("(title LIKE ? OR brand LIKE ?)")
                args += [f"%{w}%", f"%{w}%"]
        else:
            return {"n": 0, "source": None}
        rows = con.execute(f"""SELECT price, status, first_seen, sold_at FROM items WHERE {' AND '.join(where)}
                               GROUP BY id""", args).fetchall()
        source = "annonces déjà collectées par tes autres filtres (approximation)"
    if c.get("price_to") is not None:
        under = [r for r in rows if r["price"] is not None and r["price"] <= c["price_to"]]
    else:
        under = rows
    sold = sorted(r["price"] for r in rows if r["status"] == "sold" and r["price"] is not None)
    days = sorted((T.parse_iso(r["sold_at"]) - T.parse_iso(r["first_seen"])).total_seconds() / 86400
                  for r in rows if r["status"] == "sold" and r["sold_at"])
    med = lambda xs: (xs[len(xs) // 2] if len(xs) % 2 else (xs[len(xs) // 2 - 1] + xs[len(xs) // 2]) / 2) if xs else None
    return {"n": len(rows), "sold": len(sold), "rate": len(sold) / len(rows) if rows else None,
            "median_sold": med(sold), "median_days": med(days), "under_max": len(under), "source": source}
