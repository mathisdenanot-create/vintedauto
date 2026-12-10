#!/usr/bin/env python3
"""
Vinted Tracker : site local.
Lance `python3 server.py` puis ouvre http://localhost:8765
La collecte et la vérification tournent en arrière-plan tant que le site est lancé.
"""
import collections
import html
import json
import math
import os
import re
import sqlite3
import statistics
import sys
import threading
import time
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, parse_qsl, quote, urlencode, urlparse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import tracker as T  # noqa: E402
import live as L  # noqa: E402
import discovery as D  # noqa: E402
import pepites as P  # noqa: E402
import filtres as F  # noqa: E402
import bots as B  # noqa: E402
import ui_filtres as UF  # noqa: E402
import ui_opportunites as UO  # noqa: E402
import ui_achat as UA  # noqa: E402
import ui_settings as US  # noqa: E402
from purchase.api import handle_purchase_api  # noqa: E402
from purchase.security import guard  # noqa: E402
from purchase.worker import worker_loop as purchase_worker_loop  # noqa: E402
from purchase import connect as purchase_connect  # noqa: E402
from purchase.db import insert as purchase_insert, now_iso as purchase_now_iso  # noqa: E402
from purchase.api import _client_payload as purchase_client_payload  # noqa: E402

PORT = 8765
LOGS = collections.deque(maxlen=300)
STATE = {"running": False, "last_end": None, "next": None}
WAKE = threading.Event()
STARTED_AT = time.time()
PURCHASE_CONNECT = purchase_connect


def log(msg):
    line = f"[{datetime.now().strftime('%d/%m %H:%M:%S')}] {msg}"
    print(line, flush=True)
    LOGS.append(line)


T.log = log


# ================================================================ travail en fond

def worker(stop=None):
    """Analyse des ventes (collecte + vérification), en boucle. `stop` : threading.Event pour l'arrêter."""
    stop = stop or threading.Event()
    if T.load_config().get("diag_au_demarrage", True):
        try:
            con = T.db()
            row = con.execute("SELECT url FROM trackers LIMIT 1").fetchone()
            con.close()
            T.diag(T.load_config(), row["url"] if row else None)
        except Exception as e:
            log(f"Diagnostic impossible : {e}")
    while not stop.is_set():
        cfg = T.load_config()
        STATE["running"] = True
        STATE["analysis_beat"] = time.time()
        con = None
        try:
            con = T.db()
            live_count = con.execute(
                "SELECT COUNT(*) FROM trackers WHERE COALESCE(live,1)=1 AND COALESCE(active,1)=1"
            ).fetchone()[0]
            if con.execute("SELECT COUNT(*) FROM trackers WHERE COALESCE(active,1)=1").fetchone()[0]:
                # Le flux direct reste indépendant, mais l'analyse classique
                # doit continuer : c'est elle qui vérifie les disparitions et
                # détecte les ventes. Elle est lancée une fois par cycle afin
                # de limiter la pression sur Vinted.
                if live_count:
                    log("Analyse ventes démarrée en parallèle du flux direct")
                else:
                    log("Analyse démarrée")
                T.collect(con, cfg)
                T.check(con, cfg)
                log("Analyse terminée")
        except Exception as e:
            log(f"Erreur d'analyse : {e}")
        finally:
            if con is not None:
                con.close()
            STATE["running"] = False
            STATE["last_end"] = time.time()
            STATE["cycles"] = STATE.get("cycles", 0) + 1
        wait = cfg["intervalle_cycle_minutes"] * 60
        STATE["next"] = time.time() + wait
        end = time.time() + wait
        while not stop.is_set() and time.time() < end:   # réveil immédiat sur « Analyser maintenant » ou arrêt
            if WAKE.wait(min(1.0, max(0.0, end - time.time()))):
                break
            STATE["analysis_beat"] = time.time()
        WAKE.clear()


def exploration_worker(stop):
    """Explore hors filtres sans attendre la fin de l'analyse lourde des ventes."""
    while not stop.is_set():
        con = None
        try:
            cfg = T.load_config()
            con = T.db()
            result = D.run_once(con, cfg)
            if result.get("ran"):
                if result.get("error"):
                    log(f"Exploration « {result.get('query')} » : {result['error']}")
                else:
                    log(f"Exploration « {result.get('query')} » : {result.get('new', 0)} nouvelle(s)")
        except Exception as e:
            log(f"Erreur d'exploration : {e}")
        finally:
            if con is not None:
                con.close()
        # Le prochain tour respecte le cooldown de discovery.py ; ce réveil
        # court permet de reprendre rapidement après une modification de config.
        stop.wait(min(10, max(1, int(T.load_config().get("exploration_pause_s", 20)))))


def pepite_worker(stop, factory=None):
    """Pépites : marques peu connues à forte demande. Une action par tour, à rythme lent (pepites.py)."""
    while not stop.is_set():
        con = None
        try:
            cfg = T.load_config()
            con = T.db()
            res = P.run_once(con, cfg, factory=factory)
            if res.get("error"):
                log(f"Pépites : {res['error']} (pause)")
            elif res.get("action") == "mesure":
                verdict = {"grand_public": "grand public, exclue", "observation": "mise en observation",
                           "trop_bon_marche": "trop bon marché, exclue", "confidentielle": "trop confidentielle",
                           "introuvable": "introuvable"}.get(res["status"], res["status"])
                log(f"Pépites : « {res['brand']} » {res['supply']} annonces sur Vinted → {verdict}")
            elif res.get("action") == "decouverte" and res.get("new"):
                log(f"Pépites : recherche « {res['query']} » p.{res['page']} → {res['new']} nouvelle(s) marque(s) "
                    f"({', '.join(res['brands'])}{'…' if res['new'] > len(res['brands']) else ''})")
            elif res.get("action") == "verification" and res.get("checked"):
                log("Pépites : " + ", ".join(f"{k} {v}" for k, v in sorted(res["result"].items())))
        except Exception as e:
            log(f"Erreur pépites : {e}")
        finally:
            if con is not None:
                con.close()
        stop.wait(min(10, max(1, float(T.load_config().get("pepite_pause_s", 45)))))


class Background:
    """Analyse des ventes + flux direct, supervisés : un fil qui meurt est relancé (et compté), un fil figé
    est signalé dans /api/health. `start()` après un redémarrage reprend où les données s'étaient arrêtées
    (repère du flux direct enregistré, annonces suivies en base)."""

    def __init__(self, check_every=5.0):
        self.stop_event = threading.Event()
        self.check_every = check_every
        self.threads = {}
        self.targets = {"analysis": lambda: worker(self.stop_event),
                        "live": lambda: L.run(log, stop=self.stop_event),
                        "exploration": lambda: exploration_worker(self.stop_event),
                        "pepites": lambda: pepite_worker(self.stop_event),
                        "purchase": lambda: purchase_worker_loop(log, self.stop_event)}
        # Un compteur par fil : un fil ajouté plus tard ne doit jamais faire planter le superviseur.
        self.restarts = {name: 0 for name in self.targets}

    def _spawn(self, name):
        def run():
            try:
                self.targets[name]()
            except BaseException as e:      # même SystemExit : le superviseur relancera
                log(f"Fil « {name} » arrêté : {type(e).__name__}: {e}")
        t = threading.Thread(target=run, name=name, daemon=True)
        self.threads[name] = t
        t.start()

    def start(self):
        self.stop_event.clear()
        STATE["started_at"] = time.time()
        log("Flux direct démarré")
        for name in self.targets:
            self._spawn(name)
        self.sup = threading.Thread(target=self._supervise, name="supervisor", daemon=True)
        self.sup.start()
        BACKGROUND[0] = self
        return self

    def _supervise(self):
        while not self.stop_event.wait(self.check_every):
            for name, t in list(self.threads.items()):
                if not t.is_alive() and not self.stop_event.is_set():
                    self.restarts[name] = self.restarts.get(name, 0) + 1
                    log(f"Fil « {name} » relancé automatiquement ({self.restarts[name]} fois)")
                    self._spawn(name)

    def stop(self, timeout=10):
        self.stop_event.set()
        WAKE.set()
        for t in list(self.threads.values()) + [getattr(self, "sup", None)]:
            if t is not None:
                t.join(timeout)

    def status(self, now=None):
        now = now or time.time()
        cycle = T.load_config()["intervalle_cycle_minutes"] * 60
        live_beat = L.STATE.get("loop_beat")
        live_stall = max(120, 5 * (L.STATE.get("cycle_s") or 10), (L.STATE.get("backoff_until") or 0) - now + 30)
        a_beat = STATE.get("analysis_beat")
        return {
            "analysis": {"alive": self.threads.get("analysis") is not None and self.threads["analysis"].is_alive(),
                         "restarts": self.restarts["analysis"], "cycles": STATE.get("cycles", 0),
                         "running": STATE["running"], "last_end": STATE.get("last_end"),
                         # une analyse peut durer (300 vérifications) : figée = aucun signe de vie depuis 2 cycles
                         "stalled": bool(a_beat and now - a_beat > max(900, 2 * cycle))},
            "live": {"alive": self.threads.get("live") is not None and self.threads["live"].is_alive(),
                     "restarts": self.restarts["live"], "last_beat": live_beat,
                     "stalled": bool(live_beat and now - live_beat > live_stall)},
            **{name: {"alive": self.threads.get(name) is not None and self.threads[name].is_alive(),
                      "restarts": self.restarts.get(name, 0)} for name in ("exploration", "pepites", "purchase")},
        }


BACKGROUND = [None]


# ================================================================ données

def esc(x):
    return html.escape(str(x)) if x is not None else ""


def eur(x):
    return "—" if x is None else f"{x:,.2f} €".replace(",", " ").replace(".", ",")


def pct(x):
    return "—" if x is None else f"{x*100:.1f} %".replace(".", ",")


def duration(days):
    if days is None:
        return "—"
    mins = days * 1440
    if mins < 60:
        return f"{max(1, round(mins))} min"
    if mins < 1440:
        return f"{mins/60:.0f} h"
    hours = round(days * 24)
    d, h = divmod(hours, 24)
    return f"{d} j {h} h" if h else f"{d} j"


def med(xs):
    xs = [x for x in xs if x is not None]
    return statistics.median(xs) if xs else None


NICHE_STOP = {"pull", "sweat", "veste", "homme", "femme", "taille", "neuf", "bon", "état",
              "avec", "sans", "pour", "les", "des", "une", "the", "and", "xl", "xxl", "l", "m", "s"}
PRODUCT_TYPES = ("doudoune", "manteau", "blouson", "veste", "parka", "gilet", "cardigan", "polo",
                 "chemise", "pull", "sweat", "hoodie", "tshirt", "t-shirt", "jean", "pantalon",
                 "short", "robe", "jupe", "sac", "bottes", "chaussures", "baskets", "derbies")
PRODUCT_DETAIL_STOP = NICHE_STOP | {"ralph", "lauren", "polo", "moncler", "schott", "barbour", "lacoste"}
# Un détail n'est retenu que s'il aide réellement à identifier une niche
# recherchable : modèle, ligne, matière ou construction. Les couleurs, tailles,
# états et adjectifs vagues sont volontairement exclus.
PRODUCT_DETAILS = {"maya", "bady", "badia", "everest", "grenoble", "armstrong", "wax", "ciré", "cuir",
                   "laine", "cachemire", "soie", "fourrure", "vintage", "militaire", "camionneur",
                   "teddy", "matelassé", "shearling", "bomber", "trench", "marin", "workwear"}
SEX_TERMS = ("homme", "femme", "garçon", "fille", "enfant", "bébé", "unisex", "unisexe")
SEMANTIC_WORDS = set(PRODUCT_TYPES) | PRODUCT_DETAILS | set(SEX_TERMS)


class FilterBrands:
    """Marques déjà ciblées par tes filtres : identifiant de marque dans l'URL, ou nom de la marque dans le nom
    ou le texte de recherche du filtre (mot entier : « lee » n'exclut pas « fleece »)."""

    def __init__(self, con):
        self.keys, self.corpus = set(), []
        labels = {}
        try:
            labels = F.labels(con, "brand")
        except Exception:
            pass
        for t in con.execute("SELECT name, url FROM trackers WHERE name NOT LIKE '\\_\\_%' ESCAPE '\\'").fetchall():
            text = (t["name"] or "").lower()
            try:
                c = F.criteria_from_url(t["url"])
                text += " " + (c.get("search_text") or "").lower()
                for bid in c.get("brand") or []:
                    if labels.get(str(bid)):
                        self.keys.add(P.norm(labels[str(bid)]))
                    for r in con.execute("SELECT DISTINCT brand FROM items WHERE brand_id=?", (int(bid),)):
                        self.keys.add(P.norm(r[0]))
            except (TypeError, ValueError):
                pass
            self.corpus.append(" " + re.sub(r"[^\w&'’-]+", " ", text) + " ")

    def __contains__(self, brand):
        key = P.norm(brand)
        if not key or key in self.keys:
            return bool(key)
        needle = " " + re.sub(r"[^\w&'’-]+", " ", key) + " "
        if any(needle in c for c in self.corpus):
            return True
        # Même famille : « Barbour International » quand un filtre cible « barbour ».
        words = key.split()
        if len(words) >= 2 and len(words[0]) >= 5:
            head = " " + words[0] + " "
            return any(head in c for c in self.corpus) or any(k.split()[0] == words[0] for k in self.keys if k)
        return False


def big_brands(con, cfg=None):
    """Marques grand public : liste `marques_grand_public` + marques mesurées au-dessus de pepite_offre_max."""
    cfg = cfg or T.load_config()
    out = set(P.mainstream(cfg))
    try:
        P.ensure(con)
        out |= {r[0] for r in con.execute("SELECT key FROM pep_brands WHERE status='grand_public'")}
    except Exception:
        pass
    return out


def prix_min(cfg=None):
    """Prix médian minimum pour qu'une niche ou une marque soit proposée : en dessous, pas de bénéfice possible."""
    return float((cfg or T.load_config()).get("opportunite_prix_min", 25))


def opportunity_rows(con, limit=30, cfg=None, include_big=False):
    """Classe les niches observées localement, sans prétendre extrapoler tout Vinted.

    Le score favorise une demande mesurée (vendues / toutes les annonces
    observées), un délai court et un volume suffisant. Les actives restent dans
    le dénominateur : une niche avec beaucoup d'offre ne peut pas dominer.
    """
    pmin = prix_min(cfg)
    big = set() if include_big else big_brands(con, cfg)
    mine = FilterBrands(con)
    rows = con.execute("SELECT title, brand, price, status, first_seen, sold_at, tracker FROM items").fetchall()
    groups = collections.defaultdict(list)
    for r in rows:
        brand = (r["brand"] or "Sans marque").strip()
        if P.norm(brand) in big:
            continue  # objectif : des marques moins connues (lien « afficher les grandes marques » sur la page)
        if brand not in mine and brand.lower() != "sans marque":
            groups[("marque", brand)].append(r)   # une marque déjà dans tes filtres n'est pas une découverte
        words = re.findall(r"[A-Za-zÀ-ÿ0-9][A-Za-zÀ-ÿ0-9'-]{2,}", (r["title"] or "").lower())
        for word in dict.fromkeys(words):
            if word in NICHE_STOP or word.isdigit() or word not in SEMANTIC_WORDS:
                continue
            groups[("mot", word)].append(r)
    out = []
    for (kind, name), rs in groups.items():
        sold = [r for r in rs if r["status"] == "sold"]
        if len(sold) < 2 or len(rs) < 10:
            continue
        days = [(T.parse_iso(r["sold_at"]) - T.parse_iso(r["first_seen"])).total_seconds() / 86400
                for r in sold if r["sold_at"]]
        # Lissage bayésien : 3 ventes sur 3 fermées ne doivent pas être
        # présentées comme plus solides que 60 ventes sur 80 fermées.
        rate = (len(sold) + 1) / (len(rs) + 2)
        speed = 1 / (1 + (med(days) or 30) / 7)
        volume = min(1, math.log1p(len(sold)) / math.log1p(30))
        score = round(100 * rate * speed * volume)
        prices = [r["price"] for r in sold if r["price"] is not None]
        if med(prices) is None or med(prices) < pmin:
            continue  # se vend, mais trop bon marché pour dégager un bénéfice
        out.append({"kind": kind, "name": name, "total": len(rs), "closed": len(rs), "sold": len(sold),
                    "active": sum(r["status"] == "active" for r in rs), "rate": rate, "days": med(days),
                    "price": med(prices), "score": score,
                    "tracker": next((r["tracker"] for r in rs if r["tracker"]), None)})
    out.sort(key=lambda x: (x["score"], x["sold"], x["rate"]), reverse=True)
    return out[:limit]


def product_trend_rows(con, cfg=None, limit=30, include_big=False):
    """Niches produit fines : marque + public + catégorie + détail discriminant.

    Les couleurs, tailles et états ne participent jamais à la signature : ils
    fragmenteraient artificiellement les tendances sans aider à créer un filtre.
    """
    rows = con.execute("SELECT title, brand, price, status, first_seen, sold_at, tracker FROM items").fetchall()
    groups = collections.defaultdict(list)
    cfg = cfg or {}
    big = set() if include_big else big_brands(con, cfg or None)
    mine = FilterBrands(con)
    for r in rows:
        title = (r["title"] or "").lower()
        types = [p for p in PRODUCT_TYPES if re.search(r"(?<![a-z])" + re.escape(p) + r"(?![a-z])", title)]
        brand = (r["brand"] or "Sans marque").strip()
        if P.norm(brand) in big or brand in mine:
            continue
        brand_words = set(re.findall(r"[a-zà-ÿ]+", brand.lower()))
        sex = next((s for s in SEX_TERMS if re.search(r"(?<![a-z])" + re.escape(s) + r"(?![a-z])", title)), "mixte")
        details = [w for w in re.findall(r"[A-Za-zÀ-ÿ0-9][A-Za-zÀ-ÿ0-9'-]{2,}", title)
                   if w in PRODUCT_DETAILS and w not in brand_words]
        detail = " ".join(dict.fromkeys(details[:2]))
        for typ in dict.fromkeys(types):
            groups[(brand, sex, typ, detail)].append(r)
    out = []
    for (brand, sex, typ, detail), rs in groups.items():
        sold = [r for r in rs if r["status"] == "sold" and r["price"] is not None]
        if len(sold) < 3 or len(rs) < 20:
            continue
        resale = med([r["price"] for r in sold])
        if resale is None or resale < prix_min(cfg):
            continue
        days = []
        for r in sold:
            try:
                if r["sold_at"] and r["first_seen"]:
                    days.append((T.parse_iso(r["sold_at"]) - T.parse_iso(r["first_seen"])).total_seconds() / 86400)
            except (TypeError, ValueError, OverflowError):
                continue
        # Taux lissé (prior neutre) pour empêcher les petits échantillons de
        # monopoliser le classement avec un artificiel 100 %.
        rate = (len(sold) + 1) / (len(rs) + 2)
        # Modèle explicite : marge cible + risque d'invendu + frais opérationnels.
        target = float(cfg.get("niche_marge_cible_pct", 0.25))
        risk = float(cfg.get("niche_risque_invendu_pct", 0.10))
        costs = float(cfg.get("niche_couts_pct", 0.05))
        buy = round(resale * max(0.05, 1 - target - risk - costs), 2)
        margin = round(resale - buy, 2)
        score = round(100 * rate * min(1, math.log1p(len(sold)) / math.log1p(20)) /
                      (1 + (med(days) or 30) / 30))
        label = f"{brand} · {sex} · {typ}" + (f" · {detail}" if detail else "")
        confidence = min(100, round(100 * min(1, len(sold) / 10) * min(1, len(rs) / 100)))
        out.append({"name": label, "brand": brand, "sex": sex, "type": typ, "detail": detail, "sold": len(sold),
                    "closed": len(rs), "active": sum(r["status"] == "active" for r in rs),
                    "rate": rate, "days": med(days), "resale": resale, "buy": buy,
                    "margin": margin, "roi": margin / buy if buy else 0, "score": score, "confidence": confidence})
    out.sort(key=lambda x: (x["score"], x["sold"], x["roi"]), reverse=True)
    return out[:limit]


def category_trend_rows(con, limit=12, cfg=None):
    """Signaux de tendance récents par catégorie et public.

    La fenêtre glissante évite qu'un vieux stock domine le diagnostic « en ce
    moment ». Aucun pourcentage n'est présenté comme une part de marché.
    """
    cutoff = T.iso(T.now() - timedelta(days=7))
    rows = con.execute("""SELECT title, price, status, first_seen, sold_at FROM items
                         WHERE first_seen >= ? OR (status='sold' AND sold_at >= ?)""",
                       (cutoff, cutoff)).fetchall()
    groups = collections.defaultdict(list)
    for r in rows:
        title = (r["title"] or "").lower()
        typ = next((p for p in PRODUCT_TYPES if re.search(r"(?<![a-z])" + re.escape(p) + r"(?![a-z])", title)), None)
        if not typ:
            continue
        sex = next((s for s in SEX_TERMS if re.search(r"(?<![a-z])" + re.escape(s) + r"(?![a-z])", title)), "mixte")
        groups[(typ, sex)].append(r)
    out = []
    for (typ, sex), rs in groups.items():
        sold = [r for r in rs if r["status"] == "sold"]
        if len(rs) < 20 or len(sold) < 3:
            continue
        days = []
        for r in sold:
            try:
                if r["sold_at"] and r["first_seen"]:
                    days.append((T.parse_iso(r["sold_at"]) - T.parse_iso(r["first_seen"])).total_seconds() / 86400)
            except (TypeError, ValueError, OverflowError):
                pass
        prices = [r["price"] for r in sold if r["price"] is not None]
        if med(prices) is None or med(prices) < prix_min(cfg):
            continue  # catégorie trop bon marché pour revendre avec bénéfice
        rate = (len(sold) + 1) / (len(rs) + 2)
        out.append({"name": f"{typ} · {sex}", "type": typ, "sex": sex, "sold": len(sold),
                    "observed": len(rs), "rate": rate, "days": med(days), "price": med(prices)})
    return sorted(out, key=lambda x: (x["rate"], x["sold"], -x["observed"]), reverse=True)[:limit]


def discovery_candidates(con, limit=12, cfg=None, include_big=False):
    """Pistes inédites découvertes hors des filtres, sans les vendre comme des faits.

    Le signal est une combinaison d'offre observée, favoris moyens et prix
    affiché. Il sert à proposer une nouvelle recherche ; il n'entre jamais dans
    le taux de vente tant qu'une disparition n'a pas été vérifiée.
    """
    mine = FilterBrands(con)   # marques déjà ciblées par tes filtres : pas des découvertes
    rows = con.execute("""SELECT brand, title, price, favs FROM items
                         WHERE tracker='__exploration__' AND status='active'""").fetchall()
    big = set() if include_big else big_brands(con, cfg)
    rows = [r for r in rows if P.norm(r["brand"]) not in big]
    groups = collections.defaultdict(list)
    for r in rows:
        brand = (r["brand"] or "Sans marque").strip()
        if brand.lower() == "sans marque" or brand in mine:
            continue
        title = (r["title"] or "").lower()
        typ = next((p for p in PRODUCT_TYPES if re.search(r"(?<![a-z])" + re.escape(p) + r"(?![a-z])", title)), None)
        # Pas de recommandation vague « article » : une piste doit être
        # directement transformable en recherche Vinted.
        if not typ:
            continue
        groups[(brand, typ)].append(r)
    out = []
    for (brand, typ), rs in groups.items():
        prices = [float(r["price"]) for r in rs if r["price"] is not None]
        if med(prices) is None or med(prices) < prix_min(cfg):
            continue  # prix affichés trop bas : pas de bénéfice possible
        favs = [int(r["favs"]) for r in rs if r["favs"] is not None]
        # Une découverte doit avoir un minimum de profondeur avant d'être
        # proposée à quelqu'un qui débute : une ou deux annonces ne suffisent
        # pas pour justifier un nouveau filtre.
        if len(rs) < 10:
            continue
        avg_favs = statistics.mean(favs) if favs else 0
        # Le volume évite de faire remonter une annonce isolée ; les favoris
        # donnent un signal d'intérêt, sans être assimilés à une vente.
        score = round(min(100, 40 * min(1, len(rs) / 20) +
                          60 * min(1, avg_favs / 40)))
        out.append({"brand": brand, "type": typ, "count": len(rs), "avg_favs": avg_favs,
                    "price": med(prices), "score": score})
    return sorted(out, key=lambda x: (x["score"], x["avg_favs"], x["count"]), reverse=True)[:limit]


def days_between(a, b):
    return (T.parse_iso(b) - T.parse_iso(a)).total_seconds() / 86400


BANDS = (0, 15, 30, 50, 80, 120, 200)


def group_rows(groups):
    out = []
    for key, rs in groups.items():
        sold = [r for r in rs if r["status"] == "sold"]
        out.append({"key": key, "total": len(rs), "sold": len(sold), "rate": len(sold) / len(rs) if rs else 0,
                    "median_price": med([r["price"] for r in sold]),
                    "median_days": med([days_between(r["first_seen"], r["sold_at"]) for r in sold if r["sold_at"]])})
    return out


def price_bands(rows):
    """Taux de vente par tranche de prix affiché : où se trouve le prix qui part vite."""
    groups = collections.OrderedDict()
    for lo, hi in zip(BANDS, BANDS[1:] + (None,)):
        groups[f"{lo}–{hi} €" if hi else f"{lo} € et +"] = []
    keys = list(groups)
    for r in rows:
        if r["price"] is None:
            continue
        i = sum(1 for b in BANDS[1:] if r["price"] >= b)
        groups[keys[i]].append(r)
    out = [g for g in group_rows(groups) if g["total"]]
    # Meilleure tranche : meilleur taux parmi celles qui ont assez de ventes pour être crédibles
    ok = [g for g in out if g["sold"] >= 5]
    if ok:
        max(ok, key=lambda g: g["rate"])["best"] = True
    return out


def size_rows(rows, min_n):
    groups = {}
    for r in rows:
        groups.setdefault(r["size"] or "Sans taille", []).append(r)
    out = [g for g in group_rows(groups) if g["total"] >= min_n]
    out.sort(key=lambda g: (g["sold"], g["rate"]), reverse=True)
    return out[:15]


def tracker_data(con, name, cfg):
    rows = con.execute("SELECT * FROM items WHERE tracker=?", (name,)).fetchall()
    sold = [r for r in rows if r["status"] == "sold"]
    sell_days = [days_between(r["first_seen"], r["sold_at"]) for r in sold if r["sold_at"]]
    stats = T.tracker_stats(rows, cfg["min_annonces_marque"])
    # ventes par jour sur 14 jours
    today = datetime.now().date()
    per_day = collections.OrderedDict(((today - timedelta(days=i)).isoformat(), 0) for i in range(13, -1, -1))
    for r in sold:
        if r["sold_at"]:
            d = T.parse_iso(r["sold_at"]).astimezone().date().isoformat()
            if d in per_day:
                per_day[d] += 1
    now = T.now()
    cards = []
    for r in sorted(sold, key=lambda r: r["sold_at"] or "", reverse=True)[:600]:
        try:
            photos = json.loads(r["photos"] or "[]")
        except ValueError:
            photos = []
        if not photos and r["photo"]:
            photos = [r["photo"]]
        cards.append({
            "title": r["title"], "brand": r["brand"], "size": r["size"], "cond": r["condition"],
            "price": r["price"], "url": r["url"], "photos": photos[:3], "favs": r["favs"],
            "ago": (now - T.parse_iso(r["sold_at"])).total_seconds() / 86400 if r["sold_at"] else None,
            "in": days_between(r["first_seen"], r["sold_at"]) if r["sold_at"] else None,
        })
    day_ago, two_days = T.iso(now - timedelta(days=1)), T.iso(now - timedelta(days=2))
    sold_24 = sum(1 for r in sold if r["sold_at"] and r["sold_at"] >= day_ago)
    sold_prev = sum(1 for r in sold if r["sold_at"] and two_days <= r["sold_at"] < day_ago)
    new_24 = sum(1 for r in rows if r["first_seen"] >= day_ago)
    return {
        "sold_24": sold_24, "sold_prev": sold_prev, "new_24": new_24,
        "bands": price_bands(rows), "sizes": size_rows(rows, cfg["min_annonces_marque"]),
        "total": len(rows), "sold": len(sold), "active": stats["active"], "gone": stats["gone"],
        "unsold": stats["unsold"], "rate": stats["rate"], "median_price": stats["median_price"],
        "median_listed": stats["median_price_all"], "median_days": med(sell_days),
        "brands": stats["brands"], "per_day": per_day, "cards": cards,
    }


# ================================================================ styles

CSS = """
:root{--bg:#0b0d12;--side:#101218;--card:#171a22;--card2:#1b1e27;--line:#2a2f39;--line2:#343b49;
--ink:#f4f5f7;--ink2:#dfe2e8;--mute:#929aaa;--mute2:#707787;--acc:#d7ff38;--acc2:#e2ff70;--acci:#111;
--g:#43c22b;--gok:#aef34d;--blue:#8fb0ff;--bs:#1e2740;--red:#ff6b5e;--warn:#f2c14e}
*{box-sizing:border-box}html,body{margin:0}[hidden]{display:none!important}
body{font:14px/1.45 Inter,-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif;background:var(--bg);color:var(--ink);
-webkit-font-smoothing:antialiased;letter-spacing:-.005em}
a{color:inherit}

/* --- structure --- */
.app{display:grid;grid-template-columns:238px 1fr;min-height:100vh}
body>.app>aside{background:var(--side);border-right:1px solid var(--line);padding:22px 14px;display:flex;flex-direction:column;gap:4px;
position:sticky;top:0;height:100vh;overflow:auto;color:var(--ink2)}
main{padding:34px 42px 72px;min-width:0;max-width:1540px;width:100%}
.logo{display:flex;align-items:center;gap:10px;padding:2px 9px 20px;font-weight:700;font-size:16px;text-decoration:none;color:#fff}
.mark{width:30px;height:30px;border-radius:9px;background:var(--acc);color:var(--acci);display:grid;place-items:center;
font-weight:800;font-size:12px;letter-spacing:-.5px}
.navh{font-size:11px;text-transform:uppercase;letter-spacing:.06em;color:var(--mute2);padding:16px 10px 6px}
.nav{display:flex;align-items:center;justify-content:space-between;gap:8px;padding:9px 11px;border-radius:9px;
border:1px solid transparent;text-decoration:none;color:#aeb3c0;font-weight:500}
.nav:hover{background:var(--card2);border-color:var(--line)}
.nav.on{background:#242832;color:#fff;border-color:#303642;font-weight:600}
.nav .n{font-size:11.5px;background:var(--card2);color:#9da4b2;border-radius:20px;padding:1px 8px;font-weight:600}
.nav.on .n{background:var(--acc);color:var(--acci)}
.nav span.t{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.newbtn{margin:10px 2px 0;display:block;text-align:center;border:1px dashed #3a404d;border-radius:9px;padding:9px;
text-decoration:none;color:#aeb3c0;background:#151820;font-weight:500}
.newbtn:hover{border-color:var(--acc);color:var(--acc)}
.side-foot{margin-top:auto;border-top:1px solid var(--line);padding:14px 8px 2px;font-size:12.5px;color:var(--mute)}
.side-foot form{margin-top:10px}
.dot,.livedot{width:8px;height:8px;border-radius:50%;background:#59606e;display:inline-block;margin-right:7px}
.dot.on,.livedot{background:var(--g);box-shadow:0 0 0 3px #1d3a17;animation:p 1.3s infinite}
.livedot{margin:0}
@keyframes p{50%{opacity:.35}}

/* --- éléments communs --- */
.top{display:flex;justify-content:space-between;align-items:flex-start;gap:16px;margin-bottom:26px}
h1{font-size:28px;margin:0;font-weight:720;letter-spacing:-.035em;color:#fff}
.sub{color:#8e96a5;margin:4px 0 0;font-size:14px}
.sub a{color:var(--acc);text-decoration:none;font-weight:500}
.btn{font:inherit;font-size:13px;font-weight:500;border:1px solid #303642;background:var(--card);color:#e8eaf0;
padding:9px 14px;border-radius:10px;cursor:pointer;text-decoration:none;display:inline-flex;align-items:center;gap:6px}
.btn:hover{border-color:#586171}
.btn.pri{background:var(--acc);border-color:var(--acc);color:var(--acci);font-weight:600}
.btn.pri:hover{background:var(--acc2)}
.btn.dan{color:var(--red)}
.btn.full{width:100%;justify-content:center}
.btn.err{border-color:var(--red);color:#ffb3aa}.btn[aria-busy]{opacity:.6;cursor:progress}
.card,.kpi,.tc,.lbar,.filter-table{background:var(--card);border:1px solid var(--line);border-radius:16px}
.card{padding:22px 24px;margin-bottom:20px}
.card h2{font-size:15px;margin:0 0 2px;color:#fff}
.card .h2s{color:var(--mute);font-size:12.5px;margin:0 0 14px}
.two{display:grid;grid-template-columns:1fr 1fr;gap:20px}.two .card{margin-bottom:20px}
.kpis{display:grid;grid-template-columns:repeat(auto-fit,minmax(160px,1fr));gap:14px;margin-bottom:20px}
.kpi{padding:18px 20px}
.kpi b{display:block;font-size:26px;letter-spacing:-.02em;font-variant-numeric:tabular-nums;margin-top:6px;color:#fff}
.kpi span,.kpi small{font-size:12.5px;color:var(--mute)}
.kpi small{display:block;font-size:11.5px;margin-top:2px}
.kpi.hl{background:#1b2a25;border-color:#305941}.kpi.hl b{color:var(--gok)}
.msg{border-radius:10px;padding:11px 14px;margin-bottom:18px;font-size:13.5px}
.msg.ok{background:#1b2a25;color:var(--gok)}.msg.err{background:#3a1d1b;color:#ffb3aa}
.warn{background:#2e2714;color:var(--warn);border-radius:10px;padding:10px 14px;font-size:13px;margin-bottom:18px}
.empty{color:var(--mute);text-align:center;padding:36px 10px;background:var(--card);border:1px dashed var(--line2);border-radius:14px}
.foot{color:var(--mute);font-size:12px;margin-top:6px}

/* --- graphique et tableaux --- */
.chart{display:flex;align-items:flex-end;gap:6px;height:150px;padding-top:10px}
.bar{flex:1;display:flex;flex-direction:column;align-items:center;gap:6px;height:100%;justify-content:flex-end}
.bar i{display:block;width:100%;max-width:38px;border-radius:7px 7px 3px 3px;background:linear-gradient(180deg,#5fd645,#43c22b);min-height:3px}
.bar i.z{background:#2a2f39}
.bar em{font-style:normal;font-size:11px;color:var(--mute)}
.bar b{font-size:11px;font-weight:600}
table{width:100%;border-collapse:collapse}
.table-scroll{overflow-x:auto;-webkit-overflow-scrolling:touch;max-width:100%}
.table-scroll table{min-width:640px}
.card.pep{border-color:#3b4a1a}
th,td{text-align:left;padding:9px 8px;border-bottom:1px solid var(--line);font-size:13.5px}
th{font-size:12px;color:var(--mute);font-weight:500}
td.n,th.n{text-align:right;font-variant-numeric:tabular-nums;white-space:nowrap}
tr:last-child td{border-bottom:0}
tr.best td{color:var(--gok)}
.sc{display:flex;align-items:center;gap:8px;justify-content:flex-end}
.sc .tr{width:70px;height:6px;border-radius:6px;background:#2a2f39;overflow:hidden}
.sc .tr i{display:block;height:100%;background:var(--g);border-radius:6px}

/* --- cartes de ventes --- */
.filters{display:flex;flex-wrap:wrap;gap:8px;margin-bottom:16px;align-items:center}
.filters .count{margin-left:auto;color:var(--mute);font-size:12.5px}
.filters input{width:92px}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(400px,1fr));gap:12px}
.it{display:grid;grid-template-columns:auto 1fr auto;gap:14px;border:1px solid var(--line);border-radius:13px;padding:11px;background:var(--card2)}
.it:hover{border-color:var(--line2)}
.it.fresh{border-color:var(--g)}
.ph{display:grid;grid-template-columns:78px 40px;grid-template-rows:1fr 1fr;gap:4px;height:106px;position:relative}
.ph img{width:100%;height:100%;object-fit:cover;border-radius:8px;background:#20242d;display:block}
.ph img:first-child{grid-row:1/3}
.ph.one{grid-template-columns:78px}
.fav{position:absolute;top:5px;left:5px;background:rgba(0,0,0,.7);border-radius:20px;font-size:10.5px;font-weight:600;padding:1px 6px;color:#ff8fa3}
.inf{min-width:0;display:flex;flex-direction:column;gap:3px}
.row1{display:flex;align-items:center;gap:7px;flex-wrap:wrap}
.brand{font-weight:700;font-size:13.5px}
.pill,.tags span,.filter-criteria span{font-size:11px;background:#222630;border:1px solid var(--line2);color:#b1b8c5;border-radius:20px;padding:1px 8px}
.ttl{font-size:12.5px;color:#c3c8d2;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.meta,.ago{font-size:11.5px;color:var(--mute)}
.pr{font-weight:700;font-size:15px;margin-top:auto}
.lk{font-size:12px;color:var(--blue);text-decoration:none;font-weight:500}.lk:hover{text-decoration:underline}
.rt{display:flex;flex-direction:column;align-items:flex-end;justify-content:space-between;gap:6px;text-align:right}
.ago{white-space:nowrap}
.in{font-size:11.5px;background:var(--bs);color:var(--blue);border-radius:20px;padding:2px 9px;font-weight:600;white-space:nowrap}
.new{font-size:10px;font-weight:700;background:var(--acc);color:var(--acci);border-radius:6px;padding:1px 6px;letter-spacing:.04em}

/* --- vue d'ensemble --- */
.tg{display:grid;grid-template-columns:repeat(auto-fill,minmax(260px,1fr));gap:12px}
.tc{display:block;text-decoration:none;padding:16px;background:var(--card2)}
.tc:hover{border-color:var(--acc)}
.tc h3{margin:0 0 10px;font-size:14.5px}
.tc .l{display:flex;justify-content:space-between;font-size:12.5px;color:var(--mute);padding:3px 0}
.tc .l b{color:var(--ink);font-variant-numeric:tabular-nums}

/* --- formulaires --- */
input,select{font:inherit;color:var(--ink);background:var(--card);border:1px solid #303642;border-radius:9px;padding:7px 10px;font-size:13px}
input:focus,select:focus{outline:2px solid #3b4a1a;border-color:var(--acc)}
.form label{display:block;font-size:12.5px;color:var(--mute);margin:0 0 5px;font-weight:500}
.form input,.form select{width:100%;font-size:14px;padding:10px 12px;border-radius:10px;margin-bottom:14px}
.filter-form-grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:0 14px}
.picks{display:flex;flex-wrap:wrap;gap:6px;margin-bottom:16px}
.form label.pick{display:inline-flex;align-items:center;gap:6px;margin:0;padding:6px 11px;border:1px solid #303642;border-radius:20px;
color:#c3c8d2;cursor:pointer;font-size:12.5px}
.form label.pick:has(input:checked){background:var(--acc);border-color:var(--acc);color:var(--acci)}
.form .pick input{width:auto;margin:0;accent-color:#111}
details summary{user-select:none}
.steps{margin:0 0 18px;padding-left:18px;color:var(--mute);font-size:13px}
.steps li{margin:3px 0}
.logs{font:11.5px/1.6 ui-monospace,Menlo,monospace;color:var(--mute);max-height:220px;overflow:auto;white-space:pre-wrap;margin:0}

/* --- flux direct --- */
.lbar{display:flex;align-items:center;gap:14px;flex-wrap:wrap;margin-bottom:20px;padding:11px 13px;background:#151820}
.lstat{font-size:13px;font-weight:600;color:#c3c8d2;display:flex;align-items:center;gap:8px;margin-right:auto}
.chk{font-size:13px;color:var(--mute);display:flex;align-items:center;gap:6px;cursor:pointer;padding:7px 9px;border-radius:8px}
.chk:hover{background:var(--card2)}
.chk input{accent-color:var(--acc)}
.fgrid{display:grid;grid-template-columns:repeat(auto-fill,minmax(225px,1fr));gap:16px}
.fc{background:var(--card);border:1px solid var(--line);border-radius:16px;overflow:hidden;display:flex;flex-direction:column;
animation:in .35s ease;transition:transform .18s,border-color .18s}
.fc:hover{transform:translateY(-2px);border-color:var(--line2)}
@keyframes in{from{opacity:0;transform:translateY(-8px)}to{opacity:1;transform:none}}
.fc.deal{border-color:#b9e63a;box-shadow:0 0 0 2px #334c20}
.fimg{position:relative;aspect-ratio:4/5;background:#20242d}
.fimg img{width:100%;height:100%;object-fit:cover;display:block}
.chip{position:absolute;top:9px;font-size:11px;font-weight:600;background:rgba(22,24,30,.8);color:#fff;border-radius:20px;
padding:4px 9px;max-width:62%;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.chip.l{left:9px}.chip.r{right:9px}
.chip.d{top:auto;bottom:9px;left:9px;background:var(--acc);color:var(--acci)}
.fb{padding:13px 14px 14px;display:flex;flex-direction:column;gap:7px;flex:1}
.ft{font-weight:600;font-size:14px;line-height:1.3;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.fp{display:flex;align-items:baseline;gap:7px}.fp b{font-size:18px}.fp span{font-size:12px;color:var(--mute)}
.tags{display:flex;flex-wrap:wrap;gap:5px}
.est{font-size:12px;color:var(--mute);border-top:1px dashed var(--line2);padding-top:7px;margin-top:auto}
.est b{color:var(--ink)}.est .pos{color:var(--gok);font-weight:700}.est .neg{color:var(--red);font-weight:600}
.buy{display:block;text-align:center;background:var(--acc);color:var(--acci);font-weight:700;text-decoration:none;padding:11px;font-size:13px}
.buy:hover{background:var(--acc2)}

/* --- page Filtres --- */
.filters-toolbar{display:flex;gap:10px;align-items:center;flex-wrap:wrap;margin-bottom:16px}
.filters-toolbar input{flex:1;min-width:220px;padding:10px 13px;font-size:14px}
.filter-table{width:100%;overflow:auto}
.filter-row{display:grid;grid-template-columns:minmax(180px,1.3fr) minmax(230px,2fr) 120px 130px 100px 82px;align-items:center;
gap:14px;padding:14px 16px;border-bottom:1px solid var(--line);min-width:900px}
.filter-row:last-child{border-bottom:0}
.filter-head{font-size:11px;text-transform:uppercase;letter-spacing:.08em;color:#858d9d;background:#11141a;padding-top:11px;padding-bottom:11px}
.filter-name{font-weight:650}.filter-name a{color:#fff}
.filter-criteria{display:flex;gap:6px;flex-wrap:wrap}
.filter-criteria span{border-radius:7px;padding:4px 8px;white-space:nowrap;max-width:220px;overflow:hidden;text-overflow:ellipsis}
.filter-activity{color:#aeb3c0;font-variant-numeric:tabular-nums}.filter-activity b{color:var(--acc)}
.switch{position:relative;width:42px;height:24px;display:inline-block}.switch input{opacity:0;width:0;height:0}
.slider{position:absolute;inset:0;border-radius:20px;background:#3a404d;cursor:pointer}
.slider:before{content:"";position:absolute;width:18px;height:18px;left:3px;top:3px;border-radius:50%;background:#fff;transition:.18s}
.switch input:checked+.slider{background:var(--acc)}.switch input:checked+.slider:before{transform:translateX(18px);background:#17201b}

/* --- finitions marché : tendances, santé, aperçu --- */
.kpi b,.tcm b{font-feature-settings:"tnum"}
.dl{font-size:11.5px;font-weight:650;border-radius:6px;padding:1px 6px;margin-right:4px;font-variant-numeric:tabular-nums}
.dl.up{color:#9ef01a;background:#1d2b12}.dl.down{color:#ff8a7a;background:#33191a}.dl.flat{color:var(--mute);background:#20242d}
.kpi{position:relative;overflow:hidden}
.kpi.hl:after{content:"";position:absolute;inset:auto -30px -40px auto;width:120px;height:120px;border-radius:50%;
background:radial-gradient(closest-side,rgba(215,255,56,.16),transparent)}
.tch{display:flex;justify-content:space-between;align-items:flex-start;gap:10px}
.tcm{display:flex;align-items:baseline;gap:6px;margin:4px 0 10px}.tcm b{font-size:22px;color:#fff}.tcm span{color:var(--mute);font-size:12.5px;margin-right:auto}
.spark{flex:none}.spark .sl{fill:none;stroke:var(--acc);stroke-width:1.6;stroke-linejoin:round;stroke-linecap:round}
.spark .sa{fill:rgba(215,255,56,.08)}.spark .sd{fill:var(--acc)}
tbody tr:hover td{background:#1b1f28}
.hdot{width:9px;height:9px;border-radius:50%;background:#59606e;flex:none}
.hdot.ok{background:var(--g);box-shadow:0 0 0 3px #1d3a17;animation:p 1.3s infinite}
.hdot.degrade,.hdot.demarrage{background:var(--warn)}.hdot.pause{background:var(--red)}
.hpill{font-size:11px;font-weight:700;letter-spacing:.04em;text-transform:uppercase;border-radius:6px;padding:3px 7px;background:#20242d;color:var(--mute)}
.hpill.ok{background:#1d2b12;color:#9ef01a}.hpill.degrade,.hpill.demarrage{background:#2e2714;color:var(--warn)}.hpill.pause{background:#33191a;color:#ff8a7a}
.hint{font-size:12.5px;color:var(--mute);margin:-8px 0 16px}
.dpills{display:flex;gap:8px;flex-wrap:wrap;margin:-8px 0 16px}
.dpill{display:inline-flex;align-items:center;gap:7px;font-size:12px;background:var(--card);border:1px solid var(--line);border-radius:20px;padding:4px 10px}
.dpill i{width:7px;height:7px;border-radius:50%;background:#59606e}.dpill b{font-weight:600;color:var(--mute)}
.dpill.ok i{background:var(--g)}.dpill.degrade i,.dpill.demarrage i{background:var(--warn)}.dpill.pause i{background:var(--red)}
.dpill.pause b{color:#ff8a7a}
.newgrid{display:grid;grid-template-columns:minmax(0,1fr) 320px;gap:20px;align-items:start;max-width:1180px}
.preview{position:sticky;top:24px}.preview .filter-criteria{margin-bottom:12px}
.perr{color:#ffb3aa;font-size:13px;padding-left:18px;margin:8px 0}.pok{color:var(--gok);font-size:13px;margin:8px 0}
.msg ul{margin:6px 0 0;padding-left:18px}
.step{display:flex;align-items:center;gap:9px;font-weight:650;color:#fff;margin:8px 0 4px}
.step span{width:22px;height:22px;border-radius:50%;display:grid;place-items:center;background:var(--acc);color:var(--acci);font-size:12px}
.step em,.form label em{font-style:normal;color:var(--mute);font-weight:400}
.prices{display:grid;grid-template-columns:1fr 1fr;gap:0 10px}
@media(max-width:1100px){main{padding:28px 24px}.two{grid-template-columns:1fr}.newgrid{grid-template-columns:1fr}.preview{position:static}}
@media(max-width:900px){.app{grid-template-columns:1fr}.grid{grid-template-columns:1fr}
body>.app>aside{position:sticky;top:0;z-index:30;height:auto;flex-direction:row;align-items:center;gap:4px;padding:10px 12px;
overflow-x:auto;border-right:0;border-bottom:1px solid var(--line)}
body>.app>aside .logo{padding:0 8px 0 0;font-size:0;gap:0}body>.app>aside .logo .mark{font-size:12px}
body>.app>aside .navh,body>.app>aside .side-foot,body>.app>aside a.nav[href^="/t?"]{display:none}
body>.app>aside .nav{white-space:nowrap;padding:7px 10px;flex:none}body>.app>aside .newbtn{margin:0;flex:none;padding:7px 10px;white-space:nowrap}}
@media(max-width:640px){main{padding:22px 14px 48px}.top{flex-direction:column}.filter-form-grid{grid-template-columns:1fr}
.fgrid{grid-template-columns:repeat(2,minmax(0,1fr));gap:10px}.fb{padding:10px}.ft{font-size:12.5px}.fp b{font-size:16px}}
"""
CSS += UO.CSS
CSS += UF.CSS



# ================================================================ gabarit

def status_text():
    if STATE["running"]:
        return True, "Analyse en cours…"
    if STATE["next"]:
        mins = max(0, round((STATE["next"] - time.time()) / 60))
        return False, f"Prochaine analyse dans {mins} min"
    return False, "Démarrage…"


def layout(con, active, title, body, msg="", kind="ok"):
    trackers = con.execute(
        """SELECT t.name, COALESCE(SUM(i.status='sold'),0) AS s FROM trackers t
           LEFT JOIN items i ON i.tracker=t.name GROUP BY t.name ORDER BY t.name""").fetchall()
    nav = "".join(
        f'<a class="nav {"on" if active == t["name"] else ""}" href="/t?name={quote(t["name"])}">'
        f'<span class="t">{esc(t["name"])}</span><span class="n">{t["s"]}</span></a>' for t in trackers)
    running, stxt = status_text()
    banner = f'<div class="msg {kind}">{esc(msg)}</div>' if msg else ""
    return f"""<!DOCTYPE html><html lang="fr"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>{esc(title)} · Vinted Tracker</title>
<style>{CSS}</style></head><body><div class="app">
<aside>
  <a class="logo" href="/"><span class="mark">VT</span>Vinted Tracker</a>
  <a class="nav {'on' if active == '__feed' else ''}" href="/feed"><span class="t">Flux direct</span><span class="hdot {L.health()[0]}" id="hdot" title="{esc(L.health()[1])}"></span></a>
  <a class="nav {'on' if active == '__filters' else ''}" href="/filters"><span class="t">Filtres d'achat</span></a>
  <a class="nav {'on' if active == '__opportunities' else ''}" href="/opportunities"><span class="t">Opportunités</span></a>
  <a class="nav {'on' if active == '__settings' else ''}" href="/settings"><span class="t">Réglages</span></a>
  <a class="nav {'on' if active == '__home' else ''}" href="/"><span class="t">Vue d'ensemble</span></a>
  <div class="navh">Trackers</div>
  {nav or '<div class="sub" style="padding:0 10px">Aucun tracker</div>'}
  <a class="newbtn" href="/filters/new">+ Nouveau filtre</a>
  <div class="side-foot">
    <div><span class="dot {'on' if running else ''}" id="dot"></span><span id="stxt">{esc(stxt)}</span></div>
    <form method="post" action="/run"><button class="btn full" type="submit">Analyser maintenant</button></form>
  </div>
</aside>
<main><div class="warn">Mode comparaison local : collecte live et achats automatiques désactivés.</div>{banner}{body}</main></div>
<script>
let wasRunning={str(running).lower()};
async function poll(){{try{{const s=await (await fetch('/api/state')).json();
document.getElementById('stxt').textContent=s.text;
document.getElementById('dot').className='dot'+(s.running?' on':'');
const hd=document.getElementById('hdot');if(hd&&s.health){{hd.className='hdot '+s.health[0];hd.title=s.health[1];}}
const lg=document.getElementById('logs');if(lg){{const b=lg.scrollTop+lg.clientHeight>=lg.scrollHeight-10;
lg.textContent=s.logs.join('\\n');if(b)lg.scrollTop=lg.scrollHeight;}}
const typing=[...document.querySelectorAll('input')].some(i=>i===document.activeElement||(i.type!=='hidden'&&i.value));
if(wasRunning&&!s.running&&!typing)location.reload();wasRunning=s.running;}}catch(e){{}}}}
setInterval(poll,5000);
const lg=document.getElementById('logs');if(lg)lg.scrollTop=lg.scrollHeight;
</script></body></html>"""


def sparkline(values, w=120, h=32):
    """Petite courbe SVG (aucune dépendance) : tendance des ventes sur la période."""
    vals = list(values) or [0]
    mx = max(vals) or 1
    step = w / max(1, len(vals) - 1)
    pts = [(round(i * step, 1), round(h - 3 - v / mx * (h - 6), 1)) for i, v in enumerate(vals)]
    line = " ".join(f"{x},{y}" for x, y in pts)
    area = f"0,{h} {line} {w},{h}"
    return (f'<svg class="spark" viewBox="0 0 {w} {h}" width="{w}" height="{h}" aria-hidden="true">'
            f'<polygon points="{area}" class="sa"/><polyline points="{line}" class="sl"/>'
            f'<circle cx="{pts[-1][0]}" cy="{pts[-1][1]}" r="2.6" class="sd"/></svg>')


def delta(cur, prev):
    """Variation sur 24 h, prête à afficher : ▲ +3 / ▼ −2 / = ."""
    d = cur - prev
    if d > 0:
        return f'<span class="dl up">▲ +{d}</span>'
    if d < 0:
        return f'<span class="dl down">▼ −{-d}</span>'
    return '<span class="dl flat">= 0</span>'


def chart(per_day):
    mx = max(per_day.values()) or 1
    bars = []
    for d, n in per_day.items():
        h = max(3, round(n / mx * 120)) if n else 3
        lab = datetime.fromisoformat(d).strftime("%d/%m")
        bars.append(f'<div class="bar" title="{n} vente(s) le {lab}"><b>{n or ""}</b>'
                    f'<i class="{"" if n else "z"}" style="height:{h}px"></i><em>{lab}</em></div>')
    return f'<div class="chart">{"".join(bars)}</div>'


# ================================================================ pages

def page_home(con, cfg):
    trackers = [r["name"] for r in con.execute("SELECT name FROM trackers ORDER BY name")]
    if not trackers:
        body = f"""<div class="top"><div><h1>Bienvenue</h1>
        <p class="sub">Crée ton premier tracker pour voir ce qui se vend vraiment sur Vinted.</p></div></div>
        <div class="card"><h2>Comment ça marche</h2><ol class="steps">
        <li>Sur vinted.fr, règle une recherche : marque, catégorie, prix, état…</li>
        <li>Copie l'adresse de la page de résultats et colle-la dans un nouveau tracker.</li>
        <li>L'outil relit tes recherches toutes les {cfg['intervalle_cycle_minutes']} min et repère les annonces qui se vendent.</li>
        <li>Après quelques jours, tu vois les marques qui partent, à quel prix et en combien de temps.</li></ol>
        <a class="btn pri" href="/new">+ Créer un tracker</a></div>"""
        return layout(con, "__home", "Vue d'ensemble", body + logs_card())
    datas = {n: tracker_data(con, n, cfg) for n in trackers}
    tot = sum(d["total"] for d in datas.values())
    sold = sum(d["sold"] for d in datas.values())
    per_day = collections.OrderedDict()
    for d in datas.values():
        for k, v in d["per_day"].items():
            per_day[k] = per_day.get(k, 0) + v
    all_cards = sorted((c for d in datas.values() for c in d["cards"]), key=lambda c: c["ago"] if c["ago"] is not None else 1e9)
    prices = [c["price"] for c in all_cards]
    sold_24 = sum(d["sold_24"] for d in datas.values())
    sold_prev = sum(d["sold_prev"] for d in datas.values())
    new_24 = sum(d["new_24"] for d in datas.values())
    tcards = "".join(f"""<a class="tc" href="/t?name={quote(n)}">
      <div class="tch"><h3>{esc(n)}</h3>{sparkline(d['per_day'].values())}</div>
      <div class="tcm"><b>{d['sold']}</b><span>ventes</span>{delta(d['sold_24'], d['sold_prev'])}</div>
      <div class="l">Taux de vente<b>{pct(d['rate'])}</b></div>
      <div class="l">Prix médian vendu<b>{eur(d['median_price'])}</b></div>
      <div class="l">Délai médian<b>{duration(d['median_days'])}</b></div>
      <div class="l">Meilleure marque<b>{esc(d['brands'][0]['brand']) if d['brands'] else '—'}</b></div></a>"""
                     for n, d in datas.items())
    body = f"""<div class="top"><div><h1>Vue d'ensemble</h1>
      <p class="sub">{len(trackers)} tracker(s) · mis à jour en continu</p></div>
      <a class="btn pri" href="/new">+ Nouveau tracker</a></div>
    <div class="kpis">
      <div class="kpi hl"><span>Ventes 24 h</span><b>{sold_24}</b><small>{delta(sold_24, sold_prev)} vs 24 h précédentes</small></div>
      <div class="kpi"><span>Nouvelles annonces 24 h</span><b>{new_24}</b><small>sur tous les filtres</small></div>
      <div class="kpi"><span>Ventes détectées</span><b>{sold}</b><small>{tot} annonces suivies</small></div>
      <div class="kpi"><span>Taux de vente</span><b>{pct(sold / tot if tot else None)}</b><small>vendues / suivies</small></div>
      <div class="kpi"><span>Prix médian vendu</span><b>{eur(med(prices))}</b><small>tous trackers</small></div>
    </div>
    <div class="card"><h2>Ventes détectées</h2><p class="h2s">14 derniers jours, tous trackers</p>{chart(per_day)}</div>
    <div class="card"><h2>Tes trackers</h2><p class="h2s">Tendance 14 jours · variation des ventes sur 24 h</p><div class="tg">{tcards}</div></div>
    <div class="card"><h2>Dernières ventes</h2><p class="h2s">Tous trackers confondus</p>
      {cards_block(all_cards[:12], with_filters=False)}</div>
    {logs_card()}"""
    return layout(con, "__home", "Vue d'ensemble", body)


def page_opportunities(con, cfg, include_big=False):
    rows = opportunity_rows(con, 40, cfg, include_big)
    trends = product_trend_rows(con, cfg, 30, include_big)
    categories = category_trend_rows(con, 12, cfg)
    candidates = discovery_candidates(con, 12, cfg, include_big)
    pmin_txt = f"{prix_min(cfg):.0f} €"
    coverage = D.coverage(con)
    words = [r for r in rows if r["kind"] == "mot"]
    def table(data):
        if not data:
            return '<div class="empty">Pas encore assez de ventes mesurées. Laisse les filtres tourner pour construire une base fiable.</div>'
        trs = []
        for r in data:
            url = f"https://www.vinted.fr/catalog?search_text={quote(r['name'])}&order=newest_first"
            trs.append(f'<tr><td><b>{esc(r["name"])}</b><br><span class="foot">{r["kind"]} · {r["active"]} actives</span></td>'
                       f'<td class="n"><b>{r["score"]}/100</b></td><td class="n">{r["sold"]} / {r["closed"]}</td>'
                       f'<td class="n">{pct(r["rate"])}</td><td class="n">{duration(r["days"])}</td>'
                       f'<td class="n">{eur(r["price"])}</td><td><a class="btn" href="{url}" target="_blank">Ouvrir la recherche ↗</a></td></tr>')
        return '<div class="table-scroll"><table><thead><tr><th>Niche</th><th class="n">Score</th><th class="n">Ventes / annonces</th><th class="n">Taux</th><th class="n">Délai médian</th><th class="n">Prix vendu</th><th></th></tr></thead><tbody>'+''.join(trs)+'</tbody></table></div>'
    def trend_table(data):
        if not data:
            return '<div class="empty">Pas encore assez de ventes par type de produit.</div>'
        trs = []
        for r in data:
            query = " ".join(x for x in (r["brand"], r["type"], r.get("detail")) if x)
            url = f"https://www.vinted.fr/catalog?search_text={quote(query)}&order=newest_first"
            trs.append(f'<tr><td><b>{esc(r["name"])}</b><br><span class="foot">{r["active"]} actives · confiance {r["confidence"]}% · score {r["score"]}/100</span></td>'
                       f'<td class="n"><b>{r["sold"]}</b> / {r["closed"]}</td><td class="n">{pct(r["rate"])}</td>'
                       f'<td class="n">{eur(r["resale"])}</td><td class="n"><b>{eur(r["buy"])}</b></td>'
                       f'<td class="n">{duration(r["days"])}</td><td><a class="btn" href="{url}" target="_blank">Tester ↗</a></td></tr>')
        return '<div class="table-scroll"><table><thead><tr><th>Produit précis</th><th class="n">Ventes / annonces</th><th class="n">Taux</th><th class="n">Revente médiane</th><th class="n">Achat max conseillé</th><th class="n">Délai</th><th></th></tr></thead><tbody>'+''.join(trs)+'</tbody></table></div>'
    def queries_table(data):
        if not data:
            return '<div class="empty">La recherche de nouvelles marques démarre.</div>'
        kinds = {"base": "type de produit", "categorie": "catégorie d’une marque prometteuse", "type": "type de produit"}
        trs = "".join(f'<tr><td><b>{esc(q["label"])}</b><br><span class="foot">{kinds.get(q["kind"], q["kind"])}</span></td>'
                      f'<td class="n">{q["runs"]}</td><td class="n">{q["brands_new"]}</td><td class="n">{q["observation"]}</td>'
                      f'<td class="n"><b>{q["pepites"]}</b></td><td class="n">{q["page"]}</td></tr>' for q in data)
        return ('<div class="table-scroll"><table><thead><tr><th>Recherche</th><th class="n">Passages</th>'
                '<th class="n">Nouvelles marques</th><th class="n">En observation</th><th class="n">Pépites</th>'
                '<th class="n">Prochaine page</th></tr></thead><tbody>' + trs + "</tbody></table></div>")
    def category_table(data):
        if not data:
            return '<div class="empty">Pas encore assez de données par catégorie. L’exploration continue.</div>'
        trs = ''.join(f'<tr><td><b>{esc(r["name"])}</b></td><td class="n"><b>{r["sold"]}</b> / {r["observed"]}</td>'
                      f'<td class="n">{pct(r["rate"])}</td><td class="n">{duration(r["days"])}</td><td class="n">{eur(r["price"])}</td></tr>' for r in data)
        return '<div class="table-scroll"><table><thead><tr><th>Catégorie / public</th><th class="n">Ventes / annonces</th><th class="n">Taux observé</th><th class="n">Délai médian</th><th class="n">Prix vendu médian</th></tr></thead><tbody>'+trs+'</tbody></table></div>'
    pep, pep_watch, pep_counts = P.ranking(con, cfg, 20)
    offre_max_txt = f"{int(cfg.get('pepite_offre_max', 15000)):,}".replace(",", "\u202f")  # hors f-string : Python 3.11
    offre_min_txt = f"{int(cfg.get('pepite_offre_min', 300)):,}".replace(",", "\u202f")
    pep_queries = P.top_queries(con, cfg, 8)
    # Marques d'abord : une liste unique, sans tes filtres, sans grandes marques ni trop bon marché.
    big = set() if include_big else big_brands(con, cfg)
    brands = UO.unify(con, cfg, FilterBrands(con), big, prix_min(cfg), rows, candidates, pep, pep_watch)
    counts = (f"Recherche continue : {pep_counts.get('recherches', 0)} recherches ({pep_counts.get('passages', 0)} passages) · "
              f"{pep_counts.get('observation', 0)} marques suivies · {pep_counts.get('grand_public', 0)} grand public · "
              f"{pep_counts.get('confidentielle', 0)} trop confidentielles · {pep_counts.get('trop_bon_marche', 0)} trop bon marché · "
              f"{pep_counts.get('annonces', 0)} annonces suivies, {pep_counts.get('verifiees', 0)} vérifiées · "
              f"exploration publique : {coverage['items']} annonces, {coverage['brands']} marques. "
              f"Seuils : entre {offre_min_txt} et {offre_max_txt} annonces sur Vinted, prix médian ≥ {pmin_txt}.")
    secondary = f'''
    <details class="card op-more"><summary>Produits précis qui se vendent</summary>
      <p class="h2s">Marque + public + type + détail, hors marques de tes filtres et grandes marques.</p>{trend_table(trends)}</details>
    <details class="card op-more"><summary>Catégories qui tournent · 7 derniers jours</summary>
      <p class="h2s">Signaux observés dans les annonces analysées récemment, pas une part officielle de Vinted.</p>{category_table(categories)}</details>
    <details class="card op-more"><summary>Mots-clés à tester</summary>
      <p class="h2s">Termes qui reviennent dans les annonces vendues.</p>{table(words)}</details>
    <details class="card op-more"><summary>Comment l’outil cherche de nouvelles marques</summary>
      <p class="h2s">En continu, une recherche à la fois. Chaque recherche est notée selon ce qu’elle rapporte (nouvelles
      marques, marques en observation, pépites) : les plus productives repassent plus souvent, les autres restent essayées.
      Chaque passage lit la page suivante (jusqu’à {int(cfg.get("pepite_pages_max", 5))}), là où apparaissent les marques moins
      fréquentes. Quand une marque devient prometteuse, sa catégorie Vinted devient une nouvelle recherche pour trouver ses
      voisines.</p>{queries_table(pep_queries)}</details>'''
    body = UO.render(cfg, brands, counts, prix_min(cfg), include_big, secondary)
    return layout(con, "__opportunities", "Opportunités", body)


def page_tracker(con, cfg, name):
    t = con.execute("SELECT * FROM trackers WHERE name=?", (name,)).fetchone()
    if not t:
        return None
    d = tracker_data(con, name, cfg)
    live_on = (t["live"] if "live" in t.keys() else 1) != 0
    warn = ""
    if d["total"] == 0:
        warn = '<div class="warn">Première collecte en cours : les annonces arrivent dans quelques minutes.</div>'
    elif d["sold"] < 10:
        warn = ('<div class="warn">Moins de 10 ventes détectées : laisse tourner quelques jours avant de te fier '
                'aux chiffres.</div>')
    brands = "".join(
        f"<tr><td>{esc(b['brand'])}</td>"
        f"<td class='n'><div class='sc'><div class='tr'><i style='width:{b['score']}%'></i></div>{b['score']}</div></td>"
        f"<td class='n'>{b['sold']} / {b['total']}</td><td class='n'>{pct(b['rate'])}</td>"
        f"<td class='n'>{eur(b['median_price'])}</td><td class='n'>{duration(b['median_days'])}</td></tr>"
        for b in d["brands"][:25]) or (
        f"<tr><td colspan='6' class='empty'>Pas encore de marque avec au moins "
        f"{cfg['min_annonces_marque']} annonces suivies.</td></tr>")
    body = f"""<div class="top"><div><h1>{esc(name)}</h1>
      <p class="sub"><a href="{esc(t['url'])}" target="_blank" rel="noopener">Ouvrir la recherche sur Vinted ↗</a>
      · suivi depuis le {T.parse_iso(t['created_at']).astimezone().strftime('%d/%m/%Y')}</p></div>
      <div style="display:flex;gap:8px">
      <form method="post" action="/live"><input type="hidden" name="name" value="{esc(name)}">
      <button class="btn {'pri' if live_on else ''}" type="submit">Flux direct : {'activé' if live_on else 'désactivé'}</button></form>
      <form method="post" action="/remove" onsubmit="return confirm('Supprimer ce tracker et toutes ses données ?')">
      <input type="hidden" name="name" value="{esc(name)}"><button class="btn dan" type="submit">Supprimer</button></form></div></div>
    {warn}
    <div class="kpis">
      <div class="kpi"><span>Annonces suivies</span><b>{d['total']}</b><small>{d['active']} en vente · {d['gone']} disparues</small></div>
      <div class="kpi hl"><span>Ventes détectées</span><b>{d['sold']}</b><small>{d['unsold']} invendues après {cfg['duree_suivi_jours']} j</small></div>
      <div class="kpi"><span>Taux de vente</span><b>{pct(d['rate'])}</b><small>vendues / suivies</small></div>
      <div class="kpi"><span>Prix médian vendu</span><b>{eur(d['median_price'])}</b><small>affiché : {eur(d['median_listed'])}</small></div>
      <div class="kpi"><span>Délai de vente médian</span><b>{duration(d['median_days'])}</b><small>depuis la mise en ligne</small></div>
    </div>
    <div class="card"><h2>Évolution des ventes</h2><p class="h2s">Ventes détectées par jour, 14 derniers jours</p>{chart(d['per_day'])}</div>
    <div class="card"><h2>Marques qui se vendent</h2>
      <p class="h2s">Score 0-100 : taux de vente pondéré par le nombre de ventes</p>
      <table><thead><tr><th>Marque</th><th class="n">Score</th><th class="n">Vendues / suivies</th><th class="n">Taux</th>
      <th class="n">Prix médian vendu</th><th class="n">Délai médian</th></tr></thead><tbody>{brands}</tbody></table></div>
    <div class="two">
    <div class="card"><h2>Prix qui se vendent</h2>
      <p class="h2s">Taux de vente par tranche de prix affiché · en vert, la meilleure tranche (5 ventes min.)</p>
      <table><thead><tr><th>Prix</th><th class="n">Vendues / suivies</th><th class="n">Taux</th><th class="n">Délai médian</th></tr></thead>
      <tbody>{group_table(d['bands'], 4)}</tbody></table></div>
    <div class="card"><h2>Tailles qui se vendent</h2>
      <p class="h2s">Tailles avec au moins {cfg['min_annonces_marque']} annonces suivies</p>
      <table><thead><tr><th>Taille</th><th class="n">Vendues / suivies</th><th class="n">Taux</th><th class="n">Prix médian vendu</th></tr></thead>
      <tbody>{group_table(d['sizes'], 4, price=True)}</tbody></table></div>
    </div>
    <div class="card"><h2>Dernières ventes</h2><p class="h2s">Annonces vendues récemment sur ce tracker ({d['sold']} au total)
      · <a class="lk" href="/export?name={quote(name)}">Exporter en CSV</a></p>
      {cards_block(d['cards'], with_filters=True)}</div>"""
    return layout(con, name, name, body)


def group_table(groups, cols, price=False):
    if not groups:
        return f"<tr><td colspan='{cols}' class='empty'>Pas encore assez de données.</td></tr>"
    return "".join(
        f"<tr class='{'best' if g.get('best') else ''}'><td>{esc(g['key'])}</td><td class='n'>{g['sold']} / {g['total']}</td>"
        f"<td class='n'>{pct(g['rate'])}</td>"
        f"<td class='n'>{eur(g['median_price']) if price else duration(g['median_days'])}</td></tr>" for g in groups)


def export_csv(con, name):
    """Toutes les annonces vendues d'un tracker, pour un tableur (séparateur ; et virgule décimale)."""
    import csv
    import io
    buf = io.StringIO()
    buf.write("\ufeff")  # BOM : Excel lit les accents correctement
    w = csv.writer(buf, delimiter=";")
    w.writerow(["Titre", "Marque", "Taille", "État", "Prix (€)", "Vu le", "Vendu le", "Vendu en (h)", "Favoris", "Lien"])
    rows = con.execute("SELECT * FROM items WHERE tracker=? AND status='sold' ORDER BY sold_at DESC", (name,)).fetchall()
    num = lambda x: "" if x is None else f"{x:.2f}".replace(".", ",")
    local = lambda x: T.parse_iso(x).astimezone().strftime("%d/%m/%Y %H:%M") if x else ""
    for r in rows:
        hours = days_between(r["first_seen"], r["sold_at"]) * 24 if r["sold_at"] else None
        w.writerow([r["title"], r["brand"], r["size"], r["condition"], num(r["price"]), local(r["first_seen"]),
                    local(r["sold_at"]), num(hours), r["favs"] if r["favs"] is not None else "", r["url"]])
    return buf.getvalue().encode("utf-8")


def cards_block(cards, with_filters):
    if not cards:
        return '<div class="empty">Aucune vente détectée pour l\'instant. Les premières apparaissent après quelques heures.</div>'
    data = json.dumps(cards, ensure_ascii=False).replace("</", "<\\/")
    filters = ""
    if with_filters:
        filters = """<div class="filters">
      <select id="fb"><option value="">Toutes les marques</option></select>
      <select id="fc"><option value="">Tous les états</option></select>
      <input id="fmin" type="number" min="0" placeholder="Prix min">
      <input id="fmax" type="number" min="0" placeholder="Prix max">
      <select id="fs"><option value="recent">Plus récent</option><option value="fast">Vendu le plus vite</option>
        <option value="pdesc">Prix décroissant</option><option value="pasc">Prix croissant</option></select>
      <span class="count" id="fn"></span></div>"""
    uid = f"g{abs(hash(data)) % 100000}"
    return f"""{filters}<div class="grid" id="{uid}"></div>
<div style="text-align:center;margin-top:14px"><button class="btn" id="{uid}m" style="display:none">Voir plus</button></div>
<script>(()=>{{
const D={data};const G=document.getElementById('{uid}'),M=document.getElementById('{uid}m');let lim=24;
const e=s=>(s??'').toString().replace(/[&<>"']/g,c=>({{'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}})[c]);
const eur=x=>x==null?'—':x.toFixed(2).replace('.',',')+' €';
const dur=d=>{{if(d==null)return'—';const m=d*1440;if(m<60)return Math.max(1,Math.round(m))+' min';if(m<1440)return Math.round(m/60)+' h';
const H=Math.round(d*24),j=Math.floor(H/24),h=H%24;return h?j+' j '+h+' h':j+' j';}};
const sel=id=>document.getElementById(id);
if(sel('fb')){{[...new Set(D.map(c=>c.brand))].sort().forEach(b=>sel('fb').add(new Option(b,b)));
[...new Set(D.map(c=>c.cond).filter(Boolean))].sort().forEach(b=>sel('fc').add(new Option(b,b)));
['fb','fc','fmin','fmax','fs'].forEach(i=>sel(i).addEventListener('input',()=>{{lim=24;draw();}}));}}
function card(c,i){{const p=c.photos||[];const ph=p.length?`<div class="ph ${{p.length<2?'one':''}}">${{p.map((u,k)=>`<img loading="lazy" src="${{e(u)}}" alt="">`).join('')}}${{c.favs?`<span class="fav">♥ ${{c.favs}}</span>`:''}}</div>`:'<div class="ph one"><img alt=""></div>';
const fresh=c.ago!=null&&c.ago<1/24;
return `<div class="it ${{fresh&&i===0?'fresh':''}}">${{ph}}<div class="inf"><div class="row1"><span class="brand">${{e(c.brand)}}</span>
${{c.cond?`<span class="pill">${{e(c.cond)}}</span>`:''}}${{fresh?'<span class="new">NEW</span>':''}}</div>
<div class="ttl">${{e(c.title)}}</div><div class="meta">${{c.size?'Taille '+e(c.size):''}}</div>
<div class="pr">${{eur(c.price)}}</div><a class="lk" href="${{e(c.url)}}" target="_blank" rel="noopener">Voir l'annonce ↗</a></div>
<div class="rt"><span class="ago">Vendu il y a ${{dur(c.ago)}}</span><span class="in">Vendu en ${{dur(c.in)}}</span></div></div>`;}}
function draw(){{let L=D.slice();if(sel('fb')){{const b=sel('fb').value,cd=sel('fc').value,mn=parseFloat(sel('fmin').value),mx=parseFloat(sel('fmax').value),s=sel('fs').value;
L=L.filter(c=>(!b||c.brand===b)&&(!cd||c.cond===cd)&&(isNaN(mn)||c.price>=mn)&&(isNaN(mx)||c.price<=mx));
if(s==='fast')L.sort((a,b)=>(a.in??1e9)-(b.in??1e9));if(s==='pdesc')L.sort((a,b)=>(b.price??0)-(a.price??0));
if(s==='pasc')L.sort((a,b)=>(a.price??0)-(b.price??0));sel('fn').textContent=L.length+' vente(s)';}}
G.innerHTML=L.slice(0,lim).map(card).join('')||'<div class="empty">Aucune vente avec ces filtres.</div>';
M.style.display=L.length>lim?'':'none';}}
M.onclick=()=>{{lim+=24;draw();}};draw();}})();</script>"""


def feed_rows(con, cfg, after=0, limit=80):
    # Historique récent en tête au chargement ; nouveautés dans l'ordre au polling.
    order = "ASC" if after else "DESC"
    rows = con.execute(
        """SELECT i.live_seq AS rid, i.* FROM items i JOIN trackers t ON t.name=i.tracker
           WHERE i.live_seen=1 AND i.live_seq>? ORDER BY i.live_seq """ + order + " LIMIT ?", (after, limit)).fetchall()
    seen_ids = set()
    out = []
    for r in rows:
        if r["id"] in seen_ids:  # anciennes bases : une même annonce publiée par deux filtres
            continue
        seen_ids.add(r["id"])
        try:
            photos = json.loads(r["photos"] or "[]")
        except ValueError:
            photos = []
        est, n, scope, margin, deal = L.appraise(con, cfg, r["tracker"], r["brand"], r["price"], r["total"])
        out.append({"id": r["id"], "rid": r["rid"], "tracker": r["tracker"], "title": r["title"], "brand": r["brand"],
                    "size": r["size"], "cond": r["condition"], "price": r["price"], "total": r["total"],
                    "url": r["url"], "photo": (photos[0] if photos else r["photo"]), "favs": r["favs"],
                    "seen": T.parse_iso(r["live_at"] or r["first_seen"]).timestamp(), "status": r["status"],
                    "est": est, "n": n, "scope": scope, "margin": margin, "deal": deal})
    return out


def live_status():
    code, txt = L.health()
    S = L.STATE
    if code == "ok" and S.get("last_new"):
        sec = int(time.time() - S["last_new"])
        txt += f" · dernière nouveauté il y a {sec // 60} min {sec % 60:02d} s" if sec >= 60 else f" · dernière nouveauté il y a {sec} s"
    return txt


def page_feed(con, cfg):
    data = json.dumps(feed_rows(con, cfg, limit=24), ensure_ascii=False).replace("</", "<\\/")
    notif_on = "true" if cfg.get("notifications", True) else "false"
    mode = json.dumps(cfg.get("notif_mac", "toutes"))
    body = f"""<div class="top"><div><h1>Flux direct</h1>
      <p class="sub">Les nouvelles annonces de tous tes filtres, dès qu'elles sont mises en ligne.</p></div></div>
    <div class="lbar">
      <span class="lstat"><span class="hpill" id="hpill">…</span><span id="lstat">Connexion…</span></span>
      <label class="chk"><input type="checkbox" id="onlydeal"> Bonnes affaires seulement</label>
      <label class="chk"><input type="checkbox" id="snd" checked> Son</label>
      <button class="btn" id="perm" type="button" hidden>Autoriser les notifications du navigateur</button>
      <button class="btn" id="notifToggle" type="button" aria-pressed="true">Notifications : activées</button>
      <a class="btn" href="/purchase">Achats manuels</a>
    </div>
    <div class="dpills" id="dpills" hidden></div>
    <p class="hint" id="nhint"></p>
    <div class="fgrid" id="feed"></div>
    <div class="empty" id="fempty" style="display:none">Rien pour l'instant. Les nouvelles annonces de tes filtres apparaîtront ici en direct.</div>
<script>(()=>{{
let initial={data};let last=initial.length?Math.max(...initial.map(x=>x.rid)):0;let D=initial.slice(0,24);
let notificationsOn={notif_on};let MODE={mode};
const $=id=>document.getElementById(id);
const F=$('feed'),E=$('fempty'),OD=$('onlydeal'),NT=$('notifToggle'),PB=$('perm'),NH=$('nhint');
const Q=[];let draining=false;
const seenIds=new Set();D=D.filter(c=>{{if(seenIds.has(c.id))return false;seenIds.add(c.id);return true;}});
const hasN='Notification' in window;
const browserReady=()=>notificationsOn&&hasN&&Notification.permission==='granted';
function paint(){{
 NT.textContent='Notifications : '+(notificationsOn?'activées':'coupées');NT.classList.toggle('pri',notificationsOn);
 NT.setAttribute('aria-pressed',notificationsOn);
 PB.hidden=!hasN||Notification.permission!=='default';
 NH.textContent=!notificationsOn?'Aucune notification (navigateur ni macOS). Les annonces restent visibles ici.'
  :browserReady()?'Notifications du navigateur actives tant que cette page est ouverte · un clic ouvre l’annonce sur Vinted.'
  :'Notifications macOS (cette page ne peut pas notifier : '+(hasN?(Notification.permission==='denied'?'permission refusée':'permission non accordée'):'navigateur incompatible')+').';
}}
paint();
// Bouton : l'état affiché est toujours celui confirmé par le serveur (pas d'état optimiste).
NT.onclick=async()=>{{if(NT.disabled)return;const want=!notificationsOn;NT.disabled=true;NT.setAttribute('aria-busy','true');
 let ok=false;
 try{{const r=await fetch('/notifications',{{method:'POST',headers:{{'Content-Type':'application/x-www-form-urlencoded'}},body:'enabled='+(want?'1':'0')}});
  if(r.ok){{notificationsOn=(await r.json()).notifications;ok=true;}}}}catch(_){{}}
 NT.disabled=false;NT.removeAttribute('aria-busy');paint();
 if(!ok){{NT.classList.add('err');NT.textContent='Échec : notifications toujours '+(notificationsOn?'activées':'coupées');
  setTimeout(()=>{{NT.classList.remove('err');paint();}},3000);}}}};
PB.onclick=async()=>{{if(hasN)await Notification.requestPermission();if(AC)AC.resume();paint();}};
const e=s=>(s??'').toString().replace(/[&<>"']/g,c=>({{'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}})[c]);
const eur=x=>x==null?'—':(Math.round(x*100)/100).toFixed(2).replace('.',',')+' €';
const ago=t=>{{const s=Math.max(0,Date.now()/1000-t);if(s<60)return'il y a '+Math.round(s)+' s';if(s<3600)return'il y a '+Math.round(s/60)+' min';
if(s<86400)return'il y a '+Math.round(s/3600)+' h';return'il y a '+Math.round(s/86400)+' j';}};
try{{OD.checked=localStorage.getItem('od')==='1';}}catch(_){{}}
function card(c){{
 const est=c.est==null?`<div class="est">Revente : pas encore de données sur ce filtre</div>`:
  `<div class="est">Revente ~<b>${{eur(c.est)}}</b> <span style="opacity:.7">(${{c.n}} ${{c.scope}})</span><br>
   Marge <span class="${{c.margin>=0?'pos':'neg'}}">${{c.margin>=0?'+':''}}${{eur(c.margin)}}</span></div>`;
 return `<div class="fc ${{c.deal?'deal':''}}"><div class="fimg">${{c.photo?`<img loading="lazy" src="${{e(c.photo)}}" alt="">`:''}}
 <span class="chip l">${{e(c.tracker)}}</span><span class="chip r" data-t="${{c.seen}}">${{ago(c.seen)}}</span>
 ${{c.deal?'<span class="chip d">Bonne affaire</span>':''}}</div>
 <div class="fb"><div class="ft" title="${{e(c.title)}}">${{e(c.title)}}</div>
 <div class="fp"><b>${{eur(c.price)}}</b>${{c.total?`<span>~${{eur(c.total)}} avec protection</span>`:''}}</div>
 <div class="tags">${{[c.brand,c.size,c.cond].filter(Boolean).map(x=>`<span>${{e(x)}}</span>`).join('')}}${{c.status==='sold'?'<span style="color:var(--red)">Vendu</span>':''}}</div>
 ${{est}}</div><a class="buy" href="${{e(c.url)}}" target="_blank" rel="noopener">Voir sur Vinted ↗</a></div>`;}}
function draw(){{const Lst=OD.checked?D.filter(c=>c.deal):D;F.innerHTML=Lst.slice(0,150).map(card).join('');E.style.display=Lst.length?'none':'';}}
OD.onchange=()=>{{try{{localStorage.setItem('od',OD.checked?'1':'0');}}catch(_){{}}draw();}};
const AC=window.AudioContext?new AudioContext():null;
function beep(deal){{if(!$('snd').checked||!AC)return;try{{const o=AC.createOscillator(),g=AC.createGain();
o.frequency.value=deal?1046:660;g.gain.setValueAtTime(.12,AC.currentTime);g.gain.exponentialRampToValueAtTime(.001,AC.currentTime+.35);
o.connect(g);g.connect(AC.destination);o.start();o.stop(AC.currentTime+.35);}}catch(_){{}}}}
// Une notification par annonce (tag = identifiant Vinted : jamais deux fois la même), clic = URL exacte.
// Plusieurs onglets ouverts : le registre partagé (localStorage) évite qu'un 2e onglet notifie la même annonce.
const notified=new Set();const SHARED='vt-notified';
function sharedSeen(id){{try{{const a=JSON.parse(localStorage.getItem(SHARED)||'[]');if(a.includes(id))return true;
 a.push(id);localStorage.setItem(SHARED,JSON.stringify(a.slice(-500)));}}catch(_){{}}return false;}}
const exactUrl=u=>{{try{{const x=new URL(u);return x.protocol==='https:'&&/^(www\\.)?vinted\\.[a-z.]{{2,6}}$/.test(x.hostname)&&/^\\/items\\/\\d+/.test(x.pathname)?x.href:null;}}catch(_){{return null;}}}};
function browserNotify(c){{try{{
 if(!browserReady()||notified.has(c.id))return;
 if(!(MODE==='toutes'||(MODE==='affaires'&&c.deal)))return;
 notified.add(c.id);
 if(sharedSeen(c.id))return;
 const url=exactUrl(c.url);if(!url)return;
 const n=new Notification((c.deal?'Bonne affaire · ':'')+c.brand+' · '+eur(c.price),
  {{body:c.title+' · '+c.tracker+(c.est?' — revente ~'+eur(c.est):''),icon:c.photo||undefined,tag:'vinted-'+c.id}});
 n.onclick=ev=>{{ev.preventDefault();const w=window.open(url,'_blank');if(w)w.opener=null;else location.href=url;n.close();}};
}}catch(_){{/* Une permission refusée ne doit jamais bloquer la file. */}}}}
window.__vt={{browserNotify,notified}};
function drain(){{if(draining||!Q.length)return;draining=true;const c=Q.shift();
 try{{const show=!OD.checked||c.deal;if(show){{D=[c].concat(D).slice(0,500);draw();beep(c.deal);}}browserNotify(c);}}
 finally{{setTimeout(()=>{{draining=false;drain();}},90);}}
}}
async function tick(){{try{{
 // bn=1 : cette page se charge des notifications ; le serveur évite alors le doublon macOS.
 const r=await(await fetch('/api/feed?after='+last+'&bn='+(browserReady()?1:0)+'&_='+Date.now(),{{cache:'no-store'}})).json();
 $('lstat').textContent=r.status;
 $('hpill').className='hpill '+r.health;$('hpill').textContent={{ok:'OK',degrade:'Dégradé',pause:'Pause',demarrage:'Démarrage',inactif:'Inactif'}}[r.health]||r.health;
 if(typeof r.notifications==='boolean'&&r.notifications!==notificationsOn&&!NT.disabled){{notificationsOn=r.notifications;paint();}}
 if(r.mode)MODE=r.mode;
 const dp=$('dpills');if(dp){{const ds=r.domains||[];dp.hidden=ds.length<2;
  dp.innerHTML=ds.map(d=>`<span class="dpill ${{e(d.status)}}" title="${{e(d.text)}}"><i></i>${{e(d.domain)}}<b>${{e({{ok:'OK',degrade:'dégradé',pause:'pause',demarrage:'connexion'}}[d.status]||d.status)}}</b></span>`).join('');}}
 if(r.items.length){{last=Math.max(last,...r.items.map(x=>x.rid));r.items.sort((a,b)=>a.rid-b.rid).forEach(c=>{{if(!seenIds.has(c.id)){{seenIds.add(c.id);Q.push(c);}}}});drain();}}
}}catch(_){{$('hpill').className='hpill pause';$('hpill').textContent='Hors ligne';$('lstat').textContent='Serveur local injoignable';}}}}
setInterval(tick,1000);tick();
setInterval(()=>document.querySelectorAll('[data-t]').forEach(x=>x.textContent=ago(+x.dataset.t)),1000);
draw();}})();</script>"""
    return layout(con, "__feed", "Flux direct", body)


def logs_card():
    return f"""<div class="card"><h2>Journal</h2><p class="h2s">Ce que fait l'outil en ce moment</p>
<pre class="logs" id="logs">{esc(chr(10).join(list(LOGS)[-60:]))}</pre></div>"""


# Identifiants des filtres Vinted (ceux des URL /catalog?...).
GENRES = (("1904", "Femmes"), ("5", "Hommes"), ("1193", "Enfants"), ("1918", "Maison"))
ETATS = (("6", "Neuf avec étiquette"), ("1", "Neuf sans étiquette"), ("2", "Très bon état"),
         ("3", "Bon état"), ("4", "Satisfaisant"))
COULEURS = (("1", "Noir"), ("3", "Gris"), ("12", "Blanc"), ("4", "Beige"), ("2", "Marron"), ("9", "Bleu"),
            ("10", "Vert"), ("7", "Rouge"), ("5", "Rose"), ("6", "Violet"), ("8", "Jaune"), ("11", "Orange"),
            ("15", "Multicolore"))
LABELS = {"catalog": dict(GENRES), "status": dict(ETATS), "color": dict(COULEURS)}


def _num(x):
    try:
        v = float(str(x).replace(",", ".").replace("€", "").strip())
    except (TypeError, ValueError):
        return None
    return v if v >= 0 else None


def build_filter_url(f, multi=None):
    """Recherche Vinted à partir du formulaire.

    Base = l'URL collée (si fournie) : ses critères avancés (sous-catégorie, taille, marque par identifiant…)
    sont conservés tels quels. Les champs du formulaire s'ajoutent par-dessus : mots-clés et marque dans
    search_text, rayon/état/couleur dans leurs vrais paramètres, prix en remplacement.
    """
    multi = multi or {}
    params = []
    base = (f.get("url") or "").strip()
    if base:
        if not base.lower().startswith("http"):
            base = "https://" + base.lstrip("/")
        u = urlparse(base)
        params = [(k, v) for k, v in parse_qsl(u.query, keep_blank_values=False)
                  if k not in ("order", "page", "time", "search_id", "per_page")]
        # /catalog/1904-women ou /brand/362-carhartt : critère porté par le chemin
        m = re.match(r"/(catalog|brand)/(\d+)", u.path)
        if m:
            params.append(("catalog[]" if m.group(1) == "catalog" else "brand_ids[]", m.group(2)))
    have = {(k, v) for k, v in params}
    text = [v for k, v in params if k == "search_text"]
    params = [(k, v) for k, v in params if k != "search_text"]
    words = " ".join(x for x in [*text, f.get("keywords", ""), f.get("brand", "")] if x.strip())
    if words:
        params.append(("search_text", " ".join(dict.fromkeys(words.split()))))
    if f.get("gender") and ("catalog[]", f["gender"]) not in have:
        params.append(("catalog[]", f["gender"]))
    for key, name in (("condition", "status_ids[]"), ("color", "color_ids[]")):
        for v in multi.get(key, []):
            if v and (name, v) not in have:
                params.append((name, v))
    for key in ("price_from", "price_to"):
        v = _num(f.get(key))
        if v is not None:
            params = [(k, x) for k, x in params if k != key] + [(key, f"{v:g}")]
    params.append(("order", "newest_first"))
    host = "www.vinted.fr"
    if base:
        net = urlparse(base).netloc.lower()
        host = net if net.startswith("www.") else "www." + net
    return f"https://{host}/catalog?" + urlencode(params)


def validate_filter(con, f, multi):
    """(url, erreurs, critères lisibles). Aucune erreur = le filtre peut être créé."""
    errors = []
    name = f.get("name", "").strip()
    if not name:
        errors.append("Donne un nom au filtre.")
    elif len(name) > 60:
        errors.append("Nom trop long (60 caractères max).")
    elif con.execute("SELECT 1 FROM trackers WHERE name=? COLLATE NOCASE", (name,)).fetchone():
        errors.append(f"Un filtre « {name} » existe déjà : choisis un autre nom (ou supprime l'ancien).")
    for key, label in (("price_from", "Prix minimum"), ("price_to", "Prix maximum")):
        if f.get(key) and _num(f[key]) is None:
            errors.append(f"{label} : nombre positif attendu.")
    lo, hi = _num(f.get("price_from")), _num(f.get("price_to"))
    if lo is not None and hi is not None and lo > hi:
        errors.append("Le prix minimum dépasse le prix maximum.")
    url = None
    try:
        if f.get("url"):
            T.url_to_params(f["url"])  # message clair si ce n'est pas une recherche Vinted
        url = build_filter_url(f, multi)
        params = T.url_to_params(url)[1]
        if not (params.get("search_text") or any(k.startswith("attribute_ids[") for k in params)):
            errors.append("Filtre trop large : ajoute au moins un mot-clé, une marque, un rayon, un état, une couleur "
                          "ou une URL Vinted.")
    except ValueError as e:
        errors.append(str(e))
    return url, errors, (criteria_labels(url) if url else [])


def brand_names(con, tracker, limit=3):
    """Noms des marques réellement renvoyées pour ce filtre (l'URL ne contient que des identifiants)."""
    rows = con.execute("""SELECT brand, COUNT(*) n FROM items WHERE tracker=? AND brand IS NOT NULL
                          GROUP BY brand ORDER BY n DESC LIMIT ?""", (tracker, limit + 1)).fetchall()
    names = [r["brand"] for r in rows]
    return names[:limit], len(names) > limit


def criteria_labels(url, brands=None):
    """Critères lisibles d'un filtre, à partir des paramètres envoyés à l'API.
    `brands` = (noms, tronqué) appris des annonces collectées, pour afficher les marques par leur nom."""
    try:
        params = T.url_to_params(url)[1]
    except ValueError:
        return ["URL invalide"]
    out = []
    if params.get("search_text"):
        out.append(f"Recherche : {params['search_text']}")
    names = {"brand": "Marque", "catalog": "Catégorie", "size": "Taille", "status": "État",
             "color": "Couleur", "material": "Matière"}
    for key, value in params.items():
        if not key.startswith("attribute_ids["):
            continue
        attr = key[len("attribute_ids["):-1]
        ids = value.split(",")
        known = [LABELS.get(attr, {}).get(i) for i in ids]
        label = names.get(attr, attr.capitalize())
        if all(known):
            out.append(f"{label} : {', '.join(known)}")
        elif attr == "brand" and brands and brands[0]:
            out.append(f"{label} : {', '.join(brands[0])}{'…' if brands[1] else ''}")
        else:
            out.append(f"{label} : {len(ids)} choix")
    if params.get("price_from") or params.get("price_to"):
        out.append(f"Prix : {params.get('price_from', '0')}–{params.get('price_to', '∞')} €")
    return out or ["Toutes les annonces"]


def page_new(con, values=None, multi=None, errors=None):
    v = values or {}
    multi = multi or {}
    brands = [r[0] for r in con.execute(
        "SELECT DISTINCT brand FROM items WHERE brand IS NOT NULL AND brand!='' ORDER BY brand COLLATE NOCASE LIMIT 2000")]
    brand_options = ''.join(f'<option value="{esc(b)}">' for b in brands)
    gender_options = ''.join(
        f'<option value="{i}" {"selected" if v.get("gender") == i else ""}>{esc(n)}</option>' for i, n in GENRES)
    checks = lambda name, opts: ''.join(
        f'<label class="pick"><input type="checkbox" name="{name}" value="{i}" '
        f'{"checked" if i in multi.get(name, []) else ""}>{esc(n)}</label>' for i, n in opts)
    val = lambda k: esc(v.get(k, ""))
    err = ""
    if errors:
        err = '<div class="msg err" role="alert"><b>Le filtre n\'a pas été créé :</b><ul>' + "".join(
            f"<li>{esc(e)}</li>" for e in errors) + "</ul></div>"
    body = f"""<div class="top"><div><h1>Nouveau tracker</h1>
      <p class="sub">Construis ton filtre et reçois chaque nouvelle annonce dans le flux direct.</p></div></div>
    {err}
    <div class="newgrid">
    <div class="card form"><form method="post" action="/add" id="nf" novalidate>
        <label for="f-name">Nom du filtre</label>
        <input id="f-name" name="name" value="{val('name')}" placeholder="ex. Barbour homme" required maxlength="60" autofocus>
        <div class="step"><span>1</span>Partir d'une recherche Vinted <em>(recommandé)</em></div>
        <p class="h2s">Sur vinted.fr, règle sous-catégorie, tailles, marques… puis colle l'URL de la page de résultats.
        Tous ses critères sont conservés à l'identique.</p>
        <input name="url" value="{val('url')}" placeholder="https://www.vinted.fr/catalog?…" inputmode="url">
        <div class="step"><span>2</span>Ajouter ou affiner</div>
        <div class="filter-form-grid">
          <div><label>Mots-clés</label><input name="keywords" value="{val('keywords')}" placeholder="ex. veste wax"></div>
          <div><label>Marque <em>(cherchée dans le texte)</em></label><input name="brand" value="{val('brand')}" list="brand-list" placeholder="ex. Barbour"><datalist id="brand-list">{brand_options}</datalist></div>
          <div><label>Rayon</label><select name="gender"><option value="">Tous les rayons</option>{gender_options}</select></div>
          <div class="prices"><div><label>Prix min (€)</label><input name="price_from" value="{val('price_from')}" inputmode="decimal" placeholder="10"></div>
          <div><label>Prix max (€)</label><input name="price_to" value="{val('price_to')}" inputmode="decimal" placeholder="80"></div></div>
        </div>
        <label>État <em>(aucun coché = tous)</em></label><div class="picks">{checks("condition", ETATS)}</div>
        <label>Couleur <em>(aucune cochée = toutes)</em></label><div class="picks">{checks("color", COULEURS)}</div>
        <button class="btn pri" type="submit">Créer le filtre et activer le direct</button>
    </form></div>
    <div class="card preview" aria-live="polite"><h2>Ce filtre suivra</h2>
      <div id="pv"><p class="h2s">Remplis le formulaire : l'aperçu se met à jour.</p></div>
      <p class="foot">Une marque tapée ici est cherchée dans le titre et la description : des annonces qui la citent
      peuvent apparaître. Pour un filtre strict par marque, sélectionne-la sur vinted.fr et colle l'URL.</p>
    </div></div>
<script>(()=>{{const f=document.getElementById('nf'),pv=document.getElementById('pv');let t;
const e=s=>(s??'').toString().replace(/[&<>"']/g,c=>({{'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}})[c]);
async function up(){{try{{const r=await(await fetch('/api/preview',{{method:'POST',body:new URLSearchParams(new FormData(f))}})).json();
pv.innerHTML=(r.criteria.length?'<div class="filter-criteria">'+r.criteria.map(c=>`<span>${{e(c)}}</span>`).join('')+'</div>':'')
+(r.errors.length?'<ul class="perr">'+r.errors.map(x=>`<li>${{e(x)}}</li>`).join('')+'</ul>':'<p class="pok">Prêt à être créé.</p>')
+(r.url?`<a class="lk" href="${{e(r.url)}}" target="_blank" rel="noopener">Vérifier les résultats sur Vinted ↗</a>`:'');}}catch(_){{}}}}
f.addEventListener('input',()=>{{clearTimeout(t);t=setTimeout(up,250);}});up();}})();</script>"""
    return layout(con, "__new", "Nouveau tracker", body)


# ================================================================ serveur

class Handler(BaseHTTPRequestHandler):
    def end_headers(self):
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('X-Frame-Options', 'DENY')
        self.send_header('Referrer-Policy', 'no-referrer')
        self.send_header('Cache-Control', 'no-store')
        super().end_headers()

    def log_message(self, *a):
        pass

    def send_html(self, body, code=200):
        data = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def redirect(self, to="/", msg="", kind="ok"):
        self.send_response(303)
        sep = "&" if "?" in to else "?"
        self.send_header("Location", to + (f"{sep}msg={quote(msg)}&kind={kind}" if msg else ""))
        self.end_headers()

    def send_json(self, obj, code=200, extra_headers=None):
        data = B.dumps(obj)
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra_headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def send_download(self, data, ctype, filename):
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    # -- pont local des bots (extension V-Tools / Kops) ---------------------------------
    def bot_route(self, method):
        """/api/bots/<bot>/<action>. Jeton obligatoire ; ouvert aux origines d'extension (CORS)."""
        parts = urlparse(self.path).path.strip("/").split("/")
        if len(parts) != 4 or parts[:2] != ["api", "bots"]:
            return False
        bot, action = parts[2], parts[3]
        origin = self.headers.get("Origin") or ""
        cors = {"Access-Control-Allow-Origin": origin} if origin.startswith(
            ("chrome-extension://", "moz-extension://", "safari-web-extension://", "http://localhost", "http://127.0.0.1")) else {}
        if method == "OPTIONS":
            self.send_response(204)
            for k, v in dict(cors, **{"Access-Control-Allow-Methods": "GET, POST, OPTIONS",
                                      "Access-Control-Allow-Headers": "Content-Type, X-VT-Token"}).items():
                self.send_header(k, v)
            self.end_headers()
            return True
        adapter = B.ADAPTERS.get(bot)
        if not adapter:
            return self.send_json({"error": f"bot inconnu : {bot}"}, 404, cors) or True
        if not B.check_token(self.headers.get("X-VT-Token")):
            return self.send_json({"error": "jeton manquant ou invalide (X-VT-Token)"}, 401, cors) or True
        payload = {}
        if method == "POST":
            n = int(self.headers.get("Content-Length") or 0)
            try:
                payload = json.loads(self.rfile.read(n).decode("utf-8") or "{}") if n else {}
                if not isinstance(payload, dict):
                    raise ValueError("objet JSON attendu")
            except ValueError as e:
                return self.send_json({"error": f"JSON invalide : {e}"}, 400, cors) or True
        con = T.db()
        try:
            if method == "GET" and action == "filters":
                return self.send_json(adapter.filters(con), 200, cors) or True
            if method == "POST" and action == "hello":
                adapter.hello(con, payload)
                return self.send_json({"ok": True, "status": adapter.status(con)}, 200, cors) or True
            if method == "POST" and action == "ack":
                adapter.ack(con, payload)
                return self.send_json({"ok": True}, 200, cors) or True
            if method == "POST" and action == "hits":
                res = adapter.hits(con, payload)
                if res["saved"]:
                    log(f"{adapter.label} : {res['saved']} annonce(s) remontée(s)")
                return self.send_json(dict(res, ok=True), 200, cors) or True
            return self.send_json({"error": "action inconnue"}, 404, cors) or True
        except ValueError as e:
            return self.send_json({"error": str(e)}, 400, cors) or True
        finally:
            con.close()

    def filters_post(self, f):
        cfg = T.load_config()
        con = T.db()
        path = urlparse(self.path).path
        name = f.get("name", "")
        try:
            if path in ("/api/filters/preview", "/filters/save"):
                editing = f.get("editing") or None
                if editing and not F.get(con, editing):
                    return self.redirect("/filters", "Filtre introuvable.", "err")
                data, errors, warnings = F.from_form(con, f, self.multi)
                errors += F.validate(con, data, editing)
                if path == "/api/filters/preview":
                    if not f.get("name"):
                        errors = [e for e in errors if e != "Donne un nom au filtre."]
                    c = data["criteria"]
                    return self.send_json({"url": F.url_from_criteria(c), "errors": errors, "warnings": warnings,
                                           "pills": [t for _, t in F.pills(con, c, data["meta"])],
                                           "niche": F.niche_preview(con, cfg, c, editing)})
                if errors:
                    body = UF.page_form(con, cfg, data, editing, errors, warnings)
                    return self.send_html(layout(con, "__filters", "Filtre", body), 400)
                saved = F.save(con, data, editing)
                log(f"Filtre « {saved} » {'modifié' if editing else 'créé'}")
                WAKE.set()
                note = (" " + " ".join(warnings)) if warnings else ""
                return self.redirect("/filters", f"Filtre « {saved} » {'enregistré' if editing else 'créé'}.{note}")
            if path == "/api/filters/parse":
                try:
                    c = F.criteria_from_url(f.get("url", ""))
                except ValueError as e:
                    return self.send_json({"error": str(e)})
                lab = {k: {i: F.labels(con, k).get(i) for i in c[k] if F.labels(con, k).get(i)} for k in ("brand", "size", "catalog")}
                return self.send_json({"criteria": c, "url": F.url_from_criteria(c), "labels": lab,
                                       "name": F.default_name(c)})
            if path == "/filters/import":
                try:
                    entries = F.parse_import(f.get("text", ""))
                except ValueError as e:
                    return self.redirect("/filters", str(e), "err")
                folder = f.get("folder", "").strip() or None
                rep = F.run_import(con, entries, f.get("conflict", "rename"), folder, source="import")
                log(f"Import : {len(rep['created'])} créé(s), {len(rep['skipped'])} ignoré(s), {len(rep['errors'])} refusé(s)")
                WAKE.set()
                return self.send_html(layout(con, "__filters", "Import", UF.page_import_report(rep)))
            if path == "/filters/import/undo":
                try:
                    names = F.undo_import(con, f.get("batch", ""))
                except ValueError as e:
                    return self.redirect("/filters", str(e), "err")
                log(f"Import annulé : {len(names)} filtre(s) retiré(s)")
                return self.redirect("/filters", f"Import annulé : {len(names)} filtre(s) retiré(s).")
            row = F.get(con, name)
            if not row:
                if path == "/filters/toggle":
                    return self.send_json({"error": "filtre introuvable"}, 404)
                return self.redirect("/filters", "Filtre introuvable.", "err")
            if path == "/filters/toggle":
                try:
                    F.toggle(con, name, f.get("field", ""))
                except ValueError:
                    return self.send_json({"error": "champ inconnu"}, 400)
                row = F.get(con, name)
                return self.send_json({"name": name, "active": bool(row["active"]), "live": bool(row["live"]),
                                       "bot_vtools": bool(row["bot_vtools"]), "bot_kops": bool(row["bot_kops"])})
            if path == "/filters/delete":
                F.delete(con, name)
                log(f"Filtre « {name} » supprimé")
                return self.redirect("/filters", f"« {name} » supprimé.")
            if path == "/filters/duplicate":
                c = F.criteria_from_url(row["url"])
                new = F._free_name(con, f"{name} (copie)"[:60], set())
                F.save(con, {"name": new, "folder": row["folder"] or "", "criteria": c, "active": False,
                             "live": bool(row["live"]), "bot_vtools": bool(row["bot_vtools"]),
                             "bot_kops": bool(row["bot_kops"]), "meta": F.meta_of(row)})
                return self.redirect(f"/filters/edit?name={quote(new)}", "Copie créée (inactive) : ajuste-la puis active-la.")
            if path == "/filters/apply-reco":
                r = F.recommend(con, cfg, row)
                if not r["ok"]:
                    return self.redirect("/filters", r["reason"], "err")
                F.set_price_max(con, name, r["price"])
                row = F.get(con, name)
                notes = []
                for k, a in B.ADAPTERS.items():
                    if row[a.column] and row["active"]:
                        st = a.status(con)
                        notes.append(f"{a.label} : " + ("nouvelle révision disponible pour l'extension." if st["connected"]
                                                         else "non connecté, la mise à jour partira à sa prochaine connexion."))
                log(f"Filtre « {name} » : prix max → {r['price']} € (recommandation)")
                return self.redirect("/filters", f"« {name} » : prix max mis à {r['price']} €. " + " ".join(notes))
            if path == "/filters/sync":
                con.execute("UPDATE trackers SET rev=COALESCE(rev,1)+1 WHERE name=?", (name,))
                con.commit()
                parts = []
                for k, a in B.ADAPTERS.items():
                    if not row[a.column]:
                        continue
                    st = a.status(con)
                    parts.append(f"{a.label} : " + ("révision envoyée à l'extension." if st["connected"]
                                                     else "non connecté, rien n'est envoyé pour l'instant."))
                return self.redirect("/filters", " ".join(parts) or "Aucun bot activé pour ce filtre.",
                                     "ok" if parts else "err")
            return self.send_html("Introuvable", 404)
        finally:
            con.close()

    def do_OPTIONS(self):
        self.send_error(403)

    def form(self):
        n = int(self.headers.get("Content-Length") or 0)
        q = parse_qs(self.rfile.read(n).decode("utf-8"))
        self.multi = {k: [x.strip() for x in v] for k, v in q.items()}  # cases à cocher multiples
        return {k: v[0].strip() for k, v in q.items()}

    def do_GET(self):
        if not guard(self):
            return
        u = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        if u.path == "/api/health":
            con = T.db()
            try:
                trackers = con.execute("SELECT COUNT(*) FROM trackers").fetchone()[0]
                active = con.execute("SELECT COUNT(*) FROM trackers WHERE COALESCE(live,1)=1").fetchone()[0]
                items = con.execute("SELECT COUNT(*) FROM items").fetchone()[0]
                sold = con.execute("SELECT COUNT(*) FROM items WHERE status='sold'").fetchone()[0]
                bots_status = {k: {x: v[x] for x in ("state", "connected", "text")} for k, v in B.statuses(con).items()}
            finally:
                con.close()
            live_state = L.STATE
            code, text = L.health()
            cfg = T.load_config()
            data = json.dumps({
                "ok": code in ("ok", "inactif", "demarrage"),
                "status": code, "status_text": text,
                "notifications": {"enabled": bool(cfg.get("notifications", True)), "mode": cfg.get("notif_mac"),
                                  "mac": "terminal-notifier" if L._notifier_path() else cfg.get("mac_secours")},
                "uptime_s": round(time.time() - STARTED_AT),
                "server": {"running": True, "analysis_running": STATE["running"]},
                "trackers": {"total": trackers, "direct": active},
                "bots": bots_status,
                "items": {"total": items, "sold": sold},
                "live": {k: live_state.get(k) for k in ("on", "filters", "primed", "requests", "new_items", "notified", "dupes",
                                                         "errors", "fail_streak", "reconnects", "backoff_until", "last_ok",
                                                         "last_status", "last_error", "last_new", "cycle_s", "delay",
                                                         "outage_since", "last_recovery")},
                "domains": L.health_domains(),
                "threads": BACKGROUND[0].status() if BACKGROUND[0] else None,
            }, ensure_ascii=False, default=str).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)
            return
        if u.path == "/api/state":
            running, text = status_text()
            data = json.dumps({"running": running, "text": text, "logs": list(LOGS)[-60:],
                               "health": list(L.health())}, ensure_ascii=False).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(data)
            return
        if u.path.startswith("/api/bots/"):
            return self.send_json({"error":"legacy_endpoint_disabled"},410)
        if u.path.startswith('/api/purchase/'):
            con = T.db()
            try:
                handle_purchase_api(self, con, log, 'GET', self.path)
            finally:
                con.close()
            return
        cfg = T.load_config()
        con = T.db()
        try:
            if u.path in ("/filters/export.json", "/filters/export.txt"):
                names = [q["name"]] if q.get("name") else None
                if u.path.endswith(".json"):
                    data = json.dumps(F.export_all(con, names), ensure_ascii=False, indent=2).encode("utf-8")
                    fname = ("filtre_" + "".join(c if c.isalnum() else "_" for c in q["name"])) if names else "filtres"
                    return self.send_download(data, "application/json; charset=utf-8", f"{fname}.json")
                rows = F.export_all(con, names)["filters"]
                data = ("".join(f"# {r['name']}{' · ' + r['folder'] if r['folder'] else ''}\n{r['url']}\n" for r in rows)).encode("utf-8")
                return self.send_download(data, "text/plain; charset=utf-8", "filtres_vinted.txt")
            if u.path == "/api/feed":
                try:
                    after = int(q.get("after", "0"))
                except ValueError:
                    after = 0
                if q.get("bn") == "1":
                    L.STATE["browser_notif_at"] = time.time()
                data = json.dumps({"items": feed_rows(con, cfg, after, 60), "status": live_status(),
                                   "health": L.health()[0], "on": L.STATE["on"],
                                   "domains": [{"domain": L.short(d), "status": v["status"], "text": v["status_text"]}
                                               for d, v in L.health_domains().items()],
                                   "notifications": bool(cfg.get("notifications", True)),
                                   "mode": cfg.get("notif_mac", "toutes"),
                                   "debug": L.STATE}, ensure_ascii=False, default=str).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0")
                self.send_header("Pragma", "no-cache")
                self.end_headers()
                self.wfile.write(data)
                return
            if u.path == "/export":
                name = q.get("name", "")
                data = export_csv(con, name)
                fname = "".join(c if c.isalnum() else "_" for c in name) or "tracker"
                self.send_response(200)
                self.send_header("Content-Type", "text/csv; charset=utf-8")
                self.send_header("Content-Disposition", f'attachment; filename="ventes_{fname}.csv"')
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return
            if u.path == "/feed":
                html_ = page_feed(con, cfg)
            elif u.path == "/purchase":
                html_ = layout(con, "__purchase", "Achat auto", UA.page_purchase(con, cfg))
            elif u.path == "/settings":
                html_ = layout(con, "__settings", "Réglages", US.page_settings(con, cfg))
            elif u.path == "/":
                html_ = page_home(con, cfg)
            elif u.path in ("/new", "/filters/new"):
                seed = None
                if q.get("discover"):
                    name = q["discover"].strip()
                    seed_url = "https://www.vinted.fr/catalog?search_text=" + quote(name) + "&order=newest_first"
                    if q.get("brand_id", "").isdigit():   # pépite : filtre strict par marque
                        seed_url = f"https://www.vinted.fr/catalog?brand_ids[]={int(q['brand_id'])}&order=newest_first"
                        F.remember_labels(con, "brand", {q["brand_id"]: name})
                    seed = {"name": name, "folder": "Découvertes", "criteria": F.criteria_from_url(seed_url),
                            "active": True, "live": True, "bot_vtools": False, "bot_kops": False, "meta": {}}
                html_ = layout(con, "__new", "Nouveau filtre", UF.page_form(con, cfg, data=seed))
            elif u.path == "/filters/edit":
                if not F.get(con, q.get("name", "")):
                    return self.redirect("/filters", "Filtre introuvable.", "err")
                html_ = layout(con, "__filters", "Modifier un filtre", UF.page_form(con, cfg, editing=q["name"]))
            elif u.path == "/filters":
                html_ = layout(con, "__filters", "Filtres d'achat", UF.page_list(con, cfg))
            elif u.path == "/opportunities":
                html_ = page_opportunities(con, cfg, include_big=q.get("grandes") == "1")
            elif u.path == "/t":
                html_ = page_tracker(con, cfg, q.get("name", ""))
                if html_ is None:
                    return self.redirect("/", "Tracker introuvable.", "err")
            else:
                return self.send_html("Introuvable", 404)
            if q.get("msg"):
                html_ = html_.replace("<main>", f'<main><div class="msg {esc(q.get("kind", "ok"))}">{esc(q["msg"])}</div>', 1)
            self.send_html(html_)
        finally:
            con.close()

    def do_POST(self):
        if not guard(self, mutation=True):
            return
        try:
            n = int(self.headers.get('Content-Length') or 0)
        except ValueError:
            return self.send_error(400)
        if n < 0 or n > 65536 or self.headers.get('Transfer-Encoding'):
            return self.send_error(413)
        if self.path.startswith('/api/purchase/'):
            con = T.db()
            try:
                handle_purchase_api(self, con, log, 'POST', self.path)
            finally:
                con.close()
            return
        if self.path.startswith(('/purchase/', '/api/bots/')):
            return self.send_json({'error':'legacy_endpoint_disabled'}, 410)
        f = self.form()
        if self.path.startswith("/filters/") or self.path.startswith("/api/filters/"):
            return self.filters_post(f)
        if self.path == "/notifications":
            # Interrupteur général : ne touche pas au mode (toutes / affaires) choisi dans config.json
            on = f.get("enabled") == "1"
            # Si l'utilisateur réactive le bouton après avoir été en mode
            # « aucune », restaurer un canal utile : sinon l'interface disait
            # « activées » mais le filtre should_notify() continuait de tout
            # bloquer, y compris les notifications du navigateur.
            cfg_now = T.load_config()
            updates = {"notifications": on}
            if on and cfg_now.get("notif_mac") == "aucune":
                updates["notif_mac"] = "toutes"
            T.save_config(updates)
            log("Notifications " + ("réactivées" if on else "coupées"))
            data = json.dumps({"notifications": on}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(data)
            return
        if self.path == "/api/preview":
            con = T.db()
            try:
                url, errors, labels = validate_filter(con, f, self.multi)
            finally:
                con.close()
            if not f.get("name"):  # l'aperçu ne réclame pas le nom tant qu'on remplit les critères
                errors = [e for e in errors if e != "Donne un nom au filtre."]
            data = json.dumps({"url": url, "errors": errors, "criteria": labels}, ensure_ascii=False).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(data)
            return
        if self.path == "/add":
            con = T.db()
            try:
                url, errors, _ = validate_filter(con, f, self.multi)
                if errors:
                    return self.send_html(page_new(con, f, self.multi, errors), 400)
                name = f["name"].strip()
                con.execute("INSERT INTO trackers (name, url, created_at, live) VALUES (?,?,?,1)",
                            (name, url, T.iso(T.now())))
                con.commit()
            except sqlite3.Error as e:
                log(f"Création impossible : {e}")
                return self.redirect("/new", "Base occupée, réessaie dans quelques secondes.", "err")
            finally:
                con.close()
            log(f"Tracker « {name} » créé")
            WAKE.set()
            return self.redirect(f"/t?name={quote(name)}", "Tracker créé : suivi des ventes lancé et ajouté au flux direct.")
        if self.path == "/remove":
            name = f.get("name", "")
            try:
                con = T.db()
                con.execute("DELETE FROM trackers WHERE name=?", (name,))
                con.execute("DELETE FROM items WHERE tracker=?", (name,))
                con.commit()
                con.close()
            except Exception as e:
                log(f"Suppression impossible : {e}")
                return self.redirect("/", "Base occupée, réessaie dans quelques secondes.", "err")
            log(f"Tracker « {name} » supprimé")
            return self.redirect("/", f"« {name} » supprimé.")
        if self.path == "/live":
            name = f.get("name", "")
            try:
                con = T.db()
                con.execute("UPDATE trackers SET live = 1 - COALESCE(live, 1) WHERE name=?", (name,))
                con.commit()
                con.close()
            except Exception:
                return self.redirect(f"/t?name={quote(name)}", "Base occupée, réessaie.", "err")
            # Reste sur la page d'où vient le clic (liste des filtres ou fiche du tracker)
            ref = urlparse(self.headers.get("Referer") or "")
            back = "/filters" if ref.path == "/filters" else f"/t?name={quote(name)}"
            return self.redirect(back)
        if self.path == "/run":
            if not STATE["running"]:
                WAKE.set()
            ref = urlparse(self.headers.get("Referer") or "/")
            return self.redirect((ref.path or "/") + (f"?{ref.query.split('&msg=')[0]}" if ref.query and not ref.query.startswith("msg=") else ""), "Analyse lancée.")
        self.send_html("Introuvable", 404)


def main():
    if len(os.environ.get('VINTED_LOCAL_PASSWORD', '')) < 24:
        raise SystemExit('Définir VINTED_LOCAL_PASSWORD (24 caractères minimum).')
    srv = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    # Analyse des ventes et flux direct : deux fils indépendants, supervisés (relancés s'ils meurent).
    # No network workers in the comparison build. Historical analytics remain available.
    bg = Background()
    log(f"Site lancé sur http://localhost:{PORT}")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        bg.stop(timeout=3)


if __name__ == "__main__":
    main()

