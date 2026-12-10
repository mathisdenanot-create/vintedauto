"""Page Opportunités : pépites (marques peu connues à forte demande) dans un vrai navigateur.

    python3 tests/browser_opportunities.py
"""
import os
import sys
import threading
import unittest
from http.server import ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import helpers  # noqa: E402  (ajoute la racine du projet au chemin d'import)
ROOT = helpers.ROOT
T = helpers.T
import server as S  # noqa: E402
import pepites as P  # noqa: E402
from browser_common import Run  # noqa: E402
from test_pepites import Base  # noqa: E402


class Seed(Base):
    """Réutilise le faux marché des tests : 2 pépites classées, 1 marque en observation, 1 grand public."""

    def runTest(self):
        pass

    def build(self):
        self.seen("Fulsap", 5, brand_id=4242)
        self.m.add("Fulsap", 800, [(i, 60 + i % 15, 22) for i in range(1000, 1030)], brand_id=4242)
        self.seen("Atelier Noir", 5, brand_id=51, start=100)
        self.m.add("Atelier Noir", 2400, [(i, 45, 9) for i in range(2000, 2025)], brand_id=51)
        self.seen("Petite", 5, brand_id=77, start=200)
        self.m.add("Petite", 600, [(i, 30, 3) for i in range(3000, 3004)], brand_id=77)
        self.seen("Gros", 5, brand_id=8, start=300)
        self.m.add("Gros", 400000, [(i, 30, 3) for i in range(4000, 4004)], brand_id=8)
        self.measure_all()
        self.m.sold |= set(range(1000, 1022)) | set(range(2000, 2009))
        self.age(1.1)
        self.verify_all()
        self.age(7)
        # quelques passages de la recherche continue (pour la section « Comment l'outil cherche »)
        T.save_config({"pepite_requete_pause_h": 0})
        self.m.add_pool("Kiyo Studio", 3, brand_id=11, title="veste")
        self.m.add_pool("Maison Lune", 2, brand_id=12, title="pull", start=61000)
        for label in ("veste", "pull", "workwear"):
            P.seed_queries(self.con)
            self.con.execute("UPDATE pep_queries SET last_run=CASE WHEN label=? THEN NULL ELSE '9999' END", (label,))
            P.discover(self.con, T.load_config(), self.client())
        self.con.execute("UPDATE pep_queries SET last_run=NULL WHERE last_run='9999'")
        self.con.commit()


def main():
    from playwright.sync_api import sync_playwright
    seed = Seed()
    seed.setUp()
    seed.build()
    srv = ThreadingHTTPServer(("127.0.0.1", 0), S.Handler)
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    run = Run("opportunites")
    check = run.check
    with sync_playwright() as p:
        b = p.chromium.launch()
        ctx = run.new_context(b, viewport={"width": 1400, "height": 1000})
        page = run.page = ctx.new_page()
        page.goto(base + "/opportunities")
        names = page.locator("#opcards .ocard h3").all_inner_texts()
        check("marques en cartes, pépites en tête", names[:2] == ["Fulsap", "Atelier Noir"], str(names))
        check("grande marque absente", "Gros" not in names, str(names))
        first = page.locator("#opcards .ocard").first
        check("badge de source et anneau de score", first.locator(".osrc").inner_text().lower() == "pépite"
              and first.locator("svg.ring").count() == 1)
        check("prix fiable affiché (≥ 8 ventes)", "€" in first.locator(".ostats").inner_text())
        check("carte demande × rareté : points cliquables", page.locator("#opmap .pt").count() >= 2)
        page.locator("#optabs [data-f=observation]").click()
        obs = page.locator("#opcards .ocard h3").all_inner_texts()
        check("filtre par type : observation", obs == ["Petite"], str(obs))
        page.locator("#optabs [data-f=all]").click()
        page.fill("#opq", "atel")
        check("recherche", page.locator("#opcards .ocard h3").all_inner_texts() == ["Atelier Noir"])
        page.fill("#opq", "")
        page.locator('#opmap .pt[data-k="fulsap"]').click()
        check("clic sur un point : détail de la marque", "Fulsap" in page.inner_text("#opdetail"))
        check("clic sur un point : carte sélectionnée", page.locator(".ocard.sel h3").inner_text() == "Fulsap")
        page.select_option("#opsort", "rarity")
        check("tri par rareté", page.locator("#opcards .ocard").count() == len(names))
        page.locator("details.op-more", has_text="Comment l’outil cherche").locator("summary").click()
        how = page.locator("details.op-more", has_text="Comment l’outil cherche")
        check("explication de la recherche continue", "recherche à la fois" in how.inner_text())
        check("recherches notées affichées", "veste" in how.inner_text() and "Nouvelles marques" in how.inner_text())
        run.snap("opportunites")
        page.locator("#opcards .ocard", has_text="Fulsap").locator("text=Créer le filtre").click()
        page.wait_for_load_state()
        tags = page.eval_on_selector_all(".tagbox[data-name=brand] .tag", "t=>t.map(x=>x.dataset.v)")
        check("créer le filtre : marque stricte pré-remplie", tags == ["Fulsap #4242"], str(tags))
        check("créer le filtre : nom pré-rempli", page.input_value("#fn") == "Fulsap")
        mctx = run.new_context(b, viewport={"width": 390, "height": 844})
        mobile = mctx.new_page()
        mobile.goto(base + "/opportunities")
        overflow = mobile.evaluate("document.documentElement.scrollWidth - window.innerWidth")
        check("mobile : pas de débordement de page", overflow <= 1, f"{overflow}px")
        check("aucune erreur JavaScript", not run.js_errors(), str(run.js_errors()))
        srv.shutdown()
        seed.tearDown()
        run.finish()


if __name__ == "__main__":
    unittest.TestCase.maxDiff = None
    main()
