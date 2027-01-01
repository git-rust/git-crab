# Evaluate the GitCrab Linux archive

Use a fresh Debian 13 (trixie) system on amd64 or arm64. The binary links to the system libraries. Other distributions and older glibc versions are untested. The archive contains the standalone server and its embedded UI. You can run the archive without Git submodules. The [CE reference environment](https://github.com/git-rust/git-crab/blob/main/docs/ce-web.md) builds the optional `forge-ce-web` gateway separately from the `tools/ce` submodule in a GitCrab source checkout.

Choose a published version from [GitHub Releases](https://github.com/git-rust/git-crab/releases). Download the assets together into an empty directory and [verify provenance and checksums](https://github.com/git-rust/git-crab/blob/main/docs/releasing.md#verify-a-download) before extraction. Set `version` to the verified version without the `v` prefix.

Install Git, curl, trusted certificates, the PostgreSQL 17 client and util-linux (for `flock`) from trixie. Ask a database administrator for an empty PostgreSQL 17 database and a role that owns it. This example uses a local Unix socket with peer authentication for the current unprivileged user.

```bash
sudo apt-get update
sudo apt-get install git curl ca-certificates postgresql-client-17 util-linux
base="gitcrab-v${version:?set the verified version}-linux-$(dpkg --print-architecture)"
tar -xzf "$base.tar.gz"
cd "$base"
bin/gitcrab --version
bin/forge-server --version
export DATABASE_URL='postgresql://localhost/gitcrab?host=/var/run/postgresql'
umask 077
export FORGE_REPOS="$HOME/gitcrab-test/repositories"
mkdir -p "$FORGE_REPOS"
bin/gitcrab create-user alice
read -rs -p 'Browser password (at least 12 characters) ' password
printf '\n'
printf '%s\n' "$password" | bin/gitcrab set-password alice
unset password
bin/gitcrab serve --listen 127.0.0.1:3030
```

Keep the printed token private. Check `curl --fail http://127.0.0.1:3030/health/ready` in another terminal. Sign in at http://127.0.0.1:3030/users/sign_in with the browser password. Keep `build.json` and `share/doc/gitcrab/` with the binaries for provenance, licenses and notices. Store repositories outside the installation directory. See the [backup and recovery guide](https://github.com/git-rust/git-crab/blob/main/docs/operations.md) before changing versions. Keep production data on the existing server.
