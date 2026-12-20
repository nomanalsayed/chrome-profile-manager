#!/usr/bin/env python3
"""
Chrome Profile Manager Backend
Uses Google Chrome's native User Data directory as the single source of truth.
"""

import base64
import hashlib
import json
import os
import re
import shutil
import signal
import socket
import sqlite3
import struct
import subprocess
import tempfile
import threading
import time
import urllib.request
import zipfile
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

from cookie_export import CookieExportError, export_cookies

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
META_FILE = DATA_DIR / "meta.json"
EXTENSIONS_FILE = DATA_DIR / "extensions.json"
BACKUPS_DIR = DATA_DIR / "backups"
CHROME_BIN = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
SYSTEM_CHROME_DIR = Path.home() / "Library/Application Support/Google/Chrome"
CDP_USER_DATA_DIR = DATA_DIR / "chrome_user_data"
CDP_ROOT_DIR = DATA_DIR / "chrome_cdp"
PORT = int(os.environ.get("PORT", "4789"))
SERVER_VERSION = "15"
CDP_DEFAULT_PORT = 9222
SKIP_CACHE_DIRS = {
    "Cache",
    "Code Cache",
    "GPUCache",
    "GrShaderCache",
    "ShaderCache",
    "DawnCache",
    "DawnGraphiteCache",
    "DawnWebGPUCache",
}
_STATS_CACHE: dict[str, tuple[float, dict]] = {}
STATS_CACHE_TTL = 30.0


def ensure_dirs() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    BACKUPS_DIR.mkdir(parents=True, exist_ok=True)
    if not META_FILE.exists():
        META_FILE.write_text("{}", encoding="utf-8")
    if not EXTENSIONS_FILE.exists():
        EXTENSIONS_FILE.write_text("[]", encoding="utf-8")


def load_meta() -> dict:
    ensure_dirs()
    try:
        data = json.loads(META_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_meta(meta: dict) -> None:
    ensure_dirs()
    META_FILE.write_text(json.dumps(meta, indent=2), encoding="utf-8")


def load_extensions() -> list[dict]:
    ensure_dirs()
    try:
        data = json.loads(EXTENSIONS_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except Exception:
        return []


def save_extensions(exts: list[dict]) -> None:
    ensure_dirs()
    EXTENSIONS_FILE.write_text(json.dumps(exts, indent=2), encoding="utf-8")


def parse_store_extension(raw_input: str, custom_name: str = "") -> tuple[str | None, str]:
    raw = (raw_input or "").strip()
    m = re.search(r"([a-p]{32})", raw)
    if not m:
        return None, ""
    store_id = m.group(1)
    name = (custom_name or "").strip()
    if not name:
        slug_match = re.search(r"/detail/([^/]+)/[a-p]{32}", raw)
        if slug_match:
            name = slug_match.group(1).replace("-", " ").title()
        else:
            name = f"Extension {store_id[:8]}"
    return store_id, name


def sync_external_extension_file(store_id: str, enabled: bool) -> None:
    if not store_id:
        return
    ext_dir = SYSTEM_CHROME_DIR / "External Extensions"
    target = ext_dir / f"{store_id}.json"
    try:
        if enabled:
            ext_dir.mkdir(parents=True, exist_ok=True)
            target.write_text(
                json.dumps({"external_update_url": "https://clients2.google.com/service/update2/crx"}, indent=2),
                encoding="utf-8",
            )
        else:
            if target.exists():
                target.unlink()
    except OSError:
        pass


def add_custom_extension(body: dict) -> tuple[bool, dict | str]:
    ext_type = (body.get("type") or "unpacked").strip()
    is_global = bool(body.get("global", True))

    if ext_type == "store":
        store_id, name = parse_store_extension(body.get("storeInput", ""), body.get("name", ""))
        if not store_id:
            return False, "Enter a valid Chrome Web Store URL or 32-character Extension ID"

        exts = load_extensions()
        existing = next((e for e in exts if e.get("type") == "store" and e.get("storeId") == store_id), None)
        if existing:
            if (body.get("name") or "").strip():
                existing["name"] = name
            existing["global"] = is_global
            save_extensions(exts)
            sync_external_extension_file(store_id, is_global)
            return True, existing

        entry = {
            "id": f"store_{store_id}",
            "type": "store",
            "storeId": store_id,
            "name": name,
            "version": "Web Store",
            "path": f"https://chromewebstore.google.com/detail/{store_id}",
            "global": is_global,
        }
        exts.append(entry)
        save_extensions(exts)
        sync_external_extension_file(store_id, is_global)
        return True, entry

    raw = (body.get("path") or "").strip()
    if not raw:
        return False, "Extension folder path is required"
    ext_dir = Path(raw).expanduser().resolve()
    if not ext_dir.is_dir():
        return False, f"Folder not found: {ext_dir}"

    manifest_path = ext_dir / "manifest.json"
    if not manifest_path.is_file():
        return False, "manifest.json not found in that folder"

    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except Exception as e:
        return False, f"Invalid manifest.json: {e}"

    name = (manifest.get("name") or "").strip()
    if not name or name.startswith("__MSG_"):
        name = ext_dir.name
    version = str(manifest.get("version") or "1.0")

    exts = load_extensions()
    existing = next((e for e in exts if e.get("path") == str(ext_dir)), None)
    if existing:
        existing["type"] = "unpacked"
        existing["name"] = name
        existing["version"] = version
        existing["global"] = is_global
        save_extensions(exts)
        return True, existing

    entry = {
        "id": f"ext_{int(time.time() * 1000)}",
        "type": "unpacked",
        "name": name,
        "version": version,
        "path": str(ext_dir),
        "global": is_global,
    }
    exts.append(entry)
    save_extensions(exts)
    return True, entry


def update_custom_extension(ext_id: str, body: dict) -> tuple[bool, dict | str]:
    exts = load_extensions()
    for ext in exts:
        if ext.get("id") == ext_id:
            if "global" in body:
                ext["global"] = bool(body["global"])
                if ext.get("type") == "store" and ext.get("storeId"):
                    sync_external_extension_file(ext["storeId"], ext["global"])
            if "name" in body and (body["name"] or "").strip():
                ext["name"] = body["name"].strip()
            save_extensions(exts)
            return True, ext
    return False, "Extension not found"


def delete_custom_extension(ext_id: str) -> tuple[bool, str]:
    exts = load_extensions()
    target_ext = next((e for e in exts if e.get("id") == ext_id), None)
    if not target_ext:
        return False, "Extension not found"
    filtered = [e for e in exts if e.get("id") != ext_id]
    save_extensions(filtered)
    if target_ext.get("type") == "store" and target_ext.get("storeId"):
        sync_external_extension_file(target_ext["storeId"], False)
    return True, "Removed"


def pick_extension_folder() -> tuple[bool, str]:
    script = (
        'tell application "Finder"\n'
        '  activate\n'
        '  POSIX path of (choose folder with prompt "Select Chrome Extension Folder (containing manifest.json)")\n'
        'end tell'
    )
    try:
        res = subprocess.run(
            ["osascript", "-e", script],
            capture_output=True,
            text=True,
            timeout=120,
        )
        if res.returncode != 0:
            err = (res.stderr or "").strip()
            if "-128" in err or "User canceled" in err:
                return False, "Cancelled"
            return False, err or "Could not open folder picker"
        return True, res.stdout.strip().rstrip("/")
    except Exception as e:
        return False, str(e)


def resolve_profile_extension_paths(m: dict) -> list[str]:
    exts = load_extensions()
    profile_ids = set(m.get("customExtensions") or [])
    disabled_global = set(m.get("disabledGlobalExtensions") or [])
    paths: list[str] = []
    for ext in exts:
        if ext.get("type", "unpacked") != "unpacked":
            continue
        eid = ext.get("id")
        is_active = (ext.get("global") and eid not in disabled_global) or (eid in profile_ids)
        if is_active:
            p = Path(ext.get("path") or "")
            if (p / "manifest.json").is_file():
                paths.append(str(p))
    return paths


def resolve_profile_store_urls(folder: str, m: dict) -> list[str]:
    """Return Chrome Web Store URLs for per-profile store extensions not yet installed in that profile."""
    exts = load_extensions()
    profile_ids = set(m.get("customExtensions") or [])
    folder_ext_dir = SYSTEM_CHROME_DIR / folder / "Extensions"
    urls: list[str] = []
    for ext in exts:
        if ext.get("type") != "store":
            continue
        eid = ext.get("id")
        store_id = ext.get("storeId") or ""
        if not store_id:
            continue
        # Global store extensions are handled via Chrome's External Extensions JSON
        if not ext.get("global") and eid in profile_ids:
            if not (folder_ext_dir / store_id).is_dir():
                urls.append(f"https://chromewebstore.google.com/detail/{store_id}")
    return urls


def copy_to_clipboard(text: str) -> None:
    try:
        subprocess.run(["pbcopy"], input=text.encode("utf-8"), check=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        raise CookieExportError("Could not copy to the clipboard")


def is_valid_folder(folder: str) -> bool:
    return bool(folder) and "/" not in folder and "\\" not in folder and ".." not in folder


def get_dir_sizes_mb(path: Path) -> tuple[float, float]:
    """Return (total_mb, cache_mb) for a profile directory."""
    if not path.exists():
        return 0.0, 0.0
    total = 0
    cache_total = 0
    for root, _, files in os.walk(path):
        rel_parts = Path(root).relative_to(path).parts
        in_cache = any(part in SKIP_CACHE_DIRS for part in rel_parts)
        for f in files:
            try:
                sz = (Path(root) / f).stat().st_size
                total += sz
                if in_cache:
                    cache_total += sz
            except OSError:
                pass
    return round(total / (1024 * 1024), 1), round(cache_total / (1024 * 1024), 1)


def invalidate_stats_cache(folder: str | None = None) -> None:
    if folder is None:
        _STATS_CACHE.clear()
    else:
        _STATS_CACHE.pop(folder, None)


def query_sqlite_safe(db_path: Path, sql: str) -> list[tuple]:
    """Query a Chrome SQLite DB safely without blocking on Chrome locks."""
    if not db_path.is_file():
        return []
    try:
        if db_path.stat().st_size > 50 * 1024 * 1024:
            return []
    except OSError:
        return []

    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(delete=False, suffix=".sqlite") as tmp:
            tmp_path = Path(tmp.name)
        shutil.copy2(db_path, tmp_path)
        conn = sqlite3.connect(f"file:{tmp_path}?mode=ro", uri=True, timeout=0.5)
        try:
            return conn.execute(sql).fetchall()
        finally:
            conn.close()
    except Exception:
        return []
    finally:
        if tmp_path and tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


def count_bookmarks(bookmarks_path: Path) -> int:
    if not bookmarks_path.is_file():
        return 0
    try:
        data = json.loads(bookmarks_path.read_text(encoding="utf-8"))
    except Exception:
        return 0

    def walk(node: dict) -> int:
        if not isinstance(node, dict):
            return 0
        total = 1 if node.get("type") == "url" else 0
        for child in node.get("children") or []:
            total += walk(child)
        return total

    roots = data.get("roots") or {}
    return sum(walk(v) for v in roots.values() if isinstance(v, dict))


def count_user_extensions(prefs: dict) -> int:
    settings = (prefs.get("extensions") or {}).get("settings") or {}
    if not isinstance(settings, dict):
        return 0
    count = 0
    for ext in settings.values():
        if not isinstance(ext, dict):
            continue
        # Location 5 & 10 are Chrome built-in component extensions
        if ext.get("location") in (5, 10):
            continue
        if ext.get("state") == 1 and isinstance(ext.get("manifest"), dict):
            count += 1
    return count


def get_top_sites(folder_path: Path, limit: int = 4) -> list[dict]:
    rows = query_sqlite_safe(
        folder_path / "Top Sites",
        "SELECT url, title FROM top_sites ORDER BY url_rank ASC LIMIT 12",
    )
    seen: set[str] = set()
    sites: list[dict] = []
    for url, title in rows:
        if not url:
            continue
        host = (urlparse(url).hostname or "").lower()
        if host.startswith("www."):
            host = host[4:]
        if not host or host in seen:
            continue
        seen.add(host)
        sites.append({"domain": host, "title": title or host, "url": url})
        if len(sites) >= limit:
            break
    return sites


def argb_int_to_hex(val: int | None) -> str:
    if not isinstance(val, int):
        return ""
    return f"#{val & 0xFFFFFF:06x}"


def get_avatar_file(folder_path: Path, info: dict) -> Path | None:
    candidates = []
    gaia_pic = info.get("gaia_picture_file_name")
    if isinstance(gaia_pic, str) and gaia_pic:
        candidates.append(folder_path / gaia_pic)
    candidates.append(folder_path / "Google Profile Picture.png")
    for p in candidates:
        if p.is_file():
            return p
    return None


def get_cached_profile_stats(folder: str, folder_path: Path, prefs: dict) -> dict:
    now = time.time()
    cached = _STATS_CACHE.get(folder)
    if cached and (now - cached[0]) < STATS_CACHE_TTL:
        return cached[1]

    size_mb, cache_mb = get_dir_sizes_mb(folder_path)
    pw_rows = query_sqlite_safe(folder_path / "Login Data", "SELECT COUNT(*) FROM logins")
    passwords_count = int(pw_rows[0][0]) if pw_rows else 0

    stats = {
        "sizeMb": size_mb,
        "cacheMb": cache_mb,
        "bookmarksCount": count_bookmarks(folder_path / "Bookmarks"),
        "extensionsCount": count_user_extensions(prefs),
        "passwordsCount": passwords_count,
        "topSites": get_top_sites(folder_path),
    }
    _STATS_CACHE[folder] = (now, stats)
    return stats


def read_local_state() -> dict:
    ls_path = SYSTEM_CHROME_DIR / "Local State"
    if not ls_path.exists():
        return {}
    try:
        return json.loads(ls_path.read_text(encoding="utf-8"))
    except Exception:
        return {}


def write_local_state(ls: dict) -> None:
    SYSTEM_CHROME_DIR.mkdir(parents=True, exist_ok=True)
    ls_path = SYSTEM_CHROME_DIR / "Local State"
    ls_path.write_text(json.dumps(ls), encoding="utf-8")


def get_system_chrome_pids() -> tuple[list[int], list[int]]:
    """Return (main_pids, all_pids) for Google Chrome using SYSTEM_CHROME_DIR or CDP_USER_DATA_DIR, excluding the dashboard app window."""
    main_pids: list[int] = []
    all_pids: list[int] = []
    user_dir_flags = (
        f"--user-data-dir={SYSTEM_CHROME_DIR}",
        f"--user-data-dir={CDP_USER_DATA_DIR}",
        f"--user-data-dir={CDP_ROOT_DIR}",
    )
    try:
        out = subprocess.check_output(["ps", "-eo", "pid=,ppid=,args="], text=True, timeout=2)
    except Exception:
        return main_pids, all_pids

    parsed: list[tuple[int, int, str]] = []
    for line in out.splitlines():
        line = line.strip()
        if not line:
            continue
        parts = line.split(None, 2)
        if len(parts) < 3:
            continue
        try:
            pid = int(parts[0])
            ppid = int(parts[1])
        except ValueError:
            continue
        args = parts[2]
        if "Google Chrome" not in args or "dashboard_window" in args:
            continue
        parsed.append((pid, ppid, args))

    for pid, _ppid, args in parsed:
        if args.startswith(CHROME_BIN) and "--type=" not in args:
            if any(flag in args for flag in user_dir_flags) or "--user-data-dir=" not in args:
                main_pids.append(pid)

    main_pid_set = set(main_pids)
    for pid, ppid, args in parsed:
        if pid in main_pid_set:
            all_pids.append(pid)
        elif ppid in main_pid_set and (any(flag in args for flag in user_dir_flags) or "--user-data-dir=" not in args):
            all_pids.append(pid)

    return main_pids, all_pids


def get_chrome_runtime_status() -> dict:
    """Detect whether system Chrome is running and which profile folders currently have open file handles."""
    main_pids, all_pids = get_system_chrome_pids()
    if not all_pids:
        return {"chromeRunning": False, "openProfiles": []}

    open_folders: set[str] = set()
    prefixes = (f"n{SYSTEM_CHROME_DIR}/", f"n{CDP_USER_DATA_DIR}/", f"n{CDP_ROOT_DIR}/")
    main_pid_set = set(main_pids)
    ordered_pids = main_pids + [p for p in all_pids if p not in main_pid_set]
    try:
        pid_arg = ",".join(str(p) for p in ordered_pids[:64])
        res = subprocess.run(
            ["lsof", "-Fn", "-p", pid_arg],
            capture_output=True,
            text=True,
            timeout=2,
        )
        for line in res.stdout.splitlines():
            for prefix in prefixes:
                if line.startswith(prefix):
                    rel = line[len(prefix):]
                    folder = rel.split("/", 1)[0]
                    if folder and (
                        folder == "Default"
                        or folder.startswith("Profile ")
                        or (SYSTEM_CHROME_DIR / folder / "Preferences").exists()
                    ):
                        open_folders.add(folder)
                    break
    except Exception:
        pass

    return {
        "chromeRunning": bool(main_pids or all_pids),
        "openProfiles": sorted(open_folders),
    }


def close_all_chrome() -> tuple[bool, dict]:
    """Gracefully close all Google Chrome windows/tabs/profiles using SYSTEM_CHROME_DIR (never the dashboard)."""
    main_pids, all_pids = get_system_chrome_pids()
    if not main_pids and not all_pids:
        return True, {"closed": False, "message": "No Chrome profiles are currently open"}

    targets = main_pids if main_pids else all_pids
    for pid in targets:
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass

    deadline = time.time() + 3.5
    still_alive = targets
    while time.time() < deadline:
        alive = []
        for pid in targets:
            try:
                os.kill(pid, 0)
                alive.append(pid)
            except OSError:
                pass
        still_alive = alive
        if not alive:
            break
        time.sleep(0.15)

    if still_alive:
        return False, {
            "closed": False,
            "error": "Chrome did not exit (a tab may have an unsaved changes prompt).",
        }

    return True, {"closed": True, "message": "Closed all Chrome tabs and profiles"}


def _try_close_profile_windows_applescript(main_pids: list[int], profile_name: str) -> int:
    """Best-effort close of Chrome windows belonging to profile_name via System Events (targeting main_pids only)."""
    if not main_pids or not profile_name:
        return 0
    safe_suffix = f" - {profile_name}".replace("\\", "\\\\").replace('"', '\\"')
    closed = 0
    for pid in main_pids:
        script = f'''
tell application "System Events"
    set targetProcs to (every process whose unix id is {pid})
    if (count of targetProcs) is 0 then return 0
    set p to item 1 of targetProcs
    set closedCount to 0
    repeat with w in (every window of p)
        try
            set wName to name of w
            if wName ends with "{safe_suffix}" then
                click (first button of w whose subrole is "AXCloseButton")
                set closedCount to closedCount + 1
            end if
        end try
    end repeat
    return closedCount
end tell
'''
        try:
            res = subprocess.run(
                ["osascript", "-e", script],
                capture_output=True,
                text=True,
                timeout=3,
            )
            if res.returncode == 0:
                closed += int(res.stdout.strip() or "0")
        except Exception:
            pass
    return closed


def close_chrome_profile(folder: str) -> tuple[bool, int, dict]:
    """Close a single profile's windows, or quit shared Chrome if it is the only open profile."""
    if not is_valid_folder(folder) or not (SYSTEM_CHROME_DIR / folder).is_dir():
        return False, 404, {"error": "Chrome profile not found"}

    status = get_chrome_runtime_status()
    if not status["chromeRunning"]:
        return False, 400, {"error": "Chrome is not currently running"}

    open_profiles = status["openProfiles"]
    if open_profiles and folder not in open_profiles:
        return False, 400, {"error": f"{folder} does not appear to be open"}

    if len(open_profiles) > 1:
        ls = read_local_state()
        info = (ls.get("profile", {}).get("info_cache", {}) or {}).get(folder, {}) or {}
        profile_name = info.get("name") or folder
        main_pids, _ = get_system_chrome_pids()
        closed_count = _try_close_profile_windows_applescript(main_pids, profile_name)
        if closed_count > 0:
            time.sleep(0.3)
            return True, 200, {"closed": True, "message": f"Closed {profile_name} window(s)"}
        return False, 409, {
            "error": "Multiple profiles are open in Chrome's shared process. Use 'Close All Chrome' or close that window directly."
        }

    ok, result = close_all_chrome()
    return ok, (200 if ok else 500), result


def list_chrome_profiles() -> dict:
    """Read all profiles directly from Google Chrome's User Data directory."""
    if not SYSTEM_CHROME_DIR.exists():
        return {"profiles": [], "error": f"Chrome folder not found: {SYSTEM_CHROME_DIR}"}

    try:
        entries = list(SYSTEM_CHROME_DIR.iterdir())
    except OSError as e:
        return {"profiles": [], "error": f"Cannot read {SYSTEM_CHROME_DIR}: {e}"}

    ls = read_local_state()
    info_cache = ls.get("profile", {}).get("info_cache", {}) or {}
    meta_all = load_meta()
    runtime = get_chrome_runtime_status()
    open_set = set(runtime["openProfiles"])

    discovered = set(info_cache.keys())
    for entry in entries:
        if entry.is_dir() and (
            entry.name == "Default"
            or entry.name.startswith("Profile ")
            or (entry / "Preferences").exists()
        ):
            discovered.add(entry.name)

    profiles = []
    for folder in discovered:
        folder_path = SYSTEM_CHROME_DIR / folder
        if not folder_path.is_dir():
            continue

        info = info_cache.get(folder, {})
        name = info.get("name") or ""
        email = info.get("user_name") or ""

        prefs = {}
        prefs_file = folder_path / "Preferences"
        if prefs_file.exists():
            try:
                prefs = json.loads(prefs_file.read_text(encoding="utf-8"))
            except Exception:
                prefs = {}

        if not name:
            name = prefs.get("profile", {}).get("name") or ""

        acct_list = prefs.get("account_info") or []
        acct = acct_list[0] if isinstance(acct_list, list) and acct_list and isinstance(acct_list[0], dict) else {}
        if not email:
            email = acct.get("email") or ""

        full_name = acct.get("full_name") or info.get("gaia_name") or ""
        hosted_domain = acct.get("hosted_domain") or info.get("hosted_domain") or ""
        sync_completed = bool((prefs.get("sync") or {}).get("has_setup_completed"))
        is_syncing = bool(info.get("is_consented_primary_account") or sync_completed)
        sync_status = "syncing" if is_syncing else ("signed_in" if email else "none")

        active_time_raw = info.get("active_time")
        last_active = None
        if isinstance(active_time_raw, (int, float)) and active_time_raw > 0:
            try:
                last_active = datetime.fromtimestamp(active_time_raw, tz=timezone.utc).isoformat()
            except Exception:
                last_active = None

        chrome_color = argb_int_to_hex(info.get("profile_highlight_color"))
        has_avatar = get_avatar_file(folder_path, info) is not None
        stats = get_cached_profile_stats(folder, folder_path, prefs)

        m = meta_all.get(folder, {})
        active_ext_paths = resolve_profile_extension_paths(m)
        profiles.append({
            "id": folder,
            "folder": folder,
            "name": name or folder,
            "fullName": full_name,
            "email": email or m.get("email", ""),
            "hostedDomain": hosted_domain,
            "syncStatus": sync_status,
            "hasAvatar": has_avatar,
            "avatarUrl": f"/api/profiles/{folder}/avatar" if has_avatar else "",
            "tag": m.get("tag") or ("Work" if hosted_domain else "General"),
            "color": m.get("color") or chrome_color or "#0a84ff",
            "proxy": m.get("proxy") or "",
            "startUrl": m.get("startUrl") if "startUrl" in m else "https://mail.google.com",
            "notes": m.get("notes") or "",
            "customExtensions": m.get("customExtensions") or [],
            "disabledGlobalExtensions": m.get("disabledGlobalExtensions") or [],
            "activeCustomExtensionsCount": len(active_ext_paths),
            "lastLaunched": m.get("lastLaunched"),
            "lastActive": last_active or m.get("lastLaunched"),
            "sizeMb": stats["sizeMb"],
            "cacheMb": stats["cacheMb"],
            "bookmarksCount": stats["bookmarksCount"],
            "extensionsCount": stats["extensionsCount"],
            "passwordsCount": stats["passwordsCount"],
            "topSites": stats["topSites"],
            "isOpen": folder in open_set,
        })

    profiles.sort(key=lambda x: (x["folder"] != "Default", x["folder"]))
    return {"profiles": profiles, "chromeRunning": runtime["chromeRunning"], "error": None}


def next_profile_folder() -> str:
    idx = 1
    while (SYSTEM_CHROME_DIR / f"Profile {idx}").exists():
        idx += 1
    return f"Profile {idx}"


def create_chrome_profile(body: dict) -> tuple[bool, dict | str]:
    name = (body.get("name") or "").strip()
    if not name:
        return False, "Profile name is required"

    SYSTEM_CHROME_DIR.mkdir(parents=True, exist_ok=True)
    folder = next_profile_folder()
    folder_path = SYSTEM_CHROME_DIR / folder
    folder_path.mkdir(parents=True, exist_ok=True)

    # Write Chrome's Preferences so Chrome displays the exact profile name
    prefs = {"profile": {"name": name}}
    (folder_path / "Preferences").write_text(json.dumps(prefs), encoding="utf-8")

    # Register in Chrome's Local State info_cache
    ls = read_local_state()
    prof_sec = ls.setdefault("profile", {})
    info_cache = prof_sec.setdefault("info_cache", {})
    info_cache[folder] = {
        "name": name,
        "user_name": (body.get("email") or "").strip(),
        "is_using_default_name": False,
    }
    write_local_state(ls)

    meta_all = load_meta()
    meta_all[folder] = {
        "email": (body.get("email") or "").strip(),
        "tag": (body.get("tag") or "General").strip(),
        "color": (body.get("color") or "#0a84ff").strip(),
        "proxy": (body.get("proxy") or "").strip(),
        "startUrl": (body.get("startUrl") or "https://mail.google.com").strip(),
        "notes": (body.get("notes") or "").strip(),
        "customExtensions": body.get("customExtensions") if isinstance(body.get("customExtensions"), list) else [],
        "disabledGlobalExtensions": body.get("disabledGlobalExtensions") if isinstance(body.get("disabledGlobalExtensions"), list) else [],
        "lastLaunched": None,
    }
    save_meta(meta_all)

    data = list_chrome_profiles()
    created = next((p for p in data["profiles"] if p["folder"] == folder), None)
    return (True, created) if created else (False, "Created folder but failed to reload")


def update_chrome_profile(folder: str, body: dict) -> tuple[bool, dict | str]:
    if not is_valid_folder(folder) or not (SYSTEM_CHROME_DIR / folder).is_dir():
        return False, "Chrome profile not found"

    new_name = (body.get("name") or "").strip() if "name" in body else ""
    if new_name:
        prefs_path = SYSTEM_CHROME_DIR / folder / "Preferences"
        prefs = {}
        if prefs_path.exists():
            try:
                prefs = json.loads(prefs_path.read_text(encoding="utf-8"))
            except Exception:
                prefs = {}
        prefs.setdefault("profile", {})["name"] = new_name
        prefs_path.write_text(json.dumps(prefs), encoding="utf-8")

        ls = read_local_state()
        info_cache = ls.setdefault("profile", {}).setdefault("info_cache", {})
        if folder in info_cache:
            info_cache[folder]["name"] = new_name
        else:
            info_cache[folder] = {"name": new_name}
        write_local_state(ls)

    meta_all = load_meta()
    m = meta_all.get(folder, {})
    for field in ("email", "tag", "color", "proxy", "startUrl", "notes"):
        if field in body:
            m[field] = (body[field] or "").strip()
    if "customExtensions" in body and isinstance(body["customExtensions"], list):
        m["customExtensions"] = body["customExtensions"]
    if "disabledGlobalExtensions" in body and isinstance(body["disabledGlobalExtensions"], list):
        m["disabledGlobalExtensions"] = body["disabledGlobalExtensions"]
    meta_all[folder] = m
    save_meta(meta_all)

    data = list_chrome_profiles()
    updated = next((p for p in data["profiles"] if p["folder"] == folder), None)
    return (True, updated) if updated else (False, "Profile not found")


def delete_chrome_profile(folder: str) -> tuple[bool, str]:
    if not is_valid_folder(folder):
        return False, "Invalid profile folder"

    target = SYSTEM_CHROME_DIR / folder
    if target.is_dir():
        shutil.rmtree(target, ignore_errors=True)

    ls = read_local_state()
    prof_sec = ls.get("profile", {})
    info_cache = prof_sec.get("info_cache", {})
    if folder in info_cache:
        info_cache.pop(folder, None)
    last_active = prof_sec.get("last_active_profiles", [])
    if isinstance(last_active, list):
        prof_sec["last_active_profiles"] = [x for x in last_active if x != folder]
    if prof_sec.get("last_used") == folder:
        remaining = list(info_cache.keys())
        prof_sec["last_used"] = remaining[0] if remaining else "Default"
    if ls:
        write_local_state(ls)

    meta_all = load_meta()
    if folder in meta_all:
        meta_all.pop(folder, None)
        save_meta(meta_all)

    return True, "Deleted"


def clear_profile_cache(folder: str) -> tuple[bool, int, dict]:
    if not is_valid_folder(folder) or not (SYSTEM_CHROME_DIR / folder).is_dir():
        return False, 404, {"error": "Chrome profile not found"}

    runtime = get_chrome_runtime_status()
    if folder in set(runtime["openProfiles"]):
        return False, 409, {"error": "Close this profile before clearing its cache."}

    folder_path = SYSTEM_CHROME_DIR / folder
    freed_bytes = 0
    for cache_name in SKIP_CACHE_DIRS:
        target = folder_path / cache_name
        if not target.exists():
            continue
        for root, _, files in os.walk(target):
            for f in files:
                try:
                    freed_bytes += (Path(root) / f).stat().st_size
                except OSError:
                    pass
        shutil.rmtree(target, ignore_errors=True)

    invalidate_stats_cache(folder)
    freed_mb = round(freed_bytes / (1024 * 1024), 1)
    return True, 200, {"freedMb": freed_mb, "message": f"Cleared {freed_mb} MB of cache"}


def ensure_cdp_profile_link(folder: str) -> Path:
    """Keep a per-profile real user-data-dir with symlinked profile folder from SYSTEM_CHROME_DIR."""
    profile_root = CDP_ROOT_DIR / folder
    profile_root.mkdir(parents=True, exist_ok=True)
    src = SYSTEM_CHROME_DIR / folder
    dst = profile_root / folder
    if dst.is_symlink():
        if dst.resolve() != src.resolve():
            dst.unlink()
            dst.symlink_to(src)
    elif not dst.exists():
        dst.symlink_to(src)

    ext_src = SYSTEM_CHROME_DIR / "External Extensions"
    ext_dst = profile_root / "External Extensions"
    if ext_src.is_dir() and not ext_dst.exists() and not ext_dst.is_symlink():
        ext_dst.symlink_to(ext_src)
    return profile_root


def pick_cdp_port_for_profile(folder: str, meta_all: dict | None = None) -> int:
    """Return a dedicated, collision-free CDP port for this profile folder."""
    if meta_all is None:
        meta_all = load_meta()
    existing = (meta_all.get(folder) or {}).get("cdpPort")
    if isinstance(existing, int) and 9222 <= existing < 9400:
        return existing
    used_ports = {
        m.get("cdpPort")
        for k, m in meta_all.items()
        if k != folder and isinstance(m, dict) and isinstance(m.get("cdpPort"), int)
    }
    for port in range(CDP_DEFAULT_PORT, CDP_DEFAULT_PORT + 60):
        if port in used_ports:
            continue
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.15):
                continue
        except OSError:
            return port
    return CDP_DEFAULT_PORT


def launch_chrome_profile(folder: str) -> tuple[bool, str]:
    if not Path(CHROME_BIN).exists():
        return False, f"Google Chrome not found at {CHROME_BIN}"
    if not is_valid_folder(folder) or not (SYSTEM_CHROME_DIR / folder).is_dir():
        return False, "Chrome profile not found"

    profile_root = ensure_cdp_profile_link(folder)
    meta_all = load_meta()
    cdp_port = pick_cdp_port_for_profile(folder, meta_all)

    m = meta_all.get(folder, {})
    m["cdpPort"] = cdp_port
    cmd = [
        CHROME_BIN,
        f"--user-data-dir={profile_root}",
        f"--profile-directory={folder}",
        f"--remote-debugging-port={cdp_port}",
    ]

    proxy = (m.get("proxy") or "").strip()
    if proxy:
        cmd.append(f"--proxy-server={proxy}")

    ext_paths = resolve_profile_extension_paths(m)
    if ext_paths:
        cmd.append(f"--load-extension={','.join(ext_paths)}")

    start_url = (m.get("startUrl") or "https://mail.google.com").strip()
    if start_url:
        cmd.append(start_url)

    for store_url in resolve_profile_store_urls(folder, m):
        cmd.append(store_url)

    subprocess.Popen(
        cmd,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )

    m["lastLaunched"] = datetime.now(timezone.utc).isoformat()
    meta_all[folder] = m
    save_meta(meta_all)
    return True, "Launched"


def _read_active_port_file(active_port_file: Path) -> tuple[int | None, str | None, str]:
    if active_port_file.is_file():
        try:
            lines = [ln.strip() for ln in active_port_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
            if lines and lines[0].isdigit():
                port = int(lines[0])
                ws_path = lines[1] if len(lines) > 1 else None
                with socket.create_connection(("127.0.0.1", port), timeout=0.6):
                    return port, ws_path, "active_port"
        except Exception:
            pass
    return None, None, "none"


def _probe_cdp_port(port: int) -> tuple[str | None, str | None]:
    try:
        req = urllib.request.Request(f"http://127.0.0.1:{port}/json/version")
        with urllib.request.urlopen(req, timeout=0.45) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            ws_url = data.get("webSocketDebuggerUrl", "")
            return (urlparse(ws_url).path if ws_url else None), "port"
    except Exception:
        return None, None


def discover_cdp_endpoints(profile: str | None = None) -> list[tuple[str | None, int, str | None, str]]:
    """Return list of (profile_folder, port, browser_ws_path, mode) for active Chrome CDP endpoints."""
    found: list[tuple[str | None, int, str | None, str]] = []
    seen_ports: set[int] = set()
    meta_all = load_meta()

    if profile and is_valid_folder(profile):
        port, ws_path, mode = _read_active_port_file(CDP_ROOT_DIR / profile / "DevToolsActivePort")
        if port:
            return [(profile, port, ws_path, mode)]
        meta_port = (meta_all.get(profile) or {}).get("cdpPort")
        if isinstance(meta_port, int):
            ws_path, mode = _probe_cdp_port(meta_port)
            if mode:
                return [(profile, meta_port, ws_path, mode)]
        return []

    # Check known profiles from meta.json and CDP_ROOT_DIR
    candidate_profiles: list[str] = []
    for k, m in meta_all.items():
        if isinstance(m, dict) and isinstance(m.get("cdpPort"), int):
            candidate_profiles.append(k)
    if CDP_ROOT_DIR.is_dir():
        for entry in sorted(CDP_ROOT_DIR.iterdir(), key=lambda p: p.name):
            if entry.is_dir() and entry.name not in candidate_profiles:
                candidate_profiles.append(entry.name)

    for prof in candidate_profiles:
        port, ws_path, mode = _read_active_port_file(CDP_ROOT_DIR / prof / "DevToolsActivePort")
        if not port:
            meta_port = (meta_all.get(prof) or {}).get("cdpPort")
            if isinstance(meta_port, int):
                ws_path, mode = _probe_cdp_port(meta_port)
                if mode:
                    port = meta_port
        if port and port not in seen_ports:
            seen_ports.add(port)
            found.append((prof, port, ws_path, mode))

    for base_dir in (CDP_USER_DATA_DIR, SYSTEM_CHROME_DIR):
        port, ws_path, mode = _read_active_port_file(base_dir / "DevToolsActivePort")
        if port and port not in seen_ports:
            seen_ports.add(port)
            found.append((None, port, ws_path, mode))

    if not found:
        for port in range(CDP_DEFAULT_PORT, CDP_DEFAULT_PORT + 6):
            ws_path, mode = _probe_cdp_port(port)
            if mode:
                found.append((None, port, ws_path, mode))

    return found


def discover_cdp_endpoint(profile: str | None = None) -> tuple[int | None, str | None, str]:
    endpoints = discover_cdp_endpoints(profile)
    if endpoints:
        _, port, ws_path, mode = endpoints[0]
        return port, ws_path, mode
    return None, None, "none"


def list_cdp_targets(profile: str | None = None) -> dict:
    endpoints = discover_cdp_endpoints(profile)
    if not endpoints:
        return {"connected": False, "port": None, "mode": "none", "targets": [], "endpoints": []}

    targets = []
    for prof_name, port, ws_path, _mode in endpoints:
        ep_targets = []
        try:
            req = urllib.request.Request(f"http://127.0.0.1:{port}/json/list")
            with urllib.request.urlopen(req, timeout=1.2) as resp:
                raw_list = json.loads(resp.read().decode("utf-8"))
                for item in raw_list:
                    if item.get("type") == "page":
                        ep_targets.append(
                            {
                                "id": item.get("id", ""),
                                "title": item.get("title") or "Untitled",
                                "url": item.get("url") or "",
                                "port": port,
                                "profile": prof_name,
                            }
                        )
        except Exception:
            pass

        if not ep_targets and ws_path:
            try:
                sock = cdp_ws_connect("127.0.0.1", port, ws_path)
                try:
                    ws_send_frame(sock, 0x1, json.dumps({"id": 1, "method": "Target.getTargets"}).encode("utf-8"), mask=True)
                    _, _, payload = ws_recv_frame(sock)
                    msg = json.loads(payload.decode("utf-8"))
                    for t in msg.get("result", {}).get("targetInfos", []):
                        if t.get("type") == "page":
                            ep_targets.append(
                                {
                                    "id": t.get("targetId", ""),
                                    "title": t.get("title") or "Untitled",
                                    "url": t.get("url") or "",
                                    "port": port,
                                    "profile": prof_name,
                                }
                            )
                finally:
                    sock.close()
            except Exception:
                pass

        targets.extend(ep_targets)

    return {
        "connected": True,
        "port": endpoints[0][1],
        "mode": endpoints[0][3],
        "targets": targets,
        "endpoints": [{"profile": prof_name, "port": port, "mode": _mode} for prof_name, port, _, _mode in endpoints],
    }


def create_cdp_tab(url: str = "about:blank", profile: str | None = None, port: int | None = None) -> tuple[bool, dict]:
    if not port:
        port, _, _ = discover_cdp_endpoint(profile)
    if not port:
        return False, {"error": "Chrome remote debugging is not active"}
    try:
        req = urllib.request.Request(f"http://127.0.0.1:{port}/json/new?{url}", method="PUT")
        with urllib.request.urlopen(req, timeout=2.0) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            return True, {"id": data.get("id", ""), "title": data.get("title") or "New Tab", "url": data.get("url") or url, "port": port, "profile": profile}
    except Exception as exc:
        ws_path, _ = _probe_cdp_port(port)
        if ws_path:
            try:
                sock = cdp_ws_connect("127.0.0.1", port, ws_path)
                try:
                    ws_send_frame(
                        sock,
                        0x1,
                        json.dumps({"id": 1, "method": "Target.createTarget", "params": {"url": url}}).encode("utf-8"),
                        mask=True,
                    )
                    _, _, payload = ws_recv_frame(sock)
                    msg = json.loads(payload.decode("utf-8"))
                    target_id = (msg.get("result") or {}).get("targetId")
                    if target_id:
                        return True, {"id": target_id, "title": "New Tab", "url": url, "port": port, "profile": profile}
                finally:
                    sock.close()
            except Exception:
                pass
        return False, {"error": str(exc)}


def open_cdp_inspect_page() -> tuple[bool, str]:
    if not Path(CHROME_BIN).exists():
        return False, f"Google Chrome not found at {CHROME_BIN}"
    subprocess.Popen(
        [CHROME_BIN, f"--user-data-dir={SYSTEM_CHROME_DIR}", "chrome://inspect/#remote-debugging"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    return True, "Opened chrome://inspect/#remote-debugging"


def _recv_exact(sock: socket.socket, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise ConnectionError("Socket closed")
        buf.extend(chunk)
    return bytes(buf)


def ws_recv_frame(sock: socket.socket) -> tuple[bool, int, bytes]:
    header = _recv_exact(sock, 2)
    b1, b2 = header[0], header[1]
    fin = bool(b1 & 0x80)
    opcode = b1 & 0x0F
    masked = bool(b2 & 0x80)
    length = b2 & 0x7F
    if length == 126:
        length = struct.unpack("!H", _recv_exact(sock, 2))[0]
    elif length == 127:
        length = struct.unpack("!Q", _recv_exact(sock, 8))[0]
    mask_key = _recv_exact(sock, 4) if masked else b""
    payload = _recv_exact(sock, length) if length > 0 else b""
    if masked and payload:
        payload = bytes(b ^ mask_key[i % 4] for i, b in enumerate(payload))
    return fin, opcode, payload


def ws_send_frame(sock: socket.socket, opcode: int, payload: bytes, *, fin: bool = True, mask: bool = False) -> None:
    b1 = (0x80 if fin else 0x00) | (opcode & 0x0F)
    length = len(payload)
    mask_bit = 0x80 if mask else 0x00
    header = bytearray([b1])
    if length < 126:
        header.append(mask_bit | length)
    elif length < 65536:
        header.append(mask_bit | 126)
        header.extend(struct.pack("!H", length))
    else:
        header.append(mask_bit | 127)
        header.extend(struct.pack("!Q", length))
    if mask:
        key = os.urandom(4)
        header.extend(key)
        masked_payload = bytes(b ^ key[i % 4] for i, b in enumerate(payload))
        sock.sendall(bytes(header) + masked_payload)
    else:
        sock.sendall(bytes(header) + payload)


def cdp_ws_connect(host: str, port: int, ws_path: str) -> socket.socket:
    sock = socket.create_connection((host, port), timeout=5.0)
    sock.settimeout(None)
    sec_key = base64.b64encode(os.urandom(16)).decode("ascii")
    req = (
        f"GET {ws_path} HTTP/1.1\r\n"
        f"Host: {host}:{port}\r\n"
        "Upgrade: websocket\r\n"
        "Connection: Upgrade\r\n"
        f"Sec-WebSocket-Key: {sec_key}\r\n"
        "Sec-WebSocket-Version: 13\r\n\r\n"
    )
    sock.sendall(req.encode("ascii"))
    buf = b""
    while b"\r\n\r\n" not in buf:
        chunk = sock.recv(4096)
        if not chunk:
            sock.close()
            raise ConnectionError("CDP WebSocket handshake failed")
        buf += chunk
    status_line = buf.split(b"\r\n", 1)[0]
    if b"101" not in status_line:
        sock.close()
        raise ConnectionError(f"CDP WebSocket rejected: {status_line.decode('latin1', errors='replace')}")
    return sock


class DashboardHandler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args) -> None:
        pass

    def parse_request(self) -> bool:
        """Only serve this dashboard: blocks DNS rebinding and requests from other websites."""
        if not super().parse_request():
            return False
        port = self.server.server_address[1]
        hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
        origin = self.headers.get("Origin")
        if self.headers.get("Host") not in hosts or (origin and origin not in {f"http://{h}" for h in hosts}):
            self.send_error(403, "Forbidden")
            return False
        return True

    def _export_cookies(self, folder: str) -> None:
        # A custom header can't be sent cross-site without a CORS preflight, which we never allow.
        if self.headers.get("X-Dashboard") != "1":
            self._send_json(403, {"error": "Forbidden"})
            return
        profile_dir = SYSTEM_CHROME_DIR / folder
        if not is_valid_folder(folder) or not profile_dir.is_dir():
            self._send_json(404, {"error": "Profile not found"})
            return
        try:
            data = export_cookies(profile_dir)
            copy_to_clipboard(json.dumps(data))
        except CookieExportError as exc:
            self._send_json(400, {"error": str(exc)})
            return
        # The cookies go straight to the clipboard; the page only gets the counts.
        self._send_json(200, {"count": len(data["cookies"]), "failed": data["failed"]})

    def _send_json(self, status: int, payload: dict | list) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_json(self) -> dict:
        length = int(self.headers.get("Content-Length", "0"))
        if length == 0:
            return {}
        return json.loads(self.rfile.read(length).decode("utf-8"))

    def _handle_cdp_ws(self, parsed) -> None:
        if self.headers.get("Upgrade", "").lower() != "websocket":
            self._send_json(400, {"error": "WebSocket upgrade required"})
            return
        ws_key = self.headers.get("Sec-WebSocket-Key", "").strip()
        if not ws_key:
            self._send_json(400, {"error": "Missing Sec-WebSocket-Key"})
            return

        qs = parse_qs(parsed.query)
        target_id = (qs.get("targetId") or [""])[0].strip()
        if not target_id or not re.fullmatch(r"[A-Za-z0-9_-]+", target_id):
            self._send_json(400, {"error": "Invalid targetId"})
            return

        port_str = (qs.get("port") or [""])[0].strip()
        profile = (qs.get("profile") or [""])[0].strip() or None
        port = int(port_str) if port_str.isdigit() else None
        if not port:
            port, _, _ = discover_cdp_endpoint(profile)
        if not port:
            self._send_json(503, {"error": "Chrome CDP endpoint not found"})
            return

        try:
            chrome_sock = cdp_ws_connect("127.0.0.1", port, f"/devtools/page/{target_id}")
        except Exception as exc:
            self._send_json(502, {"error": f"Failed to connect to Chrome target: {exc}"})
            return

        accept = base64.b64encode(
            hashlib.sha1((ws_key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode("ascii")).digest()
        ).decode("ascii")

        handshake = (
            "HTTP/1.1 101 Switching Protocols\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Accept: {accept}\r\n\r\n"
        ).encode("ascii")
        self.wfile.write(handshake)
        self.wfile.flush()
        self.close_connection = True

        client_sock = self.connection
        client_lock = threading.Lock()
        chrome_lock = threading.Lock()
        stop_event = threading.Event()

        def relay(src: socket.socket, dst: socket.socket, dst_lock: threading.Lock, *, mask_out: bool) -> None:
            try:
                while not stop_event.is_set():
                    fin, opcode, payload = ws_recv_frame(src)
                    if opcode == 0x8:  # Close
                        break
                    if opcode == 0x9:  # Ping -> reply Pong on src
                        src_lock = chrome_lock if mask_out else client_lock
                        with src_lock:
                            ws_send_frame(src, 0xA, payload, mask=not mask_out)
                        continue
                    if opcode == 0xA:  # Pong
                        continue
                    with dst_lock:
                        ws_send_frame(dst, opcode, payload, fin=fin, mask=mask_out)
            except Exception:
                pass
            finally:
                stop_event.set()
                for s in (client_sock, chrome_sock):
                    try:
                        s.shutdown(socket.SHUT_RDWR)
                    except Exception:
                        pass

        t = threading.Thread(target=relay, args=(chrome_sock, client_sock, client_lock), kwargs={"mask_out": False}, daemon=True)
        t.start()
        relay(client_sock, chrome_sock, chrome_lock, mask_out=True)
        t.join(timeout=1.0)
        try:
            chrome_sock.close()
        except Exception:
            pass

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path

        if path == "/api/version":
            self._send_json(200, {"version": SERVER_VERSION})
            return

        if path == "/api/status":
            self._send_json(200, get_chrome_runtime_status())
            return

        if path == "/api/cdp/targets":
            qs = parse_qs(parsed.query)
            profile = (qs.get("profile") or [""])[0].strip() or None
            self._send_json(200, list_cdp_targets(profile))
            return

        if path == "/api/cdp/ws":
            self._handle_cdp_ws(parsed)
            return

        if path == "/api/extensions":
            exts = load_extensions()
            for e in exts:
                if e.get("type") == "store":
                    e["exists"] = True
                else:
                    p = Path(e.get("path") or "")
                    e["exists"] = (p / "manifest.json").is_file()
            self._send_json(200, exts)
            return

        if path == "/api/profiles":
            data = list_chrome_profiles()
            if data["error"]:
                self._send_json(500, {"error": data["error"]})
            else:
                self._send_json(200, data["profiles"])
            return

        if path.startswith("/api/profiles/") and path.endswith("/avatar"):
            folder = unquote(path.split("/")[3])
            if not is_valid_folder(folder):
                self._send_json(400, {"error": "Invalid profile"})
                return
            folder_path = SYSTEM_CHROME_DIR / folder
            if not folder_path.is_dir():
                self._send_json(404, {"error": "Profile not found"})
                return
            ls = read_local_state()
            info = (ls.get("profile", {}).get("info_cache", {}) or {}).get(folder, {})
            avatar_path = get_avatar_file(folder_path, info)
            if not avatar_path:
                self._send_json(404, {"error": "Avatar not found"})
                return
            data = avatar_path.read_bytes()
            ctype = "image/jpeg" if avatar_path.suffix.lower() in (".jpg", ".jpeg") else "image/png"
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "max-age=300")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return

        if path.startswith("/api/profiles/") and path.endswith("/backup"):
            folder = unquote(path.split("/")[3])
            if not is_valid_folder(folder):
                self._send_json(400, {"error": "Invalid profile"})
                return
            profile_dir = SYSTEM_CHROME_DIR / folder
            if not profile_dir.is_dir():
                self._send_json(404, {"error": "Profile not found"})
                return

            safe_name = "".join(c if c.isalnum() or c in "-_" else "_" for c in folder)
            zip_path = BACKUPS_DIR / f"{safe_name}.zip"
            with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
                for root, _, files in os.walk(profile_dir):
                    if any(skip in root for skip in SKIP_CACHE_DIRS):
                        continue
                    for file in files:
                        fp = Path(root) / file
                        try:
                            zf.write(fp, fp.relative_to(profile_dir))
                        except OSError:
                            pass

            data = zip_path.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "application/zip")
            self.send_header("Content-Disposition", f'attachment; filename="{zip_path.name}"')
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return

        if path == "/" or path == "/index.html":
            index_file = BASE_DIR / "index.html"
            if index_file.exists():
                content = index_file.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(content)))
                self.end_headers()
                self.wfile.write(content)
                return

        if path == "/styles.css":
            css_file = BASE_DIR / "styles.css"
            if css_file.exists():
                content = css_file.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "text/css; charset=utf-8")
                self.send_header("Content-Length", str(len(content)))
                self.end_headers()
                self.wfile.write(content)
                return

        self._send_json(404, {"error": "Not found"})

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path

        if path == "/api/chrome/close-all":
            ok, result = close_all_chrome()
            self._send_json(200 if ok else 500, result)
            return

        if path == "/api/cdp/open-inspect":
            ok, msg = open_cdp_inspect_page()
            self._send_json(200 if ok else 400, {"message": msg} if ok else {"error": msg})
            return

        if path == "/api/cdp/new-tab":
            body = self._read_json()
            url = (body.get("url") or "about:blank").strip() or "about:blank"
            profile = (body.get("profile") or "").strip() or None
            port = body.get("port") if isinstance(body.get("port"), int) else None
            ok, result = create_cdp_tab(url, profile=profile, port=port)
            self._send_json(200 if ok else 400, result)
            return

        if path == "/api/extensions/pick-folder":
            ok, result = pick_extension_folder()
            if ok:
                self._send_json(200, {"path": result})
            else:
                self._send_json(400, {"error": result})
            return

        if path == "/api/extensions":
            body = self._read_json()
            ok, result = add_custom_extension(body)
            if ok:
                self._send_json(201, result)
            else:
                self._send_json(400, {"error": result})
            return

        if path == "/api/profiles":
            body = self._read_json()
            ok, result = create_chrome_profile(body)
            if ok:
                self._send_json(201, result)
            else:
                self._send_json(400, {"error": result})
            return

        parts = path.strip("/").split("/")
        if len(parts) == 4 and parts[0] == "api" and parts[1] == "profiles" and parts[3] == "export-cookies":
            self._export_cookies(unquote(parts[2]))
            return

        if len(parts) == 4 and parts[0] == "api" and parts[1] == "profiles" and parts[3] == "launch":
            folder = unquote(parts[2])
            ok, msg = launch_chrome_profile(folder)
            if ok:
                self._send_json(200, {"message": msg})
            else:
                self._send_json(400, {"error": msg})
            return

        if len(parts) == 4 and parts[0] == "api" and parts[1] == "profiles" and parts[3] == "close":
            folder = unquote(parts[2])
            ok, status_code, payload = close_chrome_profile(folder)
            self._send_json(status_code, payload)
            return

        if len(parts) == 4 and parts[0] == "api" and parts[1] == "profiles" and parts[3] == "clear-cache":
            folder = unquote(parts[2])
            ok, status_code, payload = clear_profile_cache(folder)
            self._send_json(status_code, payload)
            return

        self._send_json(404, {"error": "Not found"})

    def do_PUT(self) -> None:
        parsed = urlparse(self.path)
        parts = parsed.path.strip("/").split("/")
        if len(parts) == 3 and parts[0] == "api" and parts[1] == "extensions":
            ext_id = unquote(parts[2])
            body = self._read_json()
            ok, result = update_custom_extension(ext_id, body)
            if ok:
                self._send_json(200, result)
            else:
                self._send_json(404, {"error": result})
            return

        if len(parts) == 3 and parts[0] == "api" and parts[1] == "profiles":
            folder = unquote(parts[2])
            body = self._read_json()
            ok, result = update_chrome_profile(folder, body)
            if ok:
                self._send_json(200, result)
            else:
                self._send_json(404, {"error": result})
            return

        self._send_json(404, {"error": "Not found"})

    def do_DELETE(self) -> None:
        parsed = urlparse(self.path)
        parts = parsed.path.strip("/").split("/")
        if len(parts) == 3 and parts[0] == "api" and parts[1] == "extensions":
            ext_id = unquote(parts[2])
            ok, msg = delete_custom_extension(ext_id)
            if ok:
                self._send_json(200, {"message": msg})
            else:
                self._send_json(404, {"error": msg})
            return

        if len(parts) == 3 and parts[0] == "api" and parts[1] == "profiles":
            folder = unquote(parts[2])
            ok, msg = delete_chrome_profile(folder)
            if ok:
                self._send_json(200, {"message": msg})
            else:
                self._send_json(400, {"error": msg})
            return

        self._send_json(404, {"error": "Not found"})


def main() -> None:
    ensure_dirs()
    server = ThreadingHTTPServer(("127.0.0.1", PORT), DashboardHandler)
    print(f"Chrome Profile Manager running at http://127.0.0.1:{PORT}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down...")
        server.server_close()


if __name__ == "__main__":
    main()
