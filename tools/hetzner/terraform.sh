#!/usr/bin/env bash
# GitHub-hosted runner only. Nothing from this directory is an artifact.
set -euo pipefail
umask 077
export CHECKPOINT_DISABLE=1 TF_IN_AUTOMATION=true
base=${RUNNER_TEMP:?}/gc-hcloud
case $1 in
    init)
        mkdir -m700 "$base"
        cp tools/hetzner/{main.tf,.terraform.lock.hcl,lab.tftest.hcl} "$base/"
        cd "$base"
        curl -fsS --retry 3 --max-time 120 -o terraform.zip \
            https://releases.hashicorp.com/terraform/1.12.2/terraform_1.12.2_linux_amd64.zip
        echo '1eaed12ca41fcfe094da3d76a7e9aa0639ad3409c43be0103ee9f5a1ff4b7437  terraform.zip' | sha256sum -c -
        unzip -q terraform.zip terraform
        ./terraform fmt -check
        ./terraform init -input=false -lockfile=readonly
        ./terraform validate
        ./terraform test
        ;;
    prepare)
        cd "$base"
        ssh-keygen -q -t ed25519 -N '' -C gc-client -f client
        ssh-keygen -q -t ed25519 -N '' -C gc-host -f host
        curl -4fsS --max-time 15 --retry 2 https://checkip.amazonaws.com/ > runner-ip
        python3 - <<'PY'
from ipaddress import IPv4Address
import json
import os
from pathlib import Path
import time

address = IPv4Address(Path('runner-ip').read_text().strip())
if not address.is_global:
    raise SystemExit('Expected public runner IP')
Path('lab.auto.tfvars.json').write_text(json.dumps({
    'runner_ip': str(address), 'born': str(int(time.time())),
    'run_id': os.environ['GITHUB_RUN_ID'], 'attempt': os.environ['GITHUB_RUN_ATTEMPT'],
    'client_public': Path('client.pub').read_text().strip(),
    'host_public': Path('host.pub').read_text().strip(),
    'host_private': Path('host').read_text(),
}))
PY
        ;;
    apply|destroy)
        cd "$base"
        : "${HCLOUD_TOKEN:?Set HCLOUD_TOKEN in the hetzner-benchmark environment}"
        # Only the API sweeper may remove detached side resources. The provider
        # can otherwise detach a firewall or an IP that someone has reassigned.
        args=()
        if [[ $1 == destroy ]]; then args=(-target=hcloud_server.bench); fi
        if ! ./terraform "$1" "${args[@]}" -input=false -auto-approve -no-color > "$1.log" 2>&1; then
            echo "Terraform $1 failed. Check project access, quota, availability and cleanup." >&2
            exit 1
        fi
        if [[ $1 == apply ]]; then
            ./terraform output -raw ipv4 > address
        fi
        ;;
    *) exit 2 ;;
esac
