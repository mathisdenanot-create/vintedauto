"""Filtres d'achat : critères, formulaire, validation, sauvegarde, compteur 7 jours, recommandation, import/export."""
import json
import os
import sqlite3
import unittest
from datetime import timedelta

from helpers import T, L, TempEnv, add_tracker
import filtres as F

URL = ("https://www.vinted.fr/catalog?search_text=detroit&brand_ids[]=362&catalog[]=5&status_ids[]=2"
       "&size_ids[]=207&material_ids[]=44&price_to=45&order=price_low_to_high")


class Base(unittest.TestCase):
    def setUp(self):
        self.env = TempEnv(alerte_marge_min_eur=15, alerte_marge_min_pct=25, frais_protection_pct=5,
                           frais_protection_fixe=0.7, reco_ventes_min=5, reco_ecart_min_eur=3)
        self.con = T.db()

    def tearDown(self):
        self.con.close()
        self.env.close()

    def add_items(self, name, n, status="sold", price=60, hours_ago=1, start=1, created_offset=None):
        now = T.now()
        for i in range(start, start + n):
            first = T.iso(now - timedelta(hours=hours_ago))
            self.con.execute("""INSERT INTO items (id, tracker, domain, title, brand, price, currency, url, first_seen,
                                status, sold_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                             (i, name, "www.vinted.fr", f"A{i}", "Carhartt", price, "EUR", f"https://x/{i}", first,
                              status, T.iso(now) if status == "sold" else None))
        self.con.commit()


class Criteria(Base):
    def test_round_trip_keeps_unknown_params(self):
        c = F.criteria_from_url(URL)
        self.assertEqual(c["brand"], ["362"])
        self.assertEqual(c["size"], ["207"])
        self.assertEqual(c["price_to"], 45)
        self.assertIn(["material_ids[]", "44"], c["extra"])
        url = F.url_from_criteria(c)
        self.assertIn("material_ids%5B%5D=44", url)
        self.assertIn("order=newest_first", url)                       # ordre imposé par l'outil
        self.assertEqual(F.criteria_from_url(url)["brand"], ["362"])
        self.assertEqual(T.url_to_params(url)[1]["attribute_ids[material]"], "44")

    def test_domain_is_the_country(self):
        c = F.criteria_from_url("https://www.vinted.be/catalog?search_text=x")
        self.assertEqual(c["domain"], "www.vinted.be")
        self.assertTrue(F.url_from_criteria(c).startswith("https://www.vinted.be/"))
        self.assertIn(("pays", "Belgique"), F.pills(self.con, c))

    def test_pills_use_learned_labels_or_show_id(self):
        c = F.criteria_from_url(URL)
        self.assertIn(("brand", "Marque : #362"), F.pills(self.con, c))
        F.remember_labels(self.con, "brand", {"362": "Carhartt"})
        pills = dict(F.pills(self.con, c))
        self.assertEqual(pills["brand"], "Marque : Carhartt")
        self.assertEqual(pills["catalog"], "Catégorie : Hommes")
        self.assertEqual(pills["extra"], "+1 critère(s) Vinted")

    def test_parse_item_learns_ids_from_api(self):
        d = T.parse_item({"id": 9, "title": "x", "brand_title": "Carhartt", "brand_id": 362, "size_title": "M",
                          "size_id": 207, "catalog_id": 2050, "price": "10"}, "https://www.vinted.fr")
        T.insert_item(self.con, "A", "www.vinted.fr", d, T.iso(T.now()))
        self.assertEqual(F.labels(self.con, "brand")["362"], "Carhartt")
        self.assertEqual(F.labels(self.con, "size")["207"], "M")
        row = self.con.execute("SELECT brand_id, size_id, catalog_id FROM items WHERE id=9").fetchone()
        self.assertEqual(tuple(row), (362, 207, 2050))


class Form(Base):
    def form(self, **kw):
        f = {"name": "Test", "url": "", "has_catalog": "1", "has_brand": "1", "has_status": "1", "has_size": "1",
             "has_color": "1", "active": "1", "search_text": "", "domain": "www.vinted.fr", "price_to": "", "price_from": ""}
        multi = {}
        for k, v in kw.items():
            if isinstance(v, list):
                multi[k] = v
            else:
                f[k] = v
        return F.from_form(self.con, f, multi)

    def test_known_brand_becomes_strict_filter(self):
        F.remember_labels(self.con, "brand", {"362": "Carhartt"})
        data, errors, warnings = self.form(brand=["carhartt"])
        self.assertEqual(data["criteria"]["brand"], ["362"])
        self.assertEqual((errors, warnings), ([], []))

    def test_suggestion_with_id(self):
        data, _, _ = self.form(brand=["Arc'teryx #319"])
        self.assertEqual(data["criteria"]["brand"], ["319"])
        self.assertEqual(data["meta"]["labels"]["brand"]["319"], "Arc'teryx")

    def test_unknown_brand_goes_to_text_with_warning(self):
        data, errors, warnings = self.form(search_text="veste", brand=["Marque Inconnue"])
        self.assertEqual(data["criteria"]["brand"], [])
        self.assertEqual(data["criteria"]["search_text"], "veste Marque Inconnue")
        self.assertTrue(warnings and "texte" in warnings[0])

    def test_unknown_size_is_refused_not_faked(self):
        _, errors, _ = self.form(search_text="x", size=["XXL"])
        self.assertTrue(any("Taille « XXL » inconnue" in e for e in errors))

    def test_edit_keeps_imported_advanced_params(self):
        data, errors, _ = self.form(url=URL, search_text="detroit", brand=["#362"], size=["207"], catalog=["5"],
                                    status=["2", "3"], price_to="50")
        self.assertEqual(errors, [])
        c = data["criteria"]
        self.assertEqual(c["status"], ["2", "3"])
        self.assertEqual(c["price_to"], 50)
        self.assertIn(["material_ids[]", "44"], c["extra"])

    def test_clearing_lists_really_clears(self):
        data, _, _ = self.form(url=URL, search_text="detroit")
        for k in ("brand", "size", "catalog", "status", "color"):
            self.assertEqual(data["criteria"][k], [], k)

    def test_bad_price(self):
        _, errors, _ = self.form(search_text="x", price_to="abc")
        self.assertTrue(any("nombre positif" in e for e in errors))


class SaveValidate(Base):
    def data(self, name="A", **kw):
        d = {"name": name, "folder": "", "criteria": F.criteria_from_url(URL), "active": True, "live": True,
             "bot_vtools": False, "bot_kops": False, "meta": {}}
        d.update(kw)
        return d

    def test_duplicate_name_refused_except_when_editing_itself(self):
        F.save(self.con, self.data("Carhartt"))
        self.assertTrue(any("existe déjà" in e for e in F.validate(self.con, self.data("carhartt"))))
        self.assertEqual(F.validate(self.con, self.data("Carhartt"), editing="Carhartt"), [])
        self.assertEqual(F.validate(self.con, self.data("CARHARTT"), editing="Carhartt"), [])

    def test_too_broad_and_prices(self):
        c = F.criteria_from_url("https://www.vinted.fr/catalog?price_to=10")
        self.assertTrue(any("trop large" in e for e in F.validate(self.con, self.data(criteria=c))))
        c = F.criteria_from_url(URL)
        c["price_from"] = 80
        self.assertTrue(any("dépasse" in e for e in F.validate(self.con, self.data(criteria=c))))

    def test_rename_moves_items_and_bot_data(self):
        F.save(self.con, self.data("Old"))
        self.add_items("Old", 3)
        self.con.execute("INSERT INTO bot_hits VALUES ('kops','Old',1,'u','t','b',1,?)", (T.iso(T.now()),))
        rev = F.get(self.con, "Old")["rev"]
        F.save(self.con, self.data("New"), editing="Old")
        self.assertIsNone(F.get(self.con, "Old"))
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM items WHERE tracker='New'").fetchone()[0], 3)
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM bot_hits WHERE tracker='New'").fetchone()[0], 1)
        self.assertEqual(F.get(self.con, "New")["rev"], rev)       # nom seul : critères inchangés, pas de resynchro

    def test_criteria_change_bumps_revision(self):
        F.save(self.con, self.data("A"))
        c = F.criteria_from_url(URL)
        c["price_to"] = 99
        F.save(self.con, self.data("A", criteria=c), editing="A")
        self.assertEqual(F.get(self.con, "A")["rev"], 2)

    def test_inactive_filter_is_not_collected_nor_live(self):
        F.save(self.con, self.data("Off", active=False))
        T.collect(self.con, T.load_config())                       # ne doit rien demander à Vinted
        self.assertTrue(any("Aucun filtre actif" in x for x in self.env.logs))
        feed = L.Feed(lambda *_: None, con=self.con, client_factory=lambda d, c: self.fail("aucune requête attendue"))
        feed.step()
        self.assertEqual(feed.watches, {})


class Fallen(Base):
    def test_backfill_excluded_bots_merged_and_deduplicated(self):
        add_tracker(self.con, "A", URL)
        self.con.execute("UPDATE trackers SET created_at=? WHERE name='A'", (T.iso(T.now() - timedelta(days=3)),))
        self.add_items("A", 5, status="active", hours_ago=3 * 24 - 0.1, start=1)   # premier relevé : exclu
        self.add_items("A", 4, status="active", hours_ago=2, start=100)           # nouveautés locales
        now = T.iso(T.now())
        for bot, ids in (("vtools", [100, 101, 500]), ("kops", [500, 501])):
            for i in ids:
                self.con.execute("INSERT INTO bot_hits VALUES (?,?,?,?,?,?,?,?)", (bot, "A", i, "u", "t", "b", 1, now))
        self.con.execute("INSERT INTO bot_hits VALUES ('kops','A',999,'u','t','b',1,?)",
                         (T.iso(T.now() - timedelta(days=9)),))          # trop vieux
        f = F.fallen_7d(self.con, F.get(self.con, "A"))
        self.assertEqual(f["local"], 4)
        self.assertEqual(f["bots"], {"vtools": 3, "kops": 2})
        self.assertEqual(f["total"], 6)                                 # 100-103 + 500 + 501
        self.assertEqual(f["bots_only"], 2)


class Recommend(Base):
    def test_insufficient_sales(self):
        add_tracker(self.con, "A", URL)
        self.add_items("A", 3)
        r = F.recommend(self.con, T.load_config(), F.get(self.con, "A"))
        self.assertFalse(r["ok"])
        self.assertIn("il en faut 5", r["reason"])

    def test_math_and_actions(self):
        add_tracker(self.con, "A", URL)                                 # prix max actuel 45
        self.add_items("A", 10, price=100)
        r = F.recommend(self.con, T.load_config(), F.get(self.con, "A"))
        # revente 100 : total max = min(100-15, 100/1.25) = 80 ; prix = (80-0,70)/1,05 = 75,5 -> 75
        self.assertTrue(r["ok"])
        self.assertEqual(r["price"], 75)
        self.assertEqual(r["action"], "raise")
        self.assertIn("100 €", r["why"])
        F.set_price_max(self.con, "A", 74)
        self.assertEqual(F.recommend(self.con, T.load_config(), F.get(self.con, "A"))["action"], "keep")
        F.set_price_max(self.con, "A", 120)
        self.assertEqual(F.recommend(self.con, T.load_config(), F.get(self.con, "A"))["action"], "lower")

    def test_set_price_max_bumps_revision_and_keeps_criteria(self):
        add_tracker(self.con, "A", URL)
        F.set_price_max(self.con, "A", 70)
        row = F.get(self.con, "A")
        c = F.criteria_from_url(row["url"])
        self.assertEqual((c["price_to"], c["brand"], row["rev"]), (70, ["362"], 2))


class ImportExport(Base):
    def test_export_then_import_round_trip(self):
        F.remember_labels(self.con, "brand", {"362": "Carhartt"})
        F.save(self.con, {"name": "A", "folder": "Workwear", "criteria": F.criteria_from_url(URL), "active": True,
                          "live": False, "bot_vtools": True, "bot_kops": False, "meta": {}})
        exp = F.export_all(self.con)
        self.assertEqual(exp["filters"][0]["labels"], {"brand": {"362": "Carhartt"}, "catalog": {"5": "Hommes"}})
        rep = F.run_import(self.con, F.parse_import(json.dumps(exp)))
        self.assertEqual(rep["created"], ["A (2)"])                    # nom déjà pris : renommé
        b = F.get(self.con, "A (2)")
        self.assertEqual((b["folder"], b["bot_vtools"], b["live"], b["url"]),
                         ("Workwear", 1, 0, F.get(self.con, "A")["url"]))

    def test_skip_conflicts_and_report_errors(self):
        add_tracker(self.con, "Detroit", URL)
        text = "\n".join([URL, "https://www.vinted.fr/items/1", "# commentaire", "https://www.vinted.fr/catalog?search_text=501"])
        rep = F.run_import(self.con, F.parse_import(text), on_conflict="skip")
        self.assertEqual(rep["skipped"], ["Detroit"])
        self.assertEqual(rep["created"], ["501"])
        self.assertEqual(len(rep["errors"]), 1)

    def test_same_names_inside_one_import(self):
        rep = F.run_import(self.con, [{"name": "X", "url": URL}, {"name": "x", "url": URL}])
        self.assertEqual(rep["created"], ["X", "x (2)"])

    def test_undo_removes_only_that_import(self):
        add_tracker(self.con, "Mien", URL)
        rep = F.run_import(self.con, [{"name": "I1", "url": URL}, {"name": "I2", "url": URL}])
        self.add_items("I1", 2)
        self.assertEqual(F.last_import(self.con)["id"], rep["batch"])
        self.assertEqual(sorted(F.undo_import(self.con, rep["batch"])), ["I1", "I2"])
        self.assertIsNotNone(F.get(self.con, "Mien"))
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM items WHERE tracker='I1'").fetchone()[0], 0)
        with self.assertRaises(ValueError):
            F.undo_import(self.con, rep["batch"])
        self.assertIsNone(F.last_import(self.con))

    def test_invalid_inputs(self):
        for bad in ("", "{oops", '{"filters": 3}'):
            with self.assertRaises(ValueError):
                F.parse_import(bad)


class Migration(unittest.TestCase):
    def test_old_database_is_upgraded_without_data_loss(self):
        env = TempEnv()
        try:
            raw = sqlite3.connect(T.DB_PATH)
            raw.executescript("""CREATE TABLE trackers (name TEXT PRIMARY KEY, url TEXT NOT NULL, created_at TEXT NOT NULL);
                CREATE TABLE items (id INTEGER NOT NULL, tracker TEXT NOT NULL, domain TEXT NOT NULL, title TEXT, brand TEXT,
                size TEXT, condition TEXT, price REAL, currency TEXT, url TEXT, photo TEXT, seller_id INTEGER,
                seller_login TEXT, first_seen TEXT NOT NULL, last_checked TEXT, status TEXT NOT NULL DEFAULT 'active',
                sold_at TEXT, PRIMARY KEY (id, tracker));
                INSERT INTO trackers VALUES ('Ancien', 'https://www.vinted.fr/catalog?search_text=x', '2026-01-01T00:00:00Z');
                INSERT INTO items (id, tracker, domain, first_seen, status) VALUES (1, 'Ancien', 'www.vinted.fr',
                '2026-01-01T00:00:00Z', 'sold');""")
            raw.close()
            con = T.db()
            row = F.get(con, "Ancien")
            self.assertEqual((row["active"], row["folder"], row["bot_vtools"], row["rev"]), (1, "", 0, 1))
            self.assertEqual(con.execute("SELECT COUNT(*) FROM items").fetchone()[0], 1)
            for table in ("bot_hits", "bot_sync", "bot_state", "import_batches", "ref_labels"):
                con.execute(f"SELECT * FROM {table}")
            con.close()
            T.db().close()                                              # migration idempotente
            self.assertTrue(os.path.exists(T.DB_PATH))
        finally:
            env.close()


if __name__ == "__main__":
    unittest.main()
