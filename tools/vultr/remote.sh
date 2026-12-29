#!/usr/bin/env bash
# No cloud token or repository credentials are passed to this step or the VM.
set -euo pipefail
umask 077
[[ $GITHUB_REF == refs/heads/main && $GITHUB_EVENT_NAME == workflow_dispatch ]]
[[ $GITHUB_SHA =~ ^[a-f0-9]{40}$ && $GITHUB_SHA == "$(git rev-parse HEAD)" ]]
[[ $CANDIDATE_SHA =~ ^[a-f0-9]{40}$ ]]
case $MODE in smoke|compatibility|performance|full) ;; *) exit 2 ;; esac
base=${RUNNER_TEMP:?}/vultr
[[ -s $base/ip && -s $base/client && -s $base/known_hosts ]] || { echo 'Missing Vultr SSH configuration' >&2; exit 1; }
ip=$(<"$base/ip")
[[ $ip =~ ^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$ ]]
remote() {
    ssh -F /dev/null -i "$base/client" -o BatchMode=yes -o IdentitiesOnly=yes \
        -o StrictHostKeyChecking=yes -o GlobalKnownHostsFile=/dev/null -o UserKnownHostsFile="$base/known_hosts" \
        -o HostKeyAlgorithms=ssh-ed25519 -o ConnectTimeout=8 -o ServerAliveInterval=30 \
        -o ServerAliveCountMax=5 "root@$ip" "$@" 2>> "$base/ssh.log"
}
ready=0
for _ in {1..36}; do
    if remote 'true' </dev/null; then ready=1; break; fi
    sleep 5
done
[[ $ready == 1 ]] || { echo 'SSH host verification or connection failed'; exit 1; }
remote 'timeout 180 cloud-init status --wait' </dev/null > "$base/cloud.log"
echo 'Installing system packages'
remote "cat > /root/install.sh && bash /root/install.sh $MODE" < tools/vultr/install.sh > "$base/packages.log"
echo 'Preparing the pinned checkout and shared cgroup'
remote "cat > /root/host.sh && bash /root/host.sh $GITHUB_SHA $CANDIDATE_SHA" < tools/vultr/host.sh > "$base/host.log"
digest=none
if [[ $MODE == performance || $MODE == full ]]; then
    sha256sum --check "$RUNNER_TEMP/candidate.sha256"
    digest=$(cut -d' ' -f1 "$RUNNER_TEMP/candidate.sha256")
    [[ $digest =~ ^[a-f0-9]{64}$ ]]
    tar -C target/release -cf - forge-server examples/e7 examples/e8 examples/e8_ci |
        remote 'runuser -u bench -- tar -C /var/tmp/gc-run -xf -'
fi
echo "Running $MODE"
status=0
remote "systemd-run --quiet --wait --collect --pipe --slice=gitcrab.slice \
  --property=BindReadOnlyPaths=/sys/fs/cgroup/gitcrab.slice:/sys/fs/cgroup \
  --working-directory=/opt/gitcrab --uid=bench --gid=bench --property=CPUWeight=100 --property=SupplementaryGroups=docker \
  --setenv=HOME=/home/bench --setenv=MODE=$MODE --setenv=GITHUB_SHA=$GITHUB_SHA \
  --setenv=GITHUB_REF=$GITHUB_REF --setenv=GITHUB_EVENT_NAME=$GITHUB_EVENT_NAME \
  --setenv=CANDIDATE_SHA=$CANDIDATE_SHA --setenv=APPROVED_BINARY_SHA256=$digest /bin/bash tools/vultr/run.sh \
  > /var/tmp/gc-run/workload.log 2>&1" </dev/null || status=$?
remote 'head -c 1024 /var/tmp/gc-run/stages' > "$base/stages"
if grep -Fxq paired "$base/stages"; then
    remote 'cd /var/tmp/gc-run/paired && for f in b/results/report.json a/results/report.json; do
        if test -s "$f"; then head -c 8388608 "$f"; break; fi
    done' > "$base/results" || { (( status != 0 )) || status=1; }
    if ! remote 'cd /opt/gitcrab && runuser -u bench -- python3 -B tools/e8/capacity_sample.py \
        --collect /var/tmp/gc-run/paired' > "$base/windows"; then
        echo 'No complete set of four matched capacity windows.'
        (( status != 0 )) || status=1
    fi
fi
python3 -B tools/vultr/report.py "$status" "$digest"
exit "$status"
