#!/usr/bin/env bash
# Exercise invalid contributor setups without editing the checkout.
set -euo pipefail
cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.."
work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT
git ls-files -z -- . ":(exclude)tools/ce" | tar -cf - --null -T - | tar -xf - -C "$work"
cd "$work"

reject() {
    local expected=$1 result=0
    shift
    "$@" >check.log 2>&1 || result=$?
    if [[ $result != 1 ]] || ! grep -Fq "$expected" check.log; then
        cat check.log >&2
        echo "Expected failure mentioning $expected" >&2
        exit 1
    fi
}

python3 scripts/check-community.py
mkdir -p tools/ce/interop/ce-web
touch tools/ce/interop/ce-web/Cargo.toml
cp CONTRIBUTING.md saved-guide
printf '\n[Optional adapter](tools/ce/interop/ce-web/Cargo.toml)\n' >> CONTRIBUTING.md
reject 'link into optional submodule tools/ce/interop/ce-web/Cargo.toml' python3 scripts/check-community.py
mv saved-guide CONTRIBUTING.md
cp -R .agents/skills/gitcrab-contribute .agents/skills/duplicate
reject '.agents/skills/duplicate' python3 scripts/check-community.py
mv .agents/skills/duplicate saved
ln -s ../../.agents/skills/gitcrab-contribute .claude/skills/duplicate
reject '.claude/skills/duplicate' python3 scripts/check-community.py
mv .claude/skills/duplicate saved-alias
for guide in deploy/README.md docs/ce-web.md tools/frontend/README.md qa/native-qa.md \
    qa/gitlab_e2e/README.md tests/compat/README.md tests/visual/README.md; do
    cp "$guide" saved-guide
    printf '\n[Broken](missing-guide.md)\n' >> "$guide"
    reject 'broken or out-of-tree link missing-guide.md' python3 scripts/check-community.py
    mv saved-guide "$guide"
done
mv tools/frontend saved-frontend
reject 'tools/frontend:' python3 scripts/check-community.py
mv saved-frontend tools/frontend
for guide in README.ru.md qa/gitlab_e2e/README.md; do
    mv "$guide" saved-guide
    reject "$guide:1: missing regular file" python3 scripts/check-community.py
    mv saved-guide "$guide"
done
printf '\n[Broken](missing-contributor-page.md)\n' >> README.md
reject 'missing-contributor-page.md' python3 scripts/check-community.py

touch scripts/package-ce.py
if [[ -f web/ce.zip ]]; then mv web/ce.zip saved-archive; fi
reject 'web/ce.zip' ./scripts/doctor ui

mkdir incompatible
cat > incompatible/git <<'EOF'
#!/bin/sh
[ "$1" = --version ] || exit 1
echo 'test tool'
EOF
chmod +x incompatible/git
ln -s git incompatible/flock
ln -s git incompatible/rustup
for mode in rust server; do
    reject 'git show-ref --exists' env PATH="$work/incompatible:$PATH" ./scripts/doctor "$mode"
done
reject 'flock --no-fork' env PATH="$work/incompatible:$PATH" ./scripts/doctor server
echo 'Verified duplicate skill, guide, link, archive and tool checks.'
