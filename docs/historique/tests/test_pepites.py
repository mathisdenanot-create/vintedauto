"""Pépites : marques peu connues à forte demande. Faux Vinted : offre par marque, annonces, pages vendues."""
import json
import threading
from datetime import timedelta
import unittest
import urllib.request
from http.server import ThreadingHTTPServer

from helpers import T, TempEnv, op_data
import pepites as P
import server as S


class Market:
    """Vinted simulé : par marque, offre totale et annonces (id, prix, favoris) ; ensemble des vendues."""

    def __init__(self):
        self.brands = {}          # nom -> {"id": int|None, "supply": int, "items": [(id, prix, favs)]}
        self.sold, self.gone = set(), set()
        self.calls = []
        self.fail = []            # codes HTTP forcés pour les prochaines requêtes
        self.pool = []            # annonces des recherches génériques : (id, marque, brand_id, catalog_id, titre)

    def add_pool(self, brand, n, brand_id=None, catalog_id=None, title="veste", start=50000):
        for i in range(n):
            self.pool.append((start + i, brand, brand_id, catalog_id, f"{title} {brand}"))

    def add(self, name, supply, items, brand_id=None, catalog=None, step_h=None):
        """step_h : écart en heures entre deux mises en ligne (dates de photo), None = pas de date."""
        self.brands[name] = {"id": brand_id, "supply": supply, "items": items, "catalog": catalog, "step_h": step_h}

    def factory(self, domain, cfg):
        market = self

        class Resp:
            def __init__(self, code, js=None, text="", url=""):
                self.status_code, self._js, self.text, self.url, self.headers = code, js or {}, text, url, {}

            def json(self):
                return self._js

        class V:
            base = "https://" + domain

            def __init__(self):
                self.cfg, self.delay, self.inline_retry, self.last_status = cfg, 0, True, 200

            def search(self, params):
                market.calls.append(("search", dict(params)))
                if market.fail:
                    self.last_status = market.fail.pop(0)
                    return Resp(self.last_status)
                self.last_status = 200
                bid = params.get("attribute_ids[brand]")
                name = next((n for n, b in market.brands.items()
                             if (bid and str(b["id"]) == str(bid)) or (not bid and n.lower() == params.get("search_text", "").lower())), None)
                if not name:
                    cat = params.get("attribute_ids[catalog]")
                    text = (params.get("search_text") or "").lower()
                    hits = [x for x in market.pool if (cat and str(x[3]) == str(cat))
                            or (not cat and text and text in x[4].lower())]
                    p, per = int(params.get("page", 1)), int(params.get("per_page", 96))
                    page = hits[(p - 1) * per: p * per]
                    return Resp(200, {"items": [{"id": i, "title": tt, "price": "40", "brand_title": b, "brand_id": bid,
                                                 "catalog_id": cid, "favourite_count": 3} for i, b, bid, cid, tt in page],
                                      "pagination": {"total_entries": len(hits)}})
                b = market.brands[name]
                live = [x for x in b["items"] if x[0] not in market.sold | market.gone]
                items = [{"id": i, "title": f"{name} veste", "price": str(p), "favourite_count": f,
                          "brand_title": name, "brand_id": b["id"], "catalog_id": b.get("catalog")} for i, p, f in live[:96]]
                if b.get("step_h"):
                    for k, it in enumerate(items):
                        it["photo"] = {"url": "x", "high_resolution": {"timestamp": 1_800_000_000 - k * b["step_h"] * 3600}}
                if not bid:   # recherche texte : du bruit d'autres marques
                    items.append({"id": 999999, "title": f"style {name}", "price": "5", "brand_title": "Autre"})
                return Resp(200, {"items": items, "pagination": {"total_entries": b["supply"]}})

            def page(self, path):
                i = int(path.rsplit("/", 1)[1])
                market.calls.append(("page", i))
                if market.fail:
                    self.last_status = market.fail.pop(0)
                    return Resp(self.last_status)
                self.last_status = 200
                if i in market.gone:
                    return Resp(404)
                closed = "true" if i in market.sold else "false"
                return Resp(200, text=f'{{"is_closed":{closed}}}', url=f"https://{domain}{path}")
        return V()


class Base(unittest.TestCase):
    def setUp(self):
        self.env = TempEnv(pepite_offre_max=15000, pepite_vues_min=3, pepite_verifs_par_tour=50,
                           pepite_verif_heures=24, pepite_rafraichir_heures=12, pepite_resolues_min=10,
                           pepite_ventes_prix=8, pepite_pause_s=0)
        self.con = T.db()
        self.m = Market()
        P._clients.clear()
        P.STATE.update(next_at=0, tick=0, requests=0, errors=0)

    def tearDown(self):
        P._clients.clear()
        self.con.close()
        self.env.close()

    def seen(self, brand, n, brand_id=None, start=1):
        """La collecte / l'exploration a vu n annonces de cette marque."""
        add = self.con.execute
        for i in range(start, start + n):
            add("""INSERT INTO items (id, tracker, domain, title, brand, brand_id, price, currency, url, first_seen, status)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?)""", (i, "__exploration__", "www.vinted.fr", f"{brand} {i}", brand, brand_id,
                                                       30, "EUR", "u", T.iso(T.now()), "active"))
        self.con.commit()

    def client(self):
        return P.client(T.load_config(), self.m.factory)

    def measure_all(self):
        """Mesure toutes les marques candidates (ou dues), indépendamment de la rotation des tours."""
        cfg = T.load_config()
        P.sync_brands(self.con, cfg)
        for _ in range(100):
            row = P.next_brand(self.con, cfg)
            if row is None:
                break
            P.measure(self.con, cfg, self.client(), row)

    def verify_all(self):
        P.check_items(self.con, T.load_config(), self.client(), 10000)

    def tick(self, n=1):
        out = []
        for _ in range(n):
            out.append(P.run_once(self.con, T.load_config(), factory=self.m.factory, force=True))
        return out

    def age(self, days):
        """Fait vieillir toutes les annonces suivies (et leurs vérifications) de `days` jours."""
        shift = lambda col: f"{col}=strftime('%Y-%m-%dT%H:%M:%SZ', {col}, '-{days} days')"
        opt = lambda col: f"{col}=CASE WHEN {col} IS NULL THEN NULL ELSE strftime('%Y-%m-%dT%H:%M:%SZ', {col}, '-{days} days') END"
        self.con.execute(f"UPDATE pep_items SET {shift('first_seen')}, {opt('checked_at')}, {opt('sold_at')}")
        self.con.execute(f"UPDATE pep_brands SET {shift('sample_at')} WHERE sample_at IS NOT NULL")
        self.con.commit()

    def brand(self, key):
        return self.con.execute("SELECT * FROM pep_brands WHERE key=?", (key,)).fetchone()


class Discovery(Base):
    def test_brands_come_from_collected_listings_without_requests(self):
        self.seen("Fulsap", 5, brand_id=4242)
        self.seen("Nike", 50, start=100)
        self.seen("Rare", 2, start=500)
        P.sync_brands(self.con, T.load_config())
        self.assertEqual(self.brand("fulsap")["status"], "candidat")
        self.assertEqual(self.brand("fulsap")["brand_id"], 4242)
        self.assertEqual(self.brand("nike")["status"], "grand_public")     # liste des marques grand public
        self.assertEqual(self.m.calls, [])
        self.assertIsNone(P.next_brand(self.con, T.load_config())["key"] == "rare" or None)

    def test_mainstream_by_supply_and_list_never_ranked(self):
        self.seen("Fulsap", 5, brand_id=4242)
        self.seen("Bigbrand", 5, brand_id=7, start=100)
        self.m.add("Fulsap", 800, [(i, 40, 10) for i in range(10000, 10030)], brand_id=4242)
        self.m.add("Bigbrand", 250000, [(i, 40, 10) for i in range(20000, 20030)], brand_id=7)
        self.measure_all()
        self.assertEqual(self.brand("fulsap")["status"], "observation")
        self.assertEqual(self.brand("fulsap")["supply"], 800)
        self.assertEqual(self.brand("bigbrand")["status"], "grand_public")
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM pep_items WHERE brand_key='bigbrand'").fetchone()[0], 0,
                         "aucune annonce suivie pour une marque grand public")
        # la recherche utilise l'identifiant de marque (filtre strict)
        self.assertTrue(any(p.get("attribute_ids[brand]") == "4242" for k, p in self.m.calls if k == "search"))

    def test_too_confidential_brands_are_set_aside_then_remeasured(self):
        self.seen("Microbrand", 5, brand_id=31)
        self.m.add("Microbrand", 120, [(i, 50, 30) for i in range(1000, 1010)], brand_id=31)
        self.measure_all()
        self.assertEqual(self.brand("microbrand")["status"], "confidentielle")
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM pep_items").fetchone()[0], 0, "pas suivie")
        self.measure_all()
        brand_calls = [c for c in self.m.calls if c[0] == "search" and c[1].get("attribute_ids[brand]")]
        self.assertEqual(len(brand_calls), 1, "pas re-mesurée tout de suite")
        # 15 jours plus tard, la marque a grandi : elle entre en observation
        self.m.brands["Microbrand"]["supply"] = 900
        self.con.execute("UPDATE pep_brands SET supply_at=strftime('%Y-%m-%dT%H:%M:%SZ', supply_at, '-15 days')")
        self.con.commit()
        self.measure_all()
        self.assertEqual(self.brand("microbrand")["status"], "observation")

    def test_text_search_fallback_keeps_only_that_brand(self):
        self.seen("Sans Id", 5)
        self.m.add("Sans Id", 320, [(i, 25, 3) for i in range(30000, 30012)])
        self.measure_all()
        row = self.brand("sans id")
        self.assertEqual((row["status"], row["supply_exact"]), ("observation", 0))
        ids = [r[0] for r in self.con.execute("SELECT id FROM pep_items")]
        self.assertNotIn(999999, ids)
        self.assertEqual(len(ids), 12)


class Demand(Base):
    def setup_two_brands(self):
        # A : 30 annonces, 20 vendues en < 7 j, beaucoup de favoris, offre 600
        # B : 30 annonces, 3 vendues, peu de favoris, offre 600
        self.seen("Alpha", 5, brand_id=1)
        self.seen("Beta", 5, brand_id=2, start=100)
        self.m.add("Alpha", 600, [(i, 60 + i % 10, 25) for i in range(1000, 1030)], brand_id=1)
        self.m.add("Beta", 600, [(i, 60, 2) for i in range(2000, 2030)], brand_id=2)
        self.measure_all()                                    # mesure + échantillon des deux marques
        self.m.sold |= set(range(1000, 1020)) | {2000, 2001, 2002}

    def test_sales_are_verified_on_item_pages_then_ranked(self):
        self.setup_two_brands()
        self.assertEqual(P.ranking(self.con, T.load_config())[0], [], "rien de classé avant vérification")
        self.age(1.1)                                          # 26 h plus tard : vérifications dues
        self.verify_all()
        sold = self.con.execute("SELECT COUNT(*) FROM pep_items WHERE status='sold'").fetchone()[0]
        self.assertEqual(sold, 23)
        self.age(7)                                            # les invendues dépassent 7 jours : résolues
        ranked, watching, counts = P.ranking(self.con, T.load_config())
        self.assertEqual([m["name"] for m in ranked], ["Alpha", "Beta"])
        a, b = ranked
        self.assertEqual((a["sold7"], a["resolved"]), (20, 30))
        self.assertGreater(a["score"], b["score"])
        self.assertTrue(a["price_reliable"])
        self.assertFalse(b["price_reliable"], "3 ventes : prix non fiable")
        self.assertIsNone(b["price"])
        self.assertLessEqual(a["price_low"], a["price"])
        self.assertGreaterEqual(a["price_high"], a["price"])

    def test_rarer_brand_wins_at_equal_demand(self):
        self.seen("Rare", 5, brand_id=1)
        self.seen("Moins", 5, brand_id=2, start=100)
        self.m.add("Rare", 350, [(i, 50, 10) for i in range(1000, 1020)], brand_id=1)
        self.m.add("Moins", 12000, [(i, 50, 10) for i in range(2000, 2020)], brand_id=2)
        self.measure_all()
        self.m.sold |= set(range(1000, 1012)) | set(range(2000, 2012))
        self.age(1.1)
        self.verify_all()
        self.age(7)
        ranked = P.ranking(self.con, T.load_config())[0]
        self.assertEqual([m["name"] for m in ranked], ["Rare", "Moins"])

    def test_small_samples_stay_in_observation(self):
        self.seen("Mini", 5, brand_id=3)
        self.m.add("Mini", 400, [(i, 50, 30) for i in range(1000, 1004)], brand_id=3)
        self.measure_all()
        self.m.sold |= {1000, 1001, 1002, 1003}
        self.age(1.1)
        self.verify_all()
        ranked, watching, _ = P.ranking(self.con, T.load_config())
        self.assertEqual(ranked, [], "4 ventes sur 4 : pas assez pour classer")
        self.assertEqual(watching[0]["needed"], 6)

    def test_withdrawn_listing_is_not_a_sale(self):
        self.seen("Alpha", 5, brand_id=1)
        self.m.add("Alpha", 300, [(i, 50, 5) for i in range(1000, 1012)], brand_id=1)
        self.measure_all()
        self.m.gone |= set(range(1000, 1012))
        self.age(1.1)
        self.verify_all()
        m = P.ranking(self.con, T.load_config())[0][0]
        self.assertEqual((m["sold"], m["resolved"]), (0, 12))
        self.assertLess(m["rate"], 0.1)

    def test_new_listings_are_added_when_sample_refreshes(self):
        self.seen("Alpha", 5, brand_id=1)
        self.m.add("Alpha", 300, [(i, 50, 5) for i in range(1000, 1005)], brand_id=1)
        self.measure_all()
        self.m.brands["Alpha"]["items"].insert(0, (1100, 55, 9))
        self.measure_all()
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM pep_items").fetchone()[0], 5, "pas avant 12 h")
        self.age(0.6)
        self.measure_all()
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM pep_items").fetchone()[0], 6)


class ContinuousDiscovery(Base):
    def setUp(self):
        super().setUp()
        T.save_config({"pepite_requete_pause_h": 0, "pepite_pages_max": 3, "pepite_exploration": 1.0})

    def only(self, label):
        """Ne garde qu'une recherche de base (les autres sont marquées comme lancées à l'instant)."""
        P.seed_queries(self.con)
        self.con.execute("UPDATE pep_queries SET last_run=? WHERE label!=?", (T.iso(T.now() + timedelta(days=1)), label))
        self.con.commit()

    def test_new_brands_found_with_their_source_mainstream_ignored(self):
        self.m.add_pool("Kiyo Studio", 3, brand_id=11)
        self.m.add_pool("Fulsap", 2, brand_id=4242, start=60000)
        self.m.add_pool("Nike", 5, brand_id=53, start=70000)
        self.m.add_pool("Sans marque", 4, start=80000)
        self.only("veste")
        res = P.discover(self.con, T.load_config(), self.client())
        self.assertEqual(res["new"], 2)
        rows = {r["key"]: r for r in self.con.execute("SELECT * FROM pep_brands")}
        self.assertEqual(set(rows), {"kiyo studio", "fulsap"})
        self.assertEqual(rows["kiyo studio"]["source_query"], "base:search_text=veste")
        self.assertEqual(rows["kiyo studio"]["market_count"], 3)   # 3 annonces vues dans la page
        q = self.con.execute("SELECT runs, brands_new, page FROM pep_queries WHERE label='veste'").fetchone()
        self.assertEqual(tuple(q), (1, 2, 1), "moins de 90 annonces : on reste sur la page 1")

    def test_reads_deeper_pages_then_wraps(self):
        for k in range(300):                           # 300 annonces, une marque différente chacune
            self.m.add_pool(f"Marque{k:03d}", 1, start=90000 + k)
        self.only("veste")
        pages = []
        for _ in range(4):
            self.con.execute("UPDATE pep_queries SET last_run=NULL WHERE label='veste'")
            pages.append(P.discover(self.con, T.load_config(), self.client())["page"])
        self.assertEqual(pages, [1, 2, 3, 1])
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM pep_brands").fetchone()[0], 288)

    def test_promising_brand_adds_its_category_as_a_new_search(self):
        self.seen("Fulsap", 5, brand_id=4242)
        self.m.add("Fulsap", 800, [(i, 60, 20) for i in range(1000, 1010)], brand_id=4242, catalog=2050)
        self.measure_all()
        q = self.con.execute("SELECT * FROM pep_queries WHERE kind='categorie'").fetchone()
        self.assertEqual(json.loads(q["params"]), {"catalog[]": "2050"})
        self.m.add_pool("Voisine", 3, brand_id=12, catalog_id=2050)
        P.seed_queries(self.con)
        self.con.execute("UPDATE pep_queries SET last_run=? WHERE kind!='categorie'", (T.iso(T.now() + timedelta(days=1)),))
        self.con.commit()
        res = P.discover(self.con, T.load_config(), self.client())
        self.assertEqual((res["query"], res["new"]), ("catégorie #2050", 1))
        self.assertEqual(self.brand("voisine")["source_query"], "categorie:catalog[]=2050")

    def test_productive_searches_come_back_more_often_others_still_tried(self):
        P.seed_queries(self.con)
        cfg = T.load_config()
        # jamais lancées : toutes à égalité, on essaie d'abord celles qui n'ont pas tourné
        first = P.pick_query(self.con, cfg)
        self.assertEqual(first["runs"], 0)
        # toutes lancées 10 fois ; « workwear » a fait entrer 3 marques en observation
        self.con.execute("UPDATE pep_queries SET runs=10, brands_new=2")
        for k in range(3):
            self.con.execute("""INSERT INTO pep_brands (key, name, status, first_seen, source_query)
                                VALUES (?,?,'observation',?, 'base:search_text=workwear')""",
                             (f"w{k}", f"W{k}", T.iso(T.now())))
        self.con.commit()
        self.assertEqual(P.pick_query(self.con, cfg)["label"], "workwear")
        # une recherche jamais essayée garde sa chance (bonus d'exploration)
        P.add_query(self.con, "type", "kimono", {"search_text": "kimono"})
        self.con.execute("UPDATE pep_queries SET runs=60, brands_new=0 WHERE label!='kimono'")
        self.con.execute("UPDATE pep_brands SET status='grand_public'")
        self.assertEqual(P.pick_query(self.con, cfg)["label"], "kimono")
        # sans exploration : seulement les meilleures
        T.save_config({"pepite_exploration": 0})
        self.con.execute("UPDATE pep_brands SET status='observation'")
        self.assertEqual(P.pick_query(self.con, T.load_config())["label"], "workwear")

    def test_same_search_waits_before_running_again(self):
        T.save_config({"pepite_requete_pause_h": 3})
        self.only("veste")
        self.con.execute("UPDATE pep_queries SET last_run=NULL WHERE label='veste'")
        self.assertIsNotNone(P.discover(self.con, T.load_config(), self.client()))
        self.assertIsNone(P.discover(self.con, T.load_config(), self.client()), "pause de 3 h par recherche")

    def test_rotation_never_stops_discovering(self):
        for k in range(5):
            self.seen(f"Cand{k}", 5, brand_id=100 + k, start=1000 * (k + 1))
            self.m.add(f"Cand{k}", 500, [(100000 * (k + 1) + j, 50, 5) for j in range(3)], brand_id=100 + k)
        self.m.add_pool("Nouvelle", 2, brand_id=999)
        actions = [r.get("action") for r in self.tick(9)]
        self.assertIn("decouverte", actions, "la découverte tourne même avec des marques à mesurer")
        self.assertIn("mesure", actions)
        self.assertGreaterEqual(actions.count("decouverte"), 2, str(actions))


class Pacing(Base):
    def test_429_pauses_the_engine(self):
        self.seen("Alpha", 5, brand_id=1)
        self.m.add("Alpha", 300, [(i, 50, 5) for i in range(1000, 1005)], brand_id=1)
        self.m.fail = [429]
        res = P.run_once(self.con, T.load_config(), factory=self.m.factory, force=True)
        self.assertIn("429", res["error"])
        n = len(self.m.calls)
        self.assertEqual(P.run_once(self.con, T.load_config(), factory=self.m.factory)["reason"], "pause")
        self.assertEqual(len(self.m.calls), n, "aucune requête pendant la pause")
        self.assertGreaterEqual(P.STATE["next_at"], __import__("time").time() + 100)

    def test_one_action_per_turn(self):
        for i, name in enumerate(("A1", "A2", "A3")):
            self.seen(name, 5, brand_id=i + 1, start=100 * (i + 1))
            self.m.add(name, 100, [(10000 * (i + 1) + k, 50, 5) for k in range(5)], brand_id=i + 1)
        self.tick(1)
        self.assertEqual(len([c for c in self.m.calls if c[0] == "search"]), 1)

    def test_separate_session_from_live_feed(self):
        self.seen("Alpha", 5, brand_id=1)
        self.m.add("Alpha", 300, [(1000, 50, 5)], brand_id=1)
        self.tick(1)
        self.assertFalse(P._clients["www.vinted.fr"].inline_retry, "pas d'attente cachée dans le moteur")


class Page(Base):
    def test_opportunities_page_and_filter_creation(self):
        self.seen("Fulsap", 5, brand_id=4242)
        self.m.add("Fulsap", 800, [(i, 60, 20) for i in range(1000, 1030)], brand_id=4242)
        self.seen("Watchme", 5, brand_id=77, start=200)
        self.m.add("Watchme", 500, [(i, 30, 2) for i in range(3000, 3003)], brand_id=77)
        self.measure_all()
        self.m.sold |= set(range(1000, 1012))
        self.age(1.1)
        self.verify_all()
        self.age(7)
        srv = ThreadingHTTPServer(("127.0.0.1", 0), S.Handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{srv.server_address[1]}"
        try:
            html = urllib.request.urlopen(base + "/opportunities", timeout=10).read().decode()
            form = urllib.request.urlopen(base + "/filters/new?discover=Fulsap&brand_id=4242", timeout=10).read().decode()
            h = json.loads(urllib.request.urlopen(base + "/api/health", timeout=10).read())
        finally:
            srv.shutdown()
            srv.server_close()
        cards = {c["name"]: c for c in op_data(html)}
        self.assertEqual(cards["Fulsap"]["source"], "pepite")
        self.assertEqual(cards["Fulsap"]["create"], "/filters/new?discover=Fulsap&brand_id=4242")
        self.assertIn("brand_ids[]=4242", cards["Fulsap"]["vinted"])
        self.assertEqual(cards["Watchme"]["source"], "observation")
        self.assertEqual(cards["Watchme"]["needed"], 7)
        self.assertNotIn("buy", cards["Fulsap"], "pas de prix d'achat max")
        self.assertIn("entre 300 et 15\u202f000 annonces", html)       # seuils affichés, format français
        self.assertIn("Fulsap #4242", form)            # filtre strict par identifiant de marque
        self.assertIn("Comment l’outil cherche de nouvelles marques", html)
        self.assertIn("recherches (", html)
        self.assertIn("pepites", json.dumps(h.get("threads") or {"pepites": 1}))

    def test_unreliable_price_is_said_not_invented(self):
        self.seen("Peu", 5, brand_id=9)
        self.m.add("Peu", 400, [(i, 90, 5) for i in range(1000, 1012)], brand_id=9)
        self.measure_all()
        self.m.sold |= {1000, 1001, 1002}
        self.age(1.1)
        self.verify_all()
        self.age(7)
        m = P.ranking(self.con, T.load_config())[0][0]
        self.assertFalse(m["price_reliable"])
        srv = ThreadingHTTPServer(("127.0.0.1", 0), S.Handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            html = urllib.request.urlopen(f"http://127.0.0.1:{srv.server_address[1]}/opportunities", timeout=10).read().decode()
        finally:
            srv.shutdown()
            srv.server_close()
        self.assertIn("prix non fiable", html)          # texte de la carte quand le prix n'est pas fiable
        self.assertIsNone({c["name"]: c for c in op_data(html)}["Peu"]["price"])


class Supervisor(unittest.TestCase):
    def test_every_thread_has_a_restart_counter(self):
        bg = S.Background()
        self.assertEqual(set(bg.restarts), set(bg.targets))
        self.assertIn("pepites", bg.targets)
        bg.threads = {"exploration": threading.Thread(target=lambda: None)}
        bg.threads["exploration"].start()
        bg.threads["exploration"].join()
        bg._spawn = lambda name: None
        bg.stop_event = threading.Event()
        # un tour de supervision avec un fil « exploration » mort ne doit pas lever KeyError
        bg.check_every = 0.01
        t = threading.Thread(target=bg._supervise, daemon=True)
        t.start()
        import time
        time.sleep(0.1)
        bg.stop_event.set()
        t.join(1)
        self.assertGreaterEqual(bg.restarts["exploration"], 1)
        self.assertFalse(t.is_alive())


if __name__ == "__main__":
    unittest.main()


class VintedCap(Base):
    """Vinted plafonne total_entries à 960 : ce n'est pas l'offre réelle."""

    def setUp(self):
        super().setUp()
        self.seen("Gemo", 5, brand_id=11, start=7000)
        self.seen("Niche", 5, brand_id=12, start=7100)
        self.seen("Mystere", 5, brand_id=13, start=7200)

    def test_saturated_total_is_replaced_by_listing_flow(self):
        many = [(i, 60, 3) for i in range(1, 97)]
        self.m.add("Gemo", 960, many, brand_id=11, step_h=0.05)          # 96 annonces en ~5 h : énorme
        self.m.add("Niche", 960, [(i + 200, 60, 3) for i in range(96)], brand_id=12, step_h=24)  # 96 en 95 jours
        self.m.add("Mystere", 960, [(i + 400, 60, 3) for i in range(96)], brand_id=13)          # pas de date
        self.measure_all()
        self.assertEqual(self.brand("gemo")["status"], "grand_public")
        niche = self.brand("niche")
        self.assertEqual(niche["status"], "observation")
        self.assertLess(niche["supply"], 960)
        self.assertEqual(niche["supply_exact"], 0)
        self.assertEqual(self.brand("mystere")["status"], "grand_public", "plafond sans date : prudence")

    def test_helpers(self):
        self.assertTrue(P.saturated(960, {"per_page": 96}))
        self.assertFalse(P.saturated(959, {"per_page": 96}))
        self.assertFalse(P.saturated(12000, {"per_page": 96}), "un vrai total multiple de 96 n'est pas le plafond")
        self.assertFalse(P.saturated(800, {}))
        self.assertIsNone(P.flow_estimate([{"id": 1}] * 50))

    def test_old_measurements_at_cap_are_redone(self):
        P.sync_brands(self.con, T.load_config())
        self.con.execute("UPDATE pep_brands SET status='observation', supply=960, supply_exact=0 WHERE key='niche'")
        self.con.commit()
        P.ensure(self.con)
        self.assertEqual(self.brand("niche")["status"], "candidat")
        self.assertIsNone(self.brand("niche")["supply"])

    def test_cheap_chains_are_mainstream(self):
        big = P.mainstream({"marques_grand_public": ["Maison Test"]})
        for n in ("gémo", "jennyfer", "pimkie", "okaïdi", "sergent major", "orchestra", "maison test", "nike"):
            self.assertIn(n, big)
