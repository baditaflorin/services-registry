#!/bin/sh
# Nightly example check, run ON the builder (CT108) by verify-examples-nightly.timer.
# Runs verify-examples-run.sh --local (a 1 h scoped key, revoked at the end), keeps the result in
# /var/lib/verify-examples/services.examples.json and writes the Prometheus textfile. Regressions (ok -> broken) go to the journal.
set -u
STATE=/var/lib/verify-examples
PROM=${VERIFY_EXAMPLES_PROM:-/var/lib/prometheus-node-exporter/textfile/fleet_examples.prom}
OUT=$STATE/services.examples.json
mkdir -p "$STATE"
[ -e "$STATE/PAUSE" ] && { echo "verify-examples-nightly: paused ($STATE/PAUSE exists)"; exit 0; }
[ -s "$OUT" ] && cp "$OUT" "$STATE/previous.json"
/usr/local/bin/verify-examples-run --local --out "$OUT" --ref origin/main
rc=$?
if [ "$rc" -ne 0 ] && [ "$rc" -ne 3 ]; then
  /usr/local/bin/verify-examples-metrics --new "$OUT" --out "$PROM" --failed
  echo "verify-examples-nightly: the run failed (exit $rc)" >&2
  exit "$rc"
fi
# The full run's key lists about 390 hostnames and the gateway forwards that list to the backend. random-proxy's Python backend
# refuses a header line over 8190 bytes, so random-proxy reads as "rejected" although it works. Check it again with a key scoped
# to it and its backends; a partial run only replaces those services in $OUT.
if [ "$rc" -eq 0 ]; then
  /usr/local/bin/verify-examples-run --local --only random-proxy,c-proxy,proxy,node-proxy,python-proxy --out "$OUT" --ref origin/main
  again=$?
  if [ "$again" -eq 3 ]; then
    rc=3
  elif [ "$again" -ne 0 ]; then
    echo "verify-examples-nightly: the proxy re-check failed (exit $again); the full run's result stands" >&2
  fi
fi
reg=$(/usr/local/bin/verify-examples-metrics --new "$OUT" --old "$STATE/previous.json" --out "$PROM")
[ -n "$reg" ] && echo "verify-examples-nightly: REGRESSED (ok -> broken): $(echo "$reg" | tr '\n' ' ')" >&2
# Publish the result to the registry (a pull request, only when a state changed and the run looks healthy). Never fails the unit.
if [ "$rc" -eq 0 ] && [ ! -e "$STATE/NO_PUBLISH" ]; then
  /usr/local/bin/verify-examples-publish --result "$OUT" || echo "verify-examples-nightly: publish did not finish (see above); the metrics are unaffected" >&2
fi
exit "$rc"     # 3 = the key could not be shown revoked: the unit fails so it is noticed
