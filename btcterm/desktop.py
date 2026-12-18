"""Desktop integration: open the app in its own window and create shortcuts.

On Windows, `btcterm install-shortcut` puts "BTC Treasury Desk" in the Start
menu and on the desktop. Right-click either one and choose "Pin to taskbar"
(Windows doesn't let programs pin themselves).
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import webbrowser
from pathlib import Path

APP_NAME = "BTC Treasury Desk"
ICON = Path(__file__).with_name("web") / "static" / "icon.ico"


def _browser_for_app_mode() -> str | None:
    """Edge or Chrome can open a URL as a standalone app window (--app)."""
    if sys.platform == "win32":
        roots = [os.environ.get(k, "") for k in ("PROGRAMFILES(X86)", "PROGRAMFILES", "LOCALAPPDATA")]
        rel = [r"Microsoft\Edge\Application\msedge.exe", r"Google\Chrome\Application\chrome.exe"]
        for r in rel:
            for root in roots:
                p = Path(root) / r
                if root and p.exists():
                    return str(p)
        return shutil.which("msedge") or shutil.which("chrome")
    if sys.platform == "darwin":
        for p in ("/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
                  "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"):
            if Path(p).exists():
                return p
        return None
    for name in ("microsoft-edge", "google-chrome", "chromium", "chromium-browser"):
        if shutil.which(name):
            return shutil.which(name)
    return None


def open_window(url: str) -> None:
    exe = _browser_for_app_mode()
    if exe:
        try:
            subprocess.Popen([exe, f"--app={url}", "--window-size=1500,950"],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return
        except OSError:
            pass
    webbrowser.open(url)


def _pythonw() -> str:
    """The console-less interpreter on Windows, so no black window stays open."""
    exe = Path(sys.executable)
    w = exe.with_name("pythonw.exe")
    return str(w if w.exists() else exe)


def install_shortcut(workdir: Path) -> list[str]:
    if sys.platform != "win32":
        raise RuntimeError("Shortcuts are created on Windows only. On a Mac, run `btcterm app --window` and keep "
                           "the window in the Dock (right-click its Dock icon → Options → Keep in Dock).")
    target = _pythonw()
    args = "-m btcterm app --window"
    made = []
    places = [
        Path(os.environ["APPDATA"]) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / f"{APP_NAME}.lnk",
        Path.home() / "Desktop" / f"{APP_NAME}.lnk",
    ]
    for lnk in places:
        lnk.parent.mkdir(parents=True, exist_ok=True)
        ps = (
            "$s = (New-Object -ComObject WScript.Shell).CreateShortcut($env:BT_LNK); "
            "$s.TargetPath = $env:BT_TARGET; $s.Arguments = $env:BT_ARGS; "
            "$s.WorkingDirectory = $env:BT_DIR; $s.IconLocation = $env:BT_ICON; "
            "$s.Description = 'MSTR, BTC and preferreds market terminal'; $s.Save()"
        )
        env = {**os.environ, "BT_LNK": str(lnk), "BT_TARGET": target, "BT_ARGS": args,
               "BT_DIR": str(workdir), "BT_ICON": str(ICON)}
        subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
                       check=True, env=env, capture_output=True)
        made.append(str(lnk))
    return made
