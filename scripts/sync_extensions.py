#!/usr/bin/env python3
"""Sync VMH extension store mirror from official Keiyoushi 1.6 (Mihon) catalog.

Generates:
- index.min.json / index.json (Mihon NetworkExtensionStore v1.6 format)
- index.html (landing page for https://vmh-extensions.pages.dev/)
- manifest.json (tracks downloaded versionCode/URLs for incremental syncs)
- apk/<packageName>.apk & icon/<packageName>.png
- Optional --deploy-dir containing only the static Cloudflare Pages assets
"""

from __future__ import annotations

import argparse
import concurrent.futures
import datetime as dt
import html
import json
import os
import re
import shutil
import sys
import time
import urllib.error
import urllib.request
import zipfile
from pathlib import Path
from typing import Any

JSDELIVR_GH_RE = re.compile(r"^https://cdn\.jsdelivr\.net/gh/([^/]+)/([^/@]+)@([^/]+)/(.+)$")


def normalize_icon_url(url: str) -> str:
    m = JSDELIVR_GH_RE.match(url.strip())
    if m:
        owner, repo, ref, path = m.groups()
        return f"https://raw.githubusercontent.com/{owner}/{repo}/{ref}/{path}"
    return url.strip()

UPSTREAM_INDEX_URL = "https://raw.githubusercontent.com/keiyoushi/extensions/repo/index.json"
STORE_BASE_URL = "https://vmh-extensions.pages.dev"
STORE_NAME = "VMH"
STORE_BADGE_LABEL = "VMH"
KEIYOUSHI_SIGNING_KEY = "9add655a78e96c4ec7a53ef89dccb557cb5d767489fac5e785d671a5a75d4da2"
MAX_APK_BYTES = 24 * 1024 * 1024  # Safely below Cloudflare Pages' 25 MiB per-file limit
USER_AGENT = "VMH-Extension-Sync/1.0 (+https://github.com/vmh-app/vmh)"
MAX_WORKERS = 20
TIMEOUT_SEC = 30
MAX_RETRIES = 3


def fetch_bytes(url: str, timeout: int = TIMEOUT_SEC) -> bytes:
    last_err: Exception | None = None
    for attempt in range(1, MAX_RETRIES + 1):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read()
        except Exception as err:
            last_err = err
            if attempt < MAX_RETRIES:
                time.sleep(0.8 * (2 ** (attempt - 1)))
    assert last_err is not None
    raise last_err


def download_file(url: str, dest: Path, is_apk: bool = False) -> int:
    data = fetch_bytes(url)
    if is_apk and len(data) > MAX_APK_BYTES:
        raise ValueError(f"APK exceeds {MAX_APK_BYTES} bytes ({len(data)} bytes)")
    tmp = dest.with_suffix(dest.suffix + ".tmp")
    tmp.write_bytes(data)
    if is_apk and not zipfile.is_zipfile(tmp):
        tmp.unlink(missing_ok=True)
        raise ValueError("Downloaded APK is not a valid ZIP archive")
    tmp.replace(dest)
    return len(data)


def load_manifest(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {"extensions": {}}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("extensions"), dict):
            return data
    except Exception as exc:
        print(f"[warn] Could not read manifest {path}: {exc}", file=sys.stderr)
    return {"extensions": {}}


def sync_one(
    ext: dict[str, Any],
    prev_entry: dict[str, Any] | None,
    apk_dir: Path,
    icon_dir: Path,
) -> tuple[str, dict[str, Any] | None, dict[str, Any] | None, str]:
    pkg = str(ext["packageName"]).strip()
    version_code = int(ext["versionCode"])
    version_name = str(ext["versionName"])
    res = ext.get("resources") or {}
    apk_url = str(res.get("apkUrl") or "").strip()
    icon_url = normalize_icon_url(str(res.get("iconUrl") or ""))

    if not apk_url:
        return pkg, None, None, "skip:missing-apk-url"

    apk_path = apk_dir / f"{pkg}.apk"
    icon_path = icon_dir / f"{pkg}.png"

    apk_reused = (
        prev_entry is not None
        and int(prev_entry.get("versionCode", -1)) == version_code
        and prev_entry.get("apkUrl") == apk_url
        and apk_path.exists()
        and apk_path.stat().st_size <= MAX_APK_BYTES
        and zipfile.is_zipfile(apk_path)
    )
    status = "reused"
    try:
        if not apk_reused:
            download_file(apk_url, apk_path, is_apk=True)
            status = "updated"
    except Exception as exc:
        apk_path.unlink(missing_ok=True)
        return pkg, None, None, f"error:apk:{exc}"

    icon_reused = (
        prev_entry is not None
        and prev_entry.get("iconUrl") == icon_url
        and icon_path.exists()
        and icon_path.stat().st_size > 0
    )
    has_icon = icon_path.exists() and icon_path.stat().st_size > 0
    if icon_url and not icon_reused:
        try:
            download_file(icon_url, icon_path, is_apk=False)
            has_icon = True
        except Exception as exc:
            print(f"[warn] Icon download failed for {pkg}: {exc}", file=sys.stderr)

    sources_out: list[dict[str, Any]] = []
    for s in ext.get("sources") or []:
        src_obj: dict[str, Any] = {
            "id": int(s["id"]),
            "name": str(s["name"]),
            "language": str(s["language"]),
            "homeUrl": str(s.get("homeUrl") or ""),
        }
        mirrors = s.get("mirrorUrls")
        if isinstance(mirrors, list) and mirrors:
            src_obj["mirrorUrls"] = [str(m) for m in mirrors]
        if s.get("message"):
            src_obj["message"] = str(s["message"])
        sources_out.append(src_obj)

    out_ext: dict[str, Any] = {
        "name": str(ext["name"]),
        "packageName": pkg,
        "resources": {
            "apkUrl": f"{STORE_BASE_URL}/apk/{pkg}.apk",
            "iconUrl": f"{STORE_BASE_URL}/icon/{pkg}.png" if has_icon else icon_url,
        },
        "extensionLib": str(ext.get("extensionLib", "1.6")),
        "versionCode": version_code,
        "versionName": version_name,
        "contentWarning": str(ext.get("contentWarning", "CONTENT_WARNING_SAFE")),
        "sources": sources_out,
    }

    manifest_entry = {
        "versionCode": version_code,
        "versionName": version_name,
        "apkUrl": apk_url,
        "iconUrl": icon_url,
    }
    return pkg, out_ext, manifest_entry, status


def render_landing_html(total: int, updated_at: str, lang_count: int) -> str:
    safe_date = html.escape(updated_at)
    index_url = f"{STORE_BASE_URL}/index.min.json"
    return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>VMH Extensions Store</title>
  <style>
    :root {{
      --bg: #070b14;
      --card: #0f172a;
      --border: rgba(138, 180, 255, 0.25);
      --accent: #8ab4ff;
      --text: #f1f5ff;
      --muted: #9aa7c2;
    }}
    * {{ box-sizing: border-box; }}
    body {{
      margin: 0;
      min-height: 100vh;
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
      background: radial-gradient(circle at top, #0b1f3a 0%, var(--bg) 55%);
      color: var(--text);
      display: flex;
      align-items: center;
      justify-content: center;
      padding: 24px;
    }}
    .card {{
      width: 100%;
      max-width: 640px;
      background: var(--card);
      border: 1px solid var(--border);
      border-radius: 20px;
      padding: 32px;
      box-shadow: 0 24px 60px rgba(0, 0, 0, 0.45);
    }}
    .eyebrow {{
      display: inline-flex;
      align-items: center;
      gap: 8px;
      font-size: 12px;
      font-weight: 700;
      letter-spacing: 0.14em;
      text-transform: uppercase;
      color: var(--accent);
      margin-bottom: 10px;
    }}
    .eyebrow::before {{
      content: "";
      width: 4px;
      height: 14px;
      border-radius: 2px;
      background: var(--accent);
    }}
    h1 {{
      margin: 0 0 10px;
      font-size: 28px;
      letter-spacing: -0.02em;
    }}
    p {{
      margin: 0 0 20px;
      color: var(--muted);
      line-height: 1.55;
    }}
    .stats {{
      display: grid;
      grid-template-columns: repeat(3, minmax(0, 1fr));
      gap: 12px;
      margin-bottom: 22px;
    }}
    .stat {{
      background: rgba(138, 180, 255, 0.06);
      border: 1px solid var(--border);
      border-radius: 12px;
      padding: 12px 14px;
    }}
    .stat .label {{ font-size: 11px; color: var(--muted); text-transform: uppercase; letter-spacing: 0.08em; }}
    .stat .value {{ font-size: 18px; font-weight: 700; margin-top: 4px; }}
    .url-box {{
      display: flex;
      gap: 8px;
      align-items: center;
      background: #070d1b;
      border: 1px solid var(--border);
      border-radius: 12px;
      padding: 10px 12px;
      margin-bottom: 18px;
    }}
    .url-box code {{
      flex: 1;
      font-size: 13px;
      color: var(--accent);
      overflow-wrap: anywhere;
    }}
    button {{
      border: 0;
      border-radius: 8px;
      padding: 8px 14px;
      font-weight: 600;
      background: var(--accent);
      color: #06214f;
      cursor: pointer;
    }}
    .meta {{
      font-size: 12px;
      color: var(--muted);
      line-height: 1.6;
    }}
    .meta code {{ color: var(--text); overflow-wrap: anywhere; }}
    a {{ color: var(--accent); text-decoration: none; }}
    a:hover {{ text-decoration: underline; }}
    @media (max-width: 520px) {{
      .stats {{ grid-template-columns: 1fr; }}
      .url-box {{ flex-direction: column; align-items: stretch; }}
    }}
  </style>
</head>
<body>
  <main class="card">
    <div class="eyebrow">VMH · Extension Store</div>
    <h1>VMH Extensions Mirror</h1>
    <p>Mirror of the official Keiyoushi (Mihon 1.6) extension catalog, preserving the original trusted signing key for instant compatibility with VMH.</p>
    <section class="stats">
      <div class="stat">
        <div class="label">Extensions</div>
        <div class="value">{total:,}</div>
      </div>
      <div class="stat">
        <div class="label">Languages</div>
        <div class="value">{lang_count}</div>
      </div>
      <div class="stat">
        <div class="label">Last Sync (UTC)</div>
        <div class="value" style="font-size:13px">{safe_date}</div>
      </div>
    </section>
    <div class="url-box">
      <code id="repoUrl">{index_url}</code>
      <button type="button" onclick="navigator.clipboard.writeText(document.getElementById('repoUrl').textContent); this.textContent='Copied';">Copy URL</button>
    </div>
    <div class="meta">
      <div><strong>Signing key (SHA-256):</strong> <code>{KEIYOUSHI_SIGNING_KEY}</code></div>
      <div><strong>App repository:</strong> <a href="https://github.com/vmh-app/vmh">github.com/vmh-app/vmh</a></div>
    </div>
  </main>
</body>
</html>
"""


def main() -> int:
    parser = argparse.ArgumentParser(description="Sync VMH extension store mirror from Keiyoushi.")
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parent.parent, help="Repo root directory")
    parser.add_argument("--deploy-dir", type=Path, default=None, help="Output directory for Cloudflare Pages deploy")
    parser.add_argument("--workers", type=int, default=MAX_WORKERS, help="Concurrent download workers")
    parser.add_argument("--no-repo-binaries", action="store_true", help="Accepted for CI parity (binaries stay untracked in CI)")
    args = parser.parse_args()

    root: Path = args.root.resolve()
    apk_dir = root / "apk"
    icon_dir = root / "icon"
    apk_dir.mkdir(parents=True, exist_ok=True)
    icon_dir.mkdir(parents=True, exist_ok=True)

    manifest_path = root / "manifest.json"
    prev_manifest = load_manifest(manifest_path)
    prev_exts: dict[str, Any] = prev_manifest.get("extensions", {})
    # Force full refresh if signing key changed (e.g. migrating from old 6704a01d key to Keiyoushi 9add655a)
    if prev_manifest.get("signingKey") != KEIYOUSHI_SIGNING_KEY:
        print("[info] Signing key changed or missing manifest — performing full fresh download of all APKs.")
        prev_exts = {}

    print(f"[info] Fetching upstream index: {UPSTREAM_INDEX_URL}")
    upstream = json.loads(fetch_bytes(UPSTREAM_INDEX_URL, timeout=60).decode("utf-8"))
    upstream_exts: list[dict[str, Any]] = upstream["extensionList"]["extensions"]
    print(f"[info] Upstream extensions found: {len(upstream_exts)}")

    synced_exts: list[dict[str, Any]] = []
    new_manifest_exts: dict[str, Any] = {}
    stats = {"updated": 0, "reused": 0, "errors": 0, "skipped": 0}
    errors: list[tuple[str, str]] = []

    with concurrent.futures.ThreadPoolExecutor(max_workers=args.workers) as pool:
        futures = [
            pool.submit(sync_one, ext, prev_exts.get(str(ext["packageName"]).strip()), apk_dir, icon_dir)
            for ext in upstream_exts
        ]
        done_count = 0
        total_upstream = len(futures)
        for fut in concurrent.futures.as_completed(futures):
            done_count += 1
            pkg, out_ext, man_entry, status = fut.result()
            if out_ext is not None and man_entry is not None:
                synced_exts.append(out_ext)
                new_manifest_exts[pkg] = man_entry
                if status == "reused":
                    stats["reused"] += 1
                else:
                    stats["updated"] += 1
            elif status.startswith("skip:"):
                stats["skipped"] += 1
                errors.append((pkg, status))
            else:
                stats["errors"] += 1
                errors.append((pkg, status))
            if done_count % 200 == 0 or done_count == total_upstream:
                print(
                    f"[progress] {done_count}/{total_upstream} "
                    f"(updated={stats['updated']} reused={stats['reused']} errors={stats['errors']})",
                    flush=True,
                )

    synced_exts.sort(key=lambda e: (e["name"].lower(), e["packageName"]))
    valid_pkgs = {e["packageName"] for e in synced_exts}

    # Remove stale APKs and icons no longer in upstream
    removed_apks = 0
    for f in apk_dir.glob("*.apk"):
        if f.stem not in valid_pkgs:
            f.unlink(missing_ok=True)
            removed_apks += 1
    removed_icons = 0
    for f in icon_dir.glob("*.png"):
        if f.stem not in valid_pkgs:
            f.unlink(missing_ok=True)
            removed_icons += 1

    langs = {s["language"] for e in synced_exts for s in e["sources"] if s.get("language")}
    updated_at = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M UTC")

    store_payload: dict[str, Any] = {
        "name": STORE_NAME,
        "badgeLabel": STORE_BADGE_LABEL,
        "signingKey": KEIYOUSHI_SIGNING_KEY,
        "contact": {
            "website": STORE_BASE_URL,
            "discord": None,
        },
        "extensionList": {
            "extensions": synced_exts,
        },
        "extensionListUrl": None,
    }

    (root / "index.min.json").write_text(
        json.dumps(store_payload, ensure_ascii=False, separators=(",", ":")),
        encoding="utf-8",
    )
    (root / "index.json").write_text(
        json.dumps(store_payload, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    (root / "index.html").write_text(
        render_landing_html(len(synced_exts), updated_at, len(langs)),
        encoding="utf-8",
    )
    manifest_payload = {
        "updatedAt": updated_at,
        "signingKey": KEIYOUSHI_SIGNING_KEY,
        "total": len(synced_exts),
        "extensions": dict(sorted(new_manifest_exts.items())),
    }
    manifest_path.write_text(
        json.dumps(manifest_payload, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    if args.deploy_dir is not None:
        deploy_dir: Path = args.deploy_dir.resolve()
        if deploy_dir.exists():
            shutil.rmtree(deploy_dir)
        deploy_dir.mkdir(parents=True, exist_ok=True)
        for name in ("index.html", "index.json", "index.min.json"):
            shutil.copy2(root / name, deploy_dir / name)
        shutil.copytree(apk_dir, deploy_dir / "apk")
        shutil.copytree(icon_dir, deploy_dir / "icon")
        print(f"[info] Assembled Cloudflare Pages deploy directory: {deploy_dir}")

    print(
        f"[summary] total={len(synced_exts)} updated={stats['updated']} reused={stats['reused']} "
        f"errors={stats['errors']} skipped={stats['skipped']} "
        f"removed_apks={removed_apks} removed_icons={removed_icons}"
    )
    if errors:
        print("[errors] Sample failures (up to 20):")
        for pkg, msg in errors[:20]:
            print(f"  - {pkg}: {msg}")

    return 0 if stats["errors"] < max(20, int(len(upstream_exts) * 0.05)) else 1


if __name__ == "__main__":
    raise SystemExit(main())
