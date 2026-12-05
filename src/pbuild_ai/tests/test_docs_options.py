"""Every command line option must be documented in README.md and the man page.

The option list is extracted from the argparse definitions in
pbuild_ai.py (the parser is built inside the __main__ block, so it is read
statically). Options marked with argparse.SUPPRESS are internal and exempt.
"""

import re
import unittest
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[3]
_MAIN = _ROOT / "src" / "pbuild_ai" / "pbuild_ai.py"
_README = _ROOT / "README.md"
_MAN = _ROOT / "man" / "pbuild-ai.1"

# Leading positional string arguments of every add_argument() call, one call
# per source line (the option names always start the call).
_ADD_RE = re.compile(r'add_argument\(\s*((?:"[^"]+"\s*,\s*)+)')


def _options():
    """(documented option names, suppressed option names) from the source."""
    options, suppressed = set(), set()
    for line in _MAIN.read_text(encoding="utf-8").splitlines():
        m = _ADD_RE.search(line)
        if not m:
            continue
        names = {o for o in re.findall(r'"([^"]+)"', m.group(1))
                 if o.startswith("--")}
        if "argparse.SUPPRESS" in line:
            suppressed |= names
        else:
            options |= names
    return options, suppressed


class TestDocumentedOptions(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.options, cls.suppressed = _options()
        cls.readme = _README.read_text(encoding="utf-8")
        cls.man = _MAN.read_text(encoding="utf-8")

    def test_parser_options_found(self):
        # Guards against the extraction regex silently matching nothing.
        self.assertIn("--fix", self.options)
        self.assertIn("--ai-server", self.options)
        self.assertTrue(self.suppressed)

    def test_every_option_is_in_readme(self):
        missing = sorted(o for o in self.options if o not in self.readme)
        self.assertEqual(missing, [], f"undocumented in README.md: {missing}")

    def test_every_option_is_in_manpage(self):
        # roff escapes the hyphens: \-\-fix
        missing = sorted(o for o in self.options
                         if o.replace("-", "\\-") not in self.man)
        self.assertEqual(missing, [], f"undocumented in man/pbuild-ai.1: {missing}")

    def test_suppressed_option_stays_hidden(self):
        for name in self.suppressed:
            self.assertNotIn(name, self.readme)

    def test_removed_all_option_is_gone(self):
        # --all was dropped; --allow-tool-scripts must not trip the check.
        self.assertIsNone(re.search(r"--all(?![\w-])", self.readme))
        self.assertIsNone(re.search(r"--all(?![\w-])", self.man))

    def test_manpage_documents_default_round_limit(self):
        # The man page once claimed 15 while the parser default is 30.
        m = re.search(r"\\-\\-max\\-ai\\-rounds N(.*?)\n\.TP", self.man, re.S)
        self.assertIsNotNone(m)
        self.assertIn("default: 30", m.group(1))


if __name__ == "__main__":
    unittest.main()
