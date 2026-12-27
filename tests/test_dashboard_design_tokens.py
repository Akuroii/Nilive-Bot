"""Design-token regressions for the dashboard restyle (dashboard/DESIGN.md).

Pins the agreed system so it cannot silently drift again:
  * tokens.css is the single colour source, defined for BOTH themes
    (a dark-only token leaks into light — that bug made the light
    topbar dark via --surface-glass);
  * the violet budget: --accent is #7f4ee6, white text on it passes
    AA, violet-as-text goes through --accent-text;
  * muted/status text colours pass AA (4.5:1) on --bg2 in both themes;
  * only the agreed font families are referenced (Geist / Geist Mono /
    Instrument Serif) — no Inter, no JetBrains Mono;
  * tokens.css loads before main.css on the shell and standalone pages;
  * macros/ui.html renders the shared patterns pages adopted.

    python scripts/run_python_tests.py design_tokens
"""
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CSS = ROOT / "dashboard" / "static" / "css"
TPL = ROOT / "dashboard" / "templates"


def _tokens(block_text):
    return dict(re.findall(r"(--[a-z0-9-]+)\s*:\s*([^;]+);", block_text))


def _theme_blocks():
    css = (CSS / "tokens.css").read_text(encoding="utf-8")
    dark = re.search(r':root\[data-theme="dark"\]\s*\{(.*?)^\}', css, re.S | re.M).group(1)
    light = re.search(r':root\[data-theme="light"\]\s*\{(.*?)^\}', css, re.S | re.M).group(1)
    return _tokens(dark), _tokens(light)


def _lum(hex_color):
    h = hex_color.strip().lstrip("#")
    rgb = [int(h[i:i + 2], 16) / 255 for i in (0, 2, 4)]
    rgb = [c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4 for c in rgb]
    return 0.2126 * rgb[0] + 0.7152 * rgb[1] + 0.0722 * rgb[2]


def contrast(fg, bg):
    l1, l2 = sorted((_lum(fg), _lum(bg)), reverse=True)
    return (l1 + 0.05) / (l2 + 0.05)


class TokenCompletenessTests(unittest.TestCase):
    def test_every_colour_token_defined_in_both_themes(self):
        dark, light = _theme_blocks()
        self.assertEqual(set(dark), set(light),
                         f"dark-only={sorted(set(dark) - set(light))} "
                         f"light-only={sorted(set(light) - set(dark))}")

    def test_violet_primary_is_the_agreed_value(self):
        dark, light = _theme_blocks()
        self.assertEqual(dark["--accent"], "#7f4ee6")
        self.assertEqual(light["--accent"], "#7f4ee6")


class ContrastTests(unittest.TestCase):
    PAIRS = [
        ("--on-accent", "--accent"),        # white on primary buttons
        ("--accent-text", "--bg2"),         # violet links/code on dark, text on light
        ("--text3", "--bg2"),               # muted text
        ("--text3", "--bg3"),               # muted text on cards (regression: was 4.43:1)
        ("--text3", "--bg4"),               # muted text on raised surfaces
        ("--text2", "--bg2"),               # secondary text
        ("--success-text", "--bg2"),
        ("--warning-text", "--bg2"),
        ("--danger-text", "--bg2"),
        ("--on-danger", "--danger"),        # hover fill text
    ]

    def test_text_pairings_pass_aa_in_both_themes(self):
        dark, light = _theme_blocks()
        for theme, tokens in (("dark", dark), ("light", light)):
            for fg_name, bg_name in self.PAIRS:
                with self.subTest(theme=theme, fg=fg_name, bg=bg_name):
                    ratio = contrast(tokens[fg_name], tokens[bg_name])
                    self.assertGreaterEqual(
                        ratio, 4.5,
                        f"{theme}: {fg_name} on {bg_name} = {ratio:.2f}:1 (< 4.5)")


class TypographyTests(unittest.TestCase):
    def test_agreed_families_are_the_only_ones_referenced(self):
        for path in sorted(CSS.glob("*.css")):
            text = path.read_text(encoding="utf-8")
            for banned in ("'Inter'", 'font-family: Inter', "JetBrains", "Fira Code"):
                self.assertNotIn(banned, text, f"{path.name} still references {banned}")
        tokens = (CSS / "tokens.css").read_text(encoding="utf-8")
        self.assertIn("'Geist'", tokens)
        self.assertIn("'Geist Mono'", tokens)
        self.assertIn("'Instrument Serif'", tokens)

    def test_shell_and_standalone_pages_load_agreed_fonts(self):
        for rel in ("base.html", "login.html", "errors/403.html",
                    "errors/404.html", "errors/500.html"):
            text = (TPL / rel).read_text(encoding="utf-8")
            self.assertIn("family=Geist", text, rel)
            self.assertIn("Instrument+Serif", text, rel)
            self.assertNotIn("family=Inter", text, rel)


class LoadOrderTests(unittest.TestCase):
    def test_tokens_load_before_main_everywhere_main_loads(self):
        cases = {
            "base.html": "css/main.css",
            "login.html": "css/main.css",
            "errors/403.html": "/static/css/main.css",
            "errors/404.html": "/static/css/main.css",
            "errors/500.html": "/static/css/main.css",
        }
        for rel, main_ref in cases.items():
            text = (TPL / rel).read_text(encoding="utf-8")
            self.assertLess(text.index("tokens.css"), text.index(main_ref),
                            f"{rel}: tokens.css must precede main.css")

    def test_main_css_keeps_colour_scheme_declarations(self):
        # Pinned by test_dashboard_stabilization_audit too; tokens.css
        # owns colours, main.css owns the UA colour-scheme hint.
        css = (CSS / "main.css").read_text(encoding="utf-8")
        self.assertIn("color-scheme: dark", css)
        self.assertIn("color-scheme: light", css)


class MacroTests(unittest.TestCase):
    def _env(self):
        from jinja2 import Environment, FileSystemLoader
        return Environment(loader=FileSystemLoader(str(TPL)))

    def test_ui_macros_render_shared_patterns(self):
        env = self._env()
        ui = env.get_template("macros/ui.html").module
        card = str(ui.stat_card("Guilds", 12, modifier="stat-accent", sub="total"))
        self.assertIn('class="stat-card stat-accent"', card)
        self.assertIn('class="stat-label">Guilds<', card)
        self.assertIn('class="stat-value">12<', card)
        self.assertIn('class="stat-sub">total<', card)
        self.assertIn('class="badge badge-warning"', str(ui.badge("Missing", "badge-warning")))
        self.assertIn('href="#nero-i-database"', str(ui.card_title("database", "Database")))

        tpl = env.from_string(
            "{% import 'macros/ui.html' as ui %}"
            "{% call ui.empty_state('pulse') %}Nothing <code>here</code>{% endcall %}")
        rendered = tpl.render()
        self.assertIn('class="empty-state"', rendered)
        self.assertIn("#nero-i-pulse", rendered)
        self.assertIn("Nothing <code>here</code>", rendered)

    def test_health_and_backups_adopt_macros(self):
        for rel in ("general/health.html", "general/backups.html"):
            text = (TPL / rel).read_text(encoding="utf-8")
            self.assertIn("macros/ui.html", text, rel)
            self.assertIn("ui.stat_card(", text, rel)
            self.assertIn("ui.empty_state(", text, rel)


if __name__ == "__main__":
    unittest.main()
