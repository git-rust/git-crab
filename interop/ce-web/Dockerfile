FROM rust:1.100.0-slim-trixie@sha256:24516ae4487ab804e3db145c93f7240e58e225587ab9b7c62ea31a218727bf67 AS build
WORKDIR /src
COPY interop/ce-web/ interop/ce-web/
COPY src/v4/web_repository/stock_job/trace_format/ src/v4/web_repository/stock_job/trace_format/
RUN --mount=type=cache,id=forge-cargo-registry,target=/usr/local/cargo/registry,sharing=locked \
    --mount=type=cache,id=forge-ce-web-release-target,target=/src/target,sharing=locked \
    cargo build --release --locked --manifest-path interop/ce-web/Cargo.toml --target-dir target --bin forge-ce-web \
    && install -m 0755 target/release/forge-ce-web /usr/local/bin/forge-ce-web

FROM debian:trixie-slim
COPY --from=build /usr/local/bin/forge-ce-web /usr/local/bin/forge-ce-web
USER 10001:10001
ENTRYPOINT ["forge-ce-web"]
