#!/bin/bash
# Run on the Docker host alongside keystone.compose.yaml. Never fetch fork code as root.
set -euo pipefail
umask 077
case "${1:-}" in ""|--check|--test) ;; *) echo "Expected --check or --test" >&2; exit 2;; esac
cd "$(dirname "$0")"
exec 9>.keystone-update.lock
flock -n 9 || exit 0
[[ ! -e .pause-keystone ]] || exit 0
compose=keystone.compose.yaml
base=ghcr.io/seearms/keystone-aio
current=$(sed -nE 's/^FROM .*keystone-aio:([0-9.]+)@sha256:.*/\1/p' keystone/Dockerfile)
[[ $current =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]]
latest=$(curl --max-time 30 --retry 2 -fsSL https://api.github.com/repos/seeARMS/keystone/releases/latest |
  python3 -c 'import json,sys; r=json.load(sys.stdin); assert not r["prerelease"] and not r["draft"];print(r["tag_name"].removeprefix("v"))')
[[ $latest =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]]
echo "$(date -Is) installed=$current stable=$latest"
if [[ ${latest%.*} != "${current%.*}" ]]; then echo 'New release series requires review'; exit 0; fi
health() {
  docker exec keystone python3 -c '
import json,urllib.request
s=json.load(urllib.request.urlopen("http://127.0.0.1:8088/api/status",timeout=5))
assert s["control"]["connected"] and s["search"]["connected"]
assert not s["aiport"]["enabled"]
assert sum(v["provider"]=="CUDAExecutionProvider" for k,v in s["inference"].items() if k.startswith(("face:","lpr:")))>=4'
}
health
if (( 10#${latest##*.} <= 10#${current##*.} )); then
  [[ ${1:-} == --test ]] || exit 0
  latest=$current
fi
[[ ${1:-} != --check ]] || exit 0
stage=$(mktemp -d .keystone-update.XXXXXXXX)
cp -a keystone "$stage/"
cp "$compose" "$stage/previous.yaml"
cp keystone/Dockerfile "$stage/previous.Dockerfile"
docker pull "$base:$latest"
digest=$(docker image inspect --format '{{range .RepoDigests}}{{println .}}{{end}}' "$base:$latest" | sed -n "s|^$base@||p" | head -1)
[[ $digest =~ ^sha256:[0-9a-f]{64}$ ]]
image="local/keystone-routed:$latest-${digest:7:12}"
sed -i "1cFROM $base:$latest@$digest" "$stage/keystone/Dockerfile"
sed "s|^    image: .*|    image: $image|" "$compose" > "$stage/next.yaml"
docker compose -f "$stage/next.yaml" config -q
docker build -t "$image" "$stage/keystone"
for test in test_routes test_recognition; do
  docker compose -f "$stage/next.yaml" config --format json | python3 -c '
import sys,json,subprocess
env=json.load(sys.stdin)["services"]["keystone"]["environment"]
args=["docker","run","--rm","-i","--network","none","--user","keystone","--gpus","device=0"]
for k,v in env.items():
 if k.startswith(("KEYSTONE_VISION_","KEYSTONE_ACCEL_","OUTDOOR_CAMERA_","HISTORY_","LUNA_")):
  args.extend(["-e",k+"="+str(v)])
with open(sys.argv[2]) as fp:
 subprocess.run(args+["-e","KEYSTONE_CONFIG=","--entrypoint","python3",sys.argv[1],"-"],stdin=fp,check=True)
' "$image" "keystone/$test.py"
done
echo "Candidate passed. Recovery files in $stage"
[[ ${1:-} != --test ]] || exit 0
up() { docker compose -f "$compose" up -d --no-build --no-deps keystone; }
rollback() {
  touch .pause-keystone
  cp "$stage/previous.yaml" "$compose"
  cp "$stage/previous.Dockerfile" keystone/Dockerfile
  up
  echo "Rolled back image and paused updates. Inspect $stage."
}
trap rollback EXIT
cp "$stage/next.yaml" "$compose"
cp "$stage/keystone/Dockerfile" keystone/Dockerfile
up
for _ in {1..24}; do
  sleep 5
  if health 2>/dev/null; then trap - EXIT; echo "Connected on $latest"; exit 0; fi
done
exit 1
