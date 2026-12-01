#!/bin/sh
# Builds, autoroutes and checks cornboard. The tools aren't in this repo: see "Tools you need" in README.md.
set -e
cd "$(dirname "$0")"

KICAD=${KICAD:-/Applications/KiCad/KiCad.app}
JAVA=${JAVA:-/opt/homebrew/opt/openjdk/bin/java}
# Any Freerouting version works: the newest jar in ~/Tools/freerouting/ is used
FREEROUTING=${FREEROUTING:-$(ls "$HOME"/Tools/freerouting/freerouting-*.jar 2>/dev/null | sort -V | tail -1)}

PY=$KICAD/Contents/Frameworks/Python.framework/Versions/Current/bin/python3
CLI=$KICAD/Contents/MacOS/kicad-cli

missing() {
  echo "Missing: $1"
  echo "See 'Tools you need' in README.md."
  exit 1
}
[ -x "$CLI" ] || missing "KiCad 10 at $KICAD (set KICAD=... if it's elsewhere)"
[ -x "$JAVA" ] || missing "Java at $JAVA (set JAVA=... if it's elsewhere)"
[ -f "$FREEROUTING" ] || missing "a Freerouting jar in ~/Tools/freerouting/ (or set FREEROUTING=...)"
echo "Using $(basename "$FREEROUTING")"

$PY make_board.py
$PY route.py export
rm -f cornboard.ses
"$JAVA" -Djava.awt.headless=true -jar "$FREEROUTING" -de cornboard.dsn -do cornboard.ses -mp 60 --gui.enabled=false > freerouting.log 2>&1
grep -E "Auto-routing stage completed" freerouting.log
$PY route.py import
$CLI pcb drc --severity-all -o drc.txt cornboard.kicad_pcb
