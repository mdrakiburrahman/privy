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
  the site itself and network connections only to `wss://*.servicebus.windows.net`. There are no
  third-party requests, the page refuses to run inside another site's frame, it is marked `noindex`,
  and it sends no referrer.
- Anyone with the connection string can see and control that machine, and can run code as the
  listener's user. Treat it like a password. A policy with only the Send right is enough.

The banner on the remote machine names the viewer as `web@<device>`, for example `web@iPhone`, and
its **Stop** button ends the session.

## Phones and tablets

- **Touchpad** (the default) uses the screen like a laptop touchpad: drag to move the pointer, tap
  to click, tap twice to double-click, tap and then touch again and drag to drag, tap with two
  fingers to right-click, and drag with two fingers to scroll.
- **Direct touch** clicks where you touch: hold to right-click, drag to drag, and drag with two
  fingers to scroll.
- Pinch to zoom in either mode; the view follows the pointer while zoomed in. The minimap and the
  arrows pan too. In **View only**, one finger pans and a double tap zooms.
- **Keyboard** opens the phone's keyboard and a row of special keys: Esc, Tab, arrows, Home, End,
  Page Up, Page Down, Delete, and F1 to F12. Ctrl, Alt, Shift, and Win stick to the next key, so
  Ctrl then C sends Ctrl+C.
- **Full screen** fills the screen with the remote one. Where the browser has no full screen for
  pages (iPhone Safari), the page fills the window instead. Add the site to the home screen to open
  it without browser bars.

The hub's Screen Control page has the same touch controls.

## Differences from the hub page

The site has no machine list, leases, or file upload: uploading needs the hub's verified transfer
jobs. It holds one Relay WebSocket per session. If the connection drops, or the listener stops
hearing from a phone that slept, the page opens a new session with the same display, zoom, and
settings.

## Build and deploy

`./scripts/build_site.sh` writes the site to `dist/site`: `index.html` and `404.html`, one script
and one stylesheet with content-hashed names, a web app manifest, icons, `robots.txt`, and
`version.json`, which records the commit. Every page also carries it as `<meta name="privy-build">`.
The site is built from the hub's own Screen Control markup, styles, and script, so both stay in
step.

The `deploy-site` job of the Publish workflow deploys every push to `main`. See
[Deployment](DEPLOYMENT.md#screen-control-site).
