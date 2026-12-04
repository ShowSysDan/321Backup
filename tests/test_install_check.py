from app.services import install_check as ic


def _cfg(tmp_path, backend="linux"):
    return {"DRIVE_BACKEND": backend, "HELPER_PATH": str(tmp_path / "helper")}


def test_sim_backend_never_warns(tmp_path):
    assert ic.helper_problem(_cfg(tmp_path, "sim")) is None


def test_missing_helper(tmp_path):
    assert "not installed" in ic.helper_problem(_cfg(tmp_path))


def test_same_helper_is_fine(tmp_path):
    (tmp_path / "helper").write_bytes(ic.REPO_HELPER.read_bytes())
    assert ic.helper_problem(_cfg(tmp_path)) is None


def test_old_helper_warns_and_cache_follows_changes(tmp_path):
    h = tmp_path / "helper"
    h.write_text("#!/bin/bash\nold\n")
    msg = ic.helper_problem(_cfg(tmp_path))
    assert msg and "install.sh" in msg
    h.write_bytes(ic.REPO_HELPER.read_bytes())
    assert ic.helper_problem(_cfg(tmp_path)) is None


def test_usage_hint():
    line = "321backup-helper: usage: /usr/local/sbin/321backup-helper probe <fsdev> | mount ..."
    hint = ic.helper_usage_hint("smart", line)
    assert "smart" in hint and "install.sh" in hint
    assert ic.helper_usage_hint("smart", "smartctl could not read /dev/sdc") is None


def test_linux_backend_maps_usage_error(monkeypatch):
    import subprocess
    from app.services.drives.linux import LinuxBackend
    from app.services.drives.base import DriveError
    import pytest
    b = LinuxBackend.__new__(LinuxBackend)
    b.helper = "/usr/local/sbin/321backup-helper"
    monkeypatch.setattr(b, "_run", lambda argv, timeout: subprocess.CompletedProcess(
        argv, 1, "", "321backup-helper: usage: /usr/local/sbin/321backup-helper probe <fsdev> | ...\n"))
    with pytest.raises(DriveError, match="does not know 'smart'"):
        b._helper("smart", "/dev/sdc")


def _root_cfg(tmp_path):
    return {"DRIVE_BACKEND": "linux", "HELPER_PATH": str(tmp_path / "helper"),
            "UNIT_PATH": str(tmp_path / "unit"), "REFRESH_SCRIPT_PATH": str(tmp_path / "refresh"),
            "HOLD_FLAG_PATH": "/srv/hold"}


def test_unit_and_refresh_script_drift(tmp_path):
    cfg = _root_cfg(tmp_path)
    (tmp_path / "helper").write_bytes(ic.REPO_HELPER.read_bytes())
    assert ic.install_problem(cfg) is None          # unit / refresh not installed: not ours to judge
    (tmp_path / "unit").write_bytes(ic._expected_unit())
    (tmp_path / "refresh").write_bytes(ic._expected_refresh("/srv/hold"))
    assert b"\nHOLD=/srv/hold " in (tmp_path / "refresh").read_bytes()
    assert ic.install_problem(cfg) is None
    (tmp_path / "unit").write_text("[Service]\nExecStart=old\n")
    msg = ic.install_problem(cfg)
    assert msg and str(tmp_path / "unit") in msg and "install.sh" in msg
    (tmp_path / "unit").write_bytes(ic._expected_unit())
    (tmp_path / "refresh").write_text("#!/bin/bash\nHOLD=/srv/hold   # old\npg_dump\n")
    assert str(tmp_path / "refresh") in ic.install_problem(cfg)
    # a refresh script that is not the 321Backup version is left alone (install.sh does too)
    (tmp_path / "refresh").write_text("#!/bin/bash\npg_dump\n")
    assert ic.install_problem(cfg) is None
    assert ic.install_problem({**cfg, "DRIVE_BACKEND": "sim"}) is None


def test_old_helper_alone_keeps_the_helper_message(tmp_path):
    cfg = _root_cfg(tmp_path)
    (tmp_path / "helper").write_text("#!/bin/bash\nold\n")
    assert "installed helper" in ic.install_problem(cfg)


def test_unit_template_has_prestart():
    unit = ic.REPO_UNIT.read_text()
    assert "ExecStartPre=/bin/bash @APP_DIR@/deploy/prestart.sh" in unit
    assert "ExecStartPre=+" not in unit.split("[Service]")[1], "prestart must never run as root"
