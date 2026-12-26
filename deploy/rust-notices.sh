#!/bin/sh
# Copy the license files shipped by Cargo crates while the registry is mounted.
set -eu
dest=/usr/share/doc/gitcrab/rust
mkdir -p "$dest"
cargo tree --locked -p forge-server -e normal,build --prefix none --format '{p}' > /tmp/tree
awk '$2 ~ /^v[0-9]/ && $1 != "forge-server" {print $1 "-" substr($2,2)}' /tmp/tree |
    sort -u > "$dest/crates.txt"
test -s "$dest/crates.txt"
while read -r crate; do
    for src in "$CARGO_HOME"/registry/src/*/"$crate"; do
        test -d "$src" || exit 1
        mkdir -p "$dest/$crate"
        for file in "$src"/LICENSE* "$src"/COPYING* "$src"/NOTICE* "$src"/LICENCE* "$src"/licenses; do
            if [ -e "$file" ]; then
                cp -rL "$file" "$dest/$crate/"
            fi
        done
        # These crate archives omit a standalone license at the root. Preserve
        # their declarations and include the applicable text for each one.
        if [ -z "$(find "$dest/$crate" -type f -size +0c -print -quit)" ]; then
            cp "$src/Cargo.toml" "$dest/$crate/"
            case "$crate" in
                Inflector-0.11.4)
                    # whatisinternet/inflector at a4a95eac75043f4bffb127c7c8ec886b5b106053, LICENSE.md
                    cp deploy/Inflector-LICENSE "$dest/$crate/LICENSE.md" ;;
                qrcodegen-1.8.0)
                    sed -n '1,/^[ ]*\*\//p' "$src/src/lib.rs" > "$dest/$crate/LICENSE"
                    grep -q 'Permission is hereby granted' "$dest/$crate/LICENSE" ;;
                asn1-rs-impl-0.2.0|delegate-0.13.5|kbkdf-0.1.0-rc.1|russh-0.65.4|russh-cryptovec-0.62.0|russh-util-0.52.0)
                    cp /usr/share/common-licenses/Apache-2.0 "$dest/$crate/LICENSE-APACHE" ;;
                crypto-glue-0.2.3|webauthn-attestation-ca-0.6.3|webauthn-rs-0.6.3|webauthn-rs-core-0.6.3|webauthn-rs-proto-0.6.3)
                    cp /usr/share/common-licenses/MPL-2.0 "$dest/$crate/LICENSE-MPL" ;;
                *) echo "Review missing license for $crate" >&2; exit 1 ;;
            esac
        fi
    done
done < "$dest/crates.txt"
cd "$dest"
find . -mindepth 2 -type f -printf '%P\0' | LC_ALL=C sort -z | xargs -0 sha256sum > SHA256SUMS
