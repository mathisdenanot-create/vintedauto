"""Régression du flux direct : nouveautés, rattrapage, déduplication, erreurs, santé, notifications."""
import time
import unittest

from helpers import T, L, TempEnv, FakeVinted, Clock, add_tracker, item

URL_A = "https://www.vinted.fr/catalog?search_text=carhartt"
URL_B = "https://www.vinted.fr/catalog?search_text=dickies"


class FeedCase(unittest.TestCase):
    def setUp(self):
        self.env = TempEnv(direct_pause_s=0, direct_intervalle_filtre_s=0, direct_pages_rattrapage=2,
                           direct_backoff_max_s=120, notif_max_par_passage=50)
        self.con = T.db()
        self.catalog = {"carhartt": list(range(1000, 990, -1)), "dickies": list(range(2000, 1990, -1))}
        self.script = []
        self.notes = []
        self.clock = Clock()
        FakeVinted.instances = []
        self.feed = L.Feed(self.env.logs.append, con=self.con, clock=self.clock,
                           client_factory=lambda d, c: FakeVinted(d, c, self.catalog, self.script),
                           notifier=lambda title, text, url=None, group=None, fallback=None:
                           self.notes.append((title, text, url, group)))

    def tearDown(self):
        self.con.close()
        self.env.close()

    def run_steps(self, n):
        for _ in range(n):
            self.feed.step()

    def publish(self, query, *ids):
        self.catalog[query] = list(ids) + self.catalog[query]

    def live_ids(self):
        return sorted(r[0] for r in self.con.execute("SELECT id FROM items WHERE live_seen=1"))

    # -- amorçage --------------------------------------------------------------
    def test_priming_never_notifies_existing_results(self):
        add_tracker(self.con, "A", URL_A)
        self.run_steps(3)
        self.assertEqual(self.notes, [])
        self.assertEqual(self.live_ids(), [])
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM items").fetchone()[0], 10)

    def test_new_listing_notified_once_with_exact_url(self):
        add_tracker(self.con, "A", URL_A)
        self.run_steps(2)
        self.publish("carhartt", 1001)
        self.run_steps(3)
        self.assertEqual(len(self.notes), 1)
        title, text, url, group = self.notes[0]
        self.assertEqual(url, "https://www.vinted.fr/items/1001-article")
        self.assertEqual(group, "vinted-1001")
        self.assertEqual(self.live_ids(), [1001])

    def test_failed_priming_does_not_flood_later(self):
        add_tracker(self.con, "A", URL_A)
        self.script.extend([503])
        self.feed.step()                      # amorçage raté
        self.clock.advance(10)
        self.run_steps(3)                     # amorçage réussi + passages normaux
        self.assertEqual(self.notes, [], "les annonces existantes ne doivent jamais être signalées")

    # -- rattrapage --------------------------------------------------------------
    def test_catch_up_reads_next_pages_when_whole_page_is_new(self):
        add_tracker(self.con, "A", URL_A)
        self.run_steps(2)
        self.publish("carhartt", *range(1150, 1000, -1))   # 150 nouveautés d'un coup
        self.run_steps(1)
        self.assertEqual(len(self.live_ids()), 150)
        pages = [c["page"] for c in FakeVinted.instances[-1].calls[-2:]]
        self.assertEqual(pages, [1, 2])

    def test_catch_up_is_bounded(self):
        add_tracker(self.con, "A", URL_A)
        self.run_steps(2)
        self.publish("carhartt", *range(1500, 1000, -1))   # 500 nouveautés : plus que 3 pages
        before = len(FakeVinted.instances[-1].calls)
        self.run_steps(1)
        self.assertEqual(len(FakeVinted.instances[-1].calls) - before, 3)  # 1 + 2 pages de rattrapage
        self.assertEqual(len(self.live_ids()), 288)

    # -- déduplication -----------------------------------------------------------
    def test_same_listing_in_two_filters_is_announced_once(self):
        self.catalog["dickies"] = list(self.catalog["carhartt"])
        add_tracker(self.con, "A", URL_A)
        add_tracker(self.con, "B", URL_B)
        self.run_steps(4)
        self.publish("carhartt", 1001)
        self.publish("dickies", 1001)
        self.run_steps(4)
        self.assertEqual(len(self.notes), 1)
        self.assertEqual(self.live_ids(), [1001])
        # mais l'annonce compte dans les statistiques des deux filtres
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM items WHERE id=1001").fetchone()[0], 2)
        self.assertGreaterEqual(L.STATE["dupes"], 1)

    def test_listing_already_collected_by_analysis_is_still_announced(self):
        add_tracker(self.con, "A", URL_A)
        self.run_steps(2)
        self.publish("carhartt", 1001)
        d = T.parse_item(item(1001), "https://www.vinted.fr")
        T.insert_item(self.con, "A", "www.vinted.fr", d, T.iso(T.now()))   # l'analyse de fond passe avant
        self.con.commit()
        self.run_steps(2)
        self.assertEqual(self.live_ids(), [1001])
        self.assertEqual(len(self.notes), 1)

    def test_live_sequence_increases_even_for_old_rows(self):
        add_tracker(self.con, "A", URL_A)
        self.run_steps(2)
        self.publish("carhartt", 1001)
        self.run_steps(2)
        self.publish("carhartt", 1002)
        self.run_steps(2)
        seqs = dict(self.con.execute("SELECT id, live_seq FROM items WHERE live_seen=1").fetchall())
        self.assertLess(seqs[1001], seqs[1002])

    # -- erreurs et santé ----------------------------------------------------------
    def test_429_triggers_backoff_and_pause_health(self):
        add_tracker(self.con, "A", URL_A)
        self.run_steps(2)
        self.script.extend([429])
        self.feed.step()
        self.assertEqual(L.health(self.clock())[0], "pause")
        calls = len(FakeVinted.instances[-1].calls)
        self.feed.step()                       # pendant l'attente : aucune requête
        self.assertEqual(len(FakeVinted.instances[-1].calls), calls)
        self.clock.advance(200)
        self.feed.step()
        self.assertEqual(L.STATE["fail_streak"], 0)
        self.assertEqual(L.health(self.clock())[0], "ok")

    def test_repeated_5xx_and_network_errors_back_off_exponentially_then_reconnect(self):
        add_tracker(self.con, "A", URL_A)
        self.run_steps(2)
        self.script.extend([500, 502, ConnectionError("réseau coupé")])
        waits = []
        for _ in range(3):
            self.clock.advance(1000)
            self.feed.step()
            if L.STATE["backoff_until"]:
                waits.append(L.STATE["backoff_until"] - self.clock())
        self.assertEqual(L.STATE["fail_streak"], 3)
        self.assertEqual(waits, [4, 8])                  # 1er échec : retente au passage suivant
        self.assertGreaterEqual(L.STATE["reconnects"], 1)
        self.assertIsNone(self.feed.client)              # nouvelle session au prochain passage
        self.clock.advance(1000)
        self.feed.step()
        self.assertEqual(len(FakeVinted.instances), 2)
        self.assertEqual(L.STATE["fail_streak"], 0)

    def test_backoff_is_capped(self):
        add_tracker(self.con, "A", URL_A)
        self.run_steps(2)
        self.script.extend([503] * 12)
        for _ in range(12):
            self.clock.advance(10_000)
            self.feed.step()
        self.assertLessEqual(L.STATE["backoff_until"] - self.clock(), 120)

    def test_invalid_json_is_an_error_not_a_crash(self):
        add_tracker(self.con, "A", URL_A)
        self.run_steps(2)
        FakeVinted.instances[-1].search = lambda p: __import__("helpers").Resp(200, raise_json=True)
        self.feed.step()
        self.assertEqual(L.STATE["fail_streak"], 1)
        self.assertIn("JSON", L.STATE["last_error"])

    def test_health_states(self):
        self.assertEqual(L.health(self.clock())[0], "inactif")
        add_tracker(self.con, "A", URL_A)
        self.script.extend([503])
        self.feed.step()
        self.assertEqual(L.health(self.clock())[0], "demarrage")
        self.clock.advance(10)
        self.run_steps(2)
        self.assertEqual(L.health(self.clock())[0], "ok")
        self.clock.advance(3600)                          # plus aucune lecture réussie depuis 1 h
        self.assertEqual(L.health(self.clock())[0], "degrade")

    # -- notifications -------------------------------------------------------------
    def test_master_switch_off_sends_nothing_but_feed_still_updates(self):
        T.save_config({"notifications": False})
        add_tracker(self.con, "A", URL_A)
        self.run_steps(2)
        self.publish("carhartt", 1001)
        self.run_steps(2)
        self.assertEqual(self.notes, [])
        self.assertEqual(self.live_ids(), [1001])

    def test_switch_does_not_override_deals_mode(self):
        self.assertTrue(L.should_notify({"notifications": True, "notif_mac": "affaires"}, True))
        self.assertFalse(L.should_notify({"notifications": True, "notif_mac": "affaires"}, False))
        self.assertFalse(L.should_notify({"notifications": False, "notif_mac": "toutes"}, True))

    def test_one_notification_per_listing_and_cap(self):
        T.save_config({"notif_max_par_passage": 3})
        add_tracker(self.con, "A", URL_A)
        self.run_steps(2)
        self.publish("carhartt", 1005, 1004, 1003, 1002, 1001)
        self.run_steps(1)
        self.assertEqual(len(self.notes), 3)
        self.assertEqual(len({n[3] for n in self.notes}), 3)  # groupes distincts = une annonce chacun

    def test_open_feed_page_prevents_duplicate_mac_notification(self):
        add_tracker(self.con, "A", URL_A)
        self.run_steps(2)
        L.STATE["browser_notif_at"] = time.time()        # la page du flux notifie elle-même
        self.publish("carhartt", 1001)
        self.run_steps(1)
        self.assertEqual(self.notes, [])
        L.STATE["browser_notif_at"] = time.time() - 60   # page fermée : retour aux notifications macOS
        self.publish("carhartt", 1002)
        self.run_steps(1)
        self.assertEqual(len(self.notes), 1)


class MacNotifyCase(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self.saved = (L.subprocess.Popen, L._notifier_path)
        L.subprocess.Popen = lambda cmd, **kw: self.calls.append(cmd)

    def tearDown(self):
        L.subprocess.Popen, L._notifier_path = self.saved

    def test_terminal_notifier_click_opens_exact_url(self):
        L._notifier_path = lambda: "/opt/homebrew/bin/terminal-notifier"
        ch = L.mac_notify("T", "texte", url="https://www.vinted.fr/items/42", group="vinted-42")
        self.assertEqual(ch, "terminal-notifier")
        cmd = self.calls[0]
        self.assertEqual(cmd[cmd.index("-open") + 1], "https://www.vinted.fr/items/42")
        self.assertEqual(cmd[cmd.index("-group") + 1], "vinted-42")

    def test_fallback_opens_listing_or_nothing(self):
        L._notifier_path = lambda: None
        # Le fallback ne doit jamais ouvrir Vinted automatiquement.
        self.assertEqual(L.mac_notify("T", "x", url="https://www.vinted.fr/items/42"), "aucun")
        self.assertEqual(L.mac_notify("T", "x", url="https://www.vinted.fr/items/43", fallback="aucun"), "aucun")
        self.assertEqual(len(self.calls), 0)


if __name__ == "__main__":
    unittest.main()
