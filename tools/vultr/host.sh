#!/usr/bin/env bash
# Run once as root on the newly provisioned VM.
set -euo pipefail
[[ $EUID == 0 && $# == 2 && $2 =~ ^[0-9a-f]{40}$ && $1 =~ ^[0-9a-f]{40}$ && ! -e /opt/gitcrab ]]
[[ $(stat -fc %T /sys/fs/cgroup) == cgroup2fs && $(nproc) == 8 ]]
useradd --create-home --shell /bin/bash --groups docker bench
install -d -o bench -g bench -m 700 /var/tmp/gc-run /opt/gitcrab
cd /opt/gitcrab
runuser -u bench -- git init -q
runuser -u bench -- git fetch -q --no-tags --depth=1 https://github.com/git-rust/git-crab.git "$1"
if [[ $1 != "$2" ]]; then
    runuser -u bench -- git fetch -q --no-tags --depth=1 https://github.com/git-rust/git-crab.git "$2"
fi
runuser -u bench -- git checkout -q --detach "$1"
runuser -u bench -- git submodule update --init --depth 1 -- tools/ce
[[ $(runuser -u bench -- git rev-parse HEAD:tools/ce) == "$(runuser -u bench -- git -C tools/ce rev-parse HEAD)" ]]

# The root cgroup lacks cpu.max and memory.max. Observe the shared parent
# of the service and its Docker containers, with no per-side limits.
cat > /etc/systemd/system/gitcrab.slice <<'EOF'
[Slice]
CPUAccounting=yes
CPUWeight=100
MemoryAccounting=yes
IOAccounting=yes
AllowedCPUs=0-7
EOF
systemctl daemon-reload
systemctl start gitcrab.slice
install -d /etc/docker
[[ ! -e /etc/docker/daemon.json ]]
echo '{"exec-opts":["native.cgroupdriver=systemd"],"cgroup-parent":"gitcrab.slice"}' > /etc/docker/daemon.json
systemctl restart docker
[[ $(docker info --format '{{.CgroupDriver}}:{{.CgroupVersion}}') == systemd:2 ]]
