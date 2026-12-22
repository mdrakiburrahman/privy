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


def workspace(service: Any, report: dict[str, Any], selected: str) -> str:
    data = html.escape(json.dumps(screen_targets(service, report), ensure_ascii=True), quote=True)
    keys = "".join(
        f'<button type="button" class="exec-button" data-keys="{html.escape(name, quote=True)}">{html.escape(label)}</button>'
        for name, label in (
            ("win", "Win"),
            ("alt-tab", "Alt+Tab"),
            ("ctrl-esc", "Ctrl+Esc"),
            ("task-manager", "Ctrl+Shift+Esc"),
            ("print-screen", "PrtScn"),
        )
    )
    return f"""
<section id="screen-control" data-target="{html.escape(selected, quote=True)}" data-state="idle">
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
<label class="exec-field screen-field-display">Display<select id="screen-display" disabled>
<option value="">Primary display</option></select></label>
<label class="exec-field screen-field-small">Quality<select id="screen-quality">
<option value="auto">Auto</option><option value="speed">Speed</option><option value="quality">Quality</option></select></label>
<label class="exec-field screen-field-small">Scale<select id="screen-scale">
<option value="fit">Fit</option><option value="1">1:1</option></select></label>
<label class="screen-check"><input type="checkbox" id="screen-view-only"> View only</label>
<button type="button" id="screen-refresh-targets" class="exec-button">Refresh</button>
<button type="button" id="screen-connect" class="exec-button primary" disabled>{SCREEN_ICON}Connect</button>
</div>
<p id="screen-machine-note" class="fine"></p>
<p class="fine">Your clicks run without a lease. On a leased group, Connect shows a heads-up; it never acquires,
renews, or takes over someone else's lease. The person at the machine sees a banner and can stop the session.</p>
<div id="screen-message" role="alert" hidden></div>
<div id="screen-panel" class="exec-terminal-panel screen-panel">
<div class="exec-terminal-bar"><div class="exec-terminal-title"><span class="exec-traffic" aria-hidden="true">
<i></i><i></i><i></i></span><span id="screen-session-label">Your next session starts here</span></div>
<div class="exec-session-actions screen-actions">
<span id="screen-stats" class="screen-stats" aria-live="off"></span>
<span id="screen-state" role="status">Ready</span>
<details class="screen-keys"><summary class="exec-button">Keys</summary><div class="screen-keys-menu">{keys}</div></details>
<button type="button" id="screen-clipboard-send" class="exec-button" disabled title="Copy this computer's clipboard text to the remote machine">Send clipboard</button>
<button type="button" id="screen-clipboard-get" class="exec-button" disabled title="Copy the remote clipboard text to this computer">Get clipboard</button>
<button type="button" id="screen-upload" class="exec-button" disabled>Upload…</button>
<button type="button" id="screen-redraw" class="exec-button" disabled>Redraw</button>
<button type="button" id="screen-fullscreen" class="exec-button" disabled>Fullscreen</button>
<button type="button" id="screen-disconnect" class="exec-button" disabled>Disconnect</button></div></div>
<div id="screen-stage" class="screen-stage">
<canvas id="screen-canvas" width="1" height="1" aria-label="Remote screen" hidden></canvas>
<div id="screen-cursor" class="screen-cursor" hidden><svg viewBox="0 0 16 22" aria-hidden="true">
<path d="M1 1v17l4.5-4.2 3 6.7 3-1.4-3-6.5H15Z" fill="#fff" stroke="#111" stroke-width="1.3" stroke-linejoin="round"/></svg></div>
<textarea id="screen-keyboard" class="screen-keyboard" aria-label="Remote keyboard" autocomplete="off"
autocorrect="off" autocapitalize="off" spellcheck="false" tabindex="-1"></textarea>
<div id="screen-placeholder" class="screen-placeholder"><div>{SCREEN_ICON}<p>Connect to a screen-capable listener to see its displays.</p>
<p class="fine">Click the screen to control it. Drop files here to upload them.</p></div></div>
<div id="screen-locked" class="screen-overlay" hidden>The remote desktop is locked or showing a secure screen.</div>
<div id="screen-drop" class="screen-overlay screen-drop" hidden>Drop files to upload them to the remote machine</div>
<div id="screen-toast" class="screen-toast" role="status" hidden></div>
</div>
<div class="exec-terminal-foot"><span id="screen-geometry">No display</span>
<span id="screen-focus">Click the screen to send mouse and keyboard input. Press Esc twice in full screen to leave it.</span>
<span id="screen-clipboard-note"></span></div>
</div>
<div id="screen-uploads" class="screen-uploads" hidden>
<div class="screen-uploads-head"><b>Upload to the remote machine</b>
<label class="exec-field">Destination folder<input id="screen-upload-folder" type="text" spellcheck="false" autocomplete="off"></label></div>
<ul id="screen-upload-list"></ul>
<div class="screen-uploads-actions"><button type="button" id="screen-upload-start" class="exec-button primary">Upload</button>
<button type="button" id="screen-upload-close" class="exec-button">Close</button></div></div>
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
.exec-heading h1 .screen-icon{width:31px;height:31px;stroke:var(--accent)}
.screen-field-display{min-width:190px}.screen-field-small{min-width:96px}
.screen-check{display:flex;align-items:center;gap:6px;height:36px;font-size:11px;font-weight:600;color:var(--muted);cursor:pointer}
.screen-actions{flex-wrap:wrap;justify-content:flex-end;gap:8px}
.screen-stats{font:10px var(--mono);color:#8fb3a7;white-space:nowrap}
#screen-state{font-size:10px;color:#b3ccbf}#screen-control[data-state="live"] #screen-state{color:#8ed8ac}
.screen-keys{position:relative}.screen-keys summary{list-style:none;height:28px;background:#203640;border-color:#36505a;
color:#c6dcdd;font-size:10px}.screen-keys summary::-webkit-details-marker{display:none}
.screen-keys-menu{position:absolute;right:0;top:34px;z-index:30;display:grid;gap:6px;padding:8px;background:#172630;
border:1px solid #36505a;border-radius:8px;box-shadow:0 10px 30px #0008;min-width:150px}
.screen-keys-menu .exec-button{height:28px;background:#203640;border-color:#36505a;color:#c6dcdd;font-size:10px}
.screen-panel{scroll-margin-top:70px}
.screen-stage{position:relative;display:flex;align-items:center;justify-content:center;height:max(340px,calc(100vh - 164px));
background:#0b141b;overflow:hidden;outline:none}
.screen-stage.one-to-one{overflow:auto;align-items:flex-start;justify-content:flex-start}
.screen-stage:fullscreen{height:100vh;width:100vw}#screen-canvas{display:block;flex-shrink:0;touch-action:none;cursor:default;background:#0b141b;image-rendering:auto}
#screen-canvas.focused{outline:2px solid #4f9d84;outline-offset:-2px}
.screen-keyboard{position:absolute;left:0;top:0;width:1px;height:1px;opacity:0;border:0;padding:0;resize:none;
pointer-events:none;overflow:hidden}
.screen-cursor{position:absolute;left:0;top:0;width:16px;height:22px;pointer-events:none;z-index:5}
.screen-cursor svg{width:16px;height:22px;display:block}
.screen-placeholder{position:absolute;inset:0;display:grid;place-items:center;color:#8aa2ad;text-align:center;padding:20px}
.screen-placeholder .screen-icon{width:42px;height:42px;stroke:#4f8a7b}.screen-placeholder p{margin:10px 0 0;font:12px var(--mono)}
.screen-overlay{position:absolute;inset:0;display:grid;place-items:center;background:#0b141bd9;color:#e6efe9;
font:600 13px var(--sans);text-align:center;padding:20px;z-index:8}.screen-overlay[hidden]{display:none}
.screen-drop{inset:14px;border:2px dashed #67c7b7;border-radius:12px}
.screen-toast{position:absolute;left:50%;bottom:16px;transform:translateX(-50%);z-index:9;background:#172630f2;color:#d6e4e6;
border:1px solid #36505a;border-radius:8px;padding:8px 14px;font:11px var(--sans);box-shadow:0 8px 26px #0007}
.screen-toast[hidden]{display:none}.screen-toast button{margin-left:10px}
.screen-uploads{margin:14px 0;padding:16px;border:1px solid var(--line);border-radius:12px;background:var(--paper)}
.screen-uploads[hidden]{display:none}
.screen-uploads-head{display:flex;gap:16px;align-items:flex-end;justify-content:space-between;flex-wrap:wrap}
.screen-uploads-head .exec-field{flex:1;min-width:260px;max-width:620px}
#screen-upload-list{list-style:none;margin:14px 0;padding:0;display:grid;gap:8px}
#screen-upload-list li{display:grid;grid-template-columns:minmax(0,1fr) 220px;gap:12px;align-items:center;font:11px var(--mono)}
#screen-upload-list .name{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
#screen-upload-list .state{color:var(--muted);font-size:10px}#screen-upload-list .state.error{color:var(--red)}
#screen-upload-list .state.done{color:var(--accent)}
#screen-upload-list progress{width:100%;height:8px}
#screen-upload-list .choices{display:flex;gap:6px;margin-top:4px}
#screen-upload-list .choices .exec-button{height:26px;font-size:10px}
.screen-uploads-actions{display:flex;gap:8px;justify-content:flex-end}
@media(max-width:900px){.screen-stats{display:none}.screen-stage{height:60vh}}
"""

SCREEN_JS = _asset("screen_control.js")
