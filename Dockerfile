# Only the packaging stage needs Python. Verify the same browser archive as CI.
FROM python:3.13-slim-trixie@sha256:608ead88b4be5e5f73e861b3fc7cc07076c9565a907051140a252e4d7be36534 AS ce-notices
WORKDIR /src
COPY scripts/package-ce.py scripts/ce-19.6.2-*-assets.json scripts/
COPY src/stock_ce_assets/ce-19.6.2.json src/stock_ce_assets/
COPY tests/fixtures/ce-19.6.2/ce-web-routes.tsv tests/fixtures/ce-19.6.2/
COPY web/ce.zip web/
RUN python3 scripts/package-ce.py --export-notices /notices

# Match the compiler version in rust-toolchain.toml.
FROM rust:1.100.0-slim-trixie@sha256:24516ae4487ab804e3db145c93f7240e58e225587ab9b7c62ea31a218727bf67 AS build
WORKDIR /src
COPY Cargo.toml Cargo.lock build.rs ./
COPY src/ src/
COPY migrations/ migrations/
COPY web/ web/
COPY scripts/ce-19.6.2-*-assets.json scripts/
COPY deploy/rust-notices.sh deploy/Inflector-LICENSE deploy/
RUN --mount=type=cache,id=forge-cargo-registry,target=/usr/local/cargo/registry,sharing=locked \
    --mount=type=cache,id=forge-release-target,target=/src/target,sharing=locked \
    cargo clean --release --package forge-server \
    && cargo build --release --locked -p forge-server \
    && install -m 0755 target/release/forge-server /usr/local/bin/ \
    && sh deploy/rust-notices.sh

# Keep relative links between bundled asset notices and their licenses intact.
COPY LICENSE ./
COPY docs/GitLab-LICENSE docs/
COPY tools/frontend/vendor/gitlab/LICENSE /usr/share/doc/gitcrab/frontend/vendor/gitlab/LICENSE
RUN cp --parents LICENSE docs/GitLab-LICENSE Cargo.lock \
        web/*/*LICENSE* web/*/*NOTICE* web/*/SOURCES.md \
        src/v4/templates/*-LICENSE src/v4/templates/SOURCES.md /usr/share/doc/gitcrab/ \
    && chmod -R a+rX /usr/share/doc/gitcrab/

FROM debian:trixie-slim AS runtime
LABEL org.opencontainers.image.title="GitCrab" \
      org.opencontainers.image.description="GitCrab, a self-hosted Git server" \
      org.opencontainers.image.source="https://github.com/git-rust/git-crab" \
      org.opencontainers.image.licenses="MIT"
RUN apt-get update && apt-get install -y --no-install-recommends git curl ca-certificates postgresql-client-17 util-linux \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --system --uid 10001 --home /var/lib/forge forge \
    && install -d -o forge -g forge -m 0700 /var/lib/forge/repositories
USER forge
ENV FORGE_REPOS=/var/lib/forge/repositories
ENTRYPOINT ["gitcrab"]
CMD ["serve","--listen","0.0.0.0:3030"]

FROM runtime AS native
USER root
COPY --from=build /usr/local/bin/forge-server /usr/local/bin/gitcrab
RUN ln -s gitcrab /usr/local/bin/forge-server
COPY --from=build /usr/share/doc/gitcrab/ /usr/share/doc/gitcrab/
COPY --from=ce-notices /notices/ /usr/share/doc/gitcrab/ce/
USER forge
