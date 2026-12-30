# Screen Control site

<https://privyhub.z9.web.core.windows.net/> is privy's [Screen Control](HUB.md#screen-control) as a
static website. It shows a Windows listener's displays and uses its mouse, keyboard, and clipboard
from any current browser, phones and tablets included. Nothing is installed and no hub runs: the
page connects straight to the listener's Hybrid Connection over Azure Relay with one connection
string.

## Connect

1. Get the connection string of a shared access policy that can Send on the listener's Hybrid
   Connection. In the Azure portal, open the Relay namespace, then **Hybrid Connections**, the
   connection, and **Shared access policies**. Or use the Azure CLI:

   ```bash
   az relay hyco authorization-rule keys list \
     --resource-group <group> --namespace-name <namespace> \
     --hybrid-connection-name <hybrid-connection> --name <policy> \
     --query primaryConnectionString --output tsv
   ```

2. Paste it into **Relay connection string** and select **Connect**.

The page checks the format before it connects and says what is wrong:

```text
Endpoint=sb://<namespace>.servicebus.windows.net/;SharedAccessKeyName=<policy>;SharedAccessKey=<key>;EntityPath=<hybrid-connection>
```

- `Endpoint` must be an `sb://` address in `servicebus.windows.net`.
- `SharedAccessKeyName` is the policy name; `SharedAccessKey` is its base64 key.
- `EntityPath` is required. A namespace-level connection string has none: copy the one from the
  Hybrid Connection's own policies, or add `;EntityPath=<hybrid-connection>`.
- No other fields are allowed, and none may repeat. Surrounding spaces and quotes are removed. A SAS
  token (`SharedAccessSignature …`) is not a connection string.

The field is masked. **Remember on this device** is off by default; when you turn it on, the
connection string is kept in this browser's local storage for this site until you clear the box.
Anyone who can use that browser profile can then connect.

The listener must run a privy release with Screen Control, on Windows, in an interactive desktop
session. See [Turn Screen Control on or off](HUB.md#turn-screen-control-on-or-off).

## What the page does with the connection string

- It never leaves the browser. For every connection the page signs a SAS token that expires in ten
  minutes, with Web Crypto (HMAC-SHA256, exactly as `privy` signs tokens), and opens
  `wss://<namespace>/$hc/<hybrid-connection>?sb-hc-action=connect&sb-hc-token=…` as a Relay sender.
- It talks to nothing else. A Content Security Policy allows scripts, styles, and images only from
  the site itself and network connections only to `*.servicebus.windows.net`: the Relay WebSocket,
  and requests from **Wake desktop** and **Resolution**. There are no third-party requests, the page
  refuses to run inside another site's frame, it is marked `noindex`, and it sends no referrer.
- Anyone with the connection string can see and control that machine, and can run code as the
  listener's user. Treat it like a password. A policy with only the Send right is enough.

The banner on the remote machine names the viewer as `web@<device>`, for example `web@iPhone`, and
its **Stop** button ends the session.

## Phones and tablets

- **Right-click** and **Double-click** act at the remote pointer in either touch mode. Move the
  pointer first, then tap the button beside the session name.
- **Touchpad** (the default) uses the screen like a laptop touchpad: drag to move the pointer, tap
  to click, tap twice to double-click, tap and then touch again and drag to drag, hold or tap with
  two fingers to right-click at the pointer, and drag with two fingers to scroll.
- **Direct touch** clicks where you touch: hold to right-click, drag to drag, and drag with two
  fingers to scroll.
- Pinch to zoom in either mode; the view follows the pointer while zoomed in. The minimap and the
  arrows pan too. In **View only**, one finger pans and a double tap zooms.
- **Keyboard** opens the phone's keyboard and a row of special keys: Esc, Tab, arrows, Home, End,
  Page Up, Page Down, Delete, and F1 to F12. Ctrl, Alt, Shift, and Win stick to the next key, so
  Ctrl then C sends Ctrl+C. The view temporarily zooms in on your last click (or the pointer if you
  haven't clicked) above the keyboard. It can't follow a caret moved with Tab or arrow keys. Pan or
  pinch to adjust the view; otherwise closing the keyboard restores the previous view.
- **Full screen** fills the screen with the remote one. Where the browser has no full screen for
  pages (iPhone Safari), the page fills the window instead. Add the site to the home screen to open
  it without browser bars.

The hub's Screen Control page has the same touch controls.

## Change the Windows resolution

Select one live display, turn off **View only** and select **Resolution**. The site sends a
PowerShell request like **Wake desktop**. Relay doesn't let the browser read the reply, so the
picker opens **inside the remote desktop**. It closes after a minute. Choose a size or use **Match
my screen** to select your screen's pixel dimensions, then select **Apply**. Only modes the Windows
driver reports are listed. Match is disabled without an exact match; Windows can still reject a
mode. Zoom and Fit change the view, not the Windows resolution.

Select **Keep changes** within 20 seconds or Windows is asked to restore the previous size, even if
the browser disconnects. **Revert** does this immediately. The stream follows the new geometry
automatically. Kept changes are not saved to the registry but remain after disconnect; use
**Resolution** again to switch back.

## Wake a disconnected desktop

Windows can stop drawing the desktop when Windows App is minimized, reconnecting or disconnected.
Privy waits for a fresh picture before restoring control. Restore Windows App if minimized. If
Windows is locked or showing a secure prompt, sign in or complete the prompt in Windows App. If the
desktop is visible in Windows App but Privy is still waiting, select **Retry picture**. This
reconnects just the Privy stream, without moving or disconnecting your Windows session.

For a disconnected virtual machine, **Wake desktop** asks the listener to move its session onto the
VM's console with `tscon <session> /dest:console`. There the session keeps running, signed in and
unlocked, and Windows App takes it back the next time it connects.

- The page signs a five-minute token and sends one request to the listener through the Relay's HTTP
  endpoint, `https://<namespace>/<hybrid-connection>`.
- Browsers can't read the listener's reply, so the command checks for itself. It acts only on the
  listener's own session, only when that session is disconnected, and only on a virtual machine.
- The screen coming back is the confirmation. PowerShell can take most of a minute to start on a
  disconnected session, so the page waits up to 90 seconds before it says what to do instead.
- It is off in **View only**, because it changes the machine's state.

Its limits:

- **Virtual machines only.** On a physical PC the unlocked desktop would appear on its monitor, so
  the command does nothing there.
- It can't unlock a lock screen or sign anyone in.
- The organization's idle lock still applies on the console. For example, an Intune device-lock
  policy (`MaxInactivityTimeDeviceLock`) locks the desktop after that many idle minutes, and Wake
  can't unlock it.
- The console starts small (1024×768 on Azure VMs), so the command switches it to the console's
  largest display mode that fits the size Windows App had: 1920×1080 on Azure VMs. Windows App
  restores its own size when it connects again.
- Dev Box still applies its stop-on-disconnect and hibernation settings.
- After a restart there is no signed-in session to wake: sign in with Windows App first.

## Differences from the hub page

The site has no machine list, leases, or file upload: uploading needs the hub's verified transfer
jobs. It holds one Relay WebSocket per session. The toolbar shows whether the page is connecting,
waiting for the listener, or waiting for a picture. It tries up to three times at startup and up to
six times after a dropped session, keeping the display, zoom, and settings. Input stays off until a
picture arrives. A locked desktop waits for unlock rather than reconnecting. **Disconnect** cancels
retries. A refusal, a full listener, or **Stop** at the machine ends the attempt; select **Connect**
to start again.

## Build and deploy

`./scripts/build_site.sh` writes the site to `dist/site`: `index.html` and `404.html`, one script
and one stylesheet with content-hashed names, a web app manifest, icons, `robots.txt`, and
`version.json`, which records the commit. Every page also carries it as `<meta name="privy-build">`.
The site is built from the hub's own Screen Control markup, styles, and script, so both stay in
step.

The `deploy-site` job of the Publish workflow deploys every push to `main`. See
[Deployment](DEPLOYMENT.md#screen-control-site).
