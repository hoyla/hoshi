"""Use the actual page in headless Chrome with a controllable local API."""
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "web" / "static"
CHROME = shutil.which("google-chrome") or shutil.which("chromium") or next(
    (str(p) for p in (Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"),
                       Path("C:/Program Files/Google/Chrome/Application/chrome.exe")) if p.is_file()), None)


@unittest.skipUnless(CHROME, "headless Chrome is unavailable")
class WebInputTests(unittest.TestCase):
    def test_only_visible_reviewed_input_can_be_submitted(self):
        fixture = (ROOT / "tests" / "web_input.js").read_text(encoding="utf-8")
        app = (STATIC / "app.js").read_text(encoding="utf-8")
        html = (STATIC / "index.html").read_text(encoding="utf-8").replace(
            '<script src="/static/app.js"></script>',
            f"<script>{fixture}</script><script>{app}</script><script>checkInput()</script>")
        with tempfile.TemporaryDirectory() as folder:
            page = Path(folder) / "test.html"
            page.write_text(html, encoding="utf-8")
            result = subprocess.run(
                [CHROME, "--headless", "--disable-gpu", "--disable-background-networking", "--no-first-run",
                 f"--user-data-dir={folder}/profile", "--virtual-time-budget=15000", "--dump-dom", page.as_uri()],
                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=40)
            self.assertEqual(result.returncode, 0, result.stderr[-2000:])
            self.assertTrue('<output id="test-verdict">passed</output>' in result.stdout,
                            result.stdout.rsplit('<output id="test-verdict">', 1)[-1][:600] or result.stderr[-600:])
