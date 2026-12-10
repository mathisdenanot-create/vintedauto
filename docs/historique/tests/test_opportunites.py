"""Page Opportunités : pas de marques trop bon marché (pas de bénéfice) ni de grandes marques par défaut."""
import threading
import unittest
import urllib.request
from datetime import timedelta
from http.server import ThreadingHTTPServer

from helpers import T, TempEnv, add_tracker, op_data
import pepites as P
import server as S
from test_pepites import Base as PepBase


def fill(con, brand, price, n=40, sold=20, title="veste homme", tracker="Mon filtre", start=1):
    """n annonces de la marque, dont `sold` vendues en 1 jour au prix `price`."""
    now = T.now()
    for i in range(start, start + n):
        is_sold = i - start < sold
        con.execute("""INSERT INTO items (id, tracker, domain, title, brand, price, currency, url, first_seen, status, sold_at, favs)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (i, tracker, "www.vinted.fr", f"{brand} {title} {i}", brand, price, "EUR", "u",
                     T.iso(now - timedelta(days=3)), "sold" if is_sold else "active",
                     T.iso(now - timedelta(days=2)) if is_sold else None, 12))
    con.commit()


class Tables(unittest.TestCase):
    def setUp(self):
        self.env = TempEnv(opportunite_prix_min=25)
        self.con = T.db()
        fill(self.con, "Ralph Lauren", 80, start=1)
        fill(self.con, "Barbour", 120, start=1000)
        fill(self.con, "Schott", 150, start=2000)
        fill(self.con, "Cheapo", 5, start=3000)            # se vend très bien… à 5 €
        fill(self.con, "Fulsap", 60, start=4000)

    def tearDown(self):
        self.con.close()
        self.env.close()

    def names(self, rows, key="name"):
        return {r[key] for r in rows}

    def test_brand_table_excludes_cheap_and_big_brands(self):
        brands = self.names([r for r in S.opportunity_rows(self.con, 40, T.load_config()) if r["kind"] == "marque"])
        self.assertEqual(brands, {"Fulsap"})
        with_big = self.names([r for r in S.opportunity_rows(self.con, 40, T.load_config(), include_big=True)
                               if r["kind"] == "marque"])
        self.assertEqual(with_big, {"Fulsap", "Ralph Lauren", "Barbour", "Schott"})
        self.assertNotIn("Cheapo", with_big, "trop bon marché, même en affichant les grandes marques")

    def test_product_trends_no_longer_dominated_by_big_brands(self):
        trends = S.product_trend_rows(self.con, T.load_config(), 30)
        self.assertEqual({r["brand"] for r in trends}, {"Fulsap"})
        self.assertTrue(all(r["resale"] >= 25 for r in trends))
        with_big = {r["brand"] for r in S.product_trend_rows(self.con, T.load_config(), 30, include_big=True)}
        self.assertEqual(with_big, {"Fulsap", "Ralph Lauren", "Barbour", "Schott"})

    def test_keywords_ignore_big_brand_listings(self):
        fill(self.con, "Fulsap", 60, n=12, sold=6, title="doudoune", start=10000)
        fill(self.con, "Ralph Lauren", 90, n=12, sold=6, title="doudoune", start=11000)
        words = [r for r in S.opportunity_rows(self.con, 40, T.load_config()) if r["kind"] == "mot"]
        doudoune = next(r for r in words if r["name"] == "doudoune")
        self.assertEqual(doudoune["total"], 12, "seulement Fulsap, sans les annonces Ralph Lauren")

    def test_measured_mainstream_brand_is_excluded_even_if_not_listed(self):
        fill(self.con, "Inconnue Mais Enorme", 70, start=5000)
        P.ensure(self.con)
        self.con.execute("""INSERT INTO pep_brands (key, name, status, first_seen, supply)
                            VALUES ('inconnue mais enorme', 'Inconnue Mais Enorme', 'grand_public', ?, 90000)""",
                         (T.iso(T.now()),))
        self.con.commit()
        brands = self.names([r for r in S.opportunity_rows(self.con, 40, T.load_config()) if r["kind"] == "marque"])
        self.assertNotIn("Inconnue Mais Enorme", brands)

    def test_categories_and_discovery_respect_price_floor(self):
        fill(self.con, "Lowcost", 4, n=30, sold=10, title="t-shirt femme", start=6000)
        cats = {r["name"] for r in S.category_trend_rows(self.con, 12, T.load_config())}
        self.assertNotIn("t-shirt · femme", cats)
        fill(self.con, "Explo Cheap", 6, n=15, sold=0, title="veste", tracker="__exploration__", start=7000)
        fill(self.con, "Explo Good", 45, n=15, sold=0, title="veste", tracker="__exploration__", start=8000)
        fill(self.con, "Nike", 45, n=15, sold=0, title="veste", tracker="__exploration__", start=9000)
        cand = {r["brand"] for r in S.discovery_candidates(self.con, 12, T.load_config())}
        self.assertEqual(cand, {"Explo Good"})

    def test_threshold_is_configurable(self):
        T.save_config({"opportunite_prix_min": 3})
        brands = self.names([r for r in S.opportunity_rows(self.con, 40, T.load_config()) if r["kind"] == "marque"])
        self.assertIn("Cheapo", brands)

    def get(self, path):
        srv = ThreadingHTTPServer(("127.0.0.1", 0), S.Handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            return urllib.request.urlopen(f"http://127.0.0.1:{srv.server_address[1]}{path}", timeout=10).read().decode()
        finally:
            srv.shutdown()
            srv.server_close()

    def test_page_brands_first_default_and_toggle(self):
        html = self.get("/opportunities")
        names = {b["name"] for b in op_data(html)}
        self.assertEqual(names, {"Fulsap"})
        self.assertIn("d’au moins 25 €", html)
        self.assertIn("Afficher aussi les grandes marques", html)
        self.assertLess(html.index('id="opcards"'), html.index("Produits précis qui se vendent"), "marques en premier")
        big = {b["name"] for b in op_data(self.get("/opportunities?grandes=1"))}
        self.assertEqual(big, {"Fulsap", "Ralph Lauren", "Barbour", "Schott"})
        self.assertNotIn("Cheapo", big)

    def test_brands_already_in_my_filters_are_not_proposed(self):
        add_tracker(self.con, "Mes Fulsap", "https://www.vinted.fr/catalog?search_text=fulsap%20veste")
        self.assertEqual(op_data(self.get("/opportunities")), [])
        trends = S.product_trend_rows(self.con, T.load_config(), 30)
        self.assertEqual(trends, [], "pas de produit d'une marque déjà suivie")

    def test_brand_targeted_by_id_is_excluded(self):
        import filtres as F
        F.remember_labels(self.con, "brand", {"4242": "Fulsap"})
        add_tracker(self.con, "Strict", "https://www.vinted.fr/catalog?brand_ids[]=4242")
        self.assertEqual(op_data(self.get("/opportunities")), [])

    def test_cards_carry_what_the_ui_needs(self):
        b = op_data(self.get("/opportunities"))[0]
        for k in ("name", "source", "score", "rate", "days", "price", "supply", "rarity", "create", "vinted",
                  "source_label", "confidence"):
            self.assertIn(k, b)
        self.assertEqual(b["source"], "collecte")
        self.assertTrue(b["create"].startswith("/filters/new?discover=Fulsap"))


class PepitesPrice(PepBase):
    def test_cheap_brand_is_not_followed(self):
        self.seen("Cheapo", 5, brand_id=31)
        self.m.add("Cheapo", 2000, [(i, 5, 40) for i in range(1000, 1020)], brand_id=31)
        self.measure_all()
        self.assertEqual(self.brand("cheapo")["status"], "trop_bon_marche")
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM pep_items").fetchone()[0], 0, "aucune requête de suivi gaspillée")

    def test_ranked_pepite_with_low_reliable_sale_price_is_dropped(self):
        T.save_config({"opportunite_prix_min": 25})
        self.seen("Mixte", 5, brand_id=32)
        # affichées à 30 € (passe le filtre d'entrée) mais vendues à 12 € : rien à gagner
        self.m.add("Mixte", 900, [(i, 30 if i >= 1012 else 12, 20) for i in range(1000, 1030)], brand_id=32)
        self.measure_all()
        self.m.sold |= set(range(1000, 1012))
        self.age(1.1)
        self.verify_all()
        self.age(7)
        ranked, watching, _ = P.ranking(self.con, T.load_config())
        self.assertEqual([m["name"] for m in ranked + watching], [])

    def test_good_price_brand_still_ranked(self):
        self.seen("Fulsap", 5, brand_id=4242)
        self.m.add("Fulsap", 800, [(i, 60, 20) for i in range(1000, 1030)], brand_id=4242)
        self.measure_all()
        self.m.sold |= set(range(1000, 1015))
        self.age(1.1)
        self.verify_all()
        self.age(7)
        self.assertEqual([m["name"] for m in P.ranking(self.con, T.load_config())[0]], ["Fulsap"])

    def test_barbour_schott_ralph_are_grand_public(self):
        big = P.mainstream(T.load_config())
        for b in ("ralph lauren", "polo ralph lauren", "barbour", "schott", "schott nyc"):
            self.assertIn(b, big)


if __name__ == "__main__":
    unittest.main()


class Rotation(unittest.TestCase):
    def test_all_clothing_types_and_styles(self):
        import discovery as Dv
        import pepites as P2
        for qs in ([q for q, _ in Dv.QUERIES], list(P2.BASE_QUERIES)):
            for q in ("pull", "jean", "baskets", "sac", "streetwear", "techwear", "japonais"):
                self.assertIn(q, qs)
            self.assertLessEqual(sum("doudoune" in q for q in qs), 1)

    def test_exploration_resumes_with_least_recent_query(self):
        import discovery as Dv
        env = TempEnv()
        self.addCleanup(env.close)
        if True:
            con = T.db()
            first = Dv.next_query(con)
            con.execute("INSERT INTO discovery_runs(query, started_at, status) VALUES (?,?, 'ok')", (first, "2026-01-01T00:00:00"))
            for q, _ in Dv.QUERIES:
                if q != first:
                    con.execute("INSERT INTO discovery_runs(query, started_at, status) VALUES (?,?, 'ok')", (q, "2026-02-01T00:00:00"))
            con.commit()
            self.assertEqual(Dv.next_query(con), first, "la plus ancienne repasse, même après redémarrage")
