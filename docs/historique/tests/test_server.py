"""Tests smoke du site local : pages, API, création de filtre, interrupteur de notifications.
Le serveur tourne sur un port libre avec une base temporaire ; aucune requête vers Vinted."""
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
from http.server import ThreadingHTTPServer

from helpers import T, L, TempEnv, add_tracker
import server as S


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **kw):
        return None


class ServerCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.env = TempEnv()
        con = T.db()
        add_tracker(con, "Carhartt homme", "https://www.vinted.fr/catalog?search_text=carhartt&catalog[]=5&status_ids[]=2")
        for i in range(1, 31):
            con.execute("""INSERT INTO items (id, tracker, domain, title, brand, size, condition, price, currency, url,
                           photos, first_seen, status, sold_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                        (i, "Carhartt homme", "www.vinted.fr", f"Veste {i}", "Carhartt", "M", "Très bon état", 10 + i,
                         "EUR", f"https://www.vinted.fr/items/{i}", "[]", T.iso(T.now()),
                         "sold" if i % 3 == 0 else "active", T.iso(T.now()) if i % 3 == 0 else None))
        T.mark_live(con, 30, "Carhartt homme")
        con.commit()
        con.close()
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), S.Handler)
        cls.base = f"http://127.0.0.1:{cls.srv.server_address[1]}"
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.opener = urllib.request.build_opener(NoRedirect)

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()
        cls.env.close()

    def get(self, path):
        try:
            r = self.opener.open(self.base + path, timeout=10)
            return r.status, r.read().decode("utf-8"), r.headers
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode("utf-8"), e.headers

    def post(self, path, data):
        body = urllib.parse.urlencode(data, doseq=True).encode()
        req = urllib.request.Request(self.base + path, data=body, method="POST",
                                     headers={"Origin": "http://127.0.0.1"})
        try:
            r = self.opener.open(req, timeout=10)
            return r.status, r.read().decode("utf-8"), r.headers
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode("utf-8"), e.headers

    # -- pages ---------------------------------------------------------------------
    def test_pages_render(self):
        for path, marker in (("/", "Vue d'ensemble"), ("/feed", "Flux direct"), ("/filters", "Carhartt homme"),
                             ("/new", "Ce filtre suivra"), ("/t?name=Carhartt%20homme", "Prix qui se vendent"),
                             ("/opportunities", "Demande × rareté")):
            code, html, _ = self.get(path)
            self.assertEqual(code, 200, path)
            self.assertIn(marker, html, path)
            self.assertNotIn("Traceback", html, path)

    @unittest.skipUnless(shutil.which("node"), "node absent : contrôle de syntaxe JavaScript ignoré")
    def test_inline_javascript_is_valid(self):
        """Une apostrophe mal échappée dans une f-string casse tout le script de la page sans erreur Python."""
        for path in ("/", "/feed", "/filters", "/new", "/t?name=Carhartt%20homme", "/opportunities"):
            html = self.get(path)[1]
            for n, js in enumerate(re.findall(r"<script>(.*?)</script>", html, re.S)):
                with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False, encoding="utf-8") as f:
                    f.write(js)
                try:
                    r = subprocess.run(["node", "--check", f.name], capture_output=True, text=True)
                finally:
                    os.unlink(f.name)
                self.assertEqual(r.returncode, 0, f"{path} script {n} : {r.stderr[-400:]}")

    def test_filters_page_shows_readable_criteria(self):
        html = self.get("/filters")[1]
        self.assertIn("Catégorie : Hommes", html)
        self.assertIn("État : Très bon état", html)

    def test_unknown_page_and_tracker(self):
        self.assertEqual(self.get("/nope")[0], 404)
        self.assertEqual(self.get("/t?name=inconnu")[0], 303)

    # -- API -----------------------------------------------------------------------
    def test_health(self):
        code, body, headers = self.get("/api/health")
        self.assertEqual(code, 200)
        h = json.loads(body)
        for key in ("ok", "status", "status_text", "uptime_s", "trackers", "items", "live", "notifications"):
            self.assertIn(key, h)
        self.assertEqual(h["trackers"]["total"] >= 1, True)
        self.assertIn(h["status"], ("inactif", "demarrage", "ok", "degrade", "pause"))
        self.assertEqual(headers["Cache-Control"], "no-store")

    def test_feed_api_returns_live_items_with_exact_urls(self):
        r = json.loads(self.get("/api/feed?after=0")[1])
        self.assertEqual([i["id"] for i in r["items"]], [30])
        self.assertEqual(r["items"][0]["url"], "https://www.vinted.fr/items/30")
        self.assertIn("health", r)
        last = r["items"][0]["rid"]
        self.assertEqual(json.loads(self.get(f"/api/feed?after={last}")[1])["items"], [])

    def test_feed_heartbeat_marks_browser_as_notifier(self):
        L.STATE["browser_notif_at"] = None
        self.get("/api/feed?after=0&bn=1")
        self.assertIsNotNone(L.STATE["browser_notif_at"])

    def test_export_csv(self):
        code, body, headers = self.get("/export?name=Carhartt%20homme")
        self.assertEqual(code, 200)
        self.assertIn("text/csv", headers["Content-Type"])
        self.assertEqual(len(body.strip().splitlines()), 1 + 10)

    # -- formulaire --------------------------------------------------------------------
    def test_preview(self):
        code, body, _ = self.post("/api/preview", {"keywords": "levis 501", "gender": "5", "condition": ["2", "3"]})
        r = json.loads(body)
        self.assertEqual(r["errors"], [])
        self.assertIn("État : Très bon état, Bon état", r["criteria"])

    def test_add_valid_then_duplicate(self):
        code, _, headers = self.post("/add", {"name": "Levis 501", "keywords": "levis 501", "color": ["1"]})
        self.assertEqual(code, 303)
        con = T.db()
        url = con.execute("SELECT url FROM trackers WHERE name='Levis 501'").fetchone()[0]
        con.close()
        self.assertIn("color_ids", url)
        code, html, _ = self.post("/add", {"name": "levis 501", "keywords": "autre"})
        self.assertEqual(code, 400)
        self.assertIn("existe déjà", html)
        self.assertIn('value="autre"', html)   # la saisie est conservée

    def test_add_rejects_item_url(self):
        code, html, _ = self.post("/add", {"name": "X", "url": "https://www.vinted.fr/items/1"})
        self.assertEqual(code, 400)
        self.assertIn("pas une recherche", html)

    def test_post_from_other_origin_is_refused(self):
        req = urllib.request.Request(self.base + "/remove", data=b"name=Carhartt+homme", method="POST",
                                     headers={"Origin": "https://evil.example"})
        with self.assertRaises(urllib.error.HTTPError) as cm:
            self.opener.open(req, timeout=10)
        self.assertEqual(cm.exception.code, 403)

    # -- notifications -------------------------------------------------------------------
    def test_notification_switch_round_trip_keeps_mode(self):
        T.save_config({"notif_mac": "affaires"})
        code, body, _ = self.post("/notifications", {"enabled": "0"})
        self.assertEqual(json.loads(body), {"notifications": False})
        h = json.loads(self.get("/api/health")[1])["notifications"]
        self.assertEqual(h["enabled"], False)
        self.assertEqual(h["mode"], "affaires")                     # le mode n'est pas écrasé
        self.assertIn("notificationsOn=false", self.get("/feed")[1])  # la page démarre dans le bon état
        self.post("/notifications", {"enabled": "1"})
        self.assertTrue(T.load_config()["notifications"])
        self.assertEqual(T.load_config()["notif_mac"], "affaires")
        # Réactiver après un mode explicitement silencieux doit restaurer un
        # canal, sinon le bouton resterait visuellement actif sans notifier.
        T.save_config({"notif_mac": "aucune"})
        self.post("/notifications", {"enabled": "1"})
        self.assertEqual(T.load_config()["notif_mac"], "toutes")

    def test_feed_notification_queue_cannot_stall(self):
        html = self.get("/feed")[1]
        self.assertIn("try{const show=!OD.checked||c.deal", html)
        self.assertIn("finally{setTimeout", html)

    def test_feed_page_notification_contract(self):
        html = self.get("/feed")[1]
        self.assertIn("tag:'vinted-'+c.id", html)                      # une notification par annonce
        self.assertIn("const url=exactUrl(c.url);if(!url)return;", html)  # lien vérifié avant de notifier
        self.assertIn("window.open(url,'_blank')", html)               # clic = URL exacte
        self.assertIn("notified.has(c.id)", html)                      # jamais deux fois la même


if __name__ == "__main__":
    unittest.main()
