#!/bin/bash
# install.sh — install, upgrade or remove 321Backup on headset (Debian/Ubuntu).
#
#   cd ~/321Backup && sudo ./install.sh            install / upgrade, then (re)start the service
#   sudo ./install.sh --no-start                   install / upgrade, leave the service stopped
#   sudo ./install.sh --user NAME                  run the service as NAME instead of you
#   sudo ./install.sh --uninstall                  remove the service, helper and sudoers rule
#                                                  (keeps the app folder, data, .env and drives)
#   sudo ./install.sh --force                      install even while a job runs, or with
#                                                  uncommitted changes to install.sh / deploy/
#   sudo ./install.sh --yes                        do not ask before installing a changed
#                                                  helper, sudoers rule or refresh script
#   sudo ./install.sh --skip-refresh-script        leave /usr/local/bin/refresh-test-db.sh alone
#
# 321Backup runs from this folder (the git checkout in your home, e.g. /home/you/321Backup)
# as the user who ran `sudo` (no separate system user). Running it again is the upgrade:
# every step is skipped or repeated safely. What it does:
#   0. refuses while a 321Backup job is running or queued (a restart would kill it);
#      removes group/other write permission in the app folder (umask 002 checkouts) and
#      hands root-owned leftovers back to the run user; refuses root-run files (install.sh,
#      deploy/) that differ from the git checkout; a changed helper, sudoers rule or
#      refresh script is shown and confirmed
#   1. checks the tools 321Backup needs (python3-venv, sudo, lsblk, mkfs.ext4, sgdisk/parted …)
#   2. creates data/ (SQLite app database) here, /var/lib/321backup (hold flag) owned by the
#      run user, and /mnt/321backup (drive mounts, root-owned)
#   3. creates venv/ here as the run user and installs requirements.txt
#   4. creates .env (random SECRET_KEY, LOCAL_PG_USER, TRUSTED_HOSTS) if missing; never
#      overwrites an existing one, only appends SECRET_KEY / LOCAL_PG_USER when they are missing
#   5. installs deploy/321backup-helper as /usr/local/sbin/321backup-helper (root:root 0755),
#      /etc/321backup/helper.conf (dock pin, empty at first) and /etc/321backup/install-id,
#      and (with cryptsetup) headset's drive key in /etc/321backup/keys (root-only)
#   6. installs the sudoers rule /etc/sudoers.d/321backup (run user → helper only) after visudo -cf
#   7. creates the PostgreSQL role named after the run user (SUPERUSER, peer auth) if missing
#   8. checks the run user can read SOURCE_ROOT and REFRESH_LOG, and grants it with ACLs if not;
#      warns when a logrotate rule would re-create the log without that ACL
#   8b. installs deploy/refresh-test-db.sh (the 02:00 refresh with the 321Backup SHA256SUMS
#      and hold-flag additions) as /usr/local/bin/refresh-test-db.sh: shows the diff against
#      the installed script, asks, keeps a dated backup, never while the refresh is running
#   9. writes /etc/systemd/system/321backup.service from deploy/321backup.service, enables
#      and (re)starts it, and prints the address of the web page
set -euo pipefail
export LC_ALL=C

readonly SERVICE=321backup
readonly PORT=5321
readonly STATE_DIR=/var/lib/321backup
readonly MOUNT_ROOT=/mnt/321backup
readonly ETC_DIR=/etc/321backup
readonly HELPER_DST=/usr/local/sbin/321backup-helper
readonly SUDOERS_DST=/etc/sudoers.d/321backup
readonly UNIT_DST=/etc/systemd/system/321backup.service
readonly REFRESH_DST=/usr/local/bin/refresh-test-db.sh
readonly REFRESH_CRON=/etc/cron.d/pg-refresh
readonly OLD_DB=/var/lib/321backup/321backup.db     # default app database before 0.2.0

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
readonly APP_DIR
START=1
UNINSTALL=0
FORCE=0
ASSUME_YES=0
SKIP_REFRESH=0
RUN_USER=${SUDO_USER:-}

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
    sed -n '4,13p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
    exit "${1:-0}"
}

while (($#)); do
    case "$1" in
        --no-start)  START=0 ;;
        --uninstall) UNINSTALL=1 ;;
        --force)     FORCE=1 ;;
        --yes|-y)    ASSUME_YES=1 ;;
        --skip-refresh-script) SKIP_REFRESH=1 ;;
        --user)      [[ $# -ge 2 ]] || usage 1; RUN_USER=$2; shift ;;
        --user=*)    RUN_USER=${1#--user=} ;;
        -h|--help)   usage 0 ;;
        *)           echo "unknown option: $1" >&2; usage 1 ;;
    esac
    shift
done

[[ $EUID -eq 0 ]] || die "run it with sudo: sudo $0"

# ── --uninstall ──────────────────────────────────────────────────────────
if ((UNINSTALL)); then
    step "Removing the 321Backup service"
    if [[ -f "$UNIT_DST" ]]; then
        systemctl disable --now "$SERVICE" >/dev/null 2>&1 || true
        rm -f "$UNIT_DST"
        systemctl daemon-reload
        ok "stopped and removed $UNIT_DST"
    else
        ok "no $UNIT_DST"
    fi
    # The app unmounts drives when a job ends; unmount anything still left so the
    # drives can be pulled safely.
    while read -r target; do
        [[ "$target" == "$MOUNT_ROOT"/* ]] || continue
        sync -f "$target" 2>/dev/null || sync
        if umount "$target" 2>/dev/null; then
            rmdir "$target" 2>/dev/null || true
            ok "unmounted $target"
        else
            warn "could not unmount $target (busy?); unmount it before pulling that drive"
        fi
    done < <(findmnt -rn -o TARGET 2>/dev/null || true)
    rm -f "$SUDOERS_DST" && ok "removed $SUDOERS_DST"
    rm -f "$HELPER_DST" && ok "removed $HELPER_DST"
    if [[ -e "$STATE_DIR/hold-refresh" ]]; then
        warn "the 02:00 refresh hold is still SET ($STATE_DIR/hold-refresh): the patched refresh-test-db.sh skips every night until you delete that file"
    fi
    step "Left in place (remove by hand if you really want them gone)"
    info "$APP_DIR (code, venv/, .env, data/321backup.db = settings and history)"
    info "$STATE_DIR (hold flag), $MOUNT_ROOT (empty mount folder)"
    info "$ETC_DIR (dock pin and install-id: keep install-id if you may reinstall,"
    info "  so drives initialized here are recognized again)"
    info "the PostgreSQL role, the read ACLs on the dump folder and refresh log,"
    info "  and every backup on the SSDs"
    info "$REFRESH_DST (the 02:00 refresh with the 321Backup additions). It works the same"
    info "  without 321Backup (no hold file = normal refresh). To go back to the original:"
    orig=$(find "$(dirname "$REFRESH_DST")" -maxdepth 1 -name "$(basename "$REFRESH_DST").pre-321backup*" 2>/dev/null | sort | head -n 1)
    info "  sudo cp -a ${orig:-<backup>} $REFRESH_DST   (see $APP_DIR/docs/SCRIPT_PATCH.md)"
    if ((${#WARNINGS[@]})); then
        echo; echo "${C_WARN}${#WARNINGS[@]} warning(s):${C_OFF}"
        for w in "${WARNINGS[@]}"; do echo "  - $w"; done
    fi
    exit 0
fi

# ── who runs it, and where ───────────────────────────────────────────────
[[ -n "$RUN_USER" && "$RUN_USER" != root ]] \
    || die "run it with sudo from your own account (sudo ./install.sh), or name the user: sudo ./install.sh --user NAME. The service does not run as root."
[[ "$RUN_USER" =~ ^[a-z_][a-z0-9_-]{0,31}$ ]] || die "user name '$RUN_USER' is not a plain Linux user name"
id -u "$RUN_USER" >/dev/null 2>&1 || die "user '$RUN_USER' does not exist"
[[ "$(id -u "$RUN_USER")" != 0 ]] || die "the service must not run as a uid 0 account"
RUN_GROUP=$(id -gn "$RUN_USER")
RUN_HOME=$(getent passwd "$RUN_USER" | cut -d: -f6)
readonly RUN_USER RUN_GROUP RUN_HOME

[[ "$APP_DIR" =~ ^/[A-Za-z0-9._/-]+$ ]] || die "app folder '$APP_DIR' must be a plain path (no spaces or special characters)"
[[ -f "$APP_DIR/run.py" && -f "$APP_DIR/requirements.txt" && -f "$APP_DIR/deploy/321backup-helper" ]] \
    || die "$APP_DIR does not look like 321Backup"
[[ "$(stat -c %U "$APP_DIR")" == "$RUN_USER" ]] \
    || die "$APP_DIR is owned by $(stat -c %U "$APP_DIR"), not $RUN_USER. Clone 321Backup as $RUN_USER (git clone … ~/321Backup) and run sudo ./install.sh from there."
[[ "$APP_DIR" == "$RUN_HOME"/* ]] || info "note: $APP_DIR is not inside $RUN_HOME (that is fine, but unusual)"

# Run a command as the run user, with its own HOME, from a neutral folder.
as_user() { (cd / && runuser -u "$RUN_USER" -- env HOME="$RUN_HOME" "$@"); }

# Value of KEY from .env (last assignment wins), without quotes or a trailing " # comment";
# empty if unset. (systemd itself keeps such a comment as part of the value: the app then
# refuses the setting and shows a banner, and the check below warns about it.)
env_get() {
    [[ -f "$APP_DIR/.env" ]] || return 0
    sed -n "s/^[[:space:]]*$1[[:space:]]*=[[:space:]]*//p" "$APP_DIR/.env" | tail -n 1 \
        | sed -e 's/[[:space:]][[:space:]]*#.*$//' -e 's/[[:space:]]*$//' \
              -e 's/^"\(.*\)"$/\1/' -e "s/^'\(.*\)'$/\1/"
}

echo "321Backup: app folder $APP_DIR, service user $RUN_USER (group $RUN_GROUP)"

# ── 0. safety checks before changing anything ───────────────────────────
step "Safety checks"
# a) A restart kills a running job (a recovery restore half done, a sync mid-copy).
app_db() {
    local url
    url=$(env_get DATABASE_URL)
    if [[ "$url" == sqlite:///* ]]; then echo "${url#sqlite:///}"; return; fi
    [[ -f "$APP_DIR/data/321backup.db" ]] && { echo "$APP_DIR/data/321backup.db"; return; }
    [[ -f "$OLD_DB" ]] && echo "$OLD_DB"
}
db_path=$(app_db || true)
if [[ -n "$db_path" && -f "$db_path" ]] && systemctl is-active --quiet "$SERVICE" 2>/dev/null; then
    busy=$(python3 - "$db_path" <<'PY' 2>/dev/null || true
import sqlite3, sys
try:
    c = sqlite3.connect(f"file:{sys.argv[1]}?mode=ro", uri=True, timeout=5)
    rows = c.execute("SELECT id, kind, status FROM jobs WHERE status IN ('running', 'queued') ORDER BY id").fetchall()
    print(", ".join(f"#{i} {k} ({s})" for i, k, s in rows))
except Exception:
    pass
PY
)
    if [[ -n "$busy" ]]; then
        if ((FORCE)); then
            warn "jobs still running or queued: $busy. --force given: they are interrupted by the restart"
        else
            die "321Backup is busy: $busy. Restarting now would interrupt it (a restore would be left half done). Wait until it finishes (dashboard, Jobs page), or run again with --force."
        fi
    else
        ok "no job is running or queued"
    fi
else
    ok "service not running (or no app database yet): no job to interrupt"
fi

# b) install.sh and deploy/ are installed as ROOT (helper, sudoers rule, unit), but they
# live in a folder the service user (and so the login-less web app) can write. Refuse
# copies others can write, and anything that differs from the git checkout.
root_files=("$APP_DIR/install.sh" "$APP_DIR/deploy/321backup-helper" "$APP_DIR/deploy/sudoers.321backup" "$APP_DIR/deploy/321backup.service" "$APP_DIR/deploy/refresh-test-db.sh")
# A umask of 002 (the Debian/Ubuntu default for users with their own group) makes git checkouts group-writable (775/664), so every
# `git pull` brings that back. Fix it here instead of failing: as root, take write access
# away from group and others across the app folder, and give files left owned by root
# (e.g. after a `sudo git pull`) back to the run user so later pulls work. A file owned
# by any third user is still refused: someone else changed it.
for f in "${root_files[@]}" "$APP_DIR/deploy" "$APP_DIR"; do
    [[ -e "$f" ]] || die "$f is missing"
    [[ ! -L "$f" ]] || die "$f is a symbolic link; refusing to install it as root"
done
foreign=$(find "$APP_DIR" -xdev \( -path "$APP_DIR/venv" -o -path "$APP_DIR/data" \) -prune -o \
          ! -user "$RUN_USER" ! -user root -print 2>/dev/null | head -n 5)
[[ -z "$foreign" ]] || die "files in $APP_DIR belong to another user (first ones below); check who changed them, then: sudo chown -R $RUN_USER:$RUN_GROUP $APP_DIR"$'\n'"$foreign"
n_root=$(find "$APP_DIR" -xdev -user root ! -type l -print 2>/dev/null | wc -l)
if ((n_root > 0)); then
    find "$APP_DIR" -xdev -user root ! -type l -exec chown "$RUN_USER:$RUN_GROUP" {} +
    info "gave $n_root root-owned file(s) in $APP_DIR back to $RUN_USER (left by a sudo git pull?)"
fi
n_gw=$(find "$APP_DIR" -xdev ! -type l -perm /022 -print 2>/dev/null | wc -l)
if ((n_gw > 0)); then
    find "$APP_DIR" -xdev ! -type l -perm /022 -exec chmod go-w {} +
    info "removed group/other write permission from $n_gw file(s) and folder(s) (umask 002 checkout)"
fi
for f in "${root_files[@]}" "$APP_DIR/deploy" "$APP_DIR"; do
    perm=$(stat -c '%a' "$f")
    (( (8#$perm & 8#022) == 0 )) || die "$f is still writable by group or others (mode $perm) after chmod go-w"
done
ok "install.sh and deploy/ are writable only by their owner"
if command -v git >/dev/null 2>&1 && [[ -d "$APP_DIR/.git" ]]; then
    if changed=$(as_user git -C "$APP_DIR" status --porcelain -- install.sh deploy/ 2>/dev/null); then
        if [[ -n "$changed" ]]; then
            if ((FORCE)); then
                warn "uncommitted changes to files installed as root (--force given):"$'\n'"$changed"
            else
                echo "$changed" | sed 's/^/       /'
                die "install.sh or deploy/ differ from the git checkout (above). These files run or are installed as root: check them (git -C $APP_DIR diff -- install.sh deploy/), then commit or 'git checkout -- install.sh deploy/', or run again with --force."
            fi
        else
            ok "install.sh and deploy/ match the git checkout ($(as_user git -C "$APP_DIR" log -1 --format='%h %cs' 2>/dev/null || echo '?'))"
        fi
    else
        warn "could not ask git whether install.sh / deploy/ were changed; check them yourself"
    fi
else
    warn "not a git checkout: cannot check install.sh / deploy/ against it"
fi

# Ask before replacing root-run code with something different (shows the change).
confirm_change() {    # confirm_change <installed file> <new file> <what>
    local cur=$1 new=$2 what=$3
    [[ -f "$cur" ]] || return 0
    cmp -s "$cur" "$new" && return 0
    echo "       The $what changes (installed as root):"
    diff -u "$cur" "$new" | sed 's/^/       /' | head -n 200 || true
    if ((ASSUME_YES)); then
        info "--yes given: installing it"
        return 0
    fi
    if [[ -t 0 ]]; then
        local answer
        read -r -p "       Install this new $what? [y/N] " answer
        [[ "$answer" == [yY]* ]] && return 0
        die "not installed: the $what was not confirmed"
    fi
    die "the $what changes and there is no terminal to confirm it; read the diff above and run again with --yes"
}

# ── 1. tools ─────────────────────────────────────────────────────────────
step "Checking required tools"
missing=()
for t in python3 sudo visudo lsblk wipefs mkfs.ext4 e2fsck debugfs blkid findmnt flock logger mountpoint runuser udevadm cmp getent smartctl timeout; do
    command -v "$t" >/dev/null 2>&1 || missing+=("$t")
done
((${#missing[@]} == 0)) || die "missing: ${missing[*]} (apt install python3 python3-venv sudo util-linux e2fsprogs udev smartmontools coreutils)"
# Drive health (SMART) reads the SSDs through the dock with smartctl -d sat (smartmontools 7.x).
ok "smartctl present ($(smartctl --version 2>/dev/null | head -n1 | awk '{print $1, $2}'))"
if command -v sgdisk >/dev/null 2>&1 || command -v parted >/dev/null 2>&1; then
    ok "partitioning tool present ($(command -v sgdisk || command -v parted))"
else
    die "neither sgdisk nor parted is installed (apt install gdisk)"
fi
python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)' \
    || die "python3 must be 3.10 or newer (found $(python3 -V 2>&1))"
python3 -c 'import venv, ensurepip' 2>/dev/null || die "python3 venv support missing (apt install python3-venv)"
command -v setfacl >/dev/null 2>&1 || info "setfacl not found (apt install acl); read access is then only checked, not granted"
ok "tools present"

# ── 2. folders ───────────────────────────────────────────────────────────
step "Folders"
install -d -o "$RUN_USER" -g "$RUN_GROUP" -m 0750 "$APP_DIR/data"
ok "$APP_DIR/data (app database)"
# The hold flag lives outside the home folder so the 02:00 refresh script (root) finds it
# at a fixed path. 0755: the flag must stay readable by root and postgres.
if [[ -d "$STATE_DIR" && "$(stat -c %U "$STATE_DIR")" != "$RUN_USER" ]]; then
    # Upgrade from an install that ran as another user (backup321): stop it first, so it
    # does not lose write access to its own files while it is still running.
    if systemctl is-active --quiet "$SERVICE" 2>/dev/null; then
        systemctl stop "$SERVICE" && info "stopped the running $SERVICE (it ran as $(stat -c %U "$STATE_DIR"))"
    fi
    chown -R "$RUN_USER:$RUN_GROUP" "$STATE_DIR"
    info "$STATE_DIR was owned by another user; now owned by $RUN_USER"
fi
install -d -o "$RUN_USER" -g "$RUN_GROUP" -m 0755 "$STATE_DIR"
ok "$STATE_DIR (02:00 refresh hold flag)"
install -d -o root -g root -m 0755 "$MOUNT_ROOT"
mnt_stat=$(stat -c '%u %a' "$MOUNT_ROOT")
[[ "$mnt_stat" == "0 755" ]] || { chown root:root "$MOUNT_ROOT"; chmod 0755 "$MOUNT_ROOT"; warn "$MOUNT_ROOT reset to root:root 0755"; }
ok "$MOUNT_ROOT (drive mounts, root-owned)"

# ── 3. venv ──────────────────────────────────────────────────────────────
step "Python virtualenv"
if [[ -d "$APP_DIR/venv" && "$(stat -c %U "$APP_DIR/venv")" != "$RUN_USER" ]]; then
    chown -R "$RUN_USER:$RUN_GROUP" "$APP_DIR/venv"
    info "venv/ was owned by another user; now owned by $RUN_USER"
fi
if [[ ! -x "$APP_DIR/venv/bin/python" ]]; then
    as_user python3 -m venv "$APP_DIR/venv"
    ok "created $APP_DIR/venv"
fi
as_user "$APP_DIR/venv/bin/python" -m pip install --quiet --disable-pip-version-check -r "$APP_DIR/requirements.txt" \
    || die "pip install -r requirements.txt failed (see above)"
as_user "$APP_DIR/venv/bin/python" -c 'import flask, flask_sqlalchemy, sqlalchemy, apscheduler, gunicorn, dotenv, asyncssh' \
    || die "venv is missing packages after pip install"
ok "requirements installed ($("$APP_DIR/venv/bin/python" -V))"

# ── 4. .env ──────────────────────────────────────────────────────────────
step "Configuration (.env)"
env_file="$APP_DIR/.env"
if [[ ! -f "$env_file" ]]; then
    secret=$(python3 -c 'import secrets; print(secrets.token_hex(32))')
    hosts=$( { hostname; hostname -f 2>/dev/null || true; hostname -I 2>/dev/null | tr ' ' '\n'; } \
             | grep -v '^$' | sort -u | paste -sd, -)
    sed -e "s/^SECRET_KEY=.*/SECRET_KEY=$secret/" \
        -e "s/^FLASK_ENV=.*/FLASK_ENV=production/" \
        -e "s/^LOCAL_PG_USER=.*/LOCAL_PG_USER=$RUN_USER/" \
        -e "s/^# TRUSTED_HOSTS=.*/TRUSTED_HOSTS=$hosts/" \
        "$APP_DIR/.env.example" > "$env_file"
    ok "created .env (LOCAL_PG_USER=$RUN_USER, TRUSTED_HOSTS=$hosts)"
else
    ok ".env exists (not overwritten)"
    case "$(env_get SECRET_KEY)" in
        ""|change-me*)
            printf '\n# added by install.sh %s\nSECRET_KEY=%s\n' "$(date +%F)" \
                "$(python3 -c 'import secrets; print(secrets.token_hex(32))')" >> "$env_file"
            ok "appended a random SECRET_KEY to .env (it had none)" ;;
    esac
    if ! grep -Eq '^[[:space:]]*LOCAL_PG_USER[[:space:]]*=' "$env_file"; then
        printf '\n# added by install.sh %s: PostgreSQL role for restores (peer auth)\nLOCAL_PG_USER=%s\n' \
            "$(date +%F)" "$RUN_USER" >> "$env_file"
        ok "appended LOCAL_PG_USER=$RUN_USER to .env"
    elif [[ "$(env_get LOCAL_PG_USER)" != "$RUN_USER" ]]; then
        warn ".env: LOCAL_PG_USER=$(env_get LOCAL_PG_USER), but the service runs as $RUN_USER. Peer authentication only lets $RUN_USER log in as role $RUN_USER: set LOCAL_PG_USER=$RUN_USER unless you configured something else on purpose."
    fi
fi
chown "$RUN_USER:$RUN_GROUP" "$env_file"
chmod 0600 "$env_file"
[[ -n "$(env_get TRUSTED_HOSTS)" ]] \
    || warn ".env: TRUSTED_HOSTS is not set; only localhost and this machine's own names/IPs are accepted"
# systemd's EnvironmentFile= keeps "KEY=value   # comment" as the whole value.
if inline=$(grep -nE '^[[:space:]]*[A-Za-z_][A-Za-z0-9_]*[[:space:]]*=.*[[:space:]]#' "$env_file"); then
    warn ".env has a comment on the same line as a setting (systemd keeps it as part of the value, and 321Backup then ignores that setting): put each comment on its own line. Lines: $(echo "$inline" | cut -d: -f1 | paste -sd, -)"
fi
[[ "$(env_get DRIVE_BACKEND)" != sim ]] || warn ".env: DRIVE_BACKEND=sim (folders, not real drives)"

# Database: the default moved from /var/lib/321backup into data/ in 0.2.0. Carry over an
# existing database once, so settings, drive records and history are kept.
new_db="$APP_DIR/data/321backup.db"
if [[ -z "$(env_get DATABASE_URL)" && -f "$OLD_DB" && ! -e "$new_db" ]]; then
    systemctl stop "$SERVICE" 2>/dev/null || true
    python3 - "$OLD_DB" "$new_db" <<'PY' || die "could not copy $OLD_DB to $new_db"
import sqlite3, sys
src = sqlite3.connect(f"file:{sys.argv[1]}?mode=ro", uri=True)
dst = sqlite3.connect(sys.argv[2])
src.backup(dst)
dst.close(); src.close()
PY
    chown "$RUN_USER:$RUN_GROUP" "$new_db"
    chmod 0640 "$new_db"
    ok "copied the app database $OLD_DB to $new_db (the old file is left in place; delete it once all is well)"
fi
if [[ -n "$(env_get DATABASE_URL)" ]]; then
    info "DATABASE_URL is set in .env: $(env_get DATABASE_URL)"
fi

# ── 5. helper ────────────────────────────────────────────────────────────
step "Privileged helper"
bash -n "$APP_DIR/deploy/321backup-helper" || die "deploy/321backup-helper has a syntax error"
confirm_change "$HELPER_DST" "$APP_DIR/deploy/321backup-helper" "privileged helper ($HELPER_DST)"
install -o root -g root -m 0755 "$APP_DIR/deploy/321backup-helper" "$HELPER_DST"
ok "$HELPER_DST (root:root 0755)"

# Root-owned helper configuration (dock pin) and installation id. The web app can read
# both but never change them.
install -d -o root -g root -m 0755 "$ETC_DIR"
if [[ ! -f "$ETC_DIR/helper.conf" ]]; then
    install -o root -g root -m 0644 /dev/null "$ETC_DIR/helper.conf"
    cat > "$ETC_DIR/helper.conf" <<'CONF'
# 321Backup dock pin, read by /usr/local/sbin/321backup-helper (and shown read-only in the app).
# Empty = any USB disk may be used. Set one or more to allow only the Blackmagic dock:
#   DRIVE_ALLOWED_PATHS   patterns over /dev/disk/by-path names of the dock's bays,
#                         e.g. pci-0000:00:14.0-usb-0:2.*   (ls -l /dev/disk/by-path)
#   DRIVE_ALLOWED_USB_IDS vendor:product of the dock's USB bridge, e.g. 174c:55aa
#                         (udevadm info -q property -n /dev/sdX | grep -E 'ID_(VENDOR|MODEL)_ID')
#   DRIVE_ALLOWED_MODELS  patterns over "vendor model" of the SSDs, e.g. Samsung*T7*
# Patterns are comma-separated, * and ? allowed. Restart 321backup after a change.
DRIVE_ALLOWED_PATHS=
DRIVE_ALLOWED_USB_IDS=
DRIVE_ALLOWED_MODELS=
CONF
    ok "created $ETC_DIR/helper.conf (no dock pin yet: see the comments in it)"
else
    chown root:root "$ETC_DIR/helper.conf" && chmod 0644 "$ETC_DIR/helper.conf"
    ok "$ETC_DIR/helper.conf exists (left as is)"
fi
if [[ ! -s "$ETC_DIR/install-id" ]]; then
    python3 -c 'import uuid; print(uuid.uuid4())' > "$ETC_DIR/install-id"
    ok "created $ETC_DIR/install-id"
fi
chown root:root "$ETC_DIR/install-id" && chmod 0644 "$ETC_DIR/install-id"

# Drive encryption (LUKS2): headset's key lives root-only in $ETC_DIR/keys, header
# backups in $ETC_DIR/luks-headers. The recovery passphrase is made on the Keys page.
if command -v cryptsetup >/dev/null 2>&1; then
    ok "cryptsetup present ($(cryptsetup --version 2>/dev/null | head -n1))"
    if "$HELPER_DST" keystore-init >/dev/null; then
        ok "drive key store ready ($ETC_DIR/keys, root-only); set the recovery passphrase on the Keys page"
    else
        warn "could not create the drive key store in $ETC_DIR/keys; see the helper's message above"
    fi
else
    warn "cryptsetup is not installed: drives cannot be encrypted (apt install cryptsetup-bin), then run install.sh again"
fi

# ── 6. sudoers ───────────────────────────────────────────────────────────
step "sudoers"
tmp=$(mktemp)
trap 'rm -f "$tmp"' EXIT
sed "s/@RUN_USER@/$RUN_USER/g" "$APP_DIR/deploy/sudoers.321backup" > "$tmp"
grep -q '@' <(grep -v '^#' "$tmp") && die "deploy/sudoers.321backup still has a placeholder after filling it in"
visudo -cf "$tmp" >/dev/null || die "the sudoers rule for $RUN_USER does not pass visudo -cf"
confirm_change "$SUDOERS_DST" "$tmp" "sudoers rule ($SUDOERS_DST)"
install -o root -g root -m 0440 "$tmp" "$SUDOERS_DST"
visudo -c >/dev/null || { rm -f "$SUDOERS_DST"; die "sudoers configuration was invalid with $SUDOERS_DST; removed it again"; }
as_user sudo -n -l "$HELPER_DST" >/dev/null 2>&1 || die "$RUN_USER cannot run $HELPER_DST through sudo without a password"
ok "$SUDOERS_DST (0440): $RUN_USER may run $HELPER_DST as root without a password, nothing else"

# ── 7. PostgreSQL role ───────────────────────────────────────────────────
pg_port=$(env_get LOCAL_PG_PORT); pg_port=${pg_port:-5432}
pg_role=$(env_get LOCAL_PG_USER); pg_role=${pg_role:-$RUN_USER}
step "PostgreSQL role $pg_role (local cluster, port $pg_port)"
# Verify and recovery restores drop and create databases, apply globals.sql (roles) and
# restore objects owned by other roles: that needs SUPERUSER on the local test cluster.
if [[ ! "$pg_role" =~ ^[a-z_][a-z0-9_-]{0,62}$ ]]; then
    warn "LOCAL_PG_USER '$pg_role' is not a plain role name; create the role by hand"
elif id -u postgres >/dev/null 2>&1 && command -v psql >/dev/null 2>&1; then
    # SQL comes on stdin so psql can quote the role name itself (:'role' / :"role").
    pg_as_postgres() { (cd / && runuser -u postgres -- psql -XAtq -p "$pg_port" -v role="$pg_role"); }
    super=$(pg_as_postgres <<<"SELECT rolsuper FROM pg_roles WHERE rolname = :'role'" 2>/dev/null || echo error)
    case "$super" in
        t)  ok "role $pg_role exists (superuser)" ;;
        f)  warn "role $pg_role exists but is not a superuser; verify and recovery restores will fail. If that is fine for you: sudo -u postgres psql -p $pg_port -c 'ALTER ROLE \"$pg_role\" SUPERUSER'" ;;
        "") if pg_as_postgres <<<'CREATE ROLE :"role" LOGIN SUPERUSER' >/dev/null; then
                ok "created role $pg_role (LOGIN SUPERUSER, peer authentication over the Unix socket)"
            else
                warn "could not create role $pg_role: sudo -u postgres createuser -p $pg_port --superuser $pg_role"
            fi ;;
        *)  warn "cannot connect to the local PostgreSQL on port $pg_port as postgres; create the role later: sudo -u postgres createuser -p $pg_port --superuser $pg_role" ;;
    esac
    if [[ "$pg_role" == "$RUN_USER" ]] && as_user psql -XAtq -p "$pg_port" -d postgres -c 'SELECT 1' >/dev/null 2>&1; then
        ok "$RUN_USER can connect to the local cluster as $pg_role"
    elif [[ "$pg_role" == "$RUN_USER" ]]; then
        warn "$RUN_USER cannot connect to the local cluster (check pg_hba.conf has 'local all all peer')"
    fi
else
    warn "PostgreSQL (psql / postgres user) not found; verify and recovery restores will not work"
fi
pgbin=$(env_get PG_BIN_DIR); pgbin=${pgbin:-/usr/lib/postgresql/17/bin}
[[ -x "$pgbin/pg_restore" ]] || warn "$pgbin/pg_restore not found; set PG_BIN_DIR in .env"

# ── 8. read access to the dumps and the refresh log ─────────────────────
step "Read access for $RUN_USER"
src=$(env_get SOURCE_ROOT); src=${src:-/home/pgbackups}
log=$(env_get REFRESH_LOG); log=${log:-/var/log/pg-refresh.log}
can_read_src() {
    as_user test -r "$src" -a -x "$src" || return 1
    local newest
    newest=$(find "$src" -mindepth 1 -maxdepth 1 -type d -name '????-??-??' 2>/dev/null | sort | tail -n 1)
    [[ -n "$newest" ]] || return 0
    as_user test -r "$newest" -a -x "$newest" || return 1
    # every file of the newest night must be readable too
    [[ -z "$(as_user find "$newest" -maxdepth 1 -type f ! -readable -print -quit 2>/dev/null)" ]]
}
if [[ ! -d "$src" ]]; then
    warn "$src does not exist yet (refresh-test-db.sh writes it); re-run install.sh after the first 02:00 run"
elif can_read_src; then
    ok "$src is readable"
elif command -v setfacl >/dev/null 2>&1; then
    # An ACL gives only this user read access, without changing owners or modes, and the
    # default ACL makes the night folders the 02:00 script creates later readable too.
    setfacl -m "u:$RUN_USER:rX" "$src"
    setfacl -R -m "u:$RUN_USER:rX" "$src"
    setfacl -R -d -m "u:$RUN_USER:rX" "$src"
    if can_read_src; then
        ok "$src: granted $RUN_USER read access with an ACL (new night folders inherit it; see getfacl $src)"
    else
        warn "$RUN_USER still cannot read $src after setfacl (a parent folder may block it, or the filesystem has no ACL support)"
    fi
else
    warn "$RUN_USER cannot read $src. Grant it: sudo apt install acl && sudo setfacl -R -m u:$RUN_USER:rX $src && sudo setfacl -R -d -m u:$RUN_USER:rX $src"
fi
if [[ ! -e "$log" ]]; then
    warn "$log does not exist yet (refresh-test-db.sh writes it); re-run install.sh after the first 02:00 run"
elif as_user test -r "$log"; then
    ok "$log is readable"
elif command -v setfacl >/dev/null 2>&1 && setfacl -m "u:$RUN_USER:r" "$log" && as_user test -r "$log"; then
    ok "$log: granted $RUN_USER read access with an ACL"
    info "if logrotate or the refresh script re-creates this file, the ACL may be lost: re-run"
    info "sudo ./install.sh to re-check, or let the script create it mode 0644"
else
    warn "$RUN_USER cannot read $log; every night shows 'unknown' and nothing is copied. Fix: sudo setfacl -m u:$RUN_USER:r $log, or make the file mode 0644"
fi
# logrotate's "create" makes a new file without the ACL: from then on 321Backup cannot
# read the log, every new night is "unknown" and Kuma goes DOWN the next morning.
if [[ -e "$log" ]]; then
    rot=$(grep -ls -- "$log" /etc/logrotate.conf /etc/logrotate.d/* 2>/dev/null | head -n 1 || true)
    if [[ -z "$rot" ]]; then
        ok "no logrotate rule rotates $log"
    elif grep -q "setfacl.*u:$RUN_USER" "$rot" || grep -Eq "^[[:space:]]*create[[:space:]]+0?6[0-7]4" "$rot"; then
        ok "logrotate rule $rot keeps $log readable"
    else
        warn "logrotate rotates $log ($rot) and the new file will not have the read ACL for $RUN_USER. Add to that rule either 'create 0644 root root', or: postrotate / setfacl -m u:$RUN_USER:r $log / endscript"
    fi
fi

# ── 8b. the 02:00 refresh script ────────────────────────────────────────
step "02:00 refresh script ($REFRESH_DST)"
# deploy/refresh-test-db.sh is the documented 2026-09-28 script plus the two 321Backup
# additions (docs/SCRIPT_PATCH.md): SHA256SUMS right after the dumps, and the hold flag
# that skips only the drop/restore of the test databases. It runs as root-owned code under
# cron (as postgres), so it is diffed against what is installed and confirmed first;
# any local edits in the installed copy show up in that diff.
# True while the refresh script itself is executing: a process whose argv[0] is the
# script, or a shell (bash/sh) running it as its script argument. (A plain
# "pgrep -f refresh-test-db.sh" would also match an editor or tail on the file.)
refresh_running() {
    local f a0="" a1="" a2=""
    for f in /proc/[0-9]*/cmdline; do
        { IFS= read -r -d '' a0 && IFS= read -r -d '' a1; IFS= read -r -d '' a2; } < "$f" 2>/dev/null || a1=${a1:-}
        [[ "$a0" == "$REFRESH_DST" ]] && return 0
        case "${a0##*/}" in
            bash|sh|dash)
                [[ "$a1" == "$REFRESH_DST" ]] && return 0
                [[ "$a1" == -c && "${a2:-}" == "$REFRESH_DST"* ]] && return 0 ;;
        esac
        a0=; a1=; a2=
    done
    return 1
}
install_refresh() {
    local new hold
    new=$(mktemp)
    # HOLD= in the script must be the path the app writes (HOLD_FLAG_PATH in .env).
    hold=$(env_get HOLD_FLAG_PATH); hold=${hold:-$STATE_DIR/hold-refresh}
    [[ "$hold" =~ ^/[A-Za-z0-9._/-]+$ ]] || { rm -f "$new"; warn "HOLD_FLAG_PATH '$hold' is not a plain path; refresh script not installed"; return; }
    sed "s|^HOLD=/var/lib/321backup/hold-refresh |HOLD=$hold |" "$APP_DIR/deploy/refresh-test-db.sh" > "$new"
    grep -q "^HOLD=$hold " "$new" || { rm -f "$new"; die "deploy/refresh-test-db.sh: could not set HOLD=$hold"; }
    bash -n "$new" || { rm -f "$new"; die "deploy/refresh-test-db.sh has a syntax error"; }
    if [[ -f "$REFRESH_DST" ]] && cmp -s "$REFRESH_DST" "$new"; then
        rm -f "$new"; ok "$REFRESH_DST is already the 321Backup version (HOLD=$hold)"; return
    fi
    # Never swap it while tonight's refresh is running.
    if refresh_running; then
        rm -f "$new"
        if ((FORCE)); then
            warn "the refresh is running right now; $REFRESH_DST NOT replaced (run install.sh again when it is done)"
            return
        fi
        die "refresh-test-db.sh is running right now (the 02:00 refresh). Wait for '=== refresh done' in $log, then run install.sh again."
    fi
    if [[ -f "$REFRESH_DST" ]]; then
        if ! grep -q 'pg_dump' "$REFRESH_DST"; then
            warn "$REFRESH_DST does not look like the refresh script (no pg_dump in it); left alone. Install deploy/refresh-test-db.sh by hand if wanted."
            rm -f "$new"; return
        fi
        confirm_change "$REFRESH_DST" "$new" "02:00 refresh script ($REFRESH_DST)"
        local backup
        backup="$REFRESH_DST.pre-321backup"
        [[ -e "$backup" ]] && backup="$REFRESH_DST.pre-321backup-$(date +%Y%m%d-%H%M%S)"
        cp -a "$REFRESH_DST" "$backup"
        ok "kept the previous script as $backup"
    else
        info "$REFRESH_DST does not exist yet; installing it"
    fi
    install -o root -g root -m 0755 "$new" "$REFRESH_DST"
    rm -f "$new"
    ok "$REFRESH_DST installed (root:root 0755, HOLD=$hold)"
}
if ((SKIP_REFRESH)); then
    info "--skip-refresh-script given: $REFRESH_DST left alone"
    if [[ -f "$REFRESH_DST" ]] && ! grep -q "hold-refresh" "$REFRESH_DST"; then
        warn "$REFRESH_DST has no 321Backup hold check: 'Hold the 02:00 refresh' will not stop it (docs/SCRIPT_PATCH.md)"
    fi
else
    install_refresh
fi
if [[ -f "$REFRESH_CRON" ]]; then
    if grep -q "$REFRESH_DST" "$REFRESH_CRON"; then
        ok "$REFRESH_CRON runs it ($(grep -v '^#' "$REFRESH_CRON" | grep "$REFRESH_DST" | awk '{print $2":"$1}' | head -n 1) daily)"
    else
        warn "$REFRESH_CRON does not mention $REFRESH_DST; check the 02:00 schedule"
    fi
else
    warn "no $REFRESH_CRON: nothing runs the refresh at 02:00. It should contain: 0 2 * * * postgres $REFRESH_DST >> /var/log/pg-refresh.log 2>&1"
fi
# The script runs as postgres and must be able to see the hold flag.
if id -u postgres >/dev/null 2>&1 && ! runuser -u postgres -- test -x "$STATE_DIR"; then
    warn "postgres cannot enter $STATE_DIR, so the refresh script cannot see the hold flag (chmod 0755 $STATE_DIR)"
fi

# ── 9. systemd unit ──────────────────────────────────────────────────────
step "systemd service"
sed -e "s|@APP_DIR@|$APP_DIR|g" -e "s|@RUN_USER@|$RUN_USER|g" -e "s|@RUN_GROUP@|$RUN_GROUP|g" \
    "$APP_DIR/deploy/321backup.service" > "$UNIT_DST.tmp"
grep -q '@[A-Z_]*@' "$UNIT_DST.tmp" && { rm -f "$UNIT_DST.tmp"; die "deploy/321backup.service has an unknown placeholder"; }
grep -q -- '--workers 1 ' "$UNIT_DST.tmp" || { rm -f "$UNIT_DST.tmp"; die "the unit must run gunicorn with --workers 1"; }
chmod 0644 "$UNIT_DST.tmp"
mv "$UNIT_DST.tmp" "$UNIT_DST"
systemctl daemon-reload
systemctl enable "$SERVICE" >/dev/null 2>&1
ok "$UNIT_DST installed and enabled (User=$RUN_USER, WorkingDirectory=$APP_DIR)"
if ((START)); then
    systemctl restart "$SERVICE"
    for _ in $(seq 1 30); do
        systemctl is-active --quiet "$SERVICE" && break
        sleep 0.5
    done
    sleep 2   # a start-up error shows up as a quick exit
    if systemctl is-active --quiet "$SERVICE"; then
        ok "$SERVICE is running"
    else
        warn "$SERVICE did not start; see: journalctl -u $SERVICE -n 50"
    fi
else
    info "not started (--no-start); start with: sudo systemctl start $SERVICE"
fi

# ── leftovers from versions before 0.2.0 ────────────────────────────────
if id -u backup321 >/dev/null 2>&1 && [[ "$RUN_USER" != backup321 ]]; then
    step "Old service user"
    info "The system user backup321 (used before 0.2.0) is no longer needed. Once 321Backup"
    info "works as $RUN_USER, remove it: sudo userdel backup321 ; sudo -u postgres dropuser backup321"
    info "Drives initialized for backup321 are handed to $RUN_USER the first time they are mounted."
    if [[ -d /opt/321Backup && "$APP_DIR" != /opt/321Backup ]]; then
        info "The old app folder /opt/321Backup can be deleted too (copy anything you want from its .env first)."
    fi
fi

# ── done ─────────────────────────────────────────────────────────────────
step "Done"
ip=$(hostname -I 2>/dev/null | awk '{print $1}')
info "Open http://${ip:-$(hostname)}:$PORT/  (also http://$(hostname):$PORT/)"
ssh_port=$(env_get TERMINAL_SSH_PORT)
ssh_port=${ssh_port:-5322}
if [[ "$ssh_port" =~ ^[0-9]+$ ]] && ((ssh_port > 0)); then
    info "Status readout: ssh -p $ssh_port status@${ip:-$(hostname)}  (read-only, no password; TERMINAL_SSH_PORT=0 in .env turns it off)"
else
    info "Status readout over SSH is off (TERMINAL_SSH_PORT=$ssh_port in .env)"
fi
info "Then: Settings (syslog, verify schedule), KUMA_PUSH_URL / SYSLOG_HOST in $env_file,"
info "      and initialize the SSDs from the dashboard. Details: $APP_DIR/README.md"
if ((${#WARNINGS[@]})); then
    echo
    echo "${C_WARN}${#WARNINGS[@]} warning(s):${C_OFF}"
    for w in "${WARNINGS[@]}"; do echo "  - $w"; done
fi
