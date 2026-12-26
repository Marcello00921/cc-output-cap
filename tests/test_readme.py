"""The README steps, followed as written, without the network."""
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
README = ROOT.joinpath("README.md").read_text(encoding="utf-8")
RAW = "https://raw.githubusercontent.com/Marcello00921/cc-output-cap/main/"


def anchor(title):
    return re.sub(r"[^\w\- ]", "", title.lower()).replace(" ", "-")


class ReadmeTest(unittest.TestCase):
    def test_links_inside_the_page_have_a_target(self):
        titles = {anchor(t) for t in re.findall(r"^#+ (.+)$", README, re.M)}
        for link in re.findall(r"\]\(#([^)]+)\)", README):
            self.assertIn(link, titles)

    def test_local_files_exist(self):
        paths = re.findall(r"\]\((?!https?:|#)([^)]+)\)", README) + re.findall(r'src="(?!https?:)([^"]+)"', README)
        self.assertTrue(paths)
        for path in paths:
            self.assertTrue(ROOT.joinpath(path).is_file(), path)

    def test_downloads_run_from_an_empty_folder(self):
        seen = 0
        for target, url in re.findall(r"^curl -fsSL -o (\S+) (\S+)$", README, re.M):
            self.assertTrue(url.startswith(RAW), url)
            with tempfile.TemporaryDirectory() as cwd:
                shutil.copy(ROOT / url[len(RAW):], Path(cwd, target))
                run = subprocess.run([sys.executable, target, "--help"], cwd=cwd, capture_output=True, timeout=60)
            self.assertEqual(run.returncode, 0, target)
            seen += 1
        self.assertGreaterEqual(seen, 3)

    def test_options_named_in_the_readme_exist(self):
        for script, options in re.findall(r"^python (\w+\.py)([^#\n]*)", README, re.M):
            source = ROOT.joinpath(script).read_text(encoding="utf-8")
            for option in re.findall(r"--[\w-]+", options):
                self.assertIn(f'"{option}"', source, script)


if __name__ == "__main__":
    unittest.main()
