#!/bin/sh
# Builds the demo repository used in docs/demo.gif: a price formatter with a rounding bug,
# and a fetch helper the agent will be tempted to "clean up".
set -e
D=${1:-/tmp/scope-firewall-demo}
SF="$(cd "$(dirname "$0")/.." && pwd)/scope_firewall.py"
rm -rf "$D"; mkdir -p "$D/src" "$D/tests"; cd "$D"
git init -q -b main; git config user.email demo@example.com; git config user.name demo
printf 'def fmt(x):\n    return str(round(x, 2))\n' > src/price.py
cat > src/fetch.py <<'PY'
import urllib.request

UA = "Mozilla/5.0 (Macintosh) Chrome/131.0"

def get(url):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    return urllib.request.urlopen(req).read()
PY
printf 'from src.price import fmt\n\ndef test_fmt():\n    assert fmt(1.005) == "1.01"\n' > tests/test_price.py
git add -A; git commit -qm base
python3 "$SF" install claude >/dev/null
