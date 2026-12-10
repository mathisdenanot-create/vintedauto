"""API et pages des filtres d'achat + pont local des bots (V-Tools, Kops), via le vrai serveur HTTP."""
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
from datetime import timedelta
from http.server import ThreadingHTTPServer

from helpers import T, TempEnv, add_tracker
import bots as B
import filtres as F
import server as S

URL = "https://www.vinted.fr/catalog?search_text=detroit&brand_ids[]=362&catalog[]=5&price_to=45"


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **kw):
        return None


class Api(unittest.TestCase):
    def setUp(self):
        self.env = TempEnv(reco_ventes_min=5)
        self.con = T.db()
        add_tracker(self.con, "Carhartt", URL)
        self.con.execute("UPDATE trackers SET folder='Workwear', bot_vtools=1 WHERE name='Carhartt'")
        F.remember_labels(self.con, "brand", {"362": "Carhartt"})
        now = T.now()
        for i in range(1, 11):
            self.con.execute("""INSERT INTO items (id, tracker, domain, title, brand, price, currency, url, first_seen,
                                status, sold_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                             (i, "Carhartt", "www.vinted.fr", f"A{i}", "Carhartt", 100, "EUR", f"https://x/{i}",
                              T.iso(now - timedelta(hours=1)), "sold", T.iso(now)))
        self.con.commit()
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), S.Handler)
        self.base = f"http://127.0.0.1:{self.srv.server_address[1]}"
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.opener = urllib.request.build_opener(NoRedirect)
        self.token = B.token()

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        self.con.close()
        self.env.close()

    # -- outils -------------------------------------------------------------------------
    def req(self, method, path, data=None, headers=None, json_body=None):
        body = None
        h = {"Origin": "http://127.0.0.1"}
        h.update(headers or {})
        if json_body is not None:
            body = json.dumps(json_body).encode()
            h["Content-Type"] = "application/json"
        elif data is not None:
            body = urllib.parse.urlencode(data, doseq=True).encode()
        r = urllib.request.Request(self.base + path, data=body, method=method, headers=h)
        try:
            resp = self.opener.open(r, timeout=10)
            return resp.status, resp.read().decode("utf-8"), resp.headers
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode("utf-8"), e.headers

    def bot(self, method, bot, action, body=None, token=True):
        h = {"X-VT-Token": self.token} if token else {}
        h["Origin"] = "chrome-extension://abcdef"
        code, txt, headers = self.req(method, f"/api/bots/{bot}/{action}", headers=h, json_body=body)
        return code, json.loads(txt), headers

    # -- pages ------------------------------------------------------------------------------
    def test_list_page(self):
        code, html, _ = self.req("GET", "/filters")
        self.assertEqual(code, 200)
        for marker in ("Filtres d'achat", "V-Tools", "Kops", "Importer", "+ Nouveau filtre", "Workwear",
                       "Marque : Carhartt", "Tous", "Actifs", "Inactifs", "Tout replier", "Tombées 7 j",
                       "Non connecté", "data-toggle=\"active\""):
            self.assertIn(marker, html, marker)
        self.assertIn("↑ 75 €", html)                               # recommandation : 45 -> 75 €

    def test_form_pages(self):
        for path in ("/filters/new", "/new", "/filters/edit?name=Carhartt"):
            code, html, _ = self.req("GET", path)
            self.assertEqual(code, 200, path)
            self.assertIn("Importer une recherche Vinted", html)
        html = self.req("GET", "/filters/edit?name=Carhartt")[1]
        self.assertIn("Tu peux monter à <b>75 €</b>", html)
        self.assertIn("V-Tools : non connecté, envoi à la prochaine connexion", html)
        self.assertEqual(self.req("GET", "/filters/edit?name=Nope")[0], 303)

    @unittest.skipUnless(shutil.which("node"), "node absent")
    def test_inline_javascript_is_valid(self):
        for path in ("/filters", "/filters/new", "/filters/edit?name=Carhartt"):
            for n, js in enumerate(re.findall(r"<script>(.*?)</script>", self.req("GET", path)[1], re.S)):
                with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False, encoding="utf-8") as f:
                    f.write(js)
                try:
                    r = subprocess.run(["node", "--check", f.name], capture_output=True, text=True)
                finally:
                    os.unlink(f.name)
                self.assertEqual(r.returncode, 0, f"{path} #{n}: {r.stderr[-300:]}")

    # -- formulaire -------------------------------------------------------------------------
    def base_form(self, **kw):
        f = {"editing": "", "url": "", "has_catalog": "1", "has_brand": "1", "has_status": "1", "has_size": "1",
             "has_color": "1", "name": "Levis", "folder": "Denim", "active": "1", "live": "1", "search_text": "501",
             "domain": "www.vinted.fr", "price_from": "", "price_to": "30"}
        f.update(kw)
        return f

    def test_create_edit_and_errors(self):
        code, _, h = self.req("POST", "/filters/save", self.base_form(brand=["Levi's #88"], status=["2"], bot_kops="1"))
        self.assertEqual(code, 303)
        row = F.get(self.con, "Levis")
        self.assertEqual((row["folder"], row["bot_kops"], row["bot_vtools"]), ("Denim", 1, 0))
        c = F.criteria_from_url(row["url"])
        self.assertEqual((c["brand"], c["status"], c["price_to"]), (["88"], ["2"], 30))
        # doublon (casse différente) : refusé, saisie conservée
        code, html, _ = self.req("POST", "/filters/save", self.base_form(name="levis", search_text="autre"))
        self.assertEqual(code, 400)
        self.assertIn("existe déjà", html)
        self.assertIn('value="autre"', html)
        # modification + renommage
        code, _, _ = self.req("POST", "/filters/save", self.base_form(editing="Levis", name="Levi's 501", url=row["url"],
                                                                     price_to="35"))
        self.assertEqual(code, 303)
        self.assertIsNone(F.get(self.con, "Levis"))
        self.assertEqual(F.criteria_from_url(F.get(self.con, "Levi's 501")["url"])["price_to"], 35)

    def test_preview_and_parse(self):
        code, body, _ = self.req("POST", "/api/filters/preview", self.base_form(name="", brand=["Inconnue"]))
        r = json.loads(body)
        self.assertEqual(r["errors"], [])
        self.assertTrue(r["warnings"])
        self.assertIn("« 501 Inconnue »", r["pills"])
        self.assertIn("niche", r)
        r = json.loads(self.req("POST", "/api/filters/parse", {"url": URL})[1])
        self.assertEqual(r["criteria"]["brand"], ["362"])
        self.assertEqual(r["labels"]["brand"], {"362": "Carhartt"})
        r = json.loads(self.req("POST", "/api/filters/parse", {"url": "https://www.vinted.fr/items/1"})[1])
        self.assertIn("pas une recherche", r["error"])

    # -- actions de ligne ---------------------------------------------------------------------
    def test_toggle_delete_duplicate(self):
        code, body, _ = self.req("POST", "/filters/toggle", {"name": "Carhartt", "field": "active"})
        self.assertEqual(json.loads(body)["active"], False)
        self.assertEqual(self.req("POST", "/filters/toggle", {"name": "Carhartt", "field": "url"})[0], 400)
        self.assertEqual(self.req("POST", "/filters/toggle", {"name": "Nope", "field": "active"})[0], 404)
        code, _, h = self.req("POST", "/filters/duplicate", {"name": "Carhartt"})
        self.assertEqual(code, 303)
        dup = F.get(self.con, "Carhartt (copie)")
        self.assertEqual(dup["active"], 0)
        self.assertEqual(F.criteria_from_url(dup["url"]), F.criteria_from_url(F.get(self.con, "Carhartt")["url"]))
        self.assertEqual(self.req("POST", "/filters/delete", {"name": "Carhartt (copie)"})[0], 303)
        self.assertIsNone(F.get(self.con, "Carhartt (copie)"))

    def test_apply_recommendation_reports_real_bot_state(self):
        code, _, h = self.req("POST", "/filters/apply-reco", {"name": "Carhartt"})
        self.assertEqual(code, 303)
        self.assertIn("V-Tools%20%3A%20non%20connect", h["Location"])
        self.assertEqual(F.criteria_from_url(F.get(self.con, "Carhartt")["url"])["price_to"], 75)

    def test_export_import_undo(self):
        code, body, h = self.req("GET", "/filters/export.json")
        self.assertIn("attachment", h["Content-Disposition"])
        exp = json.loads(body)
        self.assertEqual(exp["filters"][0]["name"], "Carhartt")
        code, body, h = self.req("GET", "/filters/export.txt")
        self.assertIn(F.get(self.con, "Carhartt")["url"], body)
        code, html, _ = self.req("POST", "/filters/import", {"text": json.dumps(exp), "conflict": "rename", "folder": ""})
        self.assertEqual(code, 200)
        self.assertIn("Carhartt (2)", html)
        batch = re.search(r'name="batch" value="([^"]+)"', html).group(1)
        self.assertEqual(self.req("POST", "/filters/import/undo", {"batch": batch})[0], 303)
        self.assertIsNone(F.get(self.con, "Carhartt (2)"))
        code, _, h = self.req("POST", "/filters/import", {"text": "{pas du json"})
        self.assertIn("JSON%20invalide", h["Location"])

    # -- pont des bots ---------------------------------------------------------------------------
    def test_token_required_and_cors(self):
        code, r, _ = self.bot("GET", "vtools", "filters", token=False)
        self.assertEqual(code, 401)
        code, r, _ = self.bot("GET", "inconnu", "filters")
        self.assertEqual(code, 404)
        code, _, h = self.req("OPTIONS", "/api/bots/vtools/hits", headers={"Origin": "chrome-extension://abcdef"})
        self.assertEqual(code, 204)
        self.assertEqual(h["Access-Control-Allow-Origin"], "chrome-extension://abcdef")
        self.assertIn("X-VT-Token", h["Access-Control-Allow-Headers"])
        # une page web quelconque ne peut pas modifier les filtres
        self.assertEqual(self.req("POST", "/filters/delete", {"name": "Carhartt"}, headers={"Origin": "https://evil.example"})[0], 403)

    def test_full_extension_cycle(self):
        st = B.statuses(self.con)["vtools"]
        self.assertEqual((st["state"], st["connected"]), ("absent", False))
        row = F.get(self.con, "Carhartt")
        self.assertEqual(B.ADAPTERS["vtools"].sync_state(self.con, row)["state"], "attente")
        self.assertEqual(B.ADAPTERS["kops"].sync_state(self.con, row)["state"], "off")
        code, r, _ = self.bot("POST", "vtools", "hello", {"version": "2.1"})
        self.assertEqual(r["status"]["state"], "connecte")
        before_seen = self.con.execute("SELECT last_seen FROM bot_state WHERE bot=?", ("vtools",)).fetchone()["last_seen"]
        code, r, _ = self.bot("GET", "vtools", "filters")
        after_seen = self.con.execute("SELECT last_seen FROM bot_state WHERE bot=?", ("vtools",)).fetchone()["last_seen"]
        self.assertEqual(after_seen, before_seen, "GET filters ne doit pas simuler un heartbeat")
        self.assertEqual([f["name"] for f in r["filters"]], ["Carhartt"])
        self.assertEqual(r["filters"][0]["api_params"]["attribute_ids[brand]"], "362")
        self.assertEqual(self.bot("GET", "kops", "filters")[1]["filters"], [])      # Kops non activé sur ce filtre
        self.assertEqual(B.ADAPTERS["vtools"].sync_state(self.con, F.get(self.con, "Carhartt"))["state"], "en_cours")
        self.bot("POST", "vtools", "ack", {"name": "Carhartt", "rev": r["filters"][0]["rev"], "ok": True})
        self.assertEqual(B.ADAPTERS["vtools"].sync_state(self.con, F.get(self.con, "Carhartt"))["state"], "ok")
        F.set_price_max(self.con, "Carhartt", 60)                                   # nouvelle révision
        self.assertEqual(B.ADAPTERS["vtools"].sync_state(self.con, F.get(self.con, "Carhartt"))["state"], "en_cours")
        self.bot("POST", "vtools", "ack", {"name": "Carhartt", "rev": 2, "ok": False, "error": "quota atteint"})
        s = B.ADAPTERS["vtools"].sync_state(self.con, F.get(self.con, "Carhartt"))
        self.assertEqual((s["state"], s["text"]), ("erreur", "V-Tools : quota atteint"))
        self.assertEqual(B.statuses(self.con)["vtools"]["state"], "erreur")          # erreur visible dans l'en-tête
        # retours d'annonces : comptés dans les 7 jours, avec provenance, sans doublon avec la collecte locale
        before = F.fallen_7d(self.con, F.get(self.con, "Carhartt"))["total"]
        code, r, _ = self.bot("POST", "vtools", "hits", {"hits": [
            {"filter": "Carhartt", "id": 1, "url": "https://www.vinted.fr/items/1", "price": 30},
            {"filter": "Carhartt", "id": 777, "url": "https://www.vinted.fr/items/777", "price": 30},
            {"filter": "Carhartt", "id": 777},
            {"filter": "Inconnu", "id": 5}, {"id": "x"}]})
        self.assertEqual((r["saved"], r["rejected"]), (2, 2))
        f = F.fallen_7d(self.con, F.get(self.con, "Carhartt"))
        self.assertEqual(f["total"], before + 1)
        self.assertEqual(f["bots"], {"vtools": 2})
        self.assertIn('title="V-Tools"', self.req("GET", "/filters")[1])
        # déconnexion : plus de signal depuis 2 min
        self.con.execute("UPDATE bot_state SET last_seen=? WHERE bot='vtools'", (T.iso(T.now() - timedelta(minutes=2)),))
        self.con.commit()
        self.assertEqual(B.statuses(self.con)["vtools"]["state"], "deconnecte")
        self.assertEqual(json.loads(self.req("GET", "/api/health")[1])["bots"]["vtools"]["connected"], False)

    def test_bad_payloads(self):
        self.assertEqual(self.bot("POST", "kops", "hits", {"hits": "nope"})[0], 400)
        self.assertEqual(self.bot("POST", "kops", "ack", {"name": "Inconnu"})[0], 400)
        code, _, _ = self.req("POST", "/api/bots/kops/hello", headers={"X-VT-Token": self.token, "Content-Type": "application/json"},
                              json_body=None, data=None)
        self.assertEqual(code, 200)

    def test_sync_button_never_fakes_a_connection(self):
        code, _, h = self.req("POST", "/filters/sync", {"name": "Carhartt"})
        self.assertIn("non%20connect", h["Location"])
        self.assertEqual(F.get(self.con, "Carhartt")["rev"], 2)


if __name__ == "__main__":
    unittest.main()
