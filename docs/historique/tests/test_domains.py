"""Isolement par site Vinted : une panne sur vinted.be ne bloque pas vinted.fr (backoff, santé, sessions, reprise)."""
import json
import threading
import unittest
import urllib.request
from http.server import ThreadingHTTPServer

from helpers import T, L, TempEnv, Clock, add_tracker
from test_resilience import Scripted, HResp
import server as S

FR = "https://www.vinted.fr/catalog?search_text=carhartt"
BE = "https://www.vinted.be/catalog?search_text=dickies"


class PerDomainScripted(Scripted):
    """Pannes scriptées par site : script[domaine] = file d'événements."""

    def __init__(self):
        super().__init__()
        self.per = {"www.vinted.fr": [], "www.vinted.be": []}

    def factory(self, domain, cfg):
        c = super().factory(domain, cfg)
        inner, world = c.search, self

        def search(params):
            q = world.per.get(domain)
            if q:
                c.calls.append(dict(params))
                ev = q.pop(0)
                if isinstance(ev, Exception):
                    raise ev
                if isinstance(ev, tuple):
                    return HResp(ev[0], headers=ev[1])
                return HResp(ev)
            return inner(params)
        c.search = search
        return c

    def calls_for(self, domain):
        return sum(len(s.calls) for s in self.sessions if s.domain == domain)

    def session(self, domain):
        return [s for s in self.sessions if s.domain == domain][-1]


class Domains(unittest.TestCase):
    def setUp(self):
        self.env = TempEnv(direct_pause_s=0, direct_intervalle_filtre_s=0, direct_pages_rattrapage=2,
                           direct_pages_reprise=5, direct_backoff_max_s=120, notif_max_par_passage=1000)
        self.con = T.db()
        self.v = PerDomainScripted()
        self.clock = Clock()
        self.notes = []
        self.feed = L.Feed(self.env.logs.append, con=self.con, clock=self.clock, client_factory=self.v.factory,
                           notifier=lambda title, text, url=None, group=None, fallback=None: self.notes.append(url))
        add_tracker(self.con, "FR", FR)
        add_tracker(self.con, "BE", BE)
        self.steps(4)                       # amorçage des deux filtres + une lecture chacun

    def tearDown(self):
        self.con.close()
        self.env.close()

    def steps(self, n, advance=0):
        for _ in range(n):
            self.clock.advance(advance)
            self.feed.step()

    def test_outage_on_be_does_not_pause_fr(self):
        self.v.per["www.vinted.be"] = [(503, {"Retry-After": "600"})] * 50
        self.steps(6, advance=1)
        be, fr = L.STATE["domains"]["www.vinted.be"], L.STATE["domains"]["www.vinted.fr"]
        self.assertGreaterEqual(be["fail_streak"], 1)
        self.assertIsNotNone(be["backoff_until"])
        self.assertEqual(fr["fail_streak"], 0)
        self.assertIsNone(fr["backoff_until"])
        self.assertIsNone(L.STATE["backoff_until"], "pas de pause globale tant qu'un site fonctionne")
        # FR continue d'être lu et de signaler ses nouveautés pendant la panne BE
        self.v.publish("carhartt", 1001)
        fr_before, be_before = self.v.calls_for("www.vinted.fr"), self.v.calls_for("www.vinted.be")
        self.steps(4, advance=0.5)
        self.assertIn("https://www.vinted.fr/items/1001-article", self.notes)
        self.assertGreater(self.v.calls_for("www.vinted.fr"), fr_before)
        self.assertEqual(self.v.calls_for("www.vinted.be"), be_before, "aucune requête BE pendant sa pause")
        code, txt = L.health(self.clock())
        self.assertEqual(code, "degrade")
        self.assertIn("vinted.be en pause", txt)
        self.assertIn("vinted.fr OK", txt)
        per = L.health_domains(self.clock())
        self.assertEqual((per["www.vinted.be"]["status"], per["www.vinted.fr"]["status"]), ("pause", "ok"))

    def test_retry_after_on_be_only(self):
        self.v.per["www.vinted.be"] = [(429, {"Retry-After": "300"})]
        self.steps(2)
        self.assertGreaterEqual(L.STATE["domains"]["www.vinted.be"]["backoff_until"] - self.clock(), 300)
        self.assertIsNone(L.STATE["domains"]["www.vinted.fr"]["backoff_until"])

    def test_both_down_is_a_global_pause(self):
        self.v.per["www.vinted.be"] = [503] * 50
        self.v.per["www.vinted.fr"] = [503] * 50
        self.steps(8, advance=0.5)
        code, txt = L.health(self.clock())
        self.assertEqual(code, "pause", txt)
        self.assertIn("tous les sites", txt)
        self.assertIsNotNone(L.STATE["backoff_until"])
        n = self.v.calls()
        wait = self.feed.step()
        self.assertGreater(wait, 0)
        self.assertEqual(self.v.calls(), n)

    def test_reconnect_only_the_failing_site(self):
        fr_session = self.v.session("www.vinted.fr")
        self.v.per["www.vinted.be"] = [ConnectionError("x")] * 3
        for _ in range(12):
            self.clock.advance(1000)
            self.feed.step()
        self.assertGreaterEqual(L.STATE["domains"]["www.vinted.be"]["reconnects"], 1)
        self.assertEqual(L.STATE["domains"]["www.vinted.fr"]["reconnects"], 0)
        self.assertIs(self.feed.clients["www.vinted.fr"], fr_session, "la session FR est conservée")

    def test_recovery_on_be_catches_up_be_only_and_reports_domain(self):
        self.v.per["www.vinted.be"] = [503, 503]
        self.steps(4, advance=1)
        self.v.publish("dickies", *range(5200, 5000, -1))        # 200 nouveautés BE pendant la panne
        for _ in range(6):
            self.clock.advance(1000)
            self.feed.step()
        be_urls = [u for u in self.notes if "vinted.be" in u]
        self.assertEqual(len(be_urls), 200)
        rec = L.STATE["domains"]["www.vinted.be"]["last_recovery"]
        self.assertEqual((rec["domain"], rec["items"]), ("www.vinted.be", 200))
        self.assertIsNone(L.STATE["domains"]["www.vinted.fr"]["last_recovery"])
        self.assertTrue(any("rétabli sur vinted.be" in x for x in self.env.logs))
        self.steps(2)                    # une lecture récente de chaque site (l'horloge du test a sauté 6 000 s)
        self.assertEqual(L.health(self.clock())[0], "ok")

    def test_removed_site_no_longer_weighs_on_health(self):
        self.v.per["www.vinted.be"] = [503] * 50
        self.steps(4, advance=1)
        self.assertEqual(L.health(self.clock())[0], "degrade")
        self.con.execute("DELETE FROM trackers WHERE name='BE'")
        self.con.commit()
        self.clock.advance(11)                                  # rechargement des filtres
        self.steps(2)
        self.assertNotIn("www.vinted.be", L.STATE["domains"])
        self.assertEqual(L.health(self.clock())[0], "ok")

    def test_logs_are_per_site_and_throttled(self):
        self.v.per["www.vinted.be"] = [503] * 50
        self.v.per["www.vinted.fr"] = [503]
        self.steps(10, advance=0.2)
        be_logs = [x for x in self.env.logs if "(vinted.be)" in x]
        fr_logs = [x for x in self.env.logs if "(vinted.fr)" in x]
        self.assertEqual((len(be_logs), len(fr_logs)), (1, 1))

    def test_api_health_exposes_domains(self):
        self.v.per["www.vinted.be"] = [503] * 50
        self.steps(4, advance=1)
        srv = ThreadingHTTPServer(("127.0.0.1", 0), S.Handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            base = f"http://127.0.0.1:{srv.server_address[1]}"
            h = json.loads(urllib.request.urlopen(base + "/api/health", timeout=5).read())
            self.assertIn("www.vinted.be", h["domains"])
            self.assertIn(h["domains"]["www.vinted.be"]["status"], ("pause", "degrade"))
            self.assertEqual(h["domains"]["www.vinted.fr"]["fail_streak"], 0)
            feed = json.loads(urllib.request.urlopen(base + "/api/feed?after=0", timeout=5).read())
            self.assertEqual(sorted(d["domain"] for d in feed["domains"]), ["vinted.be", "vinted.fr"])
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    unittest.main()
