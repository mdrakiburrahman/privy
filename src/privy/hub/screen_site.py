"""The static Screen Control website: the hub's Screen Control page, connected straight to Azure Relay.

``python -m privy.hub.screen_site OUTPUT --commit SHA`` writes the site for Azure Storage static website
hosting: ``index.html``, one script and one stylesheet with content-hashed names, a web app manifest,
icons, ``404.html``, ``robots.txt``, and ``version.json``. The page asks for one Relay connection string,
signs short-lived SAS tokens with it in the browser, and connects to nothing but that Relay namespace.
"""

from __future__ import annotations

import argparse
import hashlib
import html
import io
import json
import shutil
from datetime import datetime, timezone
from pathlib import Path

from privy import __version__
from privy.hub.dashboard_assets import CSS
from privy.hub.remote_exec import EXEC_PAGE_CSS
from privy.hub.screen_control import SCREEN_BASE_CSS, SCREEN_CSS, SCREEN_ICON, _asset, panel

#: Static websites cannot send headers, so the policy is a meta tag; frame-ancestors is not
#: allowed there, and screen_site.js refuses to run in a frame instead.
CSP = (
    "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self'; manifest-src 'self'; "
    "connect-src wss://*.servicebus.windows.net https://*.servicebus.windows.net; base-uri 'none'; form-action 'none'"
)
BACKGROUND, GLYPH = (19, 44, 49), (142, 240, 200)
THEME = "#132c31"
TITLE = "Screen Control · privy"
DESCRIPTION = "See and control a Windows machine running a privy listener from any browser, over Azure Relay."

SITE_CSS = """
html.booting body{visibility:hidden}
body{min-height:100vh;min-height:100dvh}
.site{max-width:1240px;margin:0 auto;padding:max(18px,env(safe-area-inset-top)) max(18px,env(safe-area-inset-right))
max(24px,env(safe-area-inset-bottom)) max(18px,env(safe-area-inset-left))}
.site-header{display:flex;align-items:center;justify-content:space-between;gap:12px;margin:0 0 18px}
.site-brand{display:flex;align-items:center;gap:10px;color:var(--ink);font-size:16px;font-weight:650;letter-spacing:-.3px}
.site-brand:hover{text-decoration:none}.site-brand img{width:28px;height:28px;border-radius:7px}
.site-brand span{color:var(--muted);font-weight:500}
.site-build{font:10px var(--mono);color:var(--faint)}
.site-connect{margin-bottom:4px}
.screen-panel.typing{position:fixed;inset:0;z-index:1000;height:100dvh;min-height:0;margin:0}
.screen-clicks{flex:none;width:auto;margin-left:auto;flex-wrap:nowrap}
.screen-clicks .exec-button{height:40px;font-size:12px;touch-action:manipulation}
.site-connection{flex:1 1 380px}
.site-connection input{font:12px var(--mono)}
.site-connection input[aria-invalid="true"]{border-color:var(--red);outline-color:var(--red)}
.site-remember{display:flex;align-items:center;gap:7px;flex-basis:100%;font-size:11px;color:var(--muted);cursor:pointer}
.site-error{flex-basis:100%;margin:0;color:var(--red);font-size:11px;font-weight:600}
.site-help{margin-bottom:16px}
.site-footer{display:flex;flex-wrap:wrap;gap:8px 16px;justify-content:space-between;margin-top:22px;color:var(--faint);
font:10px var(--mono)}
.site-missing{max-width:520px;margin:18vh auto;padding:0 20px;text-align:center}
.site-missing h1{font-size:24px;margin-bottom:10px}
.screen-wake{display:grid;justify-items:center;gap:12px;max-width:460px}
.screen-wake p{margin:0}.screen-wake [hidden]{display:none}
.screen-wake-confirm{display:grid;justify-items:center;gap:12px;font:400 12px/1.55 var(--sans);color:#cfe0e6}
.screen-wake-actions{display:flex;flex-wrap:wrap;justify-content:center;gap:8px}
.screen-wake-status{font:400 12px/1.5 var(--sans);color:#cfe0e6}.screen-wake-status:empty{display:none}
@media(max-width:760px){.exec-heading{margin:0 0 16px}.exec-heading h1{font-size:24px}.exec-heading p{font-size:12px}
.site-connect .exec-button.primary{flex:1 1 100%}.exec-badge{display:none}}
"""


def _hashed(stem: str, suffix: str, content: bytes) -> str:
    return f"{stem}.{hashlib.sha256(content).hexdigest()[:12]}{suffix}"


def _head(style: str, commit: str, *, script: str | None) -> str:
    load = f'\n<script src="assets/{script}" defer></script>' if script else ""
    return f"""<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<meta http-equiv="Content-Security-Policy" content="{CSP}">
<meta name="referrer" content="no-referrer">
<meta name="robots" content="noindex,nofollow">
<meta name="privy-build" content="{html.escape(commit, quote=True)}">
<meta name="description" content="{DESCRIPTION}">
<meta name="theme-color" content="{THEME}">
<meta name="color-scheme" content="light dark">
<meta name="mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-status-bar-style" content="black-translucent">
<meta name="apple-mobile-web-app-title" content="Screen Control">
<title>{TITLE}</title>
<link rel="icon" href="icon.svg" type="image/svg+xml">
<link rel="apple-touch-icon" href="apple-touch-icon.png">
<link rel="manifest" href="manifest.webmanifest">
<link rel="stylesheet" href="assets/{style}">{load}"""


def _footer(commit: str, version: str) -> str:
    return (
        f'<footer class="site-footer"><span>privy {html.escape(version)} · build '
        f'<span title="{html.escape(commit, quote=True)}">{html.escape(commit[:12])}</span></span>'
        "<span>Nothing is sent anywhere but the Azure Relay namespace in your connection string.</span></footer>"
    )


def page(commit: str, version: str, *, script: str, style: str) -> str:
    return f"""<!doctype html>
<html lang="en" class="booting">
<head>
{_head(style, commit, script=script)}
</head>
<body>
<div class="site">
<header class="site-header"><a class="site-brand" href="./"><img src="icon.svg" alt="" width="28" height="28">privy
<span>Screen Control</span></a><span class="site-build">build {html.escape(commit[:12])}</span></header>
<main>
<section id="screen-control" data-transport="relay" data-state="idle" data-zoom="fit">
<div class="exec-heading"><div><div class="eyebrow">SEE IT. CONTROL IT. NOTHING TO INSTALL.</div>
<h1>{SCREEN_ICON}Screen Control</h1>
<p>See and control a Windows machine running a privy listener, from any browser, straight over Azure Relay.</p></div>
<span class="exec-badge"><i></i> LIVE · INTERACTIVE</span></div>
<noscript><p class="status warn">JavaScript is required for Screen Control.</p></noscript>
<form class="exec-controls site-connect" autocomplete="off" novalidate>
<label class="exec-field site-connection">Relay connection string<input id="screen-connection" name="connection"
 type="password" autocomplete="off" autocapitalize="off" spellcheck="false"
 placeholder="Endpoint=sb://…;SharedAccessKeyName=…;SharedAccessKey=…;EntityPath=…"
 aria-describedby="screen-connection-error screen-connection-help"></label>
<label class="exec-field screen-field-small">Quality<select id="screen-quality">
<option value="auto">Auto</option><option value="speed">Speed</option><option value="quality">Quality</option></select></label>
<button type="submit" id="screen-connect" class="exec-button primary" disabled>{SCREEN_ICON}Connect</button>
<label class="site-remember"><input type="checkbox" id="screen-remember"> Remember on this device</label>
<p id="screen-connection-error" class="site-error" role="alert" hidden></p>
</form>
<p id="screen-connection-help" class="fine site-help">Paste the connection string of a shared access policy with Send
rights on the listener's Hybrid Connection (in the Azure portal: the Relay namespace, Hybrid Connections, the connection,
then Shared access policies). It stays in this browser: each connection signs a ten-minute token with it, and Remember
on this device keeps it in this browser's storage until you clear the box.</p>
<div id="screen-message" role="alert" hidden></div>
{panel(uploads=False, wake=True, pointer_buttons=True)}
<div class="exec-bottom"><span>{SCREEN_ICON}Anyone with the connection string can see and control that machine:
treat it like a password. The person at the machine sees a banner and can stop the session.</span>
<span>Lock screen, UAC prompts, and Ctrl+Alt+Del are out of reach. Uploading files needs privy hub.</span></div>
</section>
</main>
{_footer(commit, version)}
</div>
</body>
</html>
"""


def missing_page(commit: str, version: str, *, style: str) -> str:
    return f"""<!doctype html>
<html lang="en">
<head>
{_head(style, commit, script=None)}
</head>
<body>
<div class="site"><main class="site-missing"><h1>Nothing here</h1>
<p>This page does not exist. <a href="./">Open Screen Control</a>.</p></main>
{_footer(commit, version)}</div>
</body>
</html>
"""


def manifest() -> dict[str, object]:
    return {
        "name": "privy Screen Control",
        "short_name": "Screen Control",
        "description": DESCRIPTION,
        "start_url": "./",
        "scope": "./",
        "display": "fullscreen",
        "display_override": ["fullscreen", "standalone"],
        "orientation": "any",
        "background_color": THEME,
        "theme_color": THEME,
        "icons": [
            {"src": "icon-192.png", "sizes": "192x192", "type": "image/png", "purpose": "any maskable"},
            {"src": "icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "any maskable"},
            {"src": "icon.svg", "sizes": "any", "type": "image/svg+xml"},
        ],
    }


def icon_svg() -> str:
    hex_background = "#{:02x}{:02x}{:02x}".format(*BACKGROUND)
    hex_glyph = "#{:02x}{:02x}{:02x}".format(*GLYPH)
    return (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24">'
        f'<rect width="24" height="24" rx="5.5" fill="{hex_background}"/>'
        f'<g transform="translate(3.6 3.6) scale(.7)" fill="none" stroke="{hex_glyph}" stroke-width="2.1" '
        'stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="4" width="18" height="12" rx="2.5"/>'
        '<path d="M9 20h6m-3-4v4m-2.5-10.5 2 2 3.5-3.5"/></g></svg>\n'
    )


def icon_png(size: int) -> bytes:
    """The Screen Control glyph on a full-bleed square, safe for maskable and home-screen icons."""
    from PIL import Image, ImageDraw

    scale = 4
    side = size * scale
    image = Image.new("RGB", (side, side), BACKGROUND)
    draw = ImageDraw.Draw(image)
    unit = side * 0.62 / 24
    origin = (side - 24 * unit) / 2
    width = max(1, round(1.9 * unit))

    def at(x: float, y: float) -> tuple[float, float]:
        return origin + x * unit, origin + y * unit

    def stroke(*points: tuple[float, float]) -> None:
        corners = [at(*point) for point in points]
        draw.line(corners, fill=GLYPH, width=width, joint="curve")
        for x, y in (corners[0], corners[-1]):
            draw.ellipse([x - width / 2, y - width / 2, x + width / 2, y + width / 2], fill=GLYPH)

    draw.rounded_rectangle([*at(3, 4), *at(21, 16)], radius=2.5 * unit, outline=GLYPH, width=width)
    stroke((9, 20), (15, 20))
    stroke((12, 16), (12, 20))
    stroke((9.5, 9.5), (11.5, 11.5), (15, 8))
    output = io.BytesIO()
    image.resize((size, size), Image.LANCZOS).save(output, format="PNG", optimize=True)
    return output.getvalue()


def bundle() -> tuple[str, str]:
    """The site's script and stylesheet: the shared Screen Control client with the Relay transport."""
    relay = _asset("screen_relay.js").replace("RESOLUTION_SCRIPT", json.dumps(_asset("resolution.ps1")))
    script = "\n".join((_asset("screen_site.js"), relay, _asset("screen_control.js")))
    style = CSS + EXEC_PAGE_CSS + SCREEN_BASE_CSS + SCREEN_CSS + SITE_CSS
    return script, style


def build_site(output: Path, commit: str, *, version: str = __version__) -> list[str]:
    """Write the site to ``output`` (replacing it) and return its files, relative to ``output``."""
    script, style = bundle()
    script_bytes, style_bytes = script.encode(), style.encode()
    script_name, style_name = _hashed("app", ".js", script_bytes), _hashed("site", ".css", style_bytes)
    files: dict[str, bytes] = {
        f"assets/{script_name}": script_bytes,
        f"assets/{style_name}": style_bytes,
        "icon.svg": icon_svg().encode(),
        "icon-192.png": icon_png(192),
        "icon-512.png": icon_png(512),
        "apple-touch-icon.png": icon_png(180),
        "manifest.webmanifest": (json.dumps(manifest(), indent=2) + "\n").encode(),
        "robots.txt": b"User-agent: *\nDisallow: /\n",
        "version.json": (
            json.dumps(
                {
                    "commit": commit,
                    "version": version,
                    "built": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                },
                indent=2,
            )
            + "\n"
        ).encode(),
        "404.html": missing_page(commit, version, style=style_name).encode(),
        "index.html": page(commit, version, script=script_name, style=style_name).encode(),
    }
    shutil.rmtree(output, ignore_errors=True)
    for name, content in files.items():
        path = output / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
    return list(files)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("output", type=Path, help="folder to write the site to (replaced)")
    parser.add_argument("--commit", required=True, help="commit SHA to stamp into the site")
    args = parser.parse_args(argv)
    for name in build_site(args.output, args.commit):
        print(args.output / name)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
