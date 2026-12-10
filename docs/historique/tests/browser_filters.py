"""Parcours navigateur de la page Filtres d'achat (Playwright + Chromium).

    python3 tests/browser_filters.py
"""
import os
import sys
import threading
from datetime import timedelta
from http.server import ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from helpers import T, TempEnv  # noqa: E402
import filtres as F  # noqa: E402
from browser_common import Run  # noqa: E402
import server as S  # noqa: E402


def seed(con):
    F.remember_labels(con, "brand", {"362": "Carhartt", "65": "Dickies"})
    F.remember_labels(con, "size", {"207": "W32"})
    rows = [("Carhartt", "Workwear", "https://www.vinted.fr/catalog?search_text=detroit&brand_ids[]=362&price_to=45", 1, 9),
            ("Dickies", "Workwear", "https://www.vinted.fr/catalog?search_text=874&brand_ids[]=65&price_to=25", 1, 2),
            ("Arcteryx", "Vestes", "https://www.vinted.fr/catalog?search_text=beta&price_to=150", 0, 5)]
    now = T.now()
    rid = 1
    for name, folder, url, active, n in rows:
        con.execute("""INSERT INTO trackers (name, url, created_at, live, folder, active, meta, rev)
                       VALUES (?,?,?,1,?,?,'{}',1)""", (name, url, T.iso(now - timedelta(days=10)), folder, active))
        for _ in range(n):
            con.execute("""INSERT INTO items (id, tracker, domain, title, brand, price, currency, url, first_seen, status,
                           sold_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                        (rid, name, "www.vinted.fr", f"A{rid}", name, 100, "EUR", "https://x", T.iso(now - timedelta(hours=2)),
                         "sold", T.iso(now)))
            rid += 1
    con.commit()


def main():
    from playwright.sync_api import sync_playwright
    env = TempEnv(reco_ventes_min=5)
    con = T.db()
    seed(con)
    srv = ThreadingHTTPServer(("127.0.0.1", 0), S.Handler)
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    run = Run("filtres")
    check = run.check

    with sync_playwright() as p:
        b = p.chromium.launch()
        ctx = run.new_context(b, viewport={"width": 1400, "height": 950})
        page = run.page = ctx.new_page()
        page.on("dialog", lambda d: d.accept())
        visible = lambda: page.eval_on_selector_all(".frow[data-name]", "rs=>rs.filter(r=>!r.hidden&&r.offsetParent).map(r=>r.dataset.name)")

        page.goto(base + "/filters")
        order = page.eval_on_selector_all("[data-folder=Workwear] .frow[data-name]", "rs=>rs.map(r=>r.dataset.name)")
        check("tri par défaut : tombées 7 j", order == ["Carhartt", "Dickies"], str(order))
        page.click("[data-tab=on]")
        check("onglet Actifs", sorted(visible()) == ["Carhartt", "Dickies"], str(visible()))
        page.click("[data-tab=off]")
        check("onglet Inactifs", visible() == ["Arcteryx"], str(visible()))
        page.click("[data-tab=all]")
        page.fill("#fq", "874")
        check("recherche (mot-clé)", visible() == ["Dickies"], str(visible()))
        page.fill("#fq", "vestes")
        check("recherche (dossier)", visible() == ["Arcteryx"], str(visible()))
        page.fill("#fq", "")
        page.select_option("#fsort", "name")
        order = page.eval_on_selector_all("[data-folder=Vestes] .frow[data-name], [data-folder=Workwear] .frow[data-name]",
                                          "rs=>rs.map(r=>r.dataset.name)")
        check("tri par nom", order == ["Arcteryx", "Carhartt", "Dickies"], str(order))
        con.execute("UPDATE trackers SET updated_at=? WHERE name='Dickies'", (T.iso(T.now()),))
        con.commit()
        page.reload()
        page.select_option("#fsort", "updated")
        order = page.eval_on_selector_all("[data-folder=Workwear] .frow[data-name]", "rs=>rs.map(r=>r.dataset.name)")
        check("tri par modification", order == ["Dickies", "Carhartt"], str(order))
        page.click("#fexp")
        check("tout replier", visible() == [] and page.inner_text("#fexp") == "Tout déplier")
        page.click("#fexp")
        check("tout déplier", len(visible()) == 3)
        page.click("[data-folder=Vestes] .fold-h")
        check("dossier repliable", "Arcteryx" not in visible())
        page.reload()
        check("repli mémorisé", "Arcteryx" not in visible())
        page.click("[data-folder=Vestes] .fold-h")

        page.click(".frow[data-name=Dickies] [data-toggle=active] + .slider")
        page.wait_for_timeout(400)
        check("interrupteur actif → serveur", F.get(con, "Dickies")["active"] == 0)
        page.click("[data-tab=on]")
        check("onglet mis à jour sans rechargement", visible() == ["Carhartt"], str(visible()))
        page.click("[data-tab=all]")

        page.click(".frow[data-name=Carhartt] details.menu summary")
        check("menu d'actions", page.is_visible(".frow[data-name=Carhartt] .mlist >> text=Modifier"))
        page.click(".frow[data-name=Carhartt] .mlist >> text=/Prix max/")
        page.wait_for_load_state()
        check("appliquer la recommandation", F.criteria_from_url(F.get(con, "Carhartt")["url"])["price_to"] == 75,
              page.inner_text(".msg")[:120])

        # import + annulation
        page.click("[data-open-imp]")
        page.fill("#impf textarea", "https://www.vinted.fr/catalog?search_text=nike%20tn&price_to=60\nhttps://www.vinted.fr/items/1")
        page.fill("#impf input[name=folder]", "Sneakers")
        page.click("#impf button[type=submit]")
        page.wait_for_load_state()
        check("import : rapport", "1 filtre(s) créé(s)" in page.inner_text("main") and "Refusés" in page.inner_text("main"))
        check("import : dossier appliqué", (F.get(con, "Nike tn") or {"folder": None})["folder"] == "Sneakers")
        page.click("text=Annuler cet import")
        page.wait_for_load_state()
        check("import annulé", F.get(con, "Nike tn") is None)

        # création depuis une URL importée
        page.goto(base + "/filters/new")
        page.fill("#impurl", "https://www.vinted.fr/catalog?search_text=detroit&brand_ids[]=362&catalog[]=5&size_ids[]=207"
                             "&material_ids[]=44&price_to=40")
        page.click("#impbtn")
        page.wait_for_timeout(600)
        check("import d'URL : mots-clés", page.input_value("#fs") == "detroit")
        check("import d'URL : prix max", page.input_value("#fmax") == "40")
        check("import d'URL : catégorie cochée", page.is_checked("input[name=catalog][value='5']"))
        tags = page.eval_on_selector_all(".tagbox[data-name=brand] .tag", "t=>t.map(x=>x.dataset.v)")
        check("import d'URL : marque avec identifiant", tags == ["Carhartt #362"], str(tags))
        check("import d'URL : critère avancé conservé", "conservé" in page.inner_text("#impmsg"))
        page.fill("#fn", "Detroit W32")
        page.fill("#bt", "Dickies #65")
        page.press("#bt", "Enter")
        page.wait_for_timeout(700)
        check("aperçu en direct", "Marque : Carhartt, Dickies" in page.inner_text("#pv"), page.inner_text("#pv")[:200])
        page.click("label.swl:has(input[name=bot_kops]) .slider")
        page.click("text=Créer le filtre")
        page.wait_for_load_state()
        row = F.get(con, "Detroit W32")
        c = F.criteria_from_url(row["url"]) if row else {}
        check("filtre créé avec critères structurés", row is not None and c["brand"] == ["362", "65"] and c["size"] == ["207"]
              and ["material_ids[]", "44"] in c["extra"] and row["bot_kops"] == 1, str(c))
        k = page.get_attribute(".frow[data-name='Detroit W32'] .bico.b-kops", "title")
        check("Kops non connecté affiché honnêtement", "non connecté" in k and "sera envoyée" in k, k)
        check("badge Nouveau", page.is_visible(".frow[data-name='Detroit W32'] .badge-new"))

        page.goto(base + "/filters/new")
        page.fill("#fn", "carhartt")
        page.fill("#fs", "x")
        page.click("text=Créer le filtre")
        page.wait_for_load_state()
        check("doublon de nom refusé", "existe déjà" in page.inner_text(".msg.err"))

        page.goto(base + "/filters")
        run.snap("liste")
        page.goto(base + "/filters/edit?name=Carhartt")
        run.snap("modifier")
        mctx = run.new_context(b, viewport={"width": 390, "height": 844})
        mobile = mctx.new_page()
        mobile.goto(base + "/filters")
        overflow = mobile.evaluate("document.documentElement.scrollWidth - window.innerWidth")
        check("mobile : pas de débordement horizontal", overflow <= 1, f"{overflow}px")
        run.snap("mobile", page=mobile, full_page=False)
        check("aucune erreur JavaScript", not run.js_errors(), str(run.js_errors()))
        srv.shutdown()
        con.close()
        env.close()
        run.finish()


if __name__ == "__main__":
    main()
