FROM debian:bookworm-slim@sha256:e67eeead736ff7bbe258ef088bff683635c561b1fcfefad0806c1df4ab49ce0e
RUN apt-get update && apt-get install -y --no-install-recommends git ca-certificates bubblewrap && rm -rf /var/lib/apt/lists/*
RUN useradd --uid 10001 --create-home seat && install -d -o seat -g seat /workspace
COPY codex-exec-server /usr/local/bin/codex-exec-server
WORKDIR /workspace
USER 10001:10001
ENV HOME=/home/seat
ENTRYPOINT ["/usr/local/bin/codex-exec-server"]
