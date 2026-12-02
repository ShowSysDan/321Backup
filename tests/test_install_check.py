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
