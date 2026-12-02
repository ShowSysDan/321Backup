#!/bin/bash
# install.sh — install or update 321Backup on headset (Ubuntu). Idempotent: run it
# again after every `git pull`.
#
#   sudo ./install.sh            install / update and (re)start the service
#   sudo ./install.sh --no-start install / update but leave the service stopped
#
# What it does (each step is skipped when already done):
#   1. checks the tools 321Backup needs (python3-venv, sudo, lsblk, mkfs.ext4, sgdisk/parted …)
#   2. creates the system user backup321 and the folders /var/lib/321backup, /mnt/321backup
#   3. creates the venv in this folder and installs requirements.txt
#   4. creates .env (random SECRET_KEY, TRUSTED_HOSTS from this machine's names) if missing
#   5. installs deploy/321backup-helper as /usr/local/sbin/321backup-helper (root:root 0755)
#   6. installs deploy/sudoers.321backup as /etc/sudoers.d/321backup after `visudo -cf`
#   7. creates the PostgreSQL role backup321 (SUPERUSER, peer auth) if it is missing
#   8. checks that backup321 can read SOURCE_ROOT and REFRESH_LOG
#   9. writes /etc/systemd/system/321backup.service from deploy/321backup.service
#      (gunicorn --workers 1 --threads 8 --timeout 300 on 0.0.0.0:5321), enables and starts it
#
# The app folder (this folder) must stay readable by backup321, e.g. /opt/321Backup.
set -euo pipefail
export LC_ALL=C

readonly SVC_USER=backup321
readonly STATE_DIR=/var/lib/321backup
readonly MOUNT_ROOT=/mnt/321backup
readonly HELPER_DST=/usr/local/sbin/321backup-helper
readonly SUDOERS_DST=/etc/sudoers.d/321backup
readonly UNIT_DST=/etc/systemd/system/321backup.service
readonly SERVICE=321backup
readonly PORT=5321

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
readonly APP_DIR
START=1

if [[ -t 1 ]]; then
    C_OK=$'\e[32m'; C_WARN=$'\e[33m'; C_ERR=$'\e[31m'; C_STEP=$'\e[1;36m'; C_OFF=$'\e[0m'
else
    C_OK=""; C_WARN=""; C_ERR=""; C_STEP=""; C_OFF=""
fi
WARNINGS=()
step() { echo; echo "${C_STEP}==> $*${C_OFF}"; }
ok()   { echo "  ${C_OK}ok${C_OFF}   $*"; }
info() { echo "       $*"; }
warn() { echo "  ${C_WARN}WARN${C_OFF} $*"; WARNINGS+=("$*"); }
die()  { echo "  ${C_ERR}FAIL${C_OFF} $*" >&2; exit 1; }

usage() {
    sed -n '2,8p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
    exit "${1:-0}"
}

for arg in "$@"; do
    case "$arg" in
        --no-start) START=0 ;;
        -h|--help)  usage 0 ;;
        *)          echo "unknown option: $arg" >&2; usage 1 ;;
    esac
done

[[ $EUID -eq 0 ]] || die "run as root: sudo $0"
[[ "$APP_DIR" =~ ^/[A-Za-z0-9._/-]+$ ]] || die "install folder '$APP_DIR' must be a plain path (no spaces)"
[[ -f "$APP_DIR/run.py" && -f "$APP_DIR/requirements.txt" ]] || die "$APP_DIR does not look like 321Backup"

# Value of KEY from .env (last assignment wins), without quotes; empty if unset.
env_get() {
    [[ -f "$APP_DIR/.env" ]] || return 0
    sed -n "s/^[[:space:]]*$1[[:space:]]*=[[:space:]]*//p" "$APP_DIR/.env" | tail -n 1 \
        | sed -e 's/^"\(.*\)"$/\1/' -e "s/^'\(.*\)'$/\1/"
}

as_svc() { runuser -u "$SVC_USER" -- "$@"; }

# ── 1. tools ─────────────────────────────────────────────────────────────
step "Checking required tools"
missing=()
for t in python3 sudo visudo lsblk wipefs mkfs.ext4 flock logger mountpoint runuser udevadm; do
    command -v "$t" >/dev/null 2>&1 || missing+=("$t")
done
((${#missing[@]} == 0)) || die "missing: ${missing[*]} (apt install python3 python3-venv sudo util-linux e2fsprogs udev)"
if command -v sgdisk >/dev/null 2>&1 || command -v parted >/dev/null 2>&1; then
    ok "partitioning tool present ($(command -v sgdisk || command -v parted))"
else
    die "neither sgdisk nor parted is installed (apt install gdisk)"
fi
python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)' \
    || die "python3 must be 3.10 or newer (found $(python3 -V 2>&1))"
python3 -c 'import venv, ensurepip' 2>/dev/null || die "python3 venv support missing (apt install python3-venv)"
ok "tools present"

# ── 2. user and folders ──────────────────────────────────────────────────
step "Service user and folders"
if id -u "$SVC_USER" >/dev/null 2>&1; then
    ok "user $SVC_USER exists"
else
    useradd --system --user-group --home-dir "$STATE_DIR" --no-create-home \
            --shell /usr/sbin/nologin --comment "321Backup service" "$SVC_USER"
    ok "created system user $SVC_USER"
fi
install -d -o "$SVC_USER" -g "$SVC_USER" -m 0750 "$STATE_DIR"
install -d -o root -g root -m 0755 "$MOUNT_ROOT"
ok "$STATE_DIR (app database, hold flag) and $MOUNT_ROOT (drive mounts)"
as_svc test -r "$APP_DIR/run.py" -a -x "$APP_DIR" \
    || die "$SVC_USER cannot read $APP_DIR; install 321Backup somewhere like /opt/321Backup"

# ── 3. venv ──────────────────────────────────────────────────────────────
step "Python virtualenv"
if [[ ! -x "$APP_DIR/venv/bin/python" ]]; then
    python3 -m venv "$APP_DIR/venv"
    ok "created $APP_DIR/venv"
fi
"$APP_DIR/venv/bin/python" -m pip install --quiet --disable-pip-version-check -r "$APP_DIR/requirements.txt"
"$APP_DIR/venv/bin/python" -c 'import flask, flask_sqlalchemy, sqlalchemy, apscheduler, gunicorn, dotenv' \
    || die "venv is missing packages after pip install"
ok "requirements installed ($("$APP_DIR/venv/bin/python" -V))"

# ── 4. .env ──────────────────────────────────────────────────────────────
step "Configuration (.env)"
if [[ ! -f "$APP_DIR/.env" ]]; then
    secret=$(python3 -c 'import secrets; print(secrets.token_hex(32))')
    hosts=$( { hostname; hostname -f 2>/dev/null || true; hostname -I 2>/dev/null | tr ' ' '\n'; } \
             | grep -v '^$' | sort -u | paste -sd, -)
    sed -e "s/^SECRET_KEY=.*/SECRET_KEY=$secret/" \
        -e "s/^FLASK_ENV=.*/FLASK_ENV=production/" \
        -e "s/^# TRUSTED_HOSTS=.*/TRUSTED_HOSTS=$hosts/" \
        "$APP_DIR/.env.example" > "$APP_DIR/.env"
    ok "created .env (TRUSTED_HOSTS=$hosts)"
else
    ok ".env exists (left as is)"
fi
chown root:"$SVC_USER" "$APP_DIR/.env"
chmod 0640 "$APP_DIR/.env"
case "$(env_get SECRET_KEY)" in
    ""|change-me*) die ".env: SECRET_KEY is not set to a random value" ;;
esac
[[ "$(env_get FLASK_ENV)" == production ]] || warn ".env: FLASK_ENV is not 'production'"
[[ -n "$(env_get TRUSTED_HOSTS)" ]] \
    || warn ".env: TRUSTED_HOSTS is not set; only localhost and this machine's own names/IPs are accepted"

# ── 5. helper ────────────────────────────────────────────────────────────
step "Privileged helper"
bash -n "$APP_DIR/deploy/321backup-helper" || die "deploy/321backup-helper has a syntax error"
install -o root -g root -m 0755 "$APP_DIR/deploy/321backup-helper" "$HELPER_DST"
ok "$HELPER_DST (root:root 0755)"

# ── 6. sudoers ───────────────────────────────────────────────────────────
step "sudoers"
tmp=$(mktemp)
trap 'rm -f "$tmp"' EXIT
cp "$APP_DIR/deploy/sudoers.321backup" "$tmp"
visudo -cf "$tmp" >/dev/null || die "deploy/sudoers.321backup does not pass visudo -cf"
install -o root -g root -m 0440 "$tmp" "$SUDOERS_DST"
visudo -c >/dev/null || die "sudoers configuration is invalid after installing $SUDOERS_DST"
as_svc sudo -n -l "$HELPER_DST" >/dev/null 2>&1 || die "$SVC_USER cannot run $HELPER_DST through sudo"
ok "$SUDOERS_DST: $SVC_USER may run only $HELPER_DST"

# ── 7. PostgreSQL role ───────────────────────────────────────────────────
step "PostgreSQL role $SVC_USER (local cluster only)"
pushd / >/dev/null          # psql as postgres/backup321 must not need access to this folder
if id -u postgres >/dev/null 2>&1 && command -v psql >/dev/null 2>&1; then
    have=$(runuser -u postgres -- psql -XAtq -c "SELECT 1 FROM pg_roles WHERE rolname = '$SVC_USER'" 2>/dev/null || echo error)
    if [[ "$have" == 1 ]]; then
        ok "role $SVC_USER exists"
    elif [[ "$have" == error ]]; then
        warn "cannot connect to the local PostgreSQL as postgres; create the role later: sudo -u postgres createuser --superuser $SVC_USER"
    else
        runuser -u postgres -- psql -XAtq -c "CREATE ROLE \"$SVC_USER\" LOGIN SUPERUSER" >/dev/null
        ok "created role $SVC_USER (SUPERUSER, peer authentication over the Unix socket)"
    fi
    if as_svc psql -XAtq -d postgres -c 'SELECT 1' >/dev/null 2>&1; then
        ok "$SVC_USER can connect to the local cluster"
    else
        warn "$SVC_USER cannot connect to the local cluster (check pg_hba.conf allows 'local all all peer')"
    fi
else
    warn "PostgreSQL (psql / postgres user) not found; verify and recovery restores will not work"
fi
popd >/dev/null
pgbin=/usr/lib/postgresql/17/bin
[[ -x "$pgbin/pg_restore" ]] || warn "$pgbin/pg_restore not found; set 'PostgreSQL bin directory' in Settings"

# ── 8. read access to the dumps and the refresh log ─────────────────────
step "Read access for $SVC_USER"
src=$(env_get SOURCE_ROOT); src=${src:-/home/pgbackups}
log=$(env_get REFRESH_LOG); log=${log:-/var/log/pg-refresh.log}
if [[ -d "$src" ]]; then
    if as_svc test -r "$src" -a -x "$src"; then
        newest=$(find "$src" -mindepth 1 -maxdepth 1 -type d -name '????-??-??' | sort | tail -n 1)
        if [[ -z "$newest" ]] || as_svc test -r "$newest" -a -x "$newest"; then
            ok "$src is readable"
        else
            warn "$SVC_USER cannot read $newest. Grant it: sudo setfacl -R -m u:$SVC_USER:rX $src && sudo setfacl -R -d -m u:$SVC_USER:rX $src"
        fi
    else
        warn "$SVC_USER cannot read $src. Grant it: sudo setfacl -R -m u:$SVC_USER:rX $src && sudo setfacl -R -d -m u:$SVC_USER:rX $src"
    fi
else
    warn "$src does not exist yet (it is written by refresh-test-db.sh)"
fi
if [[ -e "$log" ]]; then
    if as_svc test -r "$log"; then
        ok "$log is readable"
    else
        warn "$SVC_USER cannot read $log; every night shows 'unknown' and nothing is copied. Fix: sudo setfacl -m u:$SVC_USER:r $log (and in the logrotate config, if any)"
    fi
else
    warn "$log does not exist yet (written by refresh-test-db.sh)"
fi

# ── 9. systemd unit ──────────────────────────────────────────────────────
step "systemd service"
sed "s|/opt/321Backup|$APP_DIR|g" "$APP_DIR/deploy/321backup.service" > "$UNIT_DST.tmp"
grep -q -- '--workers 1 ' "$UNIT_DST.tmp" || die "the unit must run gunicorn with --workers 1"
chmod 0644 "$UNIT_DST.tmp"
mv "$UNIT_DST.tmp" "$UNIT_DST"
systemctl daemon-reload
systemctl enable "$SERVICE" >/dev/null 2>&1
ok "$UNIT_DST installed and enabled"
if ((START)); then
    systemctl restart "$SERVICE"
    for _ in $(seq 1 20); do
        systemctl is-active --quiet "$SERVICE" && break
        sleep 0.5
    done
    if systemctl is-active --quiet "$SERVICE"; then
        ok "$SERVICE is running"
    else
        warn "$SERVICE did not start; see: journalctl -u $SERVICE -n 50"
    fi
else
    info "not started (--no-start); start with: sudo systemctl start $SERVICE"
fi

# ── done ─────────────────────────────────────────────────────────────────
step "Done"
ip=$(hostname -I 2>/dev/null | awk '{print $1}')
info "Open http://${ip:-$(hostname)}:$PORT/ and check Settings (syslog, Uptime Kuma, schedule)."
info "Patch refresh-test-db.sh for the hold flag and checksums: $APP_DIR/docs/SCRIPT_PATCH.md"
info "Daily operation and troubleshooting: $APP_DIR/docs/OPERATIONS.md"
if ((${#WARNINGS[@]})); then
    echo
    echo "${C_WARN}${#WARNINGS[@]} warning(s):${C_OFF}"
    for w in "${WARNINGS[@]}"; do echo "  - $w"; done
fi
