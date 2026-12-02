#!/usr/bin/env bash
#
# Tests der WB-Module auf s02 gegen die Testkopie Main_test, ohne den
# Produktivdienst anzufassen.
#
# - Testdatenbank Main_test: Kopie von Main (pg_dump/pg_restore) samt Filestore,
#   danach neutralisiert (Mailserver, Crons u. a. aus). Wird nur bei --neu oder
#   wenn sie fehlt angelegt.
# - Code: eigener Git-Worktree /opt/odoo19/src/wb_License_System-test auf dem
#   gewuenschten Branch. Der Klon, aus dem die Produktion laedt, bleibt unberuehrt.
# - Zweiter odoo-bin-Prozess auf 127.0.0.1:8169 (HttpCase-Tests laufen), eigenes
#   Log /var/log/odoo/odoo19-test.log, keine Crons.
#
# Aufruf (vom Repo-Wurzelverzeichnis, lokal):
#   scripts/test-s02.sh --branch <branch> --tests /wb_subscription
#   scripts/test-s02.sh --branch main --modules wb_subscription --tests /wb_subscription:TestFoo
#   scripts/test-s02.sh --neu ...        # Testkopie vorher frisch aus Main ziehen
#
set -euo pipefail

HOST="${WB_DEPLOY_HOST:-s02}"
BRANCH=""
MODULES="wb_subscription"
TEST_TAGS=""
NEU=0

usage() {
    sed -n '3,19p' "$0" | sed 's/^# \{0,1\}//'
    exit "${1:-0}"
}

while [ $# -gt 0 ]; do
    case "$1" in
        --branch)  BRANCH="$2"; shift 2 ;;
        --modules) MODULES="$2"; shift 2 ;;
        --tests)   TEST_TAGS="$2"; shift 2 ;;
        --neu)     NEU=1; shift ;;
        -h|--help) usage 0 ;;
        *) echo "Unbekannte Option: $1" >&2; usage 1 ;;
    esac
done

[ -n "$BRANCH" ] || BRANCH="$(git rev-parse --abbrev-ref HEAD)"
[ -n "$TEST_TAGS" ] || TEST_TAGS="/${MODULES%%,*}"

# Nur Werte ohne Sonderzeichen an die entfernte Shell geben
for wert in "$BRANCH" "$MODULES" "$TEST_TAGS"; do
    if ! [[ "$wert" =~ ^[A-Za-z0-9_./:,-]+$ ]]; then
        echo "Ungueltiger Wert: $wert" >&2
        exit 1
    fi
done

echo "Ziel:     $HOST (Main_test, Port 8169)"
echo "Branch:   $BRANCH"
echo "Module:   $MODULES"
echo "Tests:    $TEST_TAGS"
echo "Kopie neu: $([ "$NEU" = 1 ] && echo ja || echo nein)"
echo

if [ -n "$(git log "origin/$BRANCH..$BRANCH" --oneline 2>/dev/null || true)" ]; then
    echo "WARNUNG: lokale Commits sind nicht gepusht und werden nicht getestet." >&2
fi

ssh "$HOST" BRANCH="$BRANCH" MODULES="$MODULES" TEST_TAGS="$TEST_TAGS" NEU="$NEU" 'bash -s' <<'REMOTE'
set -uo pipefail

TEST_DB=Main_test
SRC=/opt/odoo19/src/wb_License_System
WT=/opt/odoo19/src/wb_License_System-test
TA=/opt/odoo19/test_addons
FS=/opt/odoo19/.local/share/Odoo/filestore
ODOO="/opt/odoo19/venv/bin/python3.12 /opt/odoo19/odoo-bin"
LOG=/var/log/odoo/odoo19-test.log

if ss -ltn | grep -q ':8169 '; then
    echo "Abbruch: Port 8169 ist belegt (laeuft schon ein Testlauf?)." >&2
    exit 1
fi

# 1. Testkopie
vorhanden="$(sudo -u postgres psql -Atc "select 1 from pg_database where datname='$TEST_DB'")"
if [ "$NEU" = "1" ] || [ "$vorhanden" != "1" ]; then
    echo "Lege $TEST_DB aus Main an ..."
    sudo -u postgres dropdb --if-exists "$TEST_DB" || exit 1
    sudo -u postgres createdb -O odoo19 "$TEST_DB" || exit 1
    # Als postgres mit den Besitzern aus dem Dump: Erweiterungen (z. B. vector fuer
    # Enterprise-KI) darf nur ein Superuser anlegen
    sudo -u postgres pg_dump -Fc Main \
        | sudo -u postgres pg_restore -d "$TEST_DB" --exit-on-error || exit 1
    rsync -a --delete "$FS/Main/" "$FS/$TEST_DB/" && chown -R odoo19:odoo19 "$FS/$TEST_DB" || exit 1
    sudo -u odoo19 $ODOO neutralize -c /etc/odoo19.conf -d "$TEST_DB" || exit 1
    echo "$TEST_DB angelegt und neutralisiert."
fi

# 2. Code des Branches in eigenem Worktree
git -C "$SRC" fetch -q origin || exit 1
# Der Worktree gehoert odoo19 (chown unten), git laeuft als root: ohne
# safe.directory bricht git ab Lauf 2 mit "dubious ownership" ab
git_wt() { git -c safe.directory="$WT" -C "$WT" "$@"; }
if [ -d "$WT" ]; then
    git_wt checkout -q --detach "origin/$BRANCH" || exit 1
else
    git -C "$SRC" worktree add -q --detach "$WT" "origin/$BRANCH" || exit 1
fi
echo "Stand: $(git_wt log --oneline -1)"
find "$WT" -name __pycache__ -prune -exec rm -rf {} + 2>/dev/null || true
chown -R odoo19:odoo19 "$WT"

# Test-Addons zuerst im Pfad: Module aus dem Worktree verdecken die Produktiv-Symlinks
rm -rf "$TA" && mkdir -p "$TA"
for d in "$WT"/*/; do
    name="$(basename "$d")"
    if [ -f "$d/__manifest__.py" ] || [ "$name" = "wb_license_client_php" ]; then
        ln -s "$WT/$name" "$TA/$name"
    fi
done
chown -h odoo19:odoo19 "$TA" "$TA"/*

# 3. Testlauf
: > "$LOG" && chown odoo19:odoo19 "$LOG"
sudo -u odoo19 $ODOO -c /etc/odoo19.conf -d "$TEST_DB" --db-filter="^${TEST_DB}\$" \
    --addons-path="$TA,/opt/odoo19/addons,/opt/odoo19/enterprise,/opt/odoo19/custom_addons" \
    -u "$MODULES" --test-enable --test-tags "$TEST_TAGS" --stop-after-init \
    --http-interface=127.0.0.1 --http-port=8169 --workers=0 --max-cron-threads=0 \
    --logfile="$LOG"
rc=$?
echo "odoo-bin Exit: $rc"
grep -E " (ERROR|CRITICAL) |odoo.tests.stats|[0-9]+ failed, [0-9]+ error" "$LOG" \
    | grep -v "Mute this logger" | cut -c1-240 | tail -40
echo "Log auf dem Server: $LOG"
if grep -qE " (ERROR|CRITICAL) " "$LOG"; then
    exit 1
fi
exit $rc
REMOTE
