# browser-display: a screen that a person watches and drives from a web
# browser, for a pod whose app needs someone at a browser window, such as an
# MCP server's sign-in. TigerVNC's Xvnc is the X display; websockify serves
# noVNC and bridges it to Xvnc. Everything comes from Debian, so a rebuild
# picks up updates and no version here needs tracking. See README.md.
FROM debian:trixie-slim@sha256:faa19aad47c2bab02ff384beff2e98af8a452d6a089015a639b502e123d48979

ARG DEBIAN_FRONTEND=noninteractive

RUN apt-get update \
    && apt-get install -y --no-install-recommends novnc tigervnc-standalone-server tini websockify \
    && rm -rf /var/lib/apt/lists/*

COPY --chmod=0755 browser-display /usr/local/bin/browser-display
# The viewer's front page: connects at once, scales the screen to the window
# and reconnects after a drop
COPY --chmod=0644 index.html /usr/share/novnc/index.html

# Runs as any user; 1000 matches the app images it sits beside
USER 1000:1000
EXPOSE 6080
ENTRYPOINT ["/usr/bin/tini", "-g", "--", "/usr/local/bin/browser-display"]
