"""Outils communs aux scénarios navigateur : vérifications, diagnostics et artefacts.

Avec VT_ARTIFACTS=<dossier> (cas de la CI), chaque scénario y écrit :
  <scénario>/trace.zip         trace Playwright (ouvrable avec `playwright show-trace trace.zip`)
  <scénario>/console.log       messages de console et erreurs JavaScript de toutes les pages
  <scénario>/echec-NN-*.png    capture de la page au moment de chaque vérification ratée
  <scénario>/<nom>.png         captures demandées par le scénario (états clés)
  <scénario>/resultats.json    liste des vérifications et leur résultat
Sans VT_ARTIFACTS, rien n'est écrit : seul le résumé s'affiche.
"""
import json
import os
import re
import sys


class Run:
    def __init__(self, name):
        self.name = name
        root = os.environ.get("VT_ARTIFACTS")
        self.dir = os.path.join(root, name) if root else None
        if self.dir:
            os.makedirs(self.dir, exist_ok=True)
        self.results = []
        self.console = []
        self.page = None          # page à capturer en cas d'échec
        self.context = None

    # -- navigateur ---------------------------------------------------------------
    def new_context(self, browser, **kw):
        ctx = browser.new_context(**kw)
        if self.dir and self.context is None:
            ctx.tracing.start(screenshots=True, snapshots=True, sources=False)
            self.context = ctx
        ctx.on("page", self.watch)
        return ctx

    def watch(self, page):
        label = f"page{len(self.console)}"
        page.on("console", lambda m: self.console.append(f"[{label}] {m.type}: {m.text}"))
        page.on("pageerror", lambda e: self.console.append(f"[{label}] ERREUR JS: {e}"))
        return page

    def js_errors(self):
        return [c for c in self.console if "ERREUR JS" in c]

    # -- vérifications --------------------------------------------------------------
    def check(self, label, ok, detail=""):
        ok = bool(ok)
        self.results.append({"check": label, "ok": ok, "detail": str(detail)[:500]})
        print("OK   " if ok else "ÉCHEC", label, detail if detail else "", flush=True)
        if not ok:
            self.snap(f"echec-{len(self.results):02d}-{label}")
        return ok

    def snap(self, name, page=None, full_page=True):
        page = page or self.page
        if not (self.dir and page):
            return None
        safe = re.sub(r"[^\w-]+", "-", name, flags=re.UNICODE).strip("-")[:80] or "capture"
        path = os.path.join(self.dir, f"{safe}.png")
        try:
            page.screenshot(path=path, full_page=full_page)
        except Exception as e:  # une capture ratée ne doit pas masquer le vrai résultat
            self.console.append(f"capture impossible ({name}) : {e}")
            return None
        return path

    # -- fin ------------------------------------------------------------------------
    def finish(self):
        if self.dir:
            if self.context is not None:
                try:
                    self.context.tracing.stop(path=os.path.join(self.dir, "trace.zip"))
                except Exception as e:
                    self.console.append(f"trace impossible : {e}")
            with open(os.path.join(self.dir, "console.log"), "w", encoding="utf-8") as f:
                f.write("\n".join(self.console) + "\n")
            with open(os.path.join(self.dir, "resultats.json"), "w", encoding="utf-8") as f:
                json.dump({"scenario": self.name, "ok": all(r["ok"] for r in self.results),
                           "checks": self.results}, f, ensure_ascii=False, indent=2)
        passed = sum(r["ok"] for r in self.results)
        print(f"\n{passed}/{len(self.results)} vérifications réussies")
        sys.exit(0 if self.results and passed == len(self.results) else 1)
