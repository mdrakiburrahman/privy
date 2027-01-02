"""Screen Control: the dashboard page that views and controls a listener's displays."""

from __future__ import annotations

import html
import json
from importlib.resources import files
from typing import Any

from privy.hub.registry import ONLINE
from privy.hub.screens import screen_capability

SCREEN_ICON = (
    '<svg class="screen-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" '
    'stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="3" y="4" width="18" '
    'height="12" rx="2.5"/><path d="M9 20h6m-3-4v4m-2.5-10.5 2 2 3.5-3.5"/></svg>'
)


def _icon(paths: str, name: str = "") -> str:
    css = f' class="{name}"' if name else ""
    return (
        f'<svg{css} viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" '
        f'stroke-linejoin="round" aria-hidden="true">{paths}</svg>'
    )


MAP_ICON = _icon('<path d="M9 4 3 6.5v13L9 17l6 2.5 6-2.5v-13L15 6.5 9 4Z"/><path d="M9 4v13m6-10.5v13"/>')
PIN_ICON = _icon('<path d="M9 3h6l-1 6 3 3v2H7v-2l3-3-1-6Z"/><path d="M12 14v7"/>')
ENTER_FULL_ICON = _icon('<path d="M4 9V4h5m6 0h5v5M4 15v5h5m6 0h5v-5"/>', "screen-full-enter")
EXIT_FULL_ICON = _icon('<path d="M9 4v5H4m11-5v5h5M9 20v-5H4m11 5v-5h5"/>', "screen-full-exit")
CHEVRON_ICON = _icon('<path d="m14.5 6-6 6 6 6"/>')
MOUSE_ICON = _icon('<rect x="6.5" y="3" width="11" height="18" rx="5.5"/><path d="M12 7v3.5"/>')


def _asset(name: str) -> str:
    return files("privy.hub").joinpath("assets").joinpath(name).read_text(encoding="utf-8")


def screen_targets(service: Any, report: dict[str, Any]) -> list[dict[str, Any]]:
    """Online targets whose listener advertises Screen Control, for the page's machine picker."""
    targets = []
    for row in report["targets"]:
        if row["status"] != ONLINE:
            continue
        probe = service.registry.cached(service.registry.resolve(row["id"]))
        capability = screen_capability(probe.info if probe else None)
        if capability is None:
            continue
        targets.append(
            {
                "id": row["id"],
                "label": row["label"],
                "host": row["host"],
                "os": row["os"],
                "displays": capability.get("displays"),
                "sessions": capability.get("active_sessions"),
                "max_sessions": capability.get("max_sessions"),
                "group": (row.get("lease_group") or {}).get("group"),
                "lease": (row.get("lease_group") or {}).get("lease"),
            }
        )
    return targets


TOUCH_ICON = _icon(
    '<path d="M9 11V5.5a1.5 1.5 0 0 1 3 0V10m0-1.5a1.5 1.5 0 0 1 3 0V11m0-1a1.5 1.5 0 0 1 3 0v4.5A6.5 6.5 0 0 1 11.5 21h-.6a5 5 0 0 1-4-2l-2.6-3.6a1.5 1.5 0 0 1 2.3-1.9L9 15"/>'
)
KEYBOARD_ICON = _icon(
    '<rect x="2.5" y="6" width="19" height="12" rx="2.5"/><path d="M6.5 10h1m3 0h1m3 0h1m3 0h.01M7 14h10"/>'
)
KEY_MENU = (
    ("win", "Win"),
    ("alt-tab", "Alt+Tab"),
    ("ctrl-esc", "Ctrl+Esc"),
    ("task-manager", "Ctrl+Shift+Esc"),
    ("print-screen", "PrtScn"),
)
#: The row above a phone's keyboard: modifiers stick to the next key, the rest are pressed at once.
SPECIAL_KEYS = (
    ("key", "Escape", "Esc"),
    ("key", "Tab", "Tab"),
    ("mod", "ControlLeft", "Ctrl"),
    ("mod", "AltLeft", "Alt"),
    ("mod", "ShiftLeft", "Shift"),
    ("mod", "MetaLeft", "Win"),
    ("key", "ArrowLeft", "←"),
    ("key", "ArrowUp", "↑"),
    ("key", "ArrowDown", "↓"),
    ("key", "ArrowRight", "→"),
    ("key", "Home", "Home"),
    ("key", "End", "End"),
    ("key", "PageUp", "PgUp"),
    ("key", "PageDown", "PgDn"),
    ("key", "Delete", "Del"),
    *(("key", f"F{number}", f"F{number}") for number in range(1, 13)),
)


def panel(*, uploads: bool, resolution: bool = False, pointer_buttons: bool = False) -> str:
    """The live screen with its toolbar, shared by the hub page and the static site."""
    keys = "".join(
        f'<button type="button" class="exec-button" data-keys="{html.escape(name, quote=True)}">{html.escape(label)}</button>'
        for name, label in KEY_MENU
    )
    special = "".join(
        f'<button type="button" class="screen-key" data-{kind}="{code}"{pressed} disabled>{html.escape(label)}</button>'
        for kind, code, label in SPECIAL_KEYS
        for pressed in (' aria-pressed="false"' if kind == "mod" else "",)
    )
    pans = "".join(
        f'<button type="button" class="screen-pan" data-pan="{name}" aria-label="Pan {name}" title="Pan {name}" '
        f"hidden>{CHEVRON_ICON}</button>"
        for name in ("left", "right", "up", "down")
    )

    def scroll_key(name: str) -> str:
        return (
            f'<button type="button" class="screen-scroll-key" data-scroll="{name}" aria-label="Scroll {name}" '
            f'title="Scroll {name}: click for a step, hold to keep scrolling" disabled>{CHEVRON_ICON}</button>'
        )

    scroll = (
        '<div id="screen-scroll" class="screen-scroll" role="group" aria-label="Scroll the remote window" hidden>'
        f"{scroll_key('up')}{scroll_key('left')}"
        '<button type="button" id="screen-scroll-stick" class="screen-scroll-stick" aria-label="Scroll stick" '
        'title="Drag in any direction to scroll; the further you drag, the faster. Arrow keys scroll a step." '
        "disabled><span></span></button>"
        f"{scroll_key('right')}{scroll_key('down')}</div>"
    )
    upload_button = '<button type="button" id="screen-upload" class="exec-button" disabled>Upload…</button>\n'
    clicks = """<span class="screen-toolbar screen-clicks" role="group" aria-label="Remote pointer">
<button type="button" id="screen-right-click" class="exec-button" data-local disabled title="Right-click at the remote pointer">Right-click</button>
<button type="button" id="screen-double-click" class="exec-button" data-local disabled title="Double-click at the remote pointer">Double-click</button></span>"""
    upload_parts = """<div id="screen-drop" class="screen-overlay screen-drop" hidden>Drop files to upload them to the remote machine</div>
<div id="screen-uploads" class="screen-uploads" hidden>
<div class="screen-uploads-head"><b>Upload to the remote machine</b>
<label class="exec-field">Destination folder<input id="screen-upload-folder" type="text" spellcheck="false" autocomplete="off"></label></div>
<ul id="screen-upload-list"></ul>
<div class="screen-uploads-actions"><button type="button" id="screen-upload-start" class="exec-button primary">Upload</button>
<button type="button" id="screen-upload-close" class="exec-button">Close</button></div></div>
"""
    hint = (
        "Click the screen to control it. Drop files here to upload them."
        if uploads
        else "Click or tap the screen to control it."
    )
    locked = "Waiting for the desktop. Control resumes automatically when it is available."
    return f"""<div id="screen-panel" class="exec-terminal-panel screen-panel">
<div id="screen-bar" class="exec-terminal-bar screen-bar"><div class="exec-terminal-title"><span class="exec-traffic"
 aria-hidden="true"><i></i><i></i><i></i></span><span id="screen-session-label">Your next session starts here</span>
<span id="screen-stats" class="screen-stats" aria-live="off"></span>{clicks if pointer_buttons else ""}</div>
<div class="screen-toolbar" role="toolbar" aria-label="Screen Control">
<span id="screen-state" role="status">Ready</span>
<select id="screen-display" class="screen-select" aria-label="Display" title="Display" disabled>
<option value="">Primary display</option></select>
{'<button type="button" id="screen-resolution" class="exec-button" disabled>Resolution</button>' if resolution else ""}
<div class="screen-zoom" role="group" aria-label="Zoom">
<button type="button" id="screen-zoom-out" class="exec-button" data-local aria-label="Zoom out" title="Zoom out" disabled>−</button>
<button type="button" id="screen-zoom-level" class="exec-button" data-local aria-label="Zoom level" disabled>Fit</button>
<button type="button" id="screen-zoom-in" class="exec-button" data-local aria-label="Zoom in" title="Zoom in" disabled>+</button></div>
<button type="button" id="screen-minimap-toggle" class="exec-button" data-local aria-pressed="true"
 title="Show or hide the minimap while you're zoomed in" disabled>{MAP_ICON}Minimap</button>
<button type="button" id="screen-scroll-toggle" class="exec-button" data-local aria-pressed="true"
 title="Show or hide the scroll pad that scrolls the remote window under the pointer" disabled>{MOUSE_ICON}Scroll pad</button>
<label class="screen-check"><input type="checkbox" id="screen-view-only"> View only</label>
<button type="button" id="screen-touch-mode" class="exec-button" data-local aria-pressed="false" hidden>{TOUCH_ICON}<span>Touchpad</span></button>
<button type="button" id="screen-soft-keyboard" class="exec-button" aria-pressed="false" title="Type on the remote machine" hidden disabled>{KEYBOARD_ICON}<span>Keyboard</span></button>
<details class="screen-keys"><summary class="exec-button">Keys</summary><div class="screen-keys-menu">{keys}</div></details>
<button type="button" id="screen-clipboard-send" class="exec-button" disabled title="Copy this computer's clipboard text to the remote machine">Send clipboard</button>
<button type="button" id="screen-clipboard-get" class="exec-button" disabled title="Copy the remote clipboard text to this computer">Get clipboard</button>
{upload_button if uploads else ""}{'<button type="button" id="screen-redraw" class="exec-button" disabled>Redraw</button>' if not resolution else ""}
<button type="button" id="screen-autohide" class="exec-button" data-local aria-pressed="false" hidden>{PIN_ICON}<span>Hover to hide</span></button>
<button type="button" id="screen-fullscreen" class="exec-button" disabled>{ENTER_FULL_ICON}{EXIT_FULL_ICON}<span>Full screen</span></button>
<button type="button" id="screen-disconnect" class="exec-button" disabled>Disconnect</button></div></div>
<div id="screen-stage" class="screen-stage">
<div id="screen-viewport" class="screen-viewport"><div id="screen-content" class="screen-content">
<canvas id="screen-canvas" width="1" height="1" aria-label="Remote screen" hidden></canvas></div></div>
<div id="screen-cursor" class="screen-cursor" hidden><svg viewBox="0 0 16 22" aria-hidden="true">
<path d="M1 1v17l4.5-4.2 3 6.7 3-1.4-3-6.5H15Z" fill="#fff" stroke="#111" stroke-width="1.3" stroke-linejoin="round"/></svg></div>
<textarea id="screen-keyboard" class="screen-keyboard" aria-label="Remote keyboard" autocomplete="off"
autocorrect="off" autocapitalize="off" spellcheck="false" tabindex="-1"></textarea>
{pans}
{scroll}
<div id="screen-minimap" class="screen-minimap" role="group" aria-label="Minimap" hidden>
<div class="screen-minimap-frame"><canvas id="screen-minimap-canvas" width="1" height="1" aria-hidden="true"></canvas>
<div id="screen-minimap-view" class="screen-minimap-view"></div>
<i id="screen-minimap-cursor" class="screen-minimap-cursor" title="Remote pointer" hidden></i></div>
<button type="button" id="screen-minimap-hide" class="screen-minimap-hide" data-local aria-label="Hide minimap"
 title="Hide minimap">×</button></div>
<div id="screen-zoom-hud" class="screen-zoom-hud" aria-hidden="true"></div>
<div id="screen-placeholder" class="screen-placeholder"><div>{SCREEN_ICON}<p>Connect to a screen-capable listener to see its displays.</p>
<p class="fine">{hint}</p></div></div>
<div id="screen-locked" class="screen-overlay" hidden><span id="screen-desktop-status">{locked}</span></div>
{upload_parts if uploads else ""}<div id="screen-toast" class="screen-toast" role="status" hidden></div>
</div>
<div id="screen-soft-keys" class="screen-soft-keys" role="toolbar" aria-label="Special keys" hidden>{special}</div>
<div class="exec-terminal-foot"><span id="screen-geometry">No display</span>
<span id="screen-focus">Click the screen to send mouse and keyboard input. Zoom with − and +; drag the minimap or use
the arrows to pan.</span>
<span id="screen-clipboard-note"></span></div>
<button type="button" id="screen-bar-handle" class="screen-bar-handle" aria-label="Show the toolbar" title="Show the toolbar"
 hidden></button>
</div>"""


def workspace(service: Any, report: dict[str, Any], selected: str) -> str:
    data = html.escape(json.dumps(screen_targets(service, report), ensure_ascii=True), quote=True)
    return f"""
<section id="screen-control" data-target="{html.escape(selected, quote=True)}" data-state="idle" data-zoom="fit">
<div id="screen-data" hidden data-targets="{data}"></div>
<div class="exec-heading"><div><div class="eyebrow">SEE IT. CONTROL IT. NOTHING TO INSTALL.</div>
<h1>{SCREEN_ICON}Screen Control</h1>
<p>A live view of a Windows machine's displays, with its mouse, keyboard, and clipboard, over Azure Relay.</p></div>
<span class="exec-badge"><i></i> LIVE · INTERACTIVE</span></div>
<noscript><p class="status warn">JavaScript is required for Screen Control.</p></noscript>
<div class="exec-controls">
<label class="exec-field exec-search-field">Find a machine<input id="screen-search" type="search"
 placeholder="Name, host, platform..." autocomplete="off"></label>
<label class="exec-field exec-machine">Screen-capable HYCO<select id="screen-target"></select></label>
<label class="exec-field screen-field-small">Quality<select id="screen-quality">
<option value="auto">Auto</option><option value="speed">Speed</option><option value="quality">Quality</option></select></label>
<button type="button" id="screen-refresh-targets" class="exec-button">Refresh</button>
<button type="button" id="screen-connect" class="exec-button primary" disabled>{SCREEN_ICON}Connect</button>
</div>
<p id="screen-machine-note" class="fine"></p>
<p class="fine">Your clicks run without a lease. On a leased group, Connect shows a heads-up; it never acquires,
renews, or takes over someone else's lease. The person at the machine sees a banner and can stop the session.</p>
<div id="screen-message" role="alert" hidden></div>
{panel(uploads=True)}
<input id="screen-file" type="file" multiple hidden>
<div class="exec-bottom"><span>{SCREEN_ICON}Keys go to the remote machine while the screen has focus; system
shortcuts like Win need Full screen or the Keys menu.</span>
<span>Lock screen, UAC prompts, and Ctrl+Alt+Del are out of reach (they need a system service).</span></div>
</section>
"""


SCREEN_BASE_CSS = """
.screen-icon{width:18px;height:18px;vertical-align:middle;flex-shrink:0}
.remote-link .screen-icon{width:13px;height:13px}
"""

SCREEN_CSS = """
#screen-control [hidden]{display:none!important}
.exec-heading h1 .screen-icon{width:31px;height:31px;stroke:var(--accent)}
.screen-field-small{min-width:96px}
.screen-panel{position:relative;display:flex;flex-direction:column;height:max(440px,calc(100vh - 84px));scroll-margin-top:70px}
.screen-bar{position:relative;z-index:20;flex-wrap:wrap;row-gap:7px;transition:transform .2s ease,box-shadow .2s ease}
.screen-bar .exec-terminal-title{flex:1 1 240px}
#screen-session-label{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.screen-stats{font:10px var(--mono);color:#8fb3a7;white-space:nowrap}
.screen-toolbar{display:flex;align-items:center;justify-content:flex-end;flex-wrap:wrap;gap:6px}
.screen-toolbar .exec-button{height:28px;padding:0 10px;background:#203640;border-color:#36505a;color:#c6dcdd;font-size:10px}
.screen-toolbar .exec-button:hover:not(:disabled){background:#2c4651;color:#fff}
.screen-toolbar .exec-button[aria-pressed="true"]{background:#24493d;border-color:#4f9d84;color:#e9fff6}
.screen-toolbar svg{width:13px;height:13px;flex-shrink:0}
#screen-state{font-size:10px;color:#b3ccbf;margin-right:4px}#screen-control[data-state="live"] #screen-state{color:#8ed8ac}
.screen-select{box-sizing:border-box;height:28px;max-width:210px;border:1px solid #36505a;border-radius:6px;
background:#203640;color:#c6dcdd;font:10px var(--sans);padding:0 6px;cursor:pointer}
.screen-select:disabled{opacity:.45;cursor:not-allowed}
.screen-zoom{display:inline-flex}
.screen-zoom .exec-button{min-width:28px;padding:0;border-radius:0;font:600 14px var(--mono)}
.screen-zoom .exec-button:first-child{border-radius:6px 0 0 6px}.screen-zoom .exec-button:last-child{border-radius:0 6px 6px 0}
#screen-zoom-level{min-width:58px;border-left:0;border-right:0;font:600 10px var(--mono)}
.screen-check{display:flex;align-items:center;gap:6px;height:28px;padding:0 4px;font:600 10px var(--sans);color:#c6dcdd;
cursor:pointer;white-space:nowrap}
.screen-keys{position:relative}.screen-keys summary{list-style:none}.screen-keys summary::-webkit-details-marker{display:none}
.screen-keys-menu{position:absolute;right:0;top:34px;z-index:30;display:grid;gap:6px;padding:8px;background:#172630;
border:1px solid #36505a;border-radius:8px;box-shadow:0 10px 30px #0008;min-width:150px}
.screen-full-exit{display:none}
.screen-panel:fullscreen .screen-full-enter{display:none}.screen-panel:fullscreen .screen-full-exit{display:block}
.screen-stage{position:relative;flex:1 1 auto;min-height:0;background:#0b141b;overflow:hidden;outline:none}
.screen-viewport{position:absolute;inset:0;overflow:auto;overscroll-behavior:contain;scrollbar-width:none}
.screen-viewport::-webkit-scrollbar{display:none}
.screen-content{position:relative}
#screen-canvas{position:absolute;left:0;top:0;display:block;touch-action:none;background:#0b141b}
#screen-canvas.focused{outline:2px solid #4f9d84;outline-offset:-2px}
#screen-canvas.grab{cursor:grab}#screen-canvas.grabbing{cursor:grabbing}
.screen-keyboard{position:absolute;left:0;top:0;width:1px;height:1px;opacity:0;border:0;padding:0;resize:none;
pointer-events:none;overflow:hidden}
.screen-cursor{position:absolute;left:0;top:0;width:16px;height:22px;pointer-events:none;z-index:5}
.screen-cursor svg{width:16px;height:22px;display:block}
.screen-pan{position:absolute;z-index:6;display:grid;place-items:center;width:34px;height:34px;padding:0;border-radius:50%;
border:1px solid #ffffff3d;background:#0b141bb8;color:#e6f3ee;cursor:pointer;opacity:.62;touch-action:none;
box-shadow:0 4px 16px #0008;backdrop-filter:blur(6px);transition:opacity .15s,transform .15s}
.screen-pan:hover,.screen-pan:focus-visible{opacity:1;transform:scale(1.08)}.screen-pan:active{transform:scale(.95)}
.screen-pan svg{width:17px;height:17px}
.screen-pan[data-pan="left"]{left:12px;top:calc(50% - 17px)}
.screen-pan[data-pan="right"]{right:12px;top:calc(50% - 17px)}.screen-pan[data-pan="right"] svg{transform:rotate(180deg)}
.screen-pan[data-pan="up"]{top:12px;left:calc(50% - 17px)}.screen-pan[data-pan="up"] svg{transform:rotate(90deg)}
.screen-pan[data-pan="down"]{bottom:12px;left:calc(50% - 17px)}.screen-pan[data-pan="down"] svg{transform:rotate(-90deg)}
.screen-scroll{position:absolute;left:14px;bottom:14px;z-index:7;display:grid;grid-template:repeat(3,30px)/repeat(3,30px);
gap:2px;padding:5px;border:1px solid #ffffff38;border-radius:22px;background:#0b141bd9;box-shadow:0 10px 28px #000b;
backdrop-filter:blur(8px);opacity:.82;transition:opacity .15s;touch-action:none}
.screen-scroll:hover,.screen-scroll:focus-within{opacity:1}
.screen-scroll-key,.screen-scroll-stick{display:grid;place-items:center;padding:0;border:0;border-radius:50%;
background:transparent;color:#e6f3ee;cursor:pointer;touch-action:none}
.screen-scroll-key:hover:not(:disabled){background:#ffffff1f}
.screen-scroll-key:active:not(:disabled){background:#8ef0c83d}
.screen-scroll-key:focus-visible,.screen-scroll-stick:focus-visible{outline:2px solid #8ef0c8;outline-offset:1px}
.screen-scroll-key:disabled,.screen-scroll-stick:disabled{opacity:.35;cursor:not-allowed}
.screen-scroll-key svg{width:17px;height:17px}
.screen-scroll-key[data-scroll="up"]{grid-area:1/2}.screen-scroll-key[data-scroll="up"] svg{transform:rotate(90deg)}
.screen-scroll-key[data-scroll="left"]{grid-area:2/1}
.screen-scroll-key[data-scroll="right"]{grid-area:2/3}.screen-scroll-key[data-scroll="right"] svg{transform:rotate(180deg)}
.screen-scroll-key[data-scroll="down"]{grid-area:3/2}.screen-scroll-key[data-scroll="down"] svg{transform:rotate(-90deg)}
.screen-scroll-stick{grid-area:2/2;background:#ffffff1a;box-shadow:inset 0 0 0 1px #ffffff3d;cursor:grab}
.screen-scroll-stick.dragging{cursor:grabbing;background:#8ef0c82e}
.screen-scroll-stick span{display:block;width:14px;height:14px;border-radius:50%;background:#8ef0c8;pointer-events:none}
.screen-minimap{position:absolute;right:14px;bottom:14px;z-index:7;padding:4px;border:1px solid #ffffff38;border-radius:9px;
background:#0b141bd9;box-shadow:0 10px 28px #000b;backdrop-filter:blur(8px);cursor:crosshair;touch-action:none;
opacity:.88;transition:opacity .15s}
.screen-minimap:hover{opacity:1}
.screen-minimap-frame{position:relative;overflow:hidden;border-radius:5px}
#screen-minimap-canvas{display:block}
.screen-minimap-view{position:absolute;left:0;top:0;box-sizing:border-box;border:1.5px solid #8ef0c8;border-radius:3px;
background:#8ef0c814;box-shadow:0 0 0 999px #0b141b80;cursor:grab}
.screen-minimap.dragging,.screen-minimap.dragging .screen-minimap-view{cursor:grabbing}
.screen-minimap-cursor{position:absolute;width:7px;height:7px;margin:-3.5px 0 0 -3.5px;border-radius:50%;background:#fff;
box-shadow:0 0 0 1.5px #e5484d,0 0 6px #e5484d;pointer-events:none}
.screen-minimap-hide{position:absolute;top:-21px;right:3px;width:20px;height:18px;padding:0;border:1px solid #ffffff4d;
border-bottom:0;border-radius:7px 7px 0 0;background:#172630;color:#e6f3ee;font:600 12px/1 var(--sans);cursor:pointer;
opacity:0;pointer-events:none;transition:opacity .15s}
.screen-minimap:hover .screen-minimap-hide,.screen-minimap-hide:focus-visible{opacity:1;pointer-events:auto}
.screen-zoom-hud{position:absolute;left:50%;top:50%;z-index:9;transform:translate(-50%,-50%);padding:9px 16px;
border-radius:999px;background:#0b141be0;color:#e9fff6;font:600 15px var(--mono);box-shadow:0 10px 30px #000a;
pointer-events:none;opacity:0;transition:opacity .25s}
.screen-zoom-hud.show{opacity:1}
.screen-placeholder{position:absolute;inset:0;display:grid;place-items:center;color:#8aa2ad;text-align:center;padding:20px}
.screen-placeholder .screen-icon{width:42px;height:42px;stroke:#4f8a7b}.screen-placeholder p{margin:10px 0 0;font:12px var(--mono)}
.screen-overlay{position:absolute;inset:0;display:grid;place-items:center;background:#0b141bd9;color:#e6efe9;
font:600 13px var(--sans);text-align:center;padding:20px;z-index:8}
.screen-drop{inset:14px;border:2px dashed #67c7b7;border-radius:12px}
.screen-toast{position:absolute;left:50%;bottom:16px;transform:translateX(-50%);z-index:9;background:#172630f2;color:#d6e4e6;
border:1px solid #36505a;border-radius:8px;padding:8px 14px;font:11px var(--sans);box-shadow:0 8px 26px #0007}
.screen-toast button{margin-left:10px}
.screen-uploads{position:absolute;top:14px;right:14px;z-index:12;box-sizing:border-box;width:min(560px,calc(100% - 28px));
max-height:calc(100% - 28px);overflow:auto;padding:16px;border:1px solid var(--line);border-radius:12px;
background:var(--paper);box-shadow:0 18px 50px #000a}
.screen-uploads-head{display:flex;gap:16px;align-items:flex-end;justify-content:space-between;flex-wrap:wrap}
.screen-uploads-head .exec-field{flex:1;min-width:220px}
#screen-upload-list{list-style:none;margin:14px 0;padding:0;display:grid;gap:8px}
#screen-upload-list li{display:grid;grid-template-columns:minmax(0,1fr) 180px;gap:12px;align-items:center;font:11px var(--mono)}
#screen-upload-list .name{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
#screen-upload-list .state{color:var(--muted);font-size:10px}#screen-upload-list .state.error{color:var(--red)}
#screen-upload-list .state.done{color:var(--accent)}
#screen-upload-list progress{width:100%;height:8px}
#screen-upload-list .choices{display:flex;gap:6px;margin-top:4px}
#screen-upload-list .choices .exec-button{height:26px;font-size:10px}
.screen-uploads-actions{display:flex;gap:8px;justify-content:flex-end}
#screen-message{border:1px solid #dfc694;border-radius:8px;background:#fff9ed;color:#74521e;padding:12px 15px;font-size:12px;
margin-bottom:15px}
.screen-panel.maximized .screen-full-enter{display:none}.screen-panel.maximized .screen-full-exit{display:block}
.screen-panel:fullscreen{width:100vw;height:100vh;border:0;border-radius:0;box-shadow:none}
.screen-panel.maximized{position:fixed;top:0;left:0;right:0;z-index:1000;width:auto;height:100vh;height:100dvh;margin:0;border:0;
border-radius:0;box-shadow:none;padding:env(safe-area-inset-top) env(safe-area-inset-right) 0 env(safe-area-inset-left)}
html.screen-maximized,html.screen-maximized body{overflow:hidden;overscroll-behavior:none}
.screen-panel:fullscreen .exec-terminal-foot,.screen-panel.maximized .exec-terminal-foot{display:none}
.screen-panel.autohide .screen-bar{position:absolute;top:env(safe-area-inset-top,0);left:0;right:0;
transform:translateY(calc(-100% - 4px - env(safe-area-inset-top,0px)));box-shadow:0 12px 32px #000a}
.screen-panel.autohide.revealed .screen-bar{transform:none}
.screen-bar-handle{position:absolute;top:env(safe-area-inset-top,0);left:calc(50% - 30px);z-index:19;width:60px;height:12px;
padding:0;border:0;border-radius:0 0 9px 9px;background:#2c4651d9;cursor:pointer;opacity:.75}
.screen-bar-handle::after{content:"";display:block;width:24px;height:2px;margin:4px auto 0;border-radius:2px;background:#c6dcdd}
.screen-bar-handle:hover{opacity:1}
.screen-stage{-webkit-user-select:none;user-select:none;-webkit-touch-callout:none}
.screen-viewport{touch-action:none}
.screen-soft-keys{display:flex;flex-shrink:0;gap:6px;overflow-x:auto;padding:7px 10px;background:#12212a;
border-top:1px solid #243640;scrollbar-width:none;padding-bottom:max(7px,env(safe-area-inset-bottom))}
.screen-soft-keys::-webkit-scrollbar{display:none}
.screen-key{flex:0 0 auto;min-width:42px;height:36px;padding:0 11px;border:1px solid #36505a;border-radius:7px;
background:#203640;color:#dbeeed;font:600 12px var(--sans);cursor:pointer;touch-action:manipulation}
.screen-key[aria-pressed="true"]{background:#2f6f5a;border-color:#8ef0c8;color:#fff}
.screen-key:disabled{opacity:.45;cursor:not-allowed}
@media(prefers-reduced-motion:reduce){.screen-bar,.screen-pan,.screen-zoom-hud,.screen-minimap,.screen-scroll{transition:none}}
@media(max-width:900px){.screen-stats{display:none}.screen-panel{height:72vh}}
@media(max-width:760px){.screen-panel{height:calc(100svh - 32px);min-height:360px}
.screen-bar{padding:6px 8px;row-gap:6px}.screen-bar .exec-terminal-title{flex-basis:100%;width:100%}
.screen-toolbar{width:100%;flex-wrap:nowrap;justify-content:flex-start;overflow-x:auto;scrollbar-width:none;padding-bottom:1px}
.screen-toolbar::-webkit-scrollbar{display:none}.screen-toolbar>*{flex-shrink:0}
#screen-fullscreen{order:-3}#screen-soft-keyboard{order:-2}#screen-touch-mode{order:-1}#screen-state{order:-4}
.exec-terminal-foot{display:none}}
@media(pointer:coarse){.screen-keys{display:none}.screen-toolbar .exec-button,.screen-select,.screen-check{height:34px}
.screen-pan{width:42px;height:42px}.screen-pan[data-pan="left"],.screen-pan[data-pan="right"]{top:calc(50% - 21px)}
.screen-pan[data-pan="up"],.screen-pan[data-pan="down"]{left:calc(50% - 21px)}
.screen-scroll{grid-template:repeat(3,40px)/repeat(3,40px)}.screen-scroll-key svg{width:20px;height:20px}
.screen-panel:not(:fullscreen):not(.maximized) .screen-scroll{bottom:54px}
.screen-minimap-hide{opacity:1;pointer-events:auto;width:26px;height:22px;top:-25px}}
"""

SCREEN_JS = _asset("screen_control.js")
