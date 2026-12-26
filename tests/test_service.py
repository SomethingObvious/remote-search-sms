import plistlib
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from remotesearch import service


def test_install_requires_existing_config(tmp_path: Path) -> None:
    with pytest.raises(SystemExit, match="No config file"):
        service.install(tmp_path / "missing.txt")


def test_linux_service_install_status_uninstall(tmp_path: Path) -> None:
    cfg = tmp_path / "config.txt"
    cfg.write_text("ALLOWED_SENDERS=+16045551234\n", encoding="utf-8")
    unit = tmp_path / "remote-search.service"
    with (
        patch("remotesearch.service.sys.platform", "linux"),
        patch("remotesearch.service._linux_unit_path", return_value=unit),
        patch("remotesearch.service._run_tool", return_value=None),
    ):
        assert "Not installed" in service.status()
        out = service.install(cfg)
        assert "Installed systemd user unit" in out
        assert unit.exists()
        content = unit.read_text(encoding="utf-8")
        assert service._systemd_escape(str(cfg.resolve())) in content
        assert "Installed (systemd user unit)" in service.status()
        assert "Removed systemd user unit" in service.uninstall()
        assert not unit.exists()


def test_macos_service_install_status_uninstall(tmp_path: Path) -> None:
    cfg = tmp_path / "config.txt"
    cfg.write_text("ALLOWED_SENDERS=+16045551234\n", encoding="utf-8")
    plist = tmp_path / "com.remotesearch.agent.plist"
    with (
        patch("remotesearch.service.sys.platform", "darwin"),
        patch("remotesearch.service._mac_plist_path", return_value=plist),
        patch("remotesearch.service._run_tool", return_value=None),
    ):
        assert "Not installed" in service.status()
        service.install(cfg)
        data = plistlib.loads(plist.read_bytes())
        assert data["Label"] == service.MAC_LABEL
        assert data["RunAtLoad"] is True
        assert str(cfg.resolve()) in data["ProgramArguments"]
        assert "Installed (LaunchAgent)" in service.status()
        assert "Removed LaunchAgent" in service.uninstall()
        assert not plist.exists()


def test_windows_service_install_status_uninstall(tmp_path: Path) -> None:
    cfg = tmp_path / "config.txt"
    cfg.write_text("ALLOWED_SENDERS=+16045551234\n", encoding="utf-8")
    store: dict[str, str] = {}

    class FakeWinreg:
        HKEY_CURRENT_USER = 1
        REG_SZ = 1
        KEY_SET_VALUE = 2

        @staticmethod
        def CreateKey(_root: int, _sub: str) -> MagicMock:  # noqa: N802
            return MagicMock(__enter__=lambda s: s, __exit__=lambda *a: None)

        @staticmethod
        def OpenKey(_root: int, _sub: str, *_a: object) -> MagicMock:  # noqa: N802
            return MagicMock(__enter__=lambda s: s, __exit__=lambda *a: None)

        @staticmethod
        def SetValueEx(_key: object, name: str, _res: int, _kind: int, val: str) -> None:  # noqa: N802
            store[name] = val

        @staticmethod
        def QueryValueEx(_key: object, name: str) -> tuple[str, int]:  # noqa: N802
            if name not in store:
                raise FileNotFoundError
            return store[name], 1

        @staticmethod
        def DeleteValue(_key: object, name: str) -> None:  # noqa: N802
            if name not in store:
                raise FileNotFoundError
            del store[name]

    with (
        patch("remotesearch.service.sys.platform", "win32"),
        patch.dict("sys.modules", {"winreg": FakeWinreg}),
    ):
        assert "Not installed" in service.status()
        assert "Installed Windows login startup" in service.install(cfg)
        assert service.WIN_VALUE_NAME in store
        assert "Installed (Windows Run)" in service.status()
        assert "Removed Windows login startup" in service.uninstall()
        assert "No Windows login startup" in service.uninstall()
