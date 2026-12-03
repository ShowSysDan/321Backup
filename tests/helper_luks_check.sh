#!/bin/bash
# Exercise the LUKS key-management verbs of deploy/321backup-helper against disk-image
# FILES with the real cryptsetup (no device-mapper needed: nothing is opened or mounted).
# Run as root with cryptsetup, e2fsprogs and python3 installed:
#     sudo bash tests/helper_luks_check.sh
# tests/test_helper_luks.py runs it when it can (and skips otherwise).
set -euo pipefail
HERE=$(cd "$(dirname "$0")" && pwd)
T=$(mktemp -d /tmp/321b-luks-check.XXXXXX)
trap 'rm -rf -- "${T:?}"' EXIT
mkdir -p "$T/run"

# A copy of the helper with its fixed paths pointed into $T.
sed -e "s#/etc/321backup/keys#$T/keys#g" \
    -e "s#/etc/321backup/luks-headers#$T/headers#g" \
    -e "s#/etc/321backup#$T/etc#g" \
    -e "s#/run/321backup-helper#$T/run/321backup-helper#g" \
    -e "s#mktemp /run/#mktemp $T/run/#g" \
    "$HERE/../deploy/321backup-helper" > "$T/helper"
mkdir -p "$T/etc"
# shellcheck disable=SC1091
source "$T/helper"
set -euo pipefail

# Files instead of USB disks: skip the dock/identity checks, and let cryptsetup treat
# a file as an inactive (offline) device.
check_321_fs() { echo "imgdisk"; }
log() { :; }
die() { echo "DIE: $* [${FUNCNAME[*]}]" >&2; exit 1; }
# (A script, not a function: the helper runs reencrypt in the background and signals that
# pid, which must be cryptsetup itself.)
mkdir -p "$T/bin"
cat > "$T/bin/cryptsetup" <<WRAP
#!/bin/bash
if [[ "\${1:-}" == reencrypt && " \$* " != *" --force-offline-reencrypt "* ]]; then
    shift; exec $(command -v cryptsetup) reencrypt --force-offline-reencrypt "\$@"
fi
exec $(command -v cryptsetup) "\$@"
WRAP
chmod 755 "$T/bin/cryptsetup"
export PATH="$T/bin:$PATH"
blockdev() { [[ "$1" == --getsize64 ]] && stat -c %s "$2"; }
# Fast KDF for the human keys too, so the check runs in seconds (the real one is checked once).
eval "real_$(declare -f luks_add_key)"
luks_add_key() {
    local out
    out=$(command cryptsetup luksAddKey -q -v "${FAST_KDF[@]}" --key-file "$2" --new-keyfile "$3" "$1" 2>&1) || die "add: $out"
    [[ "$out" =~ Key\ slot\ ([0-9]+)\ created ]] || die "no slot"
    echo "${BASH_REMATCH[1]}"
}

pass() { echo "ok   $*"; }
# must_fail '<commands>' '<message>': the commands must fail. Called as a plain statement
# (bash ignores set -e inside "( ... ) && ..." and "|| ...").
must_fail() {
    local rc
    set +e
    ( set -e; eval "$1" ) >/dev/null 2>&1
    rc=$?
    set -e
    (( rc != 0 )) || fail "$2"
}
fail() { echo "FAIL $*"; exit 1; }
slots() { slots_of "$1" | sort | tr '\n' ' '; }
token_roles() {
    command cryptsetup luksDump --dump-json-metadata "$1" | python3 -c '
import json,sys
t=json.load(sys.stdin)["tokens"]
print(" ".join(sorted(v["role"] + ":" + ",".join(v["keyslots"]) for v in t.values() if v.get("type") == "321backup")))'
}

REC=ABCD-EFGH-JKMN-PQRS-TUVW-XY23
EXTRA=2345-6789-ABCD-EFGH-JKMN-PQRS

# ── key store ────────────────────────────────────────────────────────────
out=$(do_keystore_status); [[ "$out" == *'"problem":"no key store yet"'* ]] || fail "status before init: $out"
do_keystore_init >/dev/null
[[ "$(stat -c %a "$T/keys")" == 700 && "$(stat -c %a "$HEADSET_KEY")" == 400 ]] || fail "key store modes"
[[ "$(stat -c %s "$HEADSET_KEY")" == 64 ]] || fail "headset key size"
do_keystore_init | grep -q "exists" || fail "init is idempotent"
must_fail "printf 'not-a-passphrase' | do_recovery_set rec1" "bad passphrase accepted"
printf '%s' "$REC" | do_recovery_set rec1 >/dev/null
[[ "$(cat "$RECOVERY_KEY")" == "$REC" ]] || fail "recovery stored without newline"
out=$(do_keystore_status)
python3 -c 'import json,sys; d=json.loads(sys.argv[1]); assert d["headset"]["id"] and d["recovery"]["id"]=="rec1" and d["prev"] is None, d' "$out" \
    || fail "status json: $out"
pass "key store: init, recovery-set, status"

# ── new encrypted container (as init does) ──────────────────────────────
truncate -s 64M "$T/a.img"; A=$T/a.img
U=$(tr 'A-F' 'a-f' < /proc/sys/kernel/random/uuid)
command cryptsetup luksFormat -q --type luks2 --label 321B-Blue-1 --uuid "$U" "${FAST_KDF[@]}" --key-file "$HEADSET_KEY" "$A"
s=$(luks_test_file "$A" "$HEADSET_KEY"); token_set "$A" "$s" headset hid ""
ensure_recovery_slot "$A"
[[ "$(slots "$A")" == "0 1 " ]] || fail "slots after format: $(slots "$A")"
[[ "$(token_roles "$A")" == "headset:0 recovery:1" ]] || fail "tokens: $(token_roles "$A")"
ensure_recovery_slot "$A"
[[ "$(slots "$A")" == "0 1 " ]] || fail "ensure_recovery_slot is idempotent"
[[ "$(do_luks_test "$A" recovery)" == 1 ]] || fail "recovery opens slot 1"
[[ "$(printf '%s' "$REC" | do_luks_test "$A" stdin)" == 1 ]] || fail "typed recovery opens slot 1"
[[ "$(printf 'nope' | do_luks_test "$A" stdin)" == none ]] || fail "wrong passphrase"
[[ "$(do_luks_test "$A" headset 1)" == none ]] || fail "headset key does not open slot 1"
pass "format + headset/recovery slots + luks-test"

dump=$(do_luks_dump "$A")
[[ "$dump" == *"uuid=$U"* && "$dump" == *"label=321B-Blue-1"* && "$dump" == *'---json---'* ]] || fail "dump: ${dump:0:200}"
pass "luks-dump"

# ── personal key, retag, kill (with the safety rule) ────────────────────
s=$(printf '%s' "$EXTRA" | do_luks_add "$A" headset stdin extra k1 "Envelope (safe)")
[[ "$s" == 2 && "$(token_roles "$A")" == "extra:2 headset:0 recovery:1" ]] || fail "add extra: $s $(token_roles "$A")"
[[ -f "$T/headers/$U.img" && "$(stat -c %a "$T/headers/$U.img")" == 600 ]] || fail "header backup after add"
must_fail 'printf %s "$EXTRA" | do_luks_add "$A" headset stdin extra "bad tag!" x' "bad tag accepted"
must_fail 'do_luks_retag "$A" 2 extra k1 "Dan\x27s"' "backslash in label accepted"
do_luks_retag "$A" 2 extra k2 "Envelope 2" >/dev/null
[[ "$(token_roles "$A")" == "extra:2 headset:0 recovery:1" ]] || fail "retag"
do_luks_kill "$A" 2 >/dev/null
[[ "$(slots "$A")" == "0 1 " && "$(token_roles "$A")" == "headset:0 recovery:1" ]] || fail "kill extra: $(slots "$A") $(token_roles "$A")"
do_luks_kill "$A" 1 >/dev/null                      # headset still opens slot 0
[[ "$(slots "$A")" == "0 " ]] || fail "kill recovery"
must_fail 'do_luks_kill "$A" 0' "killing the last usable slot was allowed"
[[ "$(slots "$A")" == "0 " ]] || fail "last slot kept"
ensure_recovery_slot "$A"
pass "luks-add (personal key), luks-retag, luks-kill + refusal of the last usable slot"

# ── passphrase slots: argon2id with a bounded memory cost (fits the service's cgroup) ─
s=$(real_luks_add_key "$A" "$HEADSET_KEY" "$RECOVERY_KEY" no)
kdf=$(command cryptsetup luksDump --dump-json-metadata "$A" | python3 -c '
import json,sys; k=json.load(sys.stdin)["keyslots"][sys.argv[1]]["kdf"]; print(k["type"], k.get("memory"), k.get("cpus"))' "$s")
[[ "$kdf" == "argon2id 262144 2" ]] || fail "passphrase slot KDF: $kdf"
do_luks_kill "$A" "$s" >/dev/null
pass "passphrase slots use argon2id with 256 MiB"

# ── headset key rotation: old key → prev; prev can authorise adding the new one ─
oldid=$(key_id "$HEADSET_KEY"); oldid=${oldid%% *}
do_keystore_rotate >/dev/null
[[ -f "$PREV_KEY" ]] || fail "prev kept"
must_fail 'do_keystore_rotate' "second rotation while prev is kept"
[[ "$(do_luks_test "$A" headset)" == none ]] || fail "new headset key must not open yet"
[[ "$(do_luks_test "$A" prev)" == 0 ]] || fail "prev opens slot 0"
newid=$(key_id "$HEADSET_KEY"); newid=${newid%% *}
[[ "$newid" != "$oldid" ]] || fail "new key id"
s=$(do_luks_add "$A" prev headset headset "$newid")
do_luks_kill "$A" 0 >/dev/null
[[ "$(do_luks_test "$A" headset)" == "$s" ]] || fail "new headset key opens"
do_keystore_forget_prev >/dev/null
[[ ! -e "$PREV_KEY" ]] || fail "prev forgotten"
pass "keystore-rotate / enrol through prev / forget-prev"

# ── new master key: only headset's slot is kept, recovery re-added ──────
hs=$(do_luks_test "$A" headset)
printf '%s' "$EXTRA" | do_luks_add "$A" headset stdin extra k3 "Temp" >/dev/null
take_disk_lock() { :; }
do_reencrypt "$A" "$hs" >/dev/null
roles=$(token_roles "$A")
[[ "$roles" == headset:*" recovery:"* && "$roles" != *extra* ]] || fail "after re-key: $roles"
[[ "$(do_luks_test "$A" headset)" != none && "$(do_luks_test "$A" recovery)" != none ]] || fail "both keys open after re-key"
[[ "$(printf '%s' "$EXTRA" | do_luks_test "$A" stdin)" == none ]] || fail "personal key gone after re-key"
pass "reencrypt: new master key, personal keys dropped, recovery re-added"

# ── encrypt an ext4 filesystem in place (same UUID and label) ───────────
truncate -s 128M "$T/b.img"; B=$T/b.img
mkfs.ext4 -q -L 321B-Grey-2 "$B"
debugfs -w -R "mkdir 321backup" "$B" >/dev/null 2>&1
printf 'night data' > "$T/payload"
debugfs -w -R "write $T/payload 321backup/payload" "$B" >/dev/null 2>&1
BU=$(blkid -p -o value -s UUID "$B")
refuse_if_held() { :; }
do_encrypt "$B" >/dev/null
[[ "$(blkid -p -o value -s TYPE "$B")" == crypto_LUKS ]] || fail "encrypted"
[[ "$(blkid -p -o value -s UUID "$B")" == "$BU" && "$(blkid -p -o value -s LABEL "$B")" == 321B-Grey-2 ]] || fail "same uuid/label"
[[ "$(token_roles "$B")" == "headset:0 recovery:1" ]] || fail "keys after encrypt: $(token_roles "$B")"
[[ -f "$T/headers/$BU.img" ]] || fail "header backup after encrypt"
do_encrypt "$B" | grep -q "already encrypted" || fail "encrypt twice"
# Decrypt a copy to prove the data survived.
cp "$B" "$T/c.img"
# (LUKS2 decryption moves the header out to a new file first.)
command cryptsetup reencrypt -q --force-offline-reencrypt --decrypt --header "$T/c.hdr" --key-file "$HEADSET_KEY" "$T/c.img" >/dev/null
[[ "$(debugfs -R "cat 321backup/payload" "$T/c.img" 2>/dev/null)" == "night data" ]] || fail "data after encrypt/decrypt"
pass "encrypt in place: same uuid+label, both keys, data intact"

# ── bad stdin never becomes a key: malformed / empty passphrases are refused ─
before=$(slots "$B")
must_fail "printf 'bogus' | do_luks_add \"\$B\" headset stdin extra k9" "malformed passphrase added a slot"
must_fail "printf '' | do_luks_add \"\$B\" headset stdin extra k9" "empty passphrase added a slot"
must_fail "printf '' | do_luks_test \"\$B\" stdin" "empty passphrase tested"
[[ "$(slots "$B")" == "$before" ]] || fail "a slot was added from bad stdin: $(slots "$B")"
[[ -z "$(command cryptsetup open --test-passphrase --key-file /dev/null "$B" 2>/dev/null && echo opened)" ]] || fail "an empty key opens the drive"
pass "malformed or empty stdin refused, no slot added"

# ── headset's key replaced while a re-key was unfinished: resume with the previous key ─
hs=$(do_luks_test "$B" headset)
command cryptsetup reencrypt -q --force-offline-reencrypt --init-only --key-file "$HEADSET_KEY" --key-slot "$hs" "${FAST_KDF[@]}" "$B" >/dev/null
luks_reencrypting "$B" || fail "re-key initialised but not pending"
# Known limit (cryptsetup 2.7): until the re-key has finished only headset's key opens the
# drive, not the recovery passphrase; the app never offers such a drive to take away.
[[ "$(do_luks_test "$B" recovery)" == none ]] || fail "recovery opens a half re-keyed drive (update the app's warning)"
do_keystore_rotate >/dev/null
do_reencrypt "$B" 0 >/dev/null
! luks_reencrypting "$B" || fail "re-key not finished"
[[ "$(do_luks_test "$B" headset)" != none ]] || fail "current headset key not added after resuming with prev"
[[ "$(do_luks_test "$B" recovery)" != none ]] || fail "recovery missing after resumed re-key"
do_encrypt "$B" | grep -q "already encrypted" || fail "encrypt on an encrypted drive"
do_keystore_forget_prev >/dev/null
[[ "$(do_luks_test "$B" headset)" != none ]] || fail "headset opens after forgetting prev"
pass "unfinished re-key resumes with the previous headset key and gets the current one"

# ── cancel: SIGTERM stops a re-key at a checkpoint; running it again resumes it ─
# (4 GiB: cryptsetup finishes the zone it is in, and on a small image that is all of it.)
truncate -s 4G "$T/d.img"; D=$T/d.img
command cryptsetup luksFormat -q --type luks2 "${FAST_KDF[@]}" --key-file "$HEADSET_KEY" "$D"
hs=$(luks_test_file "$D" "$HEADSET_KEY"); token_set "$D" "$hs" headset hid ""
ensure_recovery_slot "$D"
( do_reencrypt "$D" "$hs" >/dev/null 2>"$T/cancel.err" ) & rp=$!
for _ in $(seq 1 200); do luks_reencrypting "$D" && break; sleep 0.05; done
kill -TERM "$rp"
set +e; wait "$rp"; rc=$?; set -e
if (( rc == 0 )); then
    echo "skip cancel: the re-key finished before the signal"
else
    grep -q "cancelled" "$T/cancel.err" || fail "cancel message: $(cat "$T/cancel.err")"
    ! pgrep -f "reencrypt.*$D" >/dev/null || fail "cryptsetup still running after the helper ended"
    luks_reencrypting "$D" || fail "cancelled re-key is not resumable"
    PF="$T/run/321backup-helper.progress/d.img.json"
    [[ -f "$PF" ]] || fail "no progress file for the app while re-keying"
    [[ "$(stat -c %a "$PF")" == 644 ]] || fail "progress file is not readable by the app"
    do_reencrypt "$D" "$hs" >/dev/null
    ! luks_reencrypting "$D" || fail "re-key not finished after resuming"
    [[ ! -e "$PF" ]] || fail "progress file left behind after the re-key finished"
    [[ "$(do_luks_test "$D" headset)" != none && "$(do_luks_test "$D" recovery)" != none ]] || fail "keys after a resumed re-key"
    pass "cancel stops a re-key cleanly; it resumes when started again"
fi
rm -f -- "$D"

# ── crash (drive pulled, power cut): cryptsetup killed mid re-key → repair + resume ─
truncate -s 4G "$T/c.img"; C=$T/c.img
command cryptsetup luksFormat -q --type luks2 "${FAST_KDF[@]}" --key-file "$HEADSET_KEY" "$C"
hs=$(luks_test_file "$C" "$HEADSET_KEY"); token_set "$C" "$hs" headset hid ""
ensure_recovery_slot "$C"
( do_reencrypt "$C" "$hs" >/dev/null 2>"$T/crash.err" ) & rp=$!
cp=""
for _ in $(seq 1 200); do cp=$(pgrep -f "cryptsetup reencrypt.*$C" | head -n1 || true); [[ -n "$cp" ]] && luks_reencrypting "$C" && break; sleep 0.05; done
[[ -n "$cp" ]] && kill -KILL "$cp" 2>/dev/null || true
set +e; wait "$rp"; rc=$?; set -e
if (( rc == 0 )); then
    echo "skip crash: the re-key finished before it was killed"
else
    grep -q "cryptsetup:" "$T/crash.err" || fail "cryptsetup's own error is not in the message: $(cat "$T/crash.err")"
    luks_reencrypting "$C" || fail "killed re-key is not pending"
    do_reencrypt "$C" "$hs" >/dev/null           # cryptsetup repair, then resume
    ! luks_reencrypting "$C" || fail "re-key not finished after recovery"
    [[ "$(do_luks_test "$C" headset)" != none && "$(do_luks_test "$C" recovery)" != none ]] || fail "keys after a recovered re-key"
    pass "a re-key killed mid-way (pulled drive) is recovered and resumed"
fi
rm -f -- "$C"

# "Device requires reencryption recovery. Run repair first." (as on a pulled USB disk):
# on a real block device, an encryption killed mid-way needs crypt_recover before resuming.
truncate -s 3G "$T/r.img"; mkfs.ext4 -q -F "$T/r.img"
if RL=$(losetup -f --show "$T/r.img" 2>/dev/null); then
    resize2fs -f "$RL" 700000 >/dev/null 2>&1
    command cryptsetup reencrypt -q --encrypt --type luks2 --reduce-device-size 32M "${FAST_KDF[@]}" \
        --key-file "$HEADSET_KEY" "$RL" >/dev/null 2>&1 & cp=$!
    for _ in $(seq 1 200); do luks_reencrypting "$RL" && break; sleep 0.05; done
    sleep 0.5; kill -KILL "$cp" 2>/dev/null || true; wait "$cp" 2>/dev/null || true
    if luks_reencrypting "$RL"; then
        if ! command cryptsetup reencrypt -q --resume-only --key-file "$HEADSET_KEY" "$RL" >/dev/null 2>"$T/r.err"; then
            grep -qi "recovery" "$T/r.err" || fail "unexpected resume error: $(cat "$T/r.err")"
            ( crypt_recover "$RL" "$HEADSET_KEY" ) || fail "crypt_recover failed"
            command cryptsetup reencrypt -q --resume-only --key-file "$HEADSET_KEY" "$RL" >/dev/null 2>&1 \
                || fail "resume after crypt_recover failed"
        fi
        ! luks_reencrypting "$RL" || fail "encryption not finished after recovery"
        pass "an encryption killed mid-way needs repair; crypt_recover makes it resumable"
    else
        echo "skip recovery: the encryption finished before it was killed"
    fi
    losetup -d "$RL"
else
    echo "skip recovery: no loop device"
fi
rm -f -- "$T/r.img"

# ── keys are not replaced while an encryption / re-key holds its disk lock ─
mkdir -p "$DISK_LOCK_DIR"
exec 6>"$DISK_LOCK_DIR/sdz.lock"; flock -n 6
must_fail 'do_keystore_rotate' "rotate while a disk lock is held"
must_fail 'do_keystore_forget_prev' "forget-prev while a disk lock is held"
exec 6>&-
pass "rotate / forget-prev refused while a disk is being encrypted or re-keyed"

# ── a dead mount (drive pulled / moved while mounted) is detached, a live one is not ─
MP="$T/mnt-dead"; mkdir -p "$MP"
truncate -s 64M "$T/m.img"; mkfs.ext4 -q -F "$T/m.img"
if L=$(losetup -f --show "$T/m.img" 2>/dev/null); then
    mount -t ext4 "$L" "$MP"
    ! mount_source_dead "$MP" || fail "a connected disk's mount looks dead"
    maj=$(( 16#$(stat -c %t "$L") )); min=$(( 16#$(stat -c %T "$L") ))
    mv "$L" "$L.hidden"                              # the device node goes, as when a USB disk is pulled
    mount_source_dead "$MP" || { mv "$L.hidden" "$L"; fail "a pulled disk's mount is not seen as dead"; }
    mv "$L.hidden" "$L"
    umount "$MP"; losetup -d "$L"
    pass "dead mounts of pulled plain drives are recognised (live ones are not)"
else
    echo "skip dead mount: no loop device"
fi
rm -f -- "$T/m.img"

# ── crypto-erase ─────────────────────────────────────────────────────────
must_fail 'do_crypto_erase "$B" wrong-uuid' "erase without the right confirmation"
do_crypto_erase "$B" "$BU" >/dev/null
[[ -z "$(blkid -p -o value -s TYPE "$B" 2>/dev/null || true)" ]] || fail "signature wiped"
[[ ! -e "$T/headers/$BU.img" ]] || fail "header backup removed"
pass "crypto-erase"
echo "ALL OK"
