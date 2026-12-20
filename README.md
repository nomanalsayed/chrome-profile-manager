# Chrome Profile Manager (macOS App)

A native-feeling macOS launcher and dashboard for managing your Google Chrome profiles directly from Chrome's official User Data directory (`~/Library/Application Support/Google/Chrome`).

## Quick Start

1. Double-click **`Chrome Profile Manager.app`** (you can also drag it to your **Applications** folder or **Dock**).
2. Click **`+ New Profile`** to create a new Google Chrome profile directly in Chrome's official folder.
3. Click **`▶ Open Chrome`** on any profile card to launch it.

## Features

- **Single Source of Truth:** Reads and writes directly to Google Chrome's default `~/Library/Application Support/Google/Chrome` directory (`Local State` + profile folders), so Chrome and the dashboard always stay 100% in sync.
- **Live Status & Controls:** See active profiles in real time, close an individual profile (`✕`), or close all open Chrome windows/tabs at once (`✕ Close All Chrome`) without closing the dashboard window.
- **macOS App Window & Layout:** Sidebar + unified toolbar, Grid/List view toggle, automatic macOS Light & Dark mode, and standalone app window.
- **Per-Profile Proxy:** Optional `--proxy-server` support (`http://ip:port` or `socks5://ip:port`) per profile.
- **Backup:** Download a `.zip` backup of any profile's session and cookies.
