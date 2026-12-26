"""Install, inspect, or remove a login auto-start entry on Windows, macOS, or Linux."""

import os
import plistlib
import shutil
import subprocess
import sys
from pathlib import Path

SERVICE_NAME = "remote-search"
MAC_LABEL = "com.remotesearch.agent"
WIN_RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
WIN_VALUE_NAME = "RemoteSearch"


def _python_for_service() -> Path:
    # Do not call .resolve(), which follows venv symlinks out to the system Python.
    exe = Path(os.path.abspath(sys.executable))  # noqa: PTH100
    if sys.platform == "win32":
        pythonw = exe.with_name("pythonw.exe")
        if pythonw.exists():
            return pythonw
    return exe


def _systemd_escape(value: str) -> str:
    if "\n" in value or "\r" in value:
        raise SystemExit(f"Path cannot contain a line break: {value!r}")
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%")


def _command(config_path: Path, log_path: Path) -> list[str]:
    return [
        str(_python_for_service()),
        "-m",
        "remotesearch",
        "run",
        "--config",
        str(config_path),
        "--log",
        str(log_path),
    ]


def _win_command_line(config_path: Path, log_path: Path) -> str:
    return subprocess.list2cmdline(_command(config_path, log_path))


def _mac_plist_path() -> Path:
    return Path.home() / "Library" / "LaunchAgents" / f"{MAC_LABEL}.plist"


def _linux_unit_path() -> Path:
    return Path.home() / ".config" / "systemd" / "user" / f"{SERVICE_NAME}.service"


def _run_tool(name: str, *args: str) -> subprocess.CompletedProcess[str] | None:
    tool = shutil.which(name)
    if not tool:
        return None
    return subprocess.run(  # noqa: S603
        [tool, *args],
        check=False,
        capture_output=True,
        text=True,
    )


def install(config_path: str | Path, log_path: str | Path | None = None) -> str:
    """Register remote-search to start at login for the current user."""
    cfg = Path(config_path).resolve()
    if not cfg.exists():
        raise SystemExit(f"No config file at {cfg}. Run 'remote-search setup' first to create it.")
    log = Path(log_path).resolve() if log_path else cfg.parent / "remote-search.log"

    if sys.platform == "win32":
        import winreg

        value = _win_command_line(cfg, log)
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, WIN_RUN_KEY) as key:
            winreg.SetValueEx(key, WIN_VALUE_NAME, 0, winreg.REG_SZ, value)
        return (
            f"Installed Windows login startup ({WIN_VALUE_NAME}).\n"
            f"Config: {cfg}\nLog: {log}\n"
            "It will start at your next login (or run 'remote-search run' now)."
        )

    if sys.platform == "darwin":
        plist_path = _mac_plist_path()
        plist_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "Label": MAC_LABEL,
            "ProgramArguments": _command(cfg, log),
            "WorkingDirectory": str(cfg.parent),
            "RunAtLoad": True,
        }
        plist_path.write_bytes(plistlib.dumps(payload))
        uid = os.getuid() if hasattr(os, "getuid") else 0
        domain = f"gui/{uid}"
        _run_tool("launchctl", "bootout", domain, str(plist_path))
        res = _run_tool("launchctl", "bootstrap", domain, str(plist_path))
        note = (
            "Started via launchctl." if res and res.returncode == 0 else "Saved LaunchAgent plist."
        )
        return f"{note}\nPlist: {plist_path}\nConfig: {cfg}\nLog: {log}"

    unit_path = _linux_unit_path()
    unit_path.parent.mkdir(parents=True, exist_ok=True)
    exec_start = " ".join(f'"{_systemd_escape(arg)}"' for arg in _command(cfg, log))
    workdir = _systemd_escape(str(cfg.parent))
    unit = (
        "[Unit]\n"
        "Description=Remote Search over SMS\n"
        "After=network-online.target\n\n"
        "[Service]\n"
        f"WorkingDirectory={workdir}\n"
        f"ExecStart={exec_start}\n\n"
        "[Install]\n"
        "WantedBy=default.target\n"
    )
    unit_path.write_text(unit, encoding="utf-8")
    _run_tool("systemctl", "--user", "daemon-reload")
    _run_tool("systemctl", "--user", "enable", "--now", SERVICE_NAME)
    return (
        f"Installed systemd user unit at {unit_path}.\n"
        f"Config: {cfg}\nLog: {log}\n"
        "Run 'loginctl enable-linger' if you want it to stay up while logged out."
    )


def uninstall() -> str:
    """Remove the login auto-start entry for the current user."""
    if sys.platform == "win32":
        import winreg

        try:
            with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER, WIN_RUN_KEY, 0, winreg.KEY_SET_VALUE
            ) as key:
                winreg.DeleteValue(key, WIN_VALUE_NAME)
        except FileNotFoundError:
            return "No Windows login startup entry was installed."
        return f"Removed Windows login startup ({WIN_VALUE_NAME})."

    if sys.platform == "darwin":
        plist_path = _mac_plist_path()
        uid = os.getuid() if hasattr(os, "getuid") else 0
        if plist_path.exists():
            _run_tool("launchctl", "bootout", f"gui/{uid}", str(plist_path))
            plist_path.unlink()
            return f"Removed LaunchAgent at {plist_path}."
        return "No LaunchAgent was installed."

    unit_path = _linux_unit_path()
    _run_tool("systemctl", "--user", "disable", "--now", SERVICE_NAME)
    if unit_path.exists():
        unit_path.unlink()
        _run_tool("systemctl", "--user", "daemon-reload")
        return f"Removed systemd user unit at {unit_path}."
    return "No systemd user unit was installed."


def status() -> str:
    """Report whether the login auto-start entry is installed."""
    if sys.platform == "win32":
        import winreg

        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, WIN_RUN_KEY) as key:
                value, _ = winreg.QueryValueEx(key, WIN_VALUE_NAME)
        except FileNotFoundError:
            return "Not installed (Windows Run registry entry absent)."
        return f"Installed (Windows Run): {value}"

    if sys.platform == "darwin":
        plist_path = _mac_plist_path()
        if not plist_path.exists():
            return f"Not installed ({plist_path} does not exist)."
        return f"Installed (LaunchAgent): {plist_path}"

    unit_path = _linux_unit_path()
    if not unit_path.exists():
        return f"Not installed ({unit_path} does not exist)."
    active = ""
    res = _run_tool("systemctl", "--user", "is-active", SERVICE_NAME)
    if res and res.stdout.strip():
        active = f" ({res.stdout.strip()})"
    return f"Installed (systemd user unit){active}: {unit_path}"
