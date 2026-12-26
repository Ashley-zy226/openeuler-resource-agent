#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")"
py=/usr/bin/python3
[[ $EUID == 0 && $($py -EsB -c 'import sys;print(sys.version_info[:2])') == '(3, 11)' ]] || { echo 'Need guest root and /usr/bin/python3 3.11';exit 2; }
case "${1:-}" in
 ready|pack) [[ $# == 1 ]] || exit 2;;
 pair|continue) [[ $# == 2 && $2 == --apply ]] || exit 2;;
 *) echo 'ready | pair --apply | continue --apply | pack';exit 2;;
esac
exec 9>>/run/agentv2-mixed.lock
flock -n 9
if [[ $1 == pack ]]; then
 shopt -s nullglob
 files=(SHA256SUMS *.json *.jsonl *.log *.started HOST.txt)
 [[ ! -d formal ]] || files+=(formal)
 archive="../A-EulerScope-$(date +%Y%m%d-%H%M%S)-$$.tar.gz"
 tar -czf "$archive" "${files[@]}"
 sha256sum "$archive"
 exit
fi
sha256sum --quiet -c SHA256SUMS
[[ ! -e "$1.started" ]] || { echo 'Already attempted. STOP and pack.';exit 1; }
set -C
date -Is > "$1.started"
exec > >(tee "$1.log") 2>&1
readonly stage="$1"
block=0
finish(){
 rc=$?
 trap - EXIT
 set +e
 if [[ $rc != 0 ]]; then
   if [[ $block != 0 && -f before-$block.json && ! -e journal-$block.jsonl ]];then "$py" -EsB pilot.py collect "$block";fi
   if [[ -f machine.json ]];then
     if ! "$py" -EsB preflight.py > "stop-$stage.json.tmp"; then
       echo "STOP: preflight failed, check scheduler status independently" >&2
     elif [[ ! -e "stop-$stage.json" ]]; then
       mv "stop-$stage.json.tmp" "stop-$stage.json"
     fi
   fi
   echo "STOP: keep all output, no retries"
 fi
 echo "exit_code=$rc"
 exit "$rc"
}
trap finish EXIT
if [[ $1 == ready ]];then
 [[ ! -e formal && ! -e machine.json ]]
 "$py" -EsB -m unittest discover -s tests -q
 "$py" -EsB -m eulerscope.unified
 clang -O2 -g -target bpf -c wait.bpf.c -o wait.bpf.o
 "$py" -EsB pilot.py ready
 exit
fi
[[ -s ready.json ]]
if [[ $1 == pair ]];then blocks=(1);else blocks=(2 3 4);fi
for block in "${blocks[@]}";do
 "$py" -EsB pilot.py before "$block"
 "$py" -EsB probe.py
 systemd-run --quiet --wait --pipe --collect --slice=-.slice --property=Delegate=cpu --property=CPUWeight=100 --property=RuntimeMaxSec=150 --working-directory="$PWD" --unit="agentv4-$block" "$py" -EsB -u driver.py "$block" --apply
 "$py" -EsB pilot.py collect "$block"
 "$py" -EsB pilot.py after "$block"
done
echo PASS
