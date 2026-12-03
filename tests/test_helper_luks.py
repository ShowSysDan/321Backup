"""Runs tests/helper_luks_check.sh: the real cryptsetup against disk-image files, through
the LUKS verbs of deploy/321backup-helper (key store, slots, tokens, in-place encryption,
new master key, crypto-erase). Needs root, cryptsetup, e2fsprogs; skipped otherwise.
Opening and mounting (device-mapper) are not covered here."""
import os
import shutil
import subprocess

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))


@pytest.mark.skipif(os.geteuid() != 0 or not shutil.which("cryptsetup") or not shutil.which("resize2fs"),
                    reason="needs root, cryptsetup and e2fsprogs")
def test_helper_luks_verbs():
    res = subprocess.run(["bash", os.path.join(HERE, "helper_luks_check.sh")], capture_output=True, text=True,
                         timeout=900)
    assert res.returncode == 0 and "ALL OK" in res.stdout, res.stdout[-4000:] + res.stderr[-4000:]
