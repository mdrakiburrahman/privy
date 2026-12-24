"""The static Screen Control site's build: self-contained, under a strict policy, and stamped with its commit."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from html.parser import HTMLParser
from pathlib import Path

import pytest
from PIL import Image

import privy.hub
from privy.hub.screen_site import CSP, build_site

COMMIT = "0123456789abcdef0123456789abcdef01234567"
POWERSHELL = shutil.which("pwsh") or shutil.which("powershell")


class Page(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.meta: dict[str, str] = {}
        self.refs: list[str] = []
        self.inline: list[str] = []
        self._script = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = dict(attrs)
        self.inline.extend(f"{tag}[{name}]" for name in values if name == "style" or name.startswith("on"))
        if tag == "style":
            self.inline.append("style")
        if tag == "meta":
            self.meta[values.get("name") or values.get("http-equiv") or ""] = values.get("content") or ""
        for name in ("src", "href"):
            if values.get(name):
                self.refs.append(values[name])
        self._script = tag == "script" and not values.get("src")

    def handle_data(self, data: str) -> None:
        if self._script and data.strip():
            self.inline.append("script")

    def handle_endtag(self, tag: str) -> None:
        if tag == "script":
            self._script = False


def test_site_is_self_contained_under_a_strict_policy_and_stamped(tmp_path):
    files = build_site(tmp_path, COMMIT, version="9.9.9")
    assert files[-1] == "index.html", "index.html is written (and deployed) last"
    for name in ("index.html", "404.html"):
        page = Page()
        page.feed((tmp_path / name).read_text(encoding="utf-8"))
        assert page.meta["Content-Security-Policy"] == CSP
        assert (page.meta["privy-build"], page.meta["robots"], page.meta["referrer"]) == (
            COMMIT,
            "noindex,nofollow",
            "no-referrer",
        )
        assert page.inline == []
        local = [ref for ref in page.refs if not ref.startswith("./")]
        assert local and all((tmp_path / ref).is_file() for ref in local), page.refs
    assert any(re.fullmatch(r"assets/app\.[0-9a-f]{12}\.js", name) for name in files)
    assert any(re.fullmatch(r"assets/site\.[0-9a-f]{12}\.css", name) for name in files)
    manifest = json.loads((tmp_path / "manifest.webmanifest").read_text(encoding="utf-8"))
    for icon in manifest["icons"]:
        if icon["type"] == "image/png":
            side = int(icon["sizes"].split("x")[0])
            assert Image.open(tmp_path / icon["src"]).size == (side, side)
    assert Image.open(tmp_path / "apple-touch-icon.png").size == (180, 180)
    stamp = json.loads((tmp_path / "version.json").read_text(encoding="utf-8"))
    assert (stamp["commit"], stamp["version"]) == (COMMIT, "9.9.9")


@pytest.mark.skipif(POWERSHELL is None, reason="needs PowerShell")
def test_wake_command_is_valid_powershell():
    # The page can't read the listener's reply, so a command that doesn't parse would fail silently.
    script = (Path(privy.hub.__file__).parent / "assets" / "screen_relay.js").read_text(encoding="utf-8")
    command = re.search(r"WAKE_COMMAND = String\.raw`(.*?)`;", script, re.S).group(1)
    parse = (
        "$errors = $null; [void][System.Management.Automation.Language.Parser]::ParseInput("
        "[Console]::In.ReadToEnd(), [ref]$null, [ref]$errors); $errors.Count"
    )
    result = subprocess.run(
        [POWERSHELL, "-NoProfile", "-NonInteractive", "-Command", parse],
        input=command,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.stdout.strip() == "0", result.stdout + result.stderr
