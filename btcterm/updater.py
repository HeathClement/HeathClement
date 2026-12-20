"""Self-update from GitHub: download the latest code for this branch and
replace the program files in place. Your portfolio.yaml, config.yaml and
~/.btcterm/ (keys, Era state) aren't part of the download and are never touched.
"""
from __future__ import annotations

import io
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

import requests

from . import __version__

REPO = "HeathClement/HeathClement"
BRANCH = "claude/brave-cerf-963q3i"
ZIP_URL = f"https://github.com/{REPO}/archive/refs/heads/{BRANCH}.zip"
VERSION_URL = f"https://raw.githubusercontent.com/{REPO}/{BRANCH}/btcterm/__init__.py"
ROOT = Path(__file__).resolve().parents[1]  # the folder holding pyproject.toml


def _vtuple(v: str) -> tuple:
    return tuple(int(x) for x in re.findall(r"\d+", v)[:3])


def latest_version(timeout: float = 10) -> str | None:
    r = requests.get(VERSION_URL, timeout=timeout)
    r.raise_for_status()
    m = re.search(r'__version__\s*=\s*"([^"]+)"', r.text)
    return m.group(1) if m else None


def check() -> dict:
    try:
        latest = latest_version()
    except requests.RequestException as e:
        return {"current": __version__, "latest": None, "available": False, "error": f"Couldn't check: {e}"}
    return {"current": __version__, "latest": latest,
            "available": bool(latest and _vtuple(latest) > _vtuple(__version__)),
            "can_update": (ROOT / "pyproject.toml").exists()}


def apply(log=print) -> dict:
    if not (ROOT / "pyproject.toml").exists():
        raise RuntimeError(f"Can't self-update: {ROOT} isn't a source install (no pyproject.toml).")
    log(f"Downloading {ZIP_URL}")
    r = requests.get(ZIP_URL, timeout=60)
    r.raise_for_status()
    with tempfile.TemporaryDirectory() as tmp:
        zipfile.ZipFile(io.BytesIO(r.content)).extractall(tmp)
        tops = [p for p in Path(tmp).iterdir() if p.is_dir()]
        if len(tops) != 1 or not (tops[0] / "btcterm" / "__init__.py").exists():
            raise RuntimeError("The download doesn't look like btcterm.")
        src = tops[0]
        # Replace the package folder outright (so deleted files go away), merge everything else.
        pkg = ROOT / "btcterm"
        backup = ROOT / ".btcterm-previous"
        shutil.rmtree(backup, ignore_errors=True)
        shutil.copytree(pkg, backup)
        try:
            shutil.rmtree(pkg)
            shutil.copytree(src / "btcterm", pkg)
            for item in src.iterdir():
                if item.name == "btcterm":
                    continue
                dest = ROOT / item.name
                if item.is_dir():
                    shutil.copytree(item, dest, dirs_exist_ok=True)
                else:
                    shutil.copy2(item, dest)
        except Exception:
            shutil.rmtree(pkg, ignore_errors=True)
            shutil.copytree(backup, pkg)  # put the old version back
            raise
    # clean up folders left nested by earlier manual updates (btcterm\btcterm\btcterm)
    shutil.rmtree(pkg / "btcterm", ignore_errors=True)
    shutil.rmtree(ROOT / "tests" / "tests", ignore_errors=True)
    log("Installing dependencies")
    subprocess.run([sys.executable, "-m", "pip", "install", "-q", "-e", str(ROOT)], check=False,
                   capture_output=True)
    new = re.search(r'__version__\s*=\s*"([^"]+)"', (pkg / "__init__.py").read_text(encoding="utf-8")).group(1)
    log(f"Updated {__version__} -> {new}")
    return {"previous": __version__, "version": new}


def restart_app(argv: list[str] | None = None) -> None:
    """Start a fresh copy of the app (it takes over the port from this one)."""
    exe = Path(sys.executable)
    w = exe.with_name("pythonw.exe")
    py = str(w if sys.platform == "win32" and w.exists() else exe)
    args = argv or ["app", "--window"]
    kw = {"cwd": str(Path.cwd())}
    if sys.platform == "win32":
        kw["creationflags"] = 0x00000008 | 0x00000200  # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
    else:
        kw["start_new_session"] = True
    subprocess.Popen([py, "-m", "btcterm", *args], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **kw)
