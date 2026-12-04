#!/bin/bash
# deploy/prestart.sh — run by systemd (ExecStartPre=) before EVERY start of 321backup, as
# the service user (never root). It does the parts of install.sh that need no root, so an
# ordinary upgrade is just:
#
#     cd ~/321Backup && git pull && sudo systemctl restart 321backup
#
# What it does, each step skipped when there is nothing to do:
#   1. takes group/other write permission away in the app folder (a umask 002 `git pull`
#      brings it back), for the files the service user owns
#   2. creates data/ (app database)
#   3. .env: appends a random SECRET_KEY / LOCAL_PG_USER when missing, keeps it 0600
#   4. venv/: creates it if missing and runs `pip install -r requirements.txt` when
#      requirements.txt (or the Python version) changed since the last install
# Database schema changes are applied by the app itself when it starts.
#
# It deliberately does NOT touch anything installed as root: the privileged helper, the
# sudoers rule, the systemd unit and the 02:00 refresh script. The service user can write
# this checkout (and the web app runs as that user), so installing root code from it on a
# restart would hand root to anyone who took over the app. Those files change only with
# `sudo ./install.sh`, which shows the diff first; the dashboard says when one of them is
# older than the checkout, and CHANGELOG.md says which versions need it.
#
# A failure here stops the start (the reason is in: journalctl -u 321backup).
set -euo pipefail
umask 022

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$APP_DIR"
me=$(id -un)
log() { echo "prestart: $*"; }
die() { echo "prestart: FAILED: $*" >&2; exit 1; }

[[ $EUID -ne 0 ]] || die "must run as the service user, not root"
[[ -f run.py && -f requirements.txt ]] || die "$APP_DIR does not look like 321Backup"

# ── 1. permissions ──────────────────────────────────────────────────────
n=$(find "$APP_DIR" -xdev ! -type l -user "$me" -perm /022 -print -exec chmod go-w {} + 2>/dev/null | wc -l)
((n == 0)) || log "removed group/other write permission from $n file(s) and folder(s) (umask 002 checkout)"
foreign=$(find "$APP_DIR" -xdev ! -type l ! -user "$me" -print 2>/dev/null | head -n 3)
if [[ -n "$foreign" ]]; then
    # Usually a `sudo git pull`. Not fatal for the app, but the next `git pull` fails.
    log "WARNING: files in $APP_DIR are not owned by $me (a 'sudo git pull'?), e.g.:"
    echo "$foreign" | sed 's/^/prestart:   /'
    log "fix: sudo chown -R $me:$(id -gn) $APP_DIR   (or run sudo ./install.sh)"
fi

# ── 2. folders ──────────────────────────────────────────────────────────
install -d -m 0750 "$APP_DIR/data"

# ── 3. .env ─────────────────────────────────────────────────────────────
env_file="$APP_DIR/.env"
[[ -f "$env_file" ]] || die "$env_file is missing: run sudo ./install.sh once (it creates it)"
env_get() {
    sed -n "s/^[[:space:]]*$1[[:space:]]*=[[:space:]]*//p" "$env_file" | tail -n 1 \
        | sed -e 's/[[:space:]][[:space:]]*#.*$//' -e 's/[[:space:]]*$//' \
              -e 's/^"\(.*\)"$/\1/' -e "s/^'\(.*\)'$/\1/"
}
case "$(env_get SECRET_KEY)" in
    ""|change-me*)
        printf '\n# added by prestart.sh %s\nSECRET_KEY=%s\n' "$(date +%F)" \
            "$(python3 -c 'import secrets; print(secrets.token_hex(32))')" >> "$env_file"
        log "appended a random SECRET_KEY to .env (it had none)" ;;
esac
if ! grep -Eq '^[[:space:]]*LOCAL_PG_USER[[:space:]]*=' "$env_file"; then
    printf '\n# added by prestart.sh %s: PostgreSQL role for restores (peer auth)\nLOCAL_PG_USER=%s\n' \
        "$(date +%F)" "$me" >> "$env_file"
    log "appended LOCAL_PG_USER=$me to .env"
fi
chmod 0600 "$env_file"

# ── 4. venv ─────────────────────────────────────────────────────────────
venv="$APP_DIR/venv"
stamp="$venv/.321backup-requirements"
if [[ ! -x "$venv/bin/python" ]]; then
    log "creating $venv"
    python3 -m venv "$venv" || die "python3 -m venv failed (apt install python3-venv)"
    rm -f "$stamp"
fi
want="$(sha256sum requirements.txt | cut -d' ' -f1) $("$venv/bin/python" -V 2>&1)"
if [[ "$(cat "$stamp" 2>/dev/null || true)" != "$want" ]]; then
    log "requirements.txt changed: pip install -r requirements.txt"
    "$venv/bin/python" -m pip install --quiet --disable-pip-version-check -r requirements.txt \
        || die "pip install -r requirements.txt failed (see above; no network?)"
    "$venv/bin/python" -W ignore -c 'import flask, flask_sqlalchemy, sqlalchemy, apscheduler, gunicorn, dotenv, asyncssh' \
        || die "venv is missing packages after pip install"
    echo "$want" > "$stamp"
    log "requirements installed"
fi

log "ready ($(sed -n 's/^__version__ = "\(.*\)"/v\1/p' app/__version__.py 2>/dev/null))"
