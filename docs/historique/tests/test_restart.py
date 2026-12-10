"""Après un redémarrage de l'application, le flux direct ET l'analyse des ventes reprennent ; un fil qui meurt
est relancé par le superviseur. Les vrais fils de fond tournent ici (Background), avec un faux Vinted."""
import json
import threading
import time
import unittest
import urllib.request
from http.server import ThreadingHTTPServer

from helpers import T, L, TempEnv, Resp, add_tracker, item
import server as S

URL = "https://www.vinted.fr/catalog?search_text=carhartt"


class World:
    """Faux Vinted partagé par toutes les sessions : catalogue (du plus récent au plus ancien) + annonces vendues."""

    def __init__(self):
        self.ids = list(range(1000, 990, -1))
        self.sold = set()
        self.lock = threading.Lock()


def fake_vinted_class(world):
    class FakeVinted:
        def __init__(self, domain, cfg):
            self.domain, self.cfg = domain, cfg
            self.base = "https://" + domain
            self.delay, self.inline_retry, self.last_status = 0.0, True, 200

        def search(self, params):
            with world.lock:
                ids = [i for i in world.ids if i not in world.sold]
            p, per = int(params.get("page", 1)), int(params.get("per_page", 96))
            self.last_status = 200
            return Resp(200, [item(i) for i in ids[(p - 1) * per: p * per]])

        def page(self, path):
            i = int(path.rsplit("/", 1)[1])
            r = Resp(200)
            r.url = self.base + path
            r.text = '{"is_closed":true}' if i in world.sold else '{"is_closed":false}'
            return r
    return FakeVinted


def wait_until(pred, timeout=15, step=0.05):
    end = time.time() + timeout
    while time.time() < end:
        if pred():
            return True
        time.sleep(step)
    return False


class Restart(unittest.TestCase):
    def setUp(self):
        self.env = TempEnv(direct_pause_s=0, direct_intervalle_filtre_s=0, intervalle_cycle_minutes=0.01,
                           intervalle_verif_heures=0, diag_au_demarrage=False, notif_mac="aucune",
                           pause_min_s=0, direct_reprise_max_min=30)
        self.world = World()
        self.saved = T.Vinted
        T.Vinted = fake_vinted_class(self.world)
        T._clients.clear()
        con = T.db()
        add_tracker(con, "A", URL)
        con.close()
        S.STATE.update(running=False, cycles=0, last_end=None)
        self.bg = None

    def tearDown(self):
        if self.bg:
            self.bg.stop(timeout=5)
        T.Vinted = self.saved
        T._clients.clear()
        self.env.close()

    def logged(self, text):
        """Les fils de fond écrivent dans le journal du site (S.LOGS) et, via T.log, dans celui du test."""
        return any(text in x for x in list(S.LOGS) + self.env.logs)

    def q(self, sql, *args):
        con = T.db()
        try:
            return con.execute(sql, args).fetchall()
        finally:
            con.close()

    def live_ids(self):
        return sorted(r[0] for r in self.q("SELECT id FROM items WHERE live_seen=1"))

    def start(self):
        self.bg = S.Background(check_every=0.2).start()
        return self.bg

    def test_live_and_sales_analysis_resume_after_restart(self):
        # --- 1er lancement : analyse + direct actifs
        self.start()
        self.assertTrue(wait_until(lambda: S.STATE.get("cycles", 0) >= 1), "analyse lancée")
        self.assertTrue(wait_until(lambda: self.q("SELECT live_hwm FROM trackers")[0][0] == 1000), "direct amorcé")
        with self.world.lock:
            self.world.ids.insert(0, 1001)
        self.assertTrue(wait_until(lambda: self.live_ids() == [1001]), "nouveauté signalée")
        self.bg.stop()
        self.bg = None
        cycles_before = S.STATE["cycles"]

        # --- application arrêtée : une annonce est publiée, une autre se vend
        with self.world.lock:
            self.world.ids.insert(0, 1002)
            self.world.sold.add(995)

        # --- redémarrage
        self.start()
        self.assertTrue(wait_until(lambda: self.live_ids() == [1001, 1002]),
                        f"annonce publiée pendant l'arrêt rattrapée (vu : {self.live_ids()})")
        self.assertTrue(wait_until(lambda: S.STATE["cycles"] > cycles_before), "analyse relancée")
        self.assertTrue(wait_until(lambda: self.q("SELECT status FROM items WHERE id=995")[0][0] == "sold"),
                        "vente détectée après le redémarrage")
        self.assertTrue(self.logged("Reprise « A »"))
        st = self.bg.status()
        self.assertTrue(st["analysis"]["alive"] and st["live"]["alive"])
        self.assertFalse(st["live"]["stalled"] or st["analysis"]["stalled"])
        self.assertTrue(L.STATE["on"])

    def test_dead_threads_are_restarted_by_supervisor(self):
        self.start()
        self.assertTrue(wait_until(lambda: self.q("SELECT live_hwm FROM trackers")[0][0] == 1000))
        # un fil meurt (exception non interceptée, même SystemExit)
        real_run, calls = L.run, {"n": 0}

        def dying_run(log, on_new=None, stop=None):
            calls["n"] += 1
            if calls["n"] == 1:
                raise SystemExit("panne simulée")
            return real_run(log, on_new=on_new, stop=stop)
        L.run = dying_run
        try:
            # on « tue » le fil direct actuel en l'arrêtant via un faux run : on relance le fil avec dying_run
            self.bg.targets["live"] = lambda: L.run(S.log, stop=self.bg.stop_event)
            self.bg._spawn("live")       # remplace le fil direct par une version qui meurt aussitôt
            self.assertTrue(wait_until(lambda: self.bg.restarts["live"] >= 1), "fil direct relancé")
            self.assertTrue(wait_until(lambda: self.bg.status()["live"]["alive"]))
            with self.world.lock:
                self.world.ids.insert(0, 1003)
            self.assertTrue(wait_until(lambda: 1003 in self.live_ids()), "le direct fonctionne après relance")
        finally:
            L.run = real_run
        self.assertTrue(self.logged("relancé automatiquement"))

    def test_analysis_survives_errors_and_stop_is_clean(self):
        real_collect, boom = T.collect, {"n": 0}

        def flaky_collect(con, cfg):
            boom["n"] += 1
            if boom["n"] == 1:
                raise RuntimeError("base verrouillée")
            return real_collect(con, cfg)
        T.collect = flaky_collect
        try:
            self.start()
            self.assertTrue(wait_until(lambda: S.STATE.get("cycles", 0) >= 2), "l'analyse continue après une erreur")
        finally:
            T.collect = real_collect
        self.assertTrue(self.logged("Erreur d'analyse : base verrouillée"))
        t0 = time.time()
        self.bg.stop(timeout=5)
        self.assertLess(time.time() - t0, 5, "arrêt rapide (pas d'attente du cycle suivant)")
        self.assertFalse(any(t.is_alive() for t in self.bg.threads.values()))
        self.bg = None

    def test_health_reports_threads(self):
        self.start()
        self.assertTrue(wait_until(lambda: S.STATE.get("cycles", 0) >= 1))
        srv = ThreadingHTTPServer(("127.0.0.1", 0), S.Handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            h = json.loads(urllib.request.urlopen(f"http://127.0.0.1:{srv.server_address[1]}/api/health", timeout=5).read())
        finally:
            srv.shutdown()
            srv.server_close()
        self.assertTrue(h["threads"]["analysis"]["alive"])
        self.assertTrue(h["threads"]["live"]["alive"])
        self.assertGreaterEqual(h["threads"]["analysis"]["cycles"], 1)
        self.assertIn("www.vinted.fr", h["domains"])


if __name__ == "__main__":
    unittest.main()
