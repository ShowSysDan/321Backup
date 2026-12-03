# 321Backup — notes for contributors

## Versioning (required for every change)
- Every change merged to `main` bumps `__version__` in `app/__version__.py`:
  patch (0.4.0 → 0.4.1) for fixes, minor (0.4.x → 0.5.0) for new features.
- Add a dated `## <version> — YYYY-MM-DD` section at the top of `CHANGELOG.md`, with
  upgrade steps when the helper, sudoers rule, systemd unit or a system package changed
  (those need `sudo ./install.sh`).
- Never reuse a released version number: headset's web UI shows `v<version>`, and that
  is how the operator tells which code is running.
- Also update the `__version__.py` line in `docs/DESIGN.md`.

## Tests
- `python3 -m pytest -q -p no:cacheprovider` (simulated drives, throw-away PostgreSQL).
- `sudo bash tests/helper_luks_check.sh` runs the root helper's LUKS verbs against real
  cryptsetup on image files.
