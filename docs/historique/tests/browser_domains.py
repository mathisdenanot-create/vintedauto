"""Affichage de la santé par site Vinted dans le flux direct (Playwright + Chromium).

    python3 tests/browser_domains.py
"""
import os
import sys
import threading
import time
from http.server import ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from helpers import T, L, TempEnv, add_tracker  # noqa: E402
import server as S  # noqa: E402
from browser_common import Run  # noqa: E402


def set_domains(be_paused):
    now = time.time()
    L.STATE.update(on=True, filters=2, cycle_s=2, active_domains=["www.vinted.be", "www.vinted.fr"])
    fr = L.new_domain_state()
    fr.update(last_ok=now, filters=1)
    be = L.new_domain_state()
    if be_paused:
        be.update(fail_streak=3, backoff_until=now + 600, outage_since=now - 60, last_ok=now - 70,
                  last_error="HTTP 503", filters=1)
    else:
        be.update(last_ok=now, filters=1)
    L.STATE["domains"] = {"www.vinted.fr": fr, "www.vinted.be": be}
    L.aggregate(now)


def main():
    from playwright.sync_api import sync_playwright
    env = TempEnv()
    con = T.db()
    add_tracker(con, "FR", "https://www.vinted.fr/catalog?search_text=a")
    add_tracker(con, "BE", "https://www.vinted.be/catalog?search_text=b")
    srv = ThreadingHTTPServer(("127.0.0.1", 0), S.Handler)
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    run = Run("domaines")
    check = run.check
    with sync_playwright() as p:
        b = p.chromium.launch()
        ctx = run.new_context(b, viewport={"width": 1400, "height": 900})
        page = run.page = ctx.new_page()

        set_domains(be_paused=True)
        page.goto(base + "/feed")
        page.wait_for_timeout(1500)
        pills = page.eval_on_selector_all(".dpill", "ps=>ps.map(p=>p.className+' '+p.textContent)")
        check("une pastille par site", len(pills) == 2, str(pills))
        check("vinted.be en pause", any("pause" in x and "vinted.be" in x for x in pills), str(pills))
        check("vinted.fr OK", any(" ok " in f" {x} " and "vinted.fr" in x for x in pills), str(pills))
        check("état global « partiel »", "Partiel" in page.inner_text("#lstat"), page.inner_text("#lstat"))
        check("pastille globale dégradée (pas en pause)", page.get_attribute("#hpill", "class") == "hpill degrade")
        run.snap("flux-be-en-pause", full_page=False)

        set_domains(be_paused=False)
        page.wait_for_timeout(1500)
        check("retour à la normale sans recharger", page.get_attribute("#hpill", "class") == "hpill ok",
              page.inner_text("#lstat"))
        pills = page.eval_on_selector_all(".dpill", "ps=>ps.map(p=>p.className)")
        check("toutes les pastilles OK", pills == ["dpill ok", "dpill ok"], str(pills))

        L.STATE["domains"].pop("www.vinted.be")
        L.STATE["active_domains"] = ["www.vinted.fr"]
        page.wait_for_timeout(1500)
        check("un seul site : pastilles masquées", page.is_hidden("#dpills"))
        check("aucune erreur JavaScript", not run.js_errors(), str(run.js_errors()))
        srv.shutdown()
        con.close()
        env.close()
        run.finish()


if __name__ == "__main__":
    main()
