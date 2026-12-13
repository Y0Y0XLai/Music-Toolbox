"""Tests for FluxDown-inspired GitHub Releases updater and Windows self-update staging."""

from __future__ import annotations

import hashlib
import sys
import time
import tomllib
import zipfile
from pathlib import Path

import httpx
import pytest

import music_toolbox
from music_toolbox.config import clear_app_caches
from music_toolbox.updater import (
    APP_VERSION,
    DEFAULT_GITHUB_REPO,
    STARTUP_UPDATE_COOLDOWN_SEC,
    ReleaseInfo,
    build_windows_restart_script,
    check_for_updates,
    detect_github_repo,
    download_update_asset,
    format_rate_limit_message,
    install_update_and_restart,
    is_newer_version,
    launch_windows_update_helper,
    normalize_github_repo,
    resolve_update_repo,
)


def test_version_comparison_and_git_remote_detection(tmp_path: Path) -> None:
    assert is_newer_version("0.2.0", "0.1.0") is True
    assert is_newer_version("v1.0.0", "0.9.9") is True
    assert is_newer_version("0.1.0", "0.1.0") is False
    assert is_newer_version("0.1.0-rc.1", "0.1.0") is False
    assert is_newer_version("0.1.0", "0.1.0-rc.1") is True

    git_dir = tmp_path / ".git"
    git_dir.mkdir()
    (git_dir / "config").write_text(
        '[remote "origin"]\n\turl = https://github.com/octocat/music-toolbox.git\n',
        encoding="utf-8",
    )
    assert detect_github_repo(tmp_path) == "octocat/music-toolbox"


def test_check_download_sha256_and_staging_script(tmp_path: Path) -> None:
    zip_path = tmp_path / "src.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("MusicToolbox/MusicToolbox.exe", b"FAKE_EXE_PAYLOAD")
        zf.writestr("MusicToolbox/CHANGELOG.md", b"# v0.2.0")
    pkg_bytes = zip_path.read_bytes()
    pkg_sha = hashlib.sha256(pkg_bytes).hexdigest()

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.endswith("/releases/latest"):
            return httpx.Response(
                200,
                json={
                    "tag_name": "v0.2.0",
                    "name": "Music Toolbox v0.2.0",
                    "body": "- OLED 純黑主題\n- 獨立封面與歌詞下載",
                    "html_url": "https://github.com/octocat/music-toolbox/releases/tag/v0.2.0",
                    "assets": [
                        {
                            "name": "MusicToolbox-v0.2.0-win64-portable.zip",
                            "browser_download_url": "https://downloads.invalid/app.zip",
                            "size": len(pkg_bytes),
                        },
                        {
                            "name": "MusicToolbox-v0.2.0-win64-portable.zip.sha256",
                            "browser_download_url": "https://downloads.invalid/app.zip.sha256",
                            "size": 72,
                        },
                    ],
                },
            )
        if url == "https://downloads.invalid/app.zip":
            return httpx.Response(200, content=pkg_bytes, headers={"Content-Length": str(len(pkg_bytes))})
        if url == "https://downloads.invalid/app.zip.sha256":
            return httpx.Response(200, text=f"{pkg_sha}  MusicToolbox-v0.2.0-win64-portable.zip\n")
        return httpx.Response(404)

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        has_upd, rel, msg = check_for_updates("octocat/music-toolbox", current_version="0.1.0", client=client)
        assert has_upd is True
        assert rel is not None and rel.version == "0.2.0"
        assert "0.2.0" in msg

        dl_path = download_update_asset(rel, tmp_path / "dl", client=client)
        assert dl_path.is_file()
        assert dl_path.read_bytes() == pkg_bytes

        # Tampered checksum raises and removes bad file
        bad_rel = ReleaseInfo(
            version="0.2.0",
            tag_name="v0.2.0",
            title="Tampered",
            body="",
            html_url="",
            asset_name="tampered.zip",
            asset_url="https://downloads.invalid/app.zip",
            asset_size=len(pkg_bytes),
            sha256_url="",
        )
        # Re-use direct sha mismatch transport
        with httpx.Client(
            transport=httpx.MockTransport(
                lambda req: httpx.Response(200, text="0" * 64)
                if str(req.url).endswith(".sha256")
                else httpx.Response(200, content=pkg_bytes)
            )
        ) as bad_client:
            bad_rel.sha256_url = "https://downloads.invalid/bad.sha256"
            with pytest.raises(ValueError, match="SHA-256"):
                download_update_asset(bad_rel, tmp_path / "dl_bad", client=bad_client)
            assert not (tmp_path / "dl_bad" / "tampered.zip").exists()

    app_root = tmp_path / "installed_app"
    app_root.mkdir()
    script_path = install_update_and_restart(
        dl_path,
        app_root=app_root,
        is_frozen=True,
        launch_helper=False,
        staging_base=tmp_path,
    )
    assert script_path.is_file()
    script_txt = script_path.read_text(encoding="utf-8-sig")
    assert "MusicToolbox.exe" in script_txt
    assert "'settings.json'" in script_txt
    assert "'output'" in script_txt
    assert "CreateNoWindow = $true" in script_txt


def test_version_single_source_repo_resolution_and_rate_limit(tmp_path: Path) -> None:
    pyproject_path = Path(__file__).resolve().parents[1] / "pyproject.toml"
    pyproject_data = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))
    assert "version" in pyproject_data["project"].get("dynamic", [])
    assert pyproject_data["tool"]["hatch"]["version"]["path"] == "src/music_toolbox/__init__.py"
    assert APP_VERSION == music_toolbox.__version__

    assert DEFAULT_GITHUB_REPO == "Y0Y0XLai/Music-Toolbox"
    assert normalize_github_repo("HTTPS://GITHUB.COM/Y0Y0XLai/Music-Toolbox.git") == "Y0Y0XLai/Music-Toolbox"
    assert normalize_github_repo("git@github.com:Y0Y0XLai/Music-Toolbox.git") == "Y0Y0XLai/Music-Toolbox"
    assert normalize_github_repo("not-a-valid-repo") == ""

    empty_root = tmp_path / "frozen_portable"
    empty_root.mkdir()
    assert resolve_update_repo("", empty_root) == DEFAULT_GITHUB_REPO
    assert resolve_update_repo("https://github.com/custom/fork.git", empty_root) == "custom/fork"

    git_root = tmp_path / "cloned_fork"
    (git_root / ".git").mkdir(parents=True)
    (git_root / ".git" / "config").write_text(
        '[remote "origin"]\n\turl = git@github.com:someone/forked-mtb.git\n',
        encoding="utf-8",
    )
    assert resolve_update_repo("", git_root) == "someone/forked-mtb"

    with httpx.Client(transport=httpx.MockTransport(lambda _req: httpx.Response(403))) as rl_client:
        has_upd, rel, msg = check_for_updates(DEFAULT_GITHUB_REPO, client=rl_client)
        assert has_upd is False
        assert rel is None
        assert "受限" in msg


def test_source_mode_rejects_frozen_binary_zip(tmp_path: Path) -> None:
    pkg = tmp_path / "portable.zip"
    with zipfile.ZipFile(pkg, "w") as zf:
        zf.writestr("MusicToolbox/MusicToolbox.exe", b"BINARY")
        zf.writestr("MusicToolbox/_internal/python312.dll", b"DLL")

    with pytest.raises(ValueError, match="git pull"):
        install_update_and_restart(
            pkg,
            app_root=tmp_path / "repo",
            is_frozen=False,
            launch_helper=False,
            staging_base=tmp_path,
        )


@pytest.mark.skipif(sys.platform != "win32", reason="Windows PowerShell swap test")
def test_windows_restart_script_replaces_internal_dir_without_nesting(tmp_path: Path) -> None:
    app_root = tmp_path / "app"
    (app_root / "_internal").mkdir(parents=True)
    (app_root / "output").mkdir(parents=True)
    (app_root / "MusicToolbox.exe").write_bytes(b"OLD_EXE")
    (app_root / "_internal" / "old.dll").write_bytes(b"OLD_DLL")
    (app_root / "settings.json").write_text('{"keep": true}', encoding="utf-8")
    (app_root / "tasks.json").write_text('[{"id": 1}]', encoding="utf-8")
    (app_root / "output" / "song.flac").write_bytes(b"USER_MUSIC")

    staging_parent = tmp_path / "mtb_update_stage"
    stage_root = staging_parent / "extract" / "MusicToolbox"
    (stage_root / "_internal").mkdir(parents=True)
    (stage_root / "MusicToolbox.exe").write_bytes(b"NEW_EXE")
    (stage_root / "_internal" / "new.dll").write_bytes(b"NEW_DLL")
    (stage_root / "LICENSE").write_bytes(b"GPL3")
    (stage_root / "settings.json").write_text('{"overwrite": "must_not_happen"}', encoding="utf-8")

    relaunch_marker = tmp_path / "relaunch_ok.txt"
    script_text = build_windows_restart_script(
        stage_root,
        app_root,
        pid=99999999,
        relaunch_exe=Path(sys.executable),
        relaunch_args=[
            "-c",
            f"\"import pathlib; pathlib.Path(r'{relaunch_marker}').write_text('RELAUNCHED', encoding='utf-8')\"",
        ],
        cleanup_dir=staging_parent,
    )
    script_path = staging_parent / "apply.ps1"
    script_path.write_text(script_text, encoding="utf-8-sig")

    # Exercise the exact production launcher (CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP + DEVNULL + parent cwd)
    proc = launch_windows_update_helper(script_path, cwd=tmp_path)
    assert proc.wait(timeout=20) == 0

    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline and not relaunch_marker.is_file():
        time.sleep(0.05)

    assert relaunch_marker.is_file()
    assert relaunch_marker.read_text(encoding="utf-8") == "RELAUNCHED"
    assert (app_root / "MusicToolbox.exe").read_bytes() == b"NEW_EXE"
    assert (app_root / "_internal" / "new.dll").read_bytes() == b"NEW_DLL"
    assert not (app_root / "_internal" / "old.dll").exists()
    assert not (app_root / "_internal" / "_internal").exists()
    assert not (app_root / "_internal.__mtb_old").exists()
    assert (app_root / "LICENSE").read_bytes() == b"GPL3"
    assert (app_root / "settings.json").read_text(encoding="utf-8") == '{"keep": true}'
    assert (app_root / "tasks.json").read_text(encoding="utf-8") == '[{"id": 1}]'
    assert (app_root / "output" / "song.flac").read_bytes() == b"USER_MUSIC"
    assert not staging_parent.exists()


def test_updater_etag_304_and_startup_cooldown_cache(tmp_path: Path) -> None:
    cache_file = tmp_path / "music_toolbox_update_cache.json"
    calls: list[dict[str, str]] = []
    stage = {"mode": "v050"}

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append({"url": str(request.url), "if_none_match": request.headers.get("if-none-match", "")})
        if stage["mode"] == "304" and request.headers.get("if-none-match") == 'W/"etag-v050"':
            return httpx.Response(304, headers={"ETag": 'W/"etag-v050"'})
        ver = "0.5.0" if stage["mode"] == "v050" else "0.6.0"
        etag = 'W/"etag-v050"' if ver == "0.5.0" else 'W/"etag-v060"'
        return httpx.Response(
            200,
            headers={"ETag": etag},
            json={
                "tag_name": f"v{ver}",
                "name": f"v{ver}",
                "body": f"Notes {ver}",
                "html_url": f"https://github.com/Y0Y0XLai/Music-Toolbox/releases/tag/v{ver}",
                "assets": [
                    {
                        "name": f"MusicToolbox-v{ver}-win64-portable.zip",
                        "browser_download_url": f"https://downloads.invalid/v{ver}.zip",
                        "size": 1024,
                    },
                ],
            },
        )

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        # 1. Cold check populates cache with ETag
        has_upd, rel, _ = check_for_updates(
            DEFAULT_GITHUB_REPO,
            current_version="0.4.2",
            client=client,
            cache_path=cache_file,
            cooldown_sec=STARTUP_UPDATE_COOLDOWN_SEC,
            now=10_000.0,
        )
        assert has_upd is True
        assert rel is not None and rel.version == "0.5.0" and rel.from_fallback is False
        assert len(calls) == 1 and calls[0]["if_none_match"] == ""
        assert cache_file.is_file()

        # 2. Startup check within cooldown makes zero HTTP requests
        has_upd2, rel2, _ = check_for_updates(
            DEFAULT_GITHUB_REPO,
            current_version="0.4.2",
            client=client,
            cache_path=cache_file,
            cooldown_sec=STARTUP_UPDATE_COOLDOWN_SEC,
            now=10_600.0,
        )
        assert has_upd2 is True and rel2 is not None and rel2.version == "0.5.0"
        assert len(calls) == 1

        # 3. Manual check (cooldown=0) sends If-None-Match and honors 304 Not Modified without consuming quota
        stage["mode"] = "304"
        has_upd3, rel3, msg3 = check_for_updates(
            DEFAULT_GITHUB_REPO,
            current_version="0.5.0",
            client=client,
            cache_path=cache_file,
            cooldown_sec=0.0,
            now=10_700.0,
        )
        assert has_upd3 is False and rel3 is not None and rel3.version == "0.5.0"
        assert "已是最新版本" in msg3
        assert len(calls) == 2 and calls[1]["if_none_match"] == 'W/"etag-v050"'

        # 4. After cooldown expires, new release replaces cache
        stage["mode"] = "v060"
        has_upd4, rel4, _ = check_for_updates(
            DEFAULT_GITHUB_REPO,
            current_version="0.5.0",
            client=client,
            cache_path=cache_file,
            cooldown_sec=STARTUP_UPDATE_COOLDOWN_SEC,
            now=13_000.0,
        )
        assert has_upd4 is True and rel4 is not None and rel4.version == "0.6.0"
        assert len(calls) == 3 and calls[2]["if_none_match"] == 'W/"etag-v050"'

    # Cache cleanup removes music_toolbox_update_cache.json cleanly
    removed, _ = clear_app_caches(temp_root=tmp_path, include_lddc=False)
    assert removed >= 1
    assert not cache_file.exists()


def test_updater_rate_limit_403_429_fallback_302_and_asset_verification(tmp_path: Path) -> None:
    zip_path = tmp_path / "pkg.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("MusicToolbox/MusicToolbox.exe", b"EXE_V060")
    pkg_bytes = zip_path.read_bytes()
    pkg_sha = hashlib.sha256(pkg_bytes).hexdigest()

    now_ts = 1_800_000_000.0
    reset_ts = int(now_ts + 1500)  # 25 minutes later
    expected_zip_url = "https://github.com/Y0Y0XLai/Music-Toolbox/releases/download/v0.6.0/MusicToolbox-v0.6.0-win64-portable.zip"
    expected_sha_url = f"{expected_zip_url}.sha256"

    def handler_head_ok(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.startswith("https://api.github.com/"):
            return httpx.Response(403, headers={"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": str(reset_ts)})
        if url == "https://github.com/Y0Y0XLai/Music-Toolbox/releases/latest":
            return httpx.Response(302, headers={"Location": "https://github.com/Y0Y0XLai/Music-Toolbox/releases/tag/v0.6.0"})
        if url == expected_zip_url:
            if request.method == "HEAD":
                return httpx.Response(200, headers={"Content-Length": str(len(pkg_bytes))})
            return httpx.Response(200, content=pkg_bytes, headers={"Content-Length": str(len(pkg_bytes))})
        if url == expected_sha_url:
            if request.method == "HEAD":
                return httpx.Response(200, headers={"Content-Length": "106"})
            return httpx.Response(200, text=f"{pkg_sha}  MusicToolbox-v0.6.0-win64-portable.zip\n")
        return httpx.Response(404)

    cache_file = tmp_path / "upd_fallback.json"
    with httpx.Client(transport=httpx.MockTransport(handler_head_ok)) as client:
        has_upd, rel, msg = check_for_updates(
            DEFAULT_GITHUB_REPO,
            current_version="0.5.0",
            client=client,
            cache_path=cache_file,
            now=now_ts,
        )
        assert has_upd is True
        assert rel is not None
        assert rel.version == "0.6.0"
        assert rel.tag_name == "v0.6.0"
        assert rel.from_fallback is True
        assert rel.asset_name == "MusicToolbox-v0.6.0-win64-portable.zip"
        assert rel.asset_url == expected_zip_url
        assert rel.asset_size == len(pkg_bytes)
        assert rel.sha256_url == expected_sha_url
        assert "備援通道" in rel.body
        assert "約 25 分鐘後" in rel.body
        assert "0.6.0" in msg

        # End-to-end download + SHA-256 verification works cleanly on fallback ReleaseInfo
        dl_path = download_update_asset(rel, tmp_path / "dl", client=client)
        assert dl_path.read_bytes() == pkg_bytes

    # HTTP 429 + HEAD 405 -> Range bytes=0-0 fallback resolves size
    def handler_429_range(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.startswith("https://api.github.com/"):
            return httpx.Response(429, headers={"Retry-After": "45"})
        if url == "https://github.com/Y0Y0XLai/Music-Toolbox/releases/latest":
            return httpx.Response(302, headers={"Location": "/Y0Y0XLai/Music-Toolbox/releases/tag/v0.6.0"})
        if url == expected_zip_url:
            if request.method == "HEAD":
                return httpx.Response(405)
            return httpx.Response(206, content=b"P", headers={"Content-Range": "bytes 0-0/31511610"})
        if url == expected_sha_url:
            return httpx.Response(404)
        return httpx.Response(404)

    with httpx.Client(transport=httpx.MockTransport(handler_429_range)) as client2:
        has_upd2, rel2, _ = check_for_updates(DEFAULT_GITHUB_REPO, current_version="0.5.0", client=client2, now=now_ts)
        assert has_upd2 is True and rel2 is not None
        assert rel2.asset_size == 31511610
        assert rel2.sha256_url == ""
        assert "約 45 秒後" in rel2.body

    # Rate-limit message formatting when both API and web fallback fail
    msg_reset = format_rate_limit_message({"X-RateLimit-Reset": str(int(now_ts + 1200))}, now=now_ts)
    assert "受限" in msg_reset and "約 20 分鐘後" in msg_reset
    msg_retry = format_rate_limit_message({"Retry-After": "30"}, now=now_ts)
    assert "受限" in msg_retry and "約 30 秒後" in msg_retry

    with httpx.Client(
        transport=httpx.MockTransport(
            lambda req: httpx.Response(403, headers={"X-RateLimit-Reset": str(int(now_ts + 600))})
            if str(req.url).startswith("https://api.github.com/")
            else httpx.Response(503)
        )
    ) as fail_client:
        ok_f, rel_f, msg_f = check_for_updates(DEFAULT_GITHUB_REPO, current_version="0.5.0", client=fail_client, now=now_ts)
        assert ok_f is False and rel_f is None
        assert "約 10 分鐘後" in msg_f

    # UpdateDialog renders fallback button label cleanly ("開啟 GitHub 頁面")
    import os
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication
    from music_toolbox.ui.dialogs import UpdateDialog
    from music_toolbox.ui.theme import resolve_theme_palette

    app = QApplication.instance() or QApplication([])
    dlg = UpdateDialog(rel, resolve_theme_palette(is_dark=True), current_version="0.5.0", is_frozen=True)
    try:
        assert dlg.web_btn.text() == "開啟 GitHub 頁面"
        assert dlg.install_btn.text() == "下載並安裝"
        assert "備援通道" in dlg.notes_edit.toPlainText()
    finally:
        dlg.close()
        app.processEvents()

    # Shared SSL context must load bundled certifi root CAs cleanly on Windows
    from music_toolbox.gd_client import _get_shared_ssl_context

    ctx = _get_shared_ssl_context()
    assert ctx.cert_store_stats().get("x509_ca", 0) >= 100
