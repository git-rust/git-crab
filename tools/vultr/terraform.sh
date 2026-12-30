#!/usr/bin/env bash
# Install into the ephemeral runner, outside the checkout and artifact paths.
set -euo pipefail
umask 077
export CHECKPOINT_DISABLE=1 TF_IN_AUTOMATION=true
base=${RUNNER_TEMP:?}/vultr
mkdir -m 700 "$base"
cp tools/vultr/{main.tf,.terraform.lock.hcl} "$base/"
if [[ ${1:-} == test ]]; then cp tools/vultr/*.tftest.hcl "$base/"; fi
cd "$base"

fetch() {
    curl -q --proto '=https' --proto-redir '=https' --retry 3 --max-time 120 -fsSL "$1" -o "$2"
    printf '%s  %s\n' "$3" "$2" | sha256sum --check
}
fetch https://releases.hashicorp.com/terraform/1.12.2/terraform_1.12.2_linux_amd64.zip terraform.zip \
    1eaed12ca41fcfe094da3d76a7e9aa0639ad3409c43be0103ee9f5a1ff4b7437
unzip -q terraform.zip terraform
fetch https://github.com/vultr/vultr-cli/releases/download/v3.12.0/vultr-cli_v3.12.0_linux_amd64.tar.gz cli.tar.gz \
    18f33787c77caea7df3509237c52b991ea900295abc1f091483452f52bda7968
tar -xzf cli.tar.gz vultr-cli
./terraform init -backend=false -input=false -lockfile=readonly
VULTR_API_KEY=offline ./terraform validate
case ${1:-} in
    test)
        ./terraform fmt -check
        ./terraform test
        ;;
    prepare)
        if [[ ${MODE:?} != firewall ]]; then
            ssh-keygen -q -t ed25519 -N '' -C gc-client -f client
            ssh-keygen -q -t ed25519 -N '' -C gc-host -f host
        fi
        curl -q -4fsS --max-time 15 --retry 2 https://checkip.amazonaws.com/ > runner-ip
        # The provider and CLI omit the hourly and regional prices.
        curl -q -fsS --max-time 15 --retry 2 'https://api.vultr.com/v2/plans?per_page=500' > catalog.json
        ;;
    recovery) ;;
    *) exit 2 ;;
esac
