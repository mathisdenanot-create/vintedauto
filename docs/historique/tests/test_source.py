"""Hygiène du code : aucune séquence d'échappement invalide (dans une f-string HTML/JS, « \\. » devient « . »
en silence et casse une expression régulière JavaScript ; py_compile ne le signale pas)."""
import glob
import os
import shutil
import subprocess
import unittest
import warnings

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class Source(unittest.TestCase):
    def test_no_syntax_warnings(self):
        files = glob.glob(os.path.join(ROOT, "*.py")) + glob.glob(os.path.join(ROOT, "tests", "*.py"))
        self.assertTrue(files)
        for path in files:
            with open(path, encoding="utf-8") as f:
                src = f.read()
            with warnings.catch_warnings():
                warnings.simplefilter("error")
                try:
                    compile(src, path, "exec")
                except SyntaxError as e:          # SyntaxWarning transformé en erreur
                    self.fail(f"{os.path.basename(path)} : {e}")


    @unittest.skipUnless(shutil.which("python3.11"), "python3.11 absent")
    def test_compiles_on_python_311(self):
        """La CI tourne en 3.11 : une barre oblique inverse dans une expression de f-string y est une erreur
        de syntaxe (permise seulement depuis 3.12), invisible en local avec un Python plus récent."""
        files = glob.glob(os.path.join(ROOT, "*.py")) + glob.glob(os.path.join(ROOT, "tests", "*.py"))
        code = "import sys\nfor f in sys.argv[1:]:\n    compile(open(f, encoding='utf-8').read(), f, 'exec')\n"
        r = subprocess.run(["python3.11", "-c", code, *files], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr[-500:])


if __name__ == "__main__":
    unittest.main()
