"""Regression checks for the single-file frontend."""

import json
import re
from html.parser import HTMLParser
from pathlib import Path

import pytest


HTML = (Path(__file__).resolve().parents[1] / "index.html").read_text(encoding="utf-8")


class InlineScripts(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts = []
        self.in_script = False

    def handle_starttag(self, tag, attrs):
        if tag == "script":
            self.in_script = "src" not in dict(attrs)

    def handle_endtag(self, tag):
        if tag == "script":
            self.in_script = False

    def handle_data(self, data):
        if self.in_script:
            self.parts.append(data)


@pytest.fixture(scope="module")
def script():
    parser = InlineScripts()
    parser.feed(HTML)
    parser.close()
    return "\n".join(parser.parts)


def test_translation_key_parity(script):
    declaration = re.search(r"\bconst\s+I\s*=\s*(\{.*?^\s*\});", script, re.M | re.S)
    assert declaration, "Missing the inline translation dictionary"

    # Preserve quoted strings while converting bare JavaScript keys to JSON keys.
    conversion = re.compile(r'"(?:\\.|[^"\\])*"|(?P<key>\b[A-Za-z_]\w*)(?=\s*:)')
    dictionary = json.loads(conversion.sub(
        lambda match: json.dumps(match["key"]) if match["key"] else match[0],
        declaration[1],
    ))
    for locale in ("en", "hi", "mr"):
        assert isinstance(dictionary.get(locale), dict) and dictionary[locale], locale
    for locale in ("hi", "mr"):
        assert dictionary[locale].keys() == dictionary["en"].keys(), locale


def test_frontend_avoids_inner_html():
    assert not re.search(r"\binnerHTML\b", HTML)


@pytest.mark.parametrize(("action", "implementation"), [
    ("btn_ics", 'text/calendar'),
    ("btn_share", 'https://wa.me/?text='),
    ("btn_print", 'window.print('),
    ("btn_listen", 'new SpeechSynthesisUtterance('),
])
def test_result_controls_are_wired(script, action, implementation):
    assert re.search(rf'\baction\(\s*[\'"]{action}[\'"]\s*,', script)
    assert implementation in script
