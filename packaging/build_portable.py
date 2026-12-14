"""Build a portable Windows onedir zip archive and SHA-256 checksum for Music Toolbox."""

from __future__ import annotations

import argparse
import hashlib
import re
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

REPO_ROOT = Path(__file__).resolve().parents[1]
SPEC_PATH = REPO_ROOT / "packaging" / "MusicToolbox.spec"
DIST_ROOT = REPO_ROOT / "dist"
BUNDLE_DIR = DIST_ROOT / "MusicToolbox"
NOTICE_FILES = ("LICENSE", "THIRD-PARTY-NOTICES.md", "README.md")
EXCLUDED_BUNDLE_TOPLEVEL = frozenset({"settings.json", "tasks.json", "logs", "output", "cache"})


def _is_excluded_bundle_file(file_path: Path) -> bool:
    rel = file_path.relative_to(BUNDLE_DIR)
    return bool(rel.parts) and rel.parts[0].lower() in EXCLUDED_BUNDLE_TOPLEVEL


def read_pyproject_version() -> str:
    init_text = (REPO_ROOT / "src" / "music_toolbox" / "__init__.py").read_text(encoding="utf-8")
    m = re.search(r'^__version__\s*=\s*["\']([^"\']+)["\']', init_text, re.MULTILINE)
    if m:
        return m.group(1).strip().lstrip("v")
    data = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    ver = str(data.get("project", {}).get("version") or "0.1.0").strip()
    return ver.lstrip("v")


def dir_size_bytes(path: Path) -> int:
    return sum(
        p.stat().st_size
        for p in path.rglob("*")
        if p.is_file() and (path != BUNDLE_DIR or not _is_excluded_bundle_file(p))
    )


def build_portable(
    version: str,
    *,
    skip_pyinstaller: bool = False,
    keep_build: bool = False,
) -> tuple[Path, Path]:
    clean_ver = version.strip().lstrip("v") or read_pyproject_version()

    if not skip_pyinstaller:
        cmd = [
            sys.executable,
            "-m",
            "PyInstaller",
            "--noconfirm",
            "--clean",
            str(SPEC_PATH),
        ]
        subprocess.run(cmd, cwd=REPO_ROOT, check=True)

    if not BUNDLE_DIR.is_dir():
        raise FileNotFoundError(f"Expected PyInstaller output folder missing: {BUNDLE_DIR}")

    for fname in NOTICE_FILES:
        src = REPO_ROOT / fname
        if src.is_file():
            shutil.copy2(src, BUNDLE_DIR / fname)

    zip_name = f"MusicToolbox-v{clean_ver}-win64-portable.zip"
    zip_path = DIST_ROOT / zip_name
    sha_path = DIST_ROOT / f"{zip_name}.sha256"

    # Prune stale older portable archives in dist/ so only the freshly built version remains
    if DIST_ROOT.is_dir():
        for stale in DIST_ROOT.glob("MusicToolbox-v*-win64-portable.zip*"):
            if stale.name not in (zip_path.name, sha_path.name):
                stale.unlink(missing_ok=True)

    with ZipFile(zip_path, "w", compression=ZIP_DEFLATED, compresslevel=9) as zf:
        for file_path in sorted(BUNDLE_DIR.rglob("*")):
            if not file_path.is_file() or _is_excluded_bundle_file(file_path):
                continue
            arcname = Path("MusicToolbox") / file_path.relative_to(BUNDLE_DIR)
            zf.write(file_path, arcname=arcname.as_posix())

    digest = hashlib.sha256(zip_path.read_bytes()).hexdigest()
    sha_path.write_text(f"{digest}  {zip_path.name}\n", encoding="utf-8")

    build_tmp = REPO_ROOT / "build"
    if not keep_build and build_tmp.exists():
        shutil.rmtree(build_tmp, ignore_errors=True)

    folder_mb = dir_size_bytes(BUNDLE_DIR) / (1024 * 1024)
    zip_mb = zip_path.stat().st_size / (1024 * 1024)
    print(f"Built portable folder: {BUNDLE_DIR} ({folder_mb:.2f} MiB)")
    print(f"Built portable zip:    {zip_path} ({zip_mb:.2f} MiB)")
    print(f"SHA-256:               {digest}")
    return zip_path, sha_path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build portable Windows zip for Music Toolbox.")
    parser.add_argument("--version", default=read_pyproject_version(), help="Release version string without leading v")
    parser.add_argument("--skip-pyinstaller", action="store_true", help="Reuse existing dist/MusicToolbox folder")
    parser.add_argument("--keep-build", action="store_true", help="Keep intermediate PyInstaller build/ directory")
    args = parser.parse_args(argv)
    build_portable(args.version, skip_pyinstaller=args.skip_pyinstaller, keep_build=args.keep_build)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
