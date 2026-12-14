"""GitHub Releases updater with SHA-256 verification and atomic Windows restart helper."""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import zipfile
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable
from urllib.parse import unquote

if TYPE_CHECKING:
    import httpx

from . import __version__
from .config import (
    CACHE_UPDATE_CACHE_NAME,
    CACHE_UPDATES_DIR_NAME,
    TEMP_UPDATE_STAGING_PREFIX,
    TEMP_UPDATES_DIR_NAME,
    UPDATE_LOG_NAME,
    get_app_root,
    get_cache_path,
    normalize_github_repo,
)
from .formatting import SpeedTracker
from .io_utils import atomic_write_json
from .models import DownloadCancelledError

APP_VERSION = __version__
DEFAULT_GITHUB_REPO = "Y0Y0XLai/Music-Toolbox"
STARTUP_UPDATE_COOLDOWN_SEC = 1800.0
DEFAULT_UPDATE_CACHE_FILENAME = CACHE_UPDATE_CACHE_NAME

_SEMVER_RE = re.compile(r"^\s*v?(\d+)(?:\.(\d+))?(?:\.(\d+))?(?:-([0-9A-Za-z.-]+))?")
_SHA256_RE = re.compile(r"\b([0-9a-fA-F]{64})\b")
_RELEASE_TAG_PATH_RE = re.compile(r"/releases/tag/([^/?#]+)", re.IGNORECASE)
_CONTENT_RANGE_TOTAL_RE = re.compile(r"/(\d+)\s*$")


@dataclass(slots=True)
class ReleaseInfo:
    """Metadata describing one GitHub Release candidate and its Windows portable asset."""

    version: str
    tag_name: str
    title: str
    body: str
    html_url: str
    asset_name: str
    asset_url: str
    asset_size: int = 0
    sha256_url: str = ""
    published_at: str = ""
    from_fallback: bool = False


def _version_sort_key(raw: str) -> tuple[tuple[int, ...], int, str]:
    m = _SEMVER_RE.match(raw or "")
    if not m:
        return ((0, 0, 0), 0, "")
    nums = tuple(int(g or 0) for g in m.groups()[:3])
    pre = (m.group(4) or "").lower()
    # Stable release (empty prerelease) ranks higher than any prerelease of identical numbers
    return (nums, 1 if not pre else 0, pre)


def is_newer_version(remote: str, current: str = APP_VERSION) -> bool:
    """Return True if `remote` represents a strictly newer semantic version than `current`."""
    return _version_sort_key(remote) > _version_sort_key(current)


def detect_github_repo(app_root: Path) -> str:
    """Detect `owner/repo` from local `.git/config` remote origin when running from a clone."""
    git_cfg = app_root / ".git" / "config"
    if not git_cfg.is_file():
        return ""
    try:
        text = git_cfg.read_text(encoding="utf-8", errors="ignore")
    except Exception:
        return ""
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.lower().startswith("url"):
            _, _, val = stripped.partition("=")
            repo = normalize_github_repo(val)
            if repo:
                return repo
    return ""


def resolve_update_repo(configured_repo: str = "", app_root: Path | None = None) -> str:
    """Resolve effective update repo: user setting -> local git remote -> built-in default repo."""
    explicit = normalize_github_repo(configured_repo)
    if explicit:
        return explicit
    if app_root is not None:
        detected = detect_github_repo(app_root)
        if detected:
            return detected
    return DEFAULT_GITHUB_REPO


def _pick_release_assets(assets: list[dict[str, Any]]) -> tuple[dict[str, Any] | None, str]:
    main_candidates: list[tuple[int, dict[str, Any]]] = []
    sha_assets: dict[str, str] = {}
    fallback_sha = ""

    for asset in assets:
        name = str(asset.get("name") or "")
        url = str(asset.get("browser_download_url") or "")
        if not name or not url:
            continue
        low = name.lower()
        if low.endswith(".sha256") or low.endswith(".sha256.txt"):
            sha_assets[low] = url
            if not fallback_sha:
                fallback_sha = url
            continue
        if low.endswith(".zip"):
            score = 0 if ("win" in low or "portable" in low) else 1
            main_candidates.append((score, asset))
        elif low.endswith(".exe"):
            main_candidates.append((2, asset))

    if not main_candidates:
        return None, ""
    main_candidates.sort(key=lambda pair: pair[0])
    chosen = main_candidates[0][1]
    c_low = str(chosen.get("name") or "").lower()
    sha_url = (
        sha_assets.get(f"{c_low}.sha256")
        or sha_assets.get(f"{c_low}.sha256.txt")
        or fallback_sha
    )
    return chosen, sha_url


def _default_update_cache_path() -> Path:
    return get_cache_path(DEFAULT_UPDATE_CACHE_FILENAME)


def cleanup_stale_update_backups(app_root: Path | None = None) -> int:
    """Remove any leftover `*.__mtb_old` directories from an interrupted in-app update."""
    root = app_root if app_root is not None else get_app_root()
    if not root.is_dir():
        return 0
    removed = 0
    for entry in list(root.glob("*.__mtb_old")):
        try:
            if entry.is_dir():
                shutil.rmtree(entry, ignore_errors=False)
                removed += 1
            elif entry.is_file():
                entry.unlink(missing_ok=True)
                removed += 1
        except OSError:
            pass
    return removed


def _release_to_dict(rel: ReleaseInfo) -> dict[str, Any]:
    return {
        "version": rel.version,
        "tag_name": rel.tag_name,
        "title": rel.title,
        "body": rel.body,
        "html_url": rel.html_url,
        "asset_name": rel.asset_name,
        "asset_url": rel.asset_url,
        "asset_size": int(rel.asset_size or 0),
        "sha256_url": rel.sha256_url,
        "published_at": rel.published_at,
        "from_fallback": bool(rel.from_fallback),
    }


def _release_from_dict(raw: Any) -> ReleaseInfo | None:
    if not isinstance(raw, dict):
        return None
    version = str(raw.get("version") or "").strip()
    tag_name = str(raw.get("tag_name") or "").strip()
    if not version and not tag_name:
        return None
    try:
        size = max(0, int(raw.get("asset_size") or 0))
    except (TypeError, ValueError):
        size = 0
    return ReleaseInfo(
        version=version or tag_name.lstrip("vV"),
        tag_name=tag_name or version,
        title=str(raw.get("title") or tag_name or "新版本"),
        body=str(raw.get("body") or ""),
        html_url=str(raw.get("html_url") or ""),
        asset_name=str(raw.get("asset_name") or ""),
        asset_url=str(raw.get("asset_url") or ""),
        asset_size=size,
        sha256_url=str(raw.get("sha256_url") or ""),
        published_at=str(raw.get("published_at") or ""),
        from_fallback=bool(raw.get("from_fallback", False)),
    )


def _load_update_cache_entry(cache_path: Path, repo: str) -> tuple[str, float, ReleaseInfo | None]:
    if not cache_path.is_file():
        return "", 0.0, None
    try:
        payload = json.loads(cache_path.read_text(encoding="utf-8"))
    except Exception:
        return "", 0.0, None
    if not isinstance(payload, dict):
        return "", 0.0, None
    entry = payload.get(repo.lower())
    if not isinstance(entry, dict):
        return "", 0.0, None
    etag = str(entry.get("etag") or "").strip()
    try:
        checked_at = float(entry.get("checked_at") or 0.0)
    except (TypeError, ValueError):
        checked_at = 0.0
    rel = _release_from_dict(entry.get("release"))
    return etag, checked_at, rel


def _save_update_cache_entry(
    cache_path: Path,
    repo: str,
    *,
    etag: str,
    checked_at: float,
    release: ReleaseInfo,
) -> None:
    try:
        payload: dict[str, Any] = {}
        if cache_path.is_file():
            try:
                existing = json.loads(cache_path.read_text(encoding="utf-8"))
                if isinstance(existing, dict):
                    payload = existing
            except Exception:
                payload = {}
        payload[repo.lower()] = {
            "etag": etag.strip(),
            "checked_at": float(checked_at),
            "release": _release_to_dict(release),
        }
        atomic_write_json(cache_path, payload, prefix=".mtb_upd_cache_", fsync=False)
    except Exception:
        pass


def _format_reset_hint(headers: Mapping[str, str], *, now: float | None = None) -> str:
    """Parse `X-RateLimit-Reset` or `Retry-After` into a localized recovery time hint."""
    now_ts = time.time() if now is None else float(now)
    reset_ts: float | None = None

    raw_reset = str(headers.get("X-RateLimit-Reset") or headers.get("x-ratelimit-reset") or "").strip()
    if raw_reset:
        try:
            candidate = float(raw_reset)
            if candidate > now_ts:
                reset_ts = candidate
        except ValueError:
            pass

    if reset_ts is None:
        raw_retry = str(headers.get("Retry-After") or headers.get("retry-after") or "").strip()
        if raw_retry:
            try:
                delta = float(raw_retry)
                if delta > 0:
                    reset_ts = now_ts + delta
            except ValueError:
                pass

    if reset_ts is None:
        return ""
    wait_sec = reset_ts - now_ts
    if wait_sec <= 0 or wait_sec > 86400:
        return ""
    hhmm = time.strftime("%H:%M", time.localtime(reset_ts))
    if wait_sec < 60:
        return f"約 {max(1, int(round(wait_sec)))} 秒後（{hhmm}）"
    mins = max(1, int(math.ceil(wait_sec / 60.0)))
    return f"約 {mins} 分鐘後（{hhmm}）"


def format_rate_limit_message(headers: Mapping[str, str], *, now: float | None = None) -> str:
    """Build a clear Traditional Chinese GitHub rate-limit message including reset time when available."""
    hint = _format_reset_hint(headers, now=now)
    if hint:
        return f"GitHub API 請求次數暫時受限，預計{hint}恢復，請稍後再試。"
    return "GitHub API 請求次數暫時受限，請稍後再試。"


def _probe_release_asset(http: httpx.Client, url: str, headers: dict[str, str]) -> tuple[bool, int]:
    """Verify a fixed release asset URL exists via HEAD (or 1-byte Range fallback), returning `(exists, size)`."""
    try:
        resp = http.head(url, headers=headers, follow_redirects=True)
    except Exception:
        return False, 0

    if 200 <= resp.status_code < 300:
        cl = str(resp.headers.get("Content-Length") or "").strip()
        return True, (int(cl) if cl.isdigit() else 0)

    if resp.status_code in (405, 501):
        try:
            r_get = http.get(url, headers={**headers, "Range": "bytes=0-0"}, follow_redirects=True)
        except Exception:
            return False, 0
        if r_get.status_code in (200, 206):
            cr = str(r_get.headers.get("Content-Range") or "")
            m = _CONTENT_RANGE_TOTAL_RE.search(cr)
            if m:
                return True, int(m.group(1))
            cl = str(r_get.headers.get("Content-Length") or "").strip()
            return True, (int(cl) if cl.isdigit() else 0)
    return False, 0


def _check_via_web_redirect(
    http: httpx.Client,
    cleaned_repo: str,
    current_version: str,
    *,
    rate_limit_headers: Mapping[str, str],
    cached_release: ReleaseInfo | None = None,
    now: float | None = None,
) -> tuple[ReleaseInfo | None, bool]:
    """Fallback to `github.com/{repo}/releases/latest` 302 redirect when `api.github.com` is rate-limited.

    Returns ``(release_or_none, repo_has_no_release)``.
    """
    web_url = f"https://github.com/{cleaned_repo}/releases/latest"
    web_headers = {
        "User-Agent": f"MusicToolbox/{current_version}",
        "Accept": "text/html,application/xhtml+xml",
    }
    try:
        resp = http.get(web_url, headers=web_headers, follow_redirects=False)
    except Exception:
        return None, False

    if resp.status_code == 404:
        return None, True
    if resp.status_code not in (301, 302, 303, 307, 308):
        return None, False

    location = str(resp.headers.get("Location") or "").strip()
    m = _RELEASE_TAG_PATH_RE.search(location)
    if not m:
        if location.rstrip("/").endswith("/releases"):
            return None, True
        return None, False

    tag_name = unquote(m.group(1)).strip()
    if not tag_name:
        return None, False
    remote_ver = tag_name.lstrip("vV") or tag_name
    html_url = f"https://github.com/{cleaned_repo}/releases/tag/{tag_name}"

    asset_name = ""
    asset_url = ""
    asset_size = 0
    sha256_url = ""

    same_cached = (
        cached_release is not None
        and cached_release.tag_name == tag_name
    )
    if same_cached and cached_release is not None and cached_release.asset_url:
        asset_name = cached_release.asset_name
        asset_url = cached_release.asset_url
        asset_size = cached_release.asset_size
        sha256_url = cached_release.sha256_url
    elif is_newer_version(remote_ver, current_version):
        candidate_name = f"MusicToolbox-v{remote_ver}-win64-portable.zip"
        candidate_url = f"https://github.com/{cleaned_repo}/releases/download/{tag_name}/{candidate_name}"
        candidate_sha_url = f"{candidate_url}.sha256"
        asset_headers = {"User-Agent": f"MusicToolbox/{current_version}"}
        zip_ok, zip_size = _probe_release_asset(http, candidate_url, asset_headers)
        if zip_ok:
            asset_name = candidate_name
            asset_url = candidate_url
            asset_size = zip_size
            sha_ok, _ = _probe_release_asset(http, candidate_sha_url, asset_headers)
            if sha_ok:
                sha256_url = candidate_sha_url

    if same_cached and cached_release is not None and cached_release.body and not cached_release.from_fallback:
        title = cached_release.title or tag_name
        body = cached_release.body
        published_at = cached_release.published_at
        from_fallback = False
    else:
        reset_hint = _format_reset_hint(rate_limit_headers, now=now)
        reset_clause = f"（API 額度預計{reset_hint}恢復）" if reset_hint else ""
        if asset_url:
            action_clause = "備援模式不含完整發行說明，仍可直接下載安裝（含 SHA-256 校驗），或開啟 GitHub 檢視詳情。"
        else:
            action_clause = "備援模式不含完整發行說明，請開啟 GitHub 檢視詳情與下載。"
        title = tag_name
        body = f"GitHub API 已達匿名查詢上限，已透過備援通道取得 v{remote_ver}{reset_clause}。\n\n{action_clause}"
        published_at = ""
        from_fallback = True

    return (
        ReleaseInfo(
            version=remote_ver,
            tag_name=tag_name,
            title=title,
            body=body,
            html_url=html_url,
            asset_name=asset_name,
            asset_url=asset_url,
            asset_size=asset_size,
            sha256_url=sha256_url,
            published_at=published_at,
            from_fallback=from_fallback,
        ),
        False,
    )


def _format_check_result(info: ReleaseInfo, current_version: str) -> tuple[bool, ReleaseInfo, str]:
    if is_newer_version(info.version, current_version):
        return True, info, f"發現新版本 v{info.version}"
    return False, info, f"已是最新版本 (v{current_version})"


def check_for_updates(
    repo: str,
    current_version: str = APP_VERSION,
    *,
    client: httpx.Client | None = None,
    cache_path: Path | None = None,
    cooldown_sec: float = 0.0,
    now: float | None = None,
) -> tuple[bool, ReleaseInfo | None, str]:
    """Query GitHub Releases latest endpoint with ETag 304 caching, cooldown, and 302 web fallback on 403/429."""
    cleaned = normalize_github_repo(repo)
    if not cleaned:
        return False, None, "尚未設定有效的 GitHub 儲存庫（格式：owner/repo）。"

    now_ts = time.time() if now is None else float(now)
    effective_cache_path = cache_path if cache_path is not None else (_default_update_cache_path() if client is None else None)
    cached_etag = ""
    cached_checked_at = 0.0
    cached_release: ReleaseInfo | None = None
    if effective_cache_path is not None:
        cached_etag, cached_checked_at, cached_release = _load_update_cache_entry(effective_cache_path, cleaned)

    if (
        cooldown_sec > 0.0
        and cached_release is not None
        and cached_checked_at > 0.0
        and (now_ts - cached_checked_at) < float(cooldown_sec)
        and (not is_newer_version(cached_release.version, current_version) or bool(cached_release.asset_url) or not cached_release.from_fallback)
    ):
        return _format_check_result(cached_release, current_version)

    api_url = f"https://api.github.com/repos/{cleaned}/releases/latest"
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": f"MusicToolbox/{current_version}",
    }
    if cached_etag and cached_release is not None:
        headers["If-None-Match"] = cached_etag

    owns_client = client is None
    import httpx

    if client is not None:
        http = client
    else:
        from .gd_client import _get_shared_ssl_context

        http = httpx.Client(timeout=15.0, follow_redirects=True, verify=_get_shared_ssl_context())
    try:
        try:
            resp = http.get(api_url, headers=headers)
        except httpx.TimeoutException as exc:
            raise RuntimeError("連線 GitHub 更新伺服器逾時，請稍後再試。") from exc
        except httpx.RequestError as exc:
            raise RuntimeError("無法連線至 GitHub 更新伺服器，請檢查網路連線。") from exc

        if resp.status_code == 304 and cached_release is not None:
            if effective_cache_path is not None:
                _save_update_cache_entry(
                    effective_cache_path,
                    cleaned,
                    etag=str(resp.headers.get("ETag") or cached_etag),
                    checked_at=now_ts,
                    release=cached_release,
                )
            return _format_check_result(cached_release, current_version)

        if resp.status_code == 404:
            return False, None, "找不到已發布的 GitHub Release 版本。"

        if resp.status_code in (403, 429):
            fallback_rel, no_release = _check_via_web_redirect(
                http,
                cleaned,
                current_version,
                rate_limit_headers=resp.headers,
                cached_release=cached_release,
                now=now_ts,
            )
            if fallback_rel is not None:
                if effective_cache_path is not None:
                    keep_etag = cached_etag if (cached_release and cached_release.tag_name == fallback_rel.tag_name) else ""
                    _save_update_cache_entry(
                        effective_cache_path,
                        cleaned,
                        etag=keep_etag,
                        checked_at=now_ts,
                        release=fallback_rel,
                    )
                return _format_check_result(fallback_rel, current_version)
            if no_release:
                return False, None, "找不到已發布的 GitHub Release 版本。"
            return False, None, format_rate_limit_message(resp.headers, now=now_ts)

        resp.raise_for_status()
        payload = resp.json()
        resp_etag = str(resp.headers.get("ETag") or "").strip()
    finally:
        if owns_client:
            http.close()

    tag_name = str(payload.get("tag_name") or "").strip()
    remote_ver = tag_name.lstrip("vV") or str(payload.get("name") or "").strip()
    assets = payload.get("assets") or []
    asset, sha_url = _pick_release_assets(assets if isinstance(assets, list) else [])

    info = ReleaseInfo(
        version=remote_ver or tag_name or "0.0.0",
        tag_name=tag_name or remote_ver,
        title=str(payload.get("name") or tag_name or "新版本"),
        body=str(payload.get("body") or "").strip(),
        html_url=str(payload.get("html_url") or f"https://github.com/{cleaned}/releases"),
        asset_name=str(asset.get("name") or "") if asset else "",
        asset_url=str(asset.get("browser_download_url") or "") if asset else "",
        asset_size=int(asset.get("size") or 0) if asset else 0,
        sha256_url=sha_url,
        published_at=str(payload.get("published_at") or ""),
        from_fallback=False,
    )

    if effective_cache_path is not None:
        _save_update_cache_entry(
            effective_cache_path,
            cleaned,
            etag=resp_etag,
            checked_at=now_ts,
            release=info,
        )
    return _format_check_result(info, current_version)


def download_update_asset(
    release: ReleaseInfo,
    dest_dir: Path,
    *,
    progress_cb: Callable[[int, int | None], None] | None = None,
    speed_cb: Callable[[float], None] | None = None,
    cancel_event: threading.Event | None = None,
    client: httpx.Client | None = None,
) -> Path:
    """Download release package and verify SHA-256 checksum when `.sha256` asset is provided."""
    if not release.asset_url or not release.asset_name:
        raise ValueError("此版本未提供可自動下載的更新檔。")

    dest_dir.mkdir(parents=True, exist_ok=True)
    final_path = dest_dir / Path(release.asset_name).name
    fd, tmp_name = tempfile.mkstemp(prefix=".mtb_upd_", suffix=final_path.suffix, dir=dest_dir)
    os.close(fd)
    tmp_path = Path(tmp_name)

    owns_client = client is None
    if client is not None:
        http = client
    else:
        import httpx
        from .gd_client import _get_shared_ssl_context

        http = httpx.Client(timeout=30.0, follow_redirects=True, verify=_get_shared_ssl_context())
    tracker = SpeedTracker()
    last_emit = [0.0]

    try:
        headers = {"User-Agent": f"MusicToolbox/{APP_VERSION}"}
        with http.stream("GET", release.asset_url, headers=headers, follow_redirects=True) as resp:
            resp.raise_for_status()
            total_hdr = resp.headers.get("Content-Length", "")
            total_bytes = int(total_hdr) if total_hdr.isdigit() else (release.asset_size or None)
            done = 0
            hasher = hashlib.sha256()
            with tmp_path.open("wb") as fh:
                for chunk in resp.iter_bytes(chunk_size=65536):
                    if cancel_event is not None and cancel_event.is_set():
                        raise DownloadCancelledError("已取消下載更新")
                    fh.write(chunk)
                    hasher.update(chunk)
                    done += len(chunk)
                    now = time.monotonic()
                    bps = tracker.update(done, now=now)
                    if speed_cb and (now - last_emit[0] >= 0.12):
                        speed_cb(bps)
                    if progress_cb and (now - last_emit[0] >= 0.12 or (total_bytes and done >= total_bytes)):
                        last_emit[0] = now
                        progress_cb(done, total_bytes)

        actual_sha = hasher.hexdigest().lower()
        if release.sha256_url:
            sha_resp = http.get(release.sha256_url, headers=headers, follow_redirects=True)
            sha_resp.raise_for_status()
            m = _SHA256_RE.search(sha_resp.text)
            if not m:
                raise ValueError("無法解析 .sha256 校驗碼內容。")
            expected_sha = m.group(1).lower()
            if actual_sha != expected_sha:
                raise ValueError(f"更新檔 SHA-256 校驗失敗（預期 {expected_sha[:12]}，實得 {actual_sha[:12]}）。")

        os.replace(tmp_path, final_path)
        return final_path
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise
    finally:
        if speed_cb:
            speed_cb(0.0)
        if owns_client:
            http.close()


def _ps_quote(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def launch_windows_update_helper(script_path: Path, *, cwd: Path | None = None) -> subprocess.Popen[Any]:
    """Launch the Windows PowerShell update helper cleanly without console windows or DETACHED_PROCESS conflict."""
    # Note: combining CREATE_NO_WINDOW with DETACHED_PROCESS causes powershell.exe to exit 0 without running -File.
    creation_flags = (
        getattr(subprocess, "CREATE_NO_WINDOW", 0)
        | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    )
    ps_exe = shutil.which("powershell.exe") or shutil.which("powershell") or "powershell"
    work_dir = str(cwd if cwd is not None else script_path.parent.parent)
    return subprocess.Popen(
        [ps_exe, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script_path)],
        cwd=work_dir,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=creation_flags,
        close_fds=True,
    )


def build_windows_restart_script(
    staging_dir: Path,
    app_root: Path,
    pid: int,
    relaunch_exe: Path,
    relaunch_args: list[str] | None = None,
    *,
    preserve_names: tuple[str, ...] = ("settings.json", "tasks.json", "output", "logs", "cache", ".venv"),
    cleanup_dir: Path | None = None,
) -> str:
    """Build a PowerShell script that waits for PID exit, atomically swaps updated files, and relaunches."""
    preserve_array = ", ".join(_ps_quote(n.lower()) for n in preserve_names)
    args_literal = ", ".join(_ps_quote(a) for a in (relaunch_args or []))
    args_stmt = f"    $psi.Arguments = (@({args_literal}) -join ' ')" if relaunch_args else ""
    cleanup_literal = _ps_quote(str(cleanup_dir)) if cleanup_dir is not None else "''"
    log_literal = _ps_quote(str(app_root / "logs" / UPDATE_LOG_NAME))
    return "\n".join(
        [
            "$ErrorActionPreference = 'Stop'",
            f"$targetPid = {int(pid)}",
            f"$stageRoot = {_ps_quote(str(staging_dir))}",
            f"$appRoot = {_ps_quote(str(app_root))}",
            f"$relaunchExe = {_ps_quote(str(relaunch_exe))}",
            f"$cleanupRoot = {cleanup_literal}",
            f"$logFile = {log_literal}",
            f"$preserve = @({preserve_array})",
            "function Invoke-WithRetry {",
            "    param([scriptblock]$Action, [int]$Attempts = 15, [int]$DelayMs = 400)",
            "    for ($try = 1; $try -le $Attempts; $try++) {",
            "        try {",
            "            & $Action",
            "            return",
            "        } catch {",
            "            if ($try -ge $Attempts) { throw }",
            "            Start-Sleep -Milliseconds $DelayMs",
            "        }",
            "    }",
            "}",
            "try {",
            "    for ($i = 0; $i -lt 80; $i++) {",
            "        if (-not (Get-Process -Id $targetPid -ErrorAction SilentlyContinue)) { break }",
            "        Start-Sleep -Milliseconds 250",
            "    }",
            "    Start-Sleep -Milliseconds 350",
            "    Get-ChildItem -LiteralPath $stageRoot -Force | ForEach-Object {",
            "        if ($preserve -contains $_.Name.ToLower()) { return }",
            "        $dest = Join-Path $appRoot $_.Name",
            "        $srcItem = $_.FullName",
            "        if ($_.PSIsContainer) {",
            "            if (Test-Path -LiteralPath $dest) {",
            "                $backup = \"$dest.__mtb_old\"",
            "                if (Test-Path -LiteralPath $backup) {",
            "                    Remove-Item -LiteralPath $backup -Recurse -Force",
            "                }",
            "                Invoke-WithRetry { Move-Item -LiteralPath $dest -Destination $backup -Force }",
            "                try {",
            "                    Copy-Item -LiteralPath $srcItem -Destination $dest -Recurse -Force",
            "                    Remove-Item -LiteralPath $backup -Recurse -Force -ErrorAction SilentlyContinue",
            "                } catch {",
            "                    if (-not (Test-Path -LiteralPath $dest) -and (Test-Path -LiteralPath $backup)) {",
            "                        Move-Item -LiteralPath $backup -Destination $dest -Force -ErrorAction SilentlyContinue",
            "                    }",
            "                    throw",
            "                }",
            "            } else {",
            "                Copy-Item -LiteralPath $srcItem -Destination $dest -Recurse -Force",
            "            }",
            "        } else {",
            "            Invoke-WithRetry { Copy-Item -LiteralPath $srcItem -Destination $dest -Force }",
            "        }",
            "    }",
            "    foreach ($varName in @('_MEIPASS2', 'PYINSTALLER_RESET_ENVIRONMENT', 'QT_PLUGIN_PATH', 'QML2_IMPORT_PATH')) {",
            "        Remove-Item -Path \"Env:$varName\" -ErrorAction SilentlyContinue",
            "    }",
            "    $psi = New-Object System.Diagnostics.ProcessStartInfo",
            "    $psi.FileName = $relaunchExe",
            "    $psi.WorkingDirectory = $appRoot",
            "    $psi.UseShellExecute = $false",
            "    $psi.CreateNoWindow = $true",
            args_stmt,
            "    [System.Diagnostics.Process]::Start($psi) | Out-Null",
            "    Remove-Item -LiteralPath $logFile -Force -ErrorAction SilentlyContinue",
            "    if ($cleanupRoot -and (Test-Path -LiteralPath $cleanupRoot)) {",
            "        Remove-Item -LiteralPath $cleanupRoot -Recurse -Force -ErrorAction SilentlyContinue",
            "    } else {",
            "        Remove-Item -LiteralPath $stageRoot -Recurse -Force -ErrorAction SilentlyContinue",
            "    }",
            "} catch {",
            "    $logParent = Split-Path -Parent $logFile",
            "    if ($logParent -and -not (Test-Path -LiteralPath $logParent)) { New-Item -ItemType Directory -Path $logParent -Force | Out-Null }",
            "    $_ | Out-String | Set-Content -LiteralPath $logFile -Encoding UTF8",
            "    throw",
            "}",
        ]
    )


def _locate_payload_root(extract_root: Path, *, frozen_mode: bool) -> Path:
    if frozen_mode:
        exe_hits = [p for p in extract_root.rglob("*.exe") if p.name.lower() == "musictoolbox.exe"]
        if exe_hits:
            return exe_hits[0].parent
    else:
        src_hits = list(extract_root.rglob("music_toolbox"))
        for hit in src_hits:
            if hit.is_dir() and hit.parent.name == "src":
                return hit.parent.parent

    entries = [p for p in extract_root.iterdir() if not p.name.startswith("__MACOSX")]
    if len(entries) == 1 and entries[0].is_dir():
        return entries[0]
    return extract_root


def install_update_and_restart(
    package_path: Path,
    *,
    app_root: Path,
    is_frozen: bool | None = None,
    launch_helper: bool = True,
    cleanup_package: bool = False,
    staging_base: Path | None = None,
) -> Path:
    """Stage downloaded update archive, generate restart helper script, and optionally launch updater."""
    if not package_path.is_file():
        raise FileNotFoundError(f"找不到更新套件: {package_path}")

    frozen_flag = bool(getattr(sys, "frozen", False)) if is_frozen is None else bool(is_frozen)
    staging_parent = Path(
        tempfile.mkdtemp(prefix=TEMP_UPDATE_STAGING_PREFIX, dir=str(staging_base) if staging_base is not None else None)
    )
    extract_dir = staging_parent / "extract"
    extract_dir.mkdir(parents=True, exist_ok=True)

    try:
        low = package_path.suffix.lower()
        if low == ".zip":
            base_resolved = extract_dir.resolve()
            with zipfile.ZipFile(package_path, "r") as zf:
                for member in zf.infolist():
                    target = (extract_dir / member.filename).resolve()
                    if base_resolved not in target.parents and target != base_resolved:
                        raise ValueError(f"不安全的壓縮檔路徑: {member.filename}")
                zf.extractall(extract_dir)
            payload_root = _locate_payload_root(extract_dir, frozen_mode=frozen_flag)
            if not frozen_flag:
                has_src = (payload_root / "src" / "music_toolbox").is_dir()
                has_exe = any(p.name.lower() == "musictoolbox.exe" for p in payload_root.iterdir() if p.is_file())
                if has_exe and not has_src:
                    raise ValueError(
                        "偵測到免安裝執行檔封包，無法直接覆寫原始碼開發目錄；請改用 git pull 更新，或前往 GitHub Releases 下載可攜版。"
                    )
        elif low == ".exe":
            if not frozen_flag:
                raise ValueError("目前為原始碼開發模式，請前往 GitHub Releases 下載可攜版或使用 git pull 更新。")
            payload_root = extract_dir / "payload"
            payload_root.mkdir(parents=True, exist_ok=True)
            dest_exe = payload_root / "MusicToolbox.exe"
            dest_exe.write_bytes(package_path.read_bytes())
        else:
            raise ValueError(f"不支援的更新套件格式: {low}")

        if frozen_flag:
            payload_exe = next(
                (p.name for p in payload_root.iterdir() if p.is_file() and p.name.lower() == "musictoolbox.exe"),
                "MusicToolbox.exe",
            )
            relaunch_exe = app_root / payload_exe
            relaunch_args: list[str] = []
        else:
            venv_pythonw = app_root / ".venv" / "Scripts" / "pythonw.exe"
            relaunch_exe = venv_pythonw if venv_pythonw.is_file() else Path(sys.executable)
            relaunch_args = ["-m", "music_toolbox.app"]

        script_text = build_windows_restart_script(
            payload_root,
            app_root,
            os.getpid(),
            relaunch_exe,
            relaunch_args,
            cleanup_dir=staging_parent,
        )
        script_path = staging_parent / "mtb_apply_update.ps1"
        script_path.write_text(script_text, encoding="utf-8-sig")

        if launch_helper and sys.platform == "win32":
            launch_windows_update_helper(script_path, cwd=staging_parent.parent)
        if cleanup_package:
            try:
                package_path.unlink(missing_ok=True)
                parent_dir = package_path.parent
                if parent_dir.name in (CACHE_UPDATES_DIR_NAME, TEMP_UPDATES_DIR_NAME) and not any(parent_dir.iterdir()):
                    parent_dir.rmdir()
            except Exception:
                pass
        return script_path
    except Exception:
        shutil.rmtree(staging_parent, ignore_errors=True)
        raise
