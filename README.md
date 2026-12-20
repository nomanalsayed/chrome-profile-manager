# Chrome Profile Manager

A dashboard that runs in your browser for managing your Google Chrome profiles directly from Chrome's official User Data directory (`~/Library/Application Support/Google/Chrome`).

## Quick Start

1. Double-click **`Start Dashboard.command`** (or run `python3 server.py`), then use the dashboard at <http://127.0.0.1:4789>. Keep the Terminal window open while you use it.
   - If macOS blocks access to Chrome, turn on **Terminal** under **System Settings → Privacy & Security → Full Disk Access**, quit Terminal and start the dashboard again.
2. Click **`+ New Profile`** to create a new Google Chrome profile directly in Chrome's official folder.
3. Click **`▶ Open Chrome`** on any profile card to launch it.

## Features

- **Single Source of Truth:** Reads and writes directly to Google Chrome's default `~/Library/Application Support/Google/Chrome` directory (`Local State` + profile folders), so Chrome and the dashboard always stay 100% in sync.
- **Live Status & Controls:** See active profiles in real time, close an individual profile (`✕`), or close all open Chrome windows/tabs at once (`✕ Close All Chrome`) without closing the dashboard.
- **Layout:** Sidebar + unified toolbar, Grid/List view toggle, and automatic Light & Dark mode.
- **Per-Profile Proxy:** Optional `--proxy-server` support (`http://ip:port` or `socks5://ip:port`) per profile.
- **Backup:** Download a `.zip` backup of any profile's session and cookies.
- **Cookie Export:** Copy a profile's cookies and sign in from another browser (see below).

## Sign in from another browser

1. In the dashboard, click the cookie button on a profile card and approve the Keychain prompt (**Allow**, not *Always Allow*). The cookies are copied to the clipboard as JSON.
2. In the other Chromium browser (Chrome, Edge, Brave), open `chrome://extensions`, turn on **Developer mode**, click **Load unpacked** and choose the `cookie-importer` folder.
3. Click the **Profile Cookie Importer** toolbar icon, paste into the text box, click **Import**, then reload the site.
4. Copy something else to clear the clipboard. Anyone who gets the JSON can use your signed-in sessions without a password or 2FA.

Some sites (notably Google) may still ask you to sign in again when a session moves to another device. Only cookies are copied, not local storage, so sites that keep their login there stay signed out.
