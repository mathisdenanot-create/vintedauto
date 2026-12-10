"""Régression des filtres : URL Vinted → API, formulaire → URL, validation, libellés."""
import unittest
from urllib.parse import parse_qs, urlparse

from helpers import T, TempEnv, add_tracker
import server as S


def q(url):
    return parse_qs(urlparse(url).query)


class UrlToParams(unittest.TestCase):
    def test_list_params_become_attributes(self):
        dom, p = T.url_to_params("https://www.vinted.fr/catalog?search_text=jean&brand_ids[]=53&brand_ids[]=88"
                                 "&size_ids[]=207&status_ids[]=2&color_ids[]=1&catalog[]=5&price_to=40")
        self.assertEqual(dom, "www.vinted.fr")
        self.assertEqual(p["attribute_ids[brand]"], "53,88")
        self.assertEqual(p["attribute_ids[size]"], "207")
        self.assertEqual(p["attribute_ids[status]"], "2")
        self.assertEqual(p["attribute_ids[color]"], "1")
        self.assertEqual(p["attribute_ids[catalog]"], "5")
        self.assertEqual(p["order"], "newest_first")

    def test_path_criteria(self):
        p = T.url_to_params("vinted.fr/brand/362-carhartt")[1]
        self.assertEqual(p["attribute_ids[brand]"], "362")
        p = T.url_to_params("https://www.vinted.de/catalog/1904-women")[1]
        self.assertEqual(p["attribute_ids[catalog]"], "1904")

    def test_rejects_non_search_pages_and_other_sites(self):
        for bad in ("https://www.vinted.fr/items/123-veste", "https://www.vinted.fr/member/42",
                    "https://www.leboncoin.fr/recherche?text=x", "https://evil-vinted.example.com/catalog"):
            with self.assertRaises(ValueError, msg=bad):
                T.url_to_params(bad)


class BuildFilterUrl(unittest.TestCase):
    def test_structured_fields_become_real_params_not_text(self):
        url = S.build_filter_url({"keywords": "veste wax", "gender": "5", "price_from": "10", "price_to": "80,5"},
                                 {"condition": ["2", "3"], "color": ["1"]})
        p = q(url)
        self.assertEqual(p["search_text"], ["veste wax"])
        self.assertEqual(p["catalog[]"], ["5"])
        self.assertEqual(p["status_ids[]"], ["2", "3"])
        self.assertEqual(p["color_ids[]"], ["1"])
        self.assertEqual(p["price_to"], ["80.5"])
        for word in ("Hommes", "Noir", "Très"):
            self.assertNotIn(word, p["search_text"][0])

    def test_pasted_url_keeps_its_advanced_criteria_and_adds_form_fields(self):
        url = S.build_filter_url({"url": "https://www.vinted.be/catalog/2050-jackets?size_ids[]=207&brand_ids[]=362"
                                         "&search_text=wax&price_to=100&order=price_low_to_high",
                                  "keywords": "barbour wax", "price_to": "60"}, {"color": ["1"]})
        u = urlparse(url)
        p = parse_qs(u.query)
        self.assertEqual(u.netloc, "www.vinted.be")
        self.assertEqual(p["size_ids[]"], ["207"])
        self.assertEqual(p["brand_ids[]"], ["362"])
        self.assertEqual(p["catalog[]"], ["2050"])
        self.assertEqual(p["color_ids[]"], ["1"])
        self.assertEqual(p["search_text"], ["wax barbour"])   # mots dédoublonnés
        self.assertEqual(p["price_to"], ["60"])               # le formulaire l'emporte
        self.assertEqual(p["order"], ["newest_first"])
        api = T.url_to_params(url)[1]
        self.assertEqual(api["attribute_ids[size]"], "207")

    def test_no_duplicate_params(self):
        url = S.build_filter_url({"url": "https://www.vinted.fr/catalog?status_ids[]=2&catalog[]=5", "gender": "5"},
                                 {"condition": ["2"]})
        p = q(url)
        self.assertEqual(p["status_ids[]"], ["2"])
        self.assertEqual(p["catalog[]"], ["5"])


class Validation(unittest.TestCase):
    def setUp(self):
        self.env = TempEnv()
        self.con = T.db()

    def tearDown(self):
        self.con.close()
        self.env.close()

    def errors(self, f, multi=None):
        return S.validate_filter(self.con, f, multi or {})[1]

    def test_valid(self):
        self.assertEqual(self.errors({"name": "Levi's", "keywords": "501"}), [])

    def test_duplicate_name_is_refused_case_insensitively(self):
        add_tracker(self.con, "Barbour", "https://www.vinted.fr/catalog?search_text=barbour")
        self.assertTrue(any("existe déjà" in e for e in self.errors({"name": "barbour", "keywords": "x"})))

    def test_prices(self):
        self.assertTrue(any("dépasse" in e for e in self.errors({"name": "a", "keywords": "x", "price_from": "50",
                                                                  "price_to": "10"})))
        self.assertTrue(any("nombre positif" in e for e in self.errors({"name": "a", "keywords": "x",
                                                                         "price_from": "abc"})))

    def test_too_broad_is_refused(self):
        self.assertTrue(any("trop large" in e for e in self.errors({"name": "a", "price_to": "20"})))

    def test_item_url_gives_clear_message(self):
        errs = self.errors({"name": "a", "url": "https://www.vinted.fr/items/123"})
        self.assertTrue(any("pas une recherche" in e for e in errs), errs)


class Labels(unittest.TestCase):
    def test_known_ids_are_named(self):
        labels = S.criteria_labels("https://www.vinted.fr/catalog?search_text=jean&catalog[]=5&status_ids[]=2"
                                   "&color_ids[]=12&price_from=5")
        self.assertIn("Catégorie : Hommes", labels)
        self.assertIn("État : Très bon état", labels)
        self.assertIn("Couleur : Blanc", labels)
        self.assertIn("Prix : 5–∞ €", labels)

    def test_brand_ids_use_names_learned_from_results(self):
        labels = S.criteria_labels("https://www.vinted.fr/catalog?brand_ids[]=362", (["Carhartt"], False))
        self.assertIn("Marque : Carhartt", labels)
        self.assertIn("Marque : 1 choix", S.criteria_labels("https://www.vinted.fr/catalog?brand_ids[]=362"))


if __name__ == "__main__":
    unittest.main()
