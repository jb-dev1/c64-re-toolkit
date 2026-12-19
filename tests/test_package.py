"""The package's version is the one that pyproject.toml gives, and the documentation's links lead to files that exist."""
import os
import re
import unittest

import c64re
from tests.test_emulator import ROOT


class Package(unittest.TestCase):
    def test_version(self):
        with open(os.path.join(ROOT, "pyproject.toml"), encoding="utf-8") as file:
            self.assertIn(f'version = "{c64re.__version__}"', file.read())

    def test_links(self):
        """Every link to a file of the repository, and to a heading in one, leads somewhere."""
        names = ["README.md", "THIRD-PARTY.md"] + [os.path.join("docs", name) for name in os.listdir(os.path.join(ROOT, "docs"))]
        for name in names:
            with open(os.path.join(ROOT, name), encoding="utf-8") as file:
                text = file.read()
            text = re.sub(r"`[^`\n]*`", "", re.sub(r"(?s)```.*?```", "", text))      # code is no link
            for target in re.findall(r"\]\(([^)]+)\)", text):
                if target.startswith("http"):
                    continue
                path, _, anchor = target.partition("#")
                path = os.path.normpath(os.path.join(ROOT, os.path.dirname(name), path)) if path else os.path.join(ROOT, name)
                with self.subTest(name=name, target=target):
                    self.assertTrue(os.path.exists(path))
                    if anchor:
                        with open(path, encoding="utf-8") as file:
                            headings = [line.lstrip("#").strip() for line in file if line.startswith("#")]
                        made = [re.sub(r"[^\w\- ]", "", heading.lower()).replace(" ", "-") for heading in headings]
                        self.assertIn(anchor, made)


if __name__ == "__main__":
    unittest.main()
