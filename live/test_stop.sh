#!/bin/bash
# Offline test of the real EXIT handler only. Never start a guest service.
set -eu
source_file="$(dirname "$0")/run.sh"
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
sed -n '/^readonly stage=/,/^trap finish EXIT/p' "$source_file" > "$tmp/handler.sh"
cd "$tmp"
cat >>handler.sh <<'END'
py=mock
mock(){
  [[ $2 == preflight.py ]] || return 5
  echo '{"status":"mock"}'
  return "$probe_rc"
}
exit 17
END
touch machine.json
for stage in ready first continue; do
  rc=0
  probe_rc=0 bash -euC handler.sh "$stage" > "$stage.log" || rc=$?
  [[ $rc == 17 ]]
  grep -q mock "stop-$stage.json"
  grep -q exit_code=17 "$stage.log"
done
rc=0
probe_rc=2 bash -euC handler.sh failed > failed.log 2>&1 || rc=$?
[[ $rc == 17 && ! -e stop-failed.json ]]
grep -q 'preflight failed' failed.log
echo 'STOP tests PASS'
