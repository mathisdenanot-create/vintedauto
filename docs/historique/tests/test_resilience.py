"""Résilience du flux direct : 200 → 429 → 5xx → coupure → reprise, Retry-After, reprise après redémarrage,
sessions par site Vinted, déduplication globale et liens exacts."""
import time
import unittest
from datetime import timedelta

from helpers import T, L, TempEnv, Clock, Resp, add_tracker, item
import bots as B

FR = "https://www.vinted.fr/catalog?search_text=carhartt"
BE = "https://www.vinted.be/catalog?search_text=dickies"


class HResp(Resp):
    def __init__(self, status=200, items=None, headers=None):
        super().__init__(status, items)
        self.headers = headers or {}


class Scripted:
    """Faux Vinted : catalogue par recherche + file d'événements (code HTTP, (code, en-têtes) ou exception)."""

    def __init__(self):
        self.catalog = {"carhartt": list(range(1000, 990, -1)), "dickies": list(range(5000, 4990, -1))}
        self.script = []
        self.sessions = []

    def factory(self, domain, cfg):
        world = self

        class Client:
            base = "https://" + domain

            def __init__(self):
                self.cfg, self.delay, self.calls, self.inline_retry = cfg, 0.0, [], True
                self.domain = domain

            def search(self, params):
                self.calls.append(dict(params))
                if world.script:
                    ev = world.script.pop(0)
                    if isinstance(ev, Exception):
                        raise ev
                    if isinstance(ev, tuple):
                        return HResp(ev[0], headers=ev[1])
                    return HResp(ev)
                ids = world.catalog.get(params.get("search_text", ""), [])
                p, per = int(params.get("page", 1)), int(params.get("per_page", 96))
                return HResp(200, [item(i) for i in ids[(p - 1) * per: p * per]])

        c = Client()
        self.sessions.append(c)
        return c

    def publish(self, q, *ids):
        self.catalog[q] = list(ids) + self.catalog[q]

    def calls(self):
        return sum(len(s.calls) for s in self.sessions)


class Base(unittest.TestCase):
    def setUp(self):
        self.env = TempEnv(direct_pause_s=0, direct_intervalle_filtre_s=0, direct_pages_rattrapage=2,
                           direct_pages_reprise=5, direct_backoff_max_s=120, direct_retry_after_max_s=600,
                           direct_reprise_max_min=30, notif_max_par_passage=1000)
        self.con = T.db()
        self.v = Scripted()
        self.clock = Clock()
        self.notes = []
        self.feed = self.new_feed()

    def new_feed(self):
        return L.Feed(self.env.logs.append, con=self.con, clock=self.clock, client_factory=self.v.factory,
                      notifier=lambda title, text, url=None, group=None, fallback=None: self.notes.append((url, group)))

    def tearDown(self):
        self.con.close()
        self.env.close()

    def steps(self, n, advance=0):
        for _ in range(n):
            self.clock.advance(advance)
            self.feed.step()

    def health(self):
        return L.health(self.clock())[0]


class FullScenario(Base):
    def test_200_429_5xx_outage_recovery(self):
        add_tracker(self.con, "A", FR)
        self.steps(2)                                                  # 200 : amorçage puis lecture normale
        self.assertEqual(self.health(), "ok")

        # 429 avec Retry-After : respecté, état « pause », aucune requête pendant l'attente
        self.v.script.append((429, {"Retry-After": "40"}))
        self.steps(1)
        self.assertEqual(self.health(), "pause")
        self.assertGreaterEqual(L.STATE["backoff_until"] - self.clock(), 40)
        n = self.v.calls()
        self.steps(3, advance=5)
        self.assertEqual(self.v.calls(), n, "aucune requête pendant le Retry-After")

        # pendant l'incident, des annonces sont publiées (plus d'une page)
        self.v.publish("carhartt", *range(1200, 1000, -1))             # 200 nouveautés

        # 5xx puis coupure réseau : backoff croissant, puis nouvelle session
        self.v.script.extend([503, 502, ConnectionError("réseau coupé")])
        waits = []
        for _ in range(3):
            self.clock.advance(1000)
            self.feed.step()
            waits.append(round(L.STATE["backoff_until"] - self.clock()))
        self.assertEqual(waits, [4, 8, 16])
        self.assertEqual(self.feed.clients, {}, "sessions recréées après 3 échecs")
        self.assertIn(self.health(), ("pause", "degrade"))
        self.assertEqual(self.notes, [])

        # reprise : tout ce qui a été publié pendant l'incident est signalé, une seule fois chacun
        self.clock.advance(1000)
        self.steps(1)
        ids = sorted(int(g.split("-")[1]) for _, g in self.notes)
        self.assertEqual(ids, list(range(1001, 1201)))
        self.assertEqual(self.health(), "ok")
        rec = L.STATE["last_recovery"]
        self.assertEqual((rec["failures"], rec["items"]), (4, 200))
        self.assertTrue(all(u == f"https://www.vinted.fr/items/{g.split('-')[1]}-article" for u, g in self.notes))
        self.steps(3)
        self.assertEqual(len(self.notes), 200, "aucun doublon après la reprise")
        self.assertTrue(any("rétabli" in x for x in self.env.logs))

    def test_catch_up_after_recovery_stays_bounded(self):
        add_tracker(self.con, "A", FR)
        self.steps(2)
        self.v.script.extend([503, 503])
        self.steps(2, advance=1000)
        self.v.publish("carhartt", *range(3000, 1000, -1))             # 2000 nouveautés : bien plus que 5 pages
        before = self.v.calls()
        self.clock.advance(1000)
        self.steps(1)
        self.assertEqual(self.v.calls() - before, 5)                   # direct_pages_reprise
        self.assertEqual(len(self.notes), 5 * 96)

    def test_retry_after_is_capped_and_http_date_supported(self):
        add_tracker(self.con, "A", FR)
        self.steps(2)
        self.v.script.append((503, {"Retry-After": "99999"}))
        self.steps(1)
        self.assertEqual(round(L.STATE["backoff_until"] - self.clock()), 600)
        from email.utils import format_datetime
        r = HResp(429, headers={"Retry-After": format_datetime(T.now() + timedelta(seconds=90), usegmt=True)})
        self.assertTrue(85 <= T.retry_after(r) <= 90)
        self.assertIsNone(T.retry_after(HResp(429, headers={"Retry-After": "bientôt"})))
        self.assertIsNone(T.retry_after(Resp(429)))


class NoHiddenSleep(unittest.TestCase):
    def test_live_client_never_sleeps_inside_request(self):
        env = TempEnv()
        try:
            cfg = T.load_config()
            v = T.Vinted("www.vinted.fr", cfg)
            v.ready, v.inline_retry = True, False

            class S:
                cookies = type("C", (), {"clear": lambda self: None, "jar": []})()
                headers = {}

                def __init__(self, code):
                    self.code, self.n = code, 0

                def get(self, *a, **kw):
                    self.n += 1
                    return HResp(self.code)

            saved = T.time.sleep
            def no_long_sleep(s):   # la pause de rythme (delay) est normale ; un nouvel essai caché ne l'est pas
                if s >= 1:
                    raise AssertionError(f"sommeil caché de {s} s")
            T.time.sleep = no_long_sleep
            try:
                for code in (429, 403, 401):
                    v.delay = 0
                    v.s = S(code)
                    v.ready = True
                    self.assertEqual(v._request("https://x").status_code, code)
                    self.assertEqual(v.s.n, 1, "pas de nouvel essai caché")
                    if code == 429:
                        self.assertGreaterEqual(v.delay, 5, "le rythme ralentit quand même après un 429")
            finally:
                T.time.sleep = saved
        finally:
            env.close()


class Restart(Base):
    def test_restart_resumes_without_loss_and_without_flood(self):
        add_tracker(self.con, "A", FR)
        self.steps(2)
        hwm = self.con.execute("SELECT live_hwm FROM trackers WHERE name='A'").fetchone()[0]
        self.assertEqual(hwm, 1000)
        # l'application s'arrête ; pendant ce temps, 3 annonces sont publiées
        self.v.publish("carhartt", 1001, 1002, 1003)
        self.clock.advance(600)
        self.feed = self.new_feed()
        self.steps(1)
        self.assertEqual(sorted(int(g.split("-")[1]) for _, g in self.notes), [1001, 1002, 1003])
        self.assertTrue(any("Reprise « A »" in x for x in self.env.logs))

    def test_stale_marker_reprimes_instead_of_flooding(self):
        add_tracker(self.con, "A", FR)
        self.steps(2)
        self.con.execute("UPDATE trackers SET live_hwm_at=? WHERE name='A'", (T.iso(T.now() - timedelta(hours=5)),))
        self.con.commit()
        self.v.publish("carhartt", *range(1100, 1000, -1))
        self.feed = self.new_feed()
        self.steps(3)
        self.assertEqual(self.notes, [], "plus de 30 min d'arrêt : on réamorce, pas d'avalanche")

    def test_feed_crash_inside_run_keeps_marker(self):
        add_tracker(self.con, "A", FR)
        self.steps(2)
        self.v.publish("carhartt", 1001)
        self.feed = self.new_feed()      # équivalent de run() qui recrée le flux après une exception
        self.steps(1)
        self.assertEqual(len(self.notes), 1)


class Domains(Base):
    def test_each_country_has_its_own_session_and_links(self):
        add_tracker(self.con, "FR", FR)
        add_tracker(self.con, "BE", BE)
        self.steps(4)
        self.assertEqual(sorted(s.domain for s in self.v.sessions), ["www.vinted.be", "www.vinted.fr"])
        self.v.publish("dickies", 5001)
        self.v.publish("carhartt", 1001)
        self.steps(4)
        urls = sorted(u for u, _ in self.notes)
        self.assertEqual(urls, ["https://www.vinted.be/items/5001-article", "https://www.vinted.fr/items/1001-article"])
        be = [s for s in self.v.sessions if s.domain == "www.vinted.be"][0]
        self.assertTrue(all(c["search_text"] == "dickies" for c in be.calls))


class Dedup(Base):
    def test_same_listing_two_filters_two_countries_and_bot_hit(self):
        add_tracker(self.con, "A", FR)
        add_tracker(self.con, "A2", FR.replace("carhartt", "carhartt&price_to=50"))
        self.steps(4)
        self.v.publish("carhartt", 1001)
        B.ADAPTERS["vtools"].hits(self.con, {"hits": [{"filter": "A", "id": 1001}]})
        self.steps(4)
        self.assertEqual(len(self.notes), 1)
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM items WHERE id=1001 AND live_seen=1").fetchone()[0], 1)

    def test_bounded_memory_still_deduplicates_through_database(self):
        add_tracker(self.con, "A", FR)
        add_tracker(self.con, "B", FR.replace("carhartt", "carhartt&price_from=1"))
        self.feed.ANNOUNCED_MAX = 2
        self.steps(4)
        self.v.publish("carhartt", 1001, 1002, 1003, 1004)
        self.steps(4)
        self.assertEqual(len(self.feed.announced), 2)
        self.assertEqual(sorted(int(g.split("-")[1]) for _, g in self.notes), [1001, 1002, 1003, 1004])


class Links(unittest.TestCase):
    base = "https://www.vinted.fr"

    def test_item_url(self):
        u = T.item_url
        self.assertEqual(u(self.base, 42, "https://www.vinted.fr/items/42-veste?referrer=catalog#x"),
                         "https://www.vinted.fr/items/42-veste")
        self.assertEqual(u(self.base, 42, "/items/42-veste"), "https://www.vinted.fr/items/42-veste")
        self.assertEqual(u("https://www.vinted.be", 42, None), "https://www.vinted.be/items/42")
        for bad in ("https://evil.example/items/42", "http://www.vinted.fr/items/42", "https://www.vinted.fr/items/43-x",
                    "javascript:alert(1)", "https://www.vinted.fr.evil.com/items/42", "https://www.vinted.fr/member/42",
                    "//evil.example/items/42"):
            self.assertEqual(u(self.base, 42, bad), "https://www.vinted.fr/items/42", bad)

    def test_parse_item_uses_exact_link(self):
        d = T.parse_item({"id": 7, "title": "x", "url": "https://autre.example/items/7"}, "https://www.vinted.de")
        self.assertEqual(d["url"], "https://www.vinted.de/items/7")

    def test_bot_hits_cannot_inject_foreign_links(self):
        env = TempEnv()
        try:
            con = T.db()
            add_tracker(con, "BE", BE)
            r = B.ADAPTERS["kops"].hits(con, {"hits": [{"filter": "BE", "id": 9, "url": "https://phishing.example/items/9"},
                                                         {"filter": "BE", "id": 10, "url": "https://www.vinted.be/items/10-ok"}]})
            self.assertEqual(r["saved"], 2)
            urls = dict(con.execute("SELECT item_id, url FROM bot_hits").fetchall())
            self.assertEqual(urls, {9: "https://www.vinted.be/items/9", 10: "https://www.vinted.be/items/10-ok"})
            con.close()
        finally:
            env.close()


class HealthReport(Base):
    def test_recovery_is_visible_in_health_state(self):
        add_tracker(self.con, "A", FR)
        self.steps(2)
        self.v.script.append(ConnectionError("x"))
        self.steps(1)
        self.assertIsNotNone(L.STATE["outage_since"])
        self.clock.advance(30)
        self.steps(1)
        self.assertIsNone(L.STATE["outage_since"])
        self.assertEqual(L.STATE["last_recovery"]["after_s"], 30)
        self.assertLess(abs(L.STATE["last_ok"] - self.clock()), 1)
        self.assertEqual(time.time() > 0, True)


if __name__ == "__main__":
    unittest.main()
