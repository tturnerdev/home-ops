# mcpb-bridge

A Claude Desktop extension (an [MCP Bundle](https://github.com/modelcontextprotocol/mcpb),
`.mcpb`) that connects Claude Desktop to one MCP server behind the MCP gateway
(`kubernetes/apps/mcp`). Every server gets a bundle of its own, built from this
template.

## Why

- Desktop's custom connectors (Settings → Connectors) connect from Anthropic's
  cloud, which cannot reach the gateway: it answers on the home network and
  the VPN only.
- `claude_desktop_config.json` can only start local programs that speak stdio.
  A bridge started from there (`npx mcp-remote`) needs Node.js installed on the
  desktop and downloads its code on every start.
- An extension runs on the Node.js that Claude Desktop ships with ("Use
  built-in Node.js for MCP", on by default). Every dependency is inside the
  bundle, pinned by `package-lock.json`, so nothing is installed or downloaded
  on the desktop. The device key is a sensitive setting, which Desktop stores
  encrypted with the OS keychain rather than in a file.

## How it works

`server/index.js` reads two variables that the manifest sets:
`MCP_SERVER_URL`, written into the manifest when the bundle is built, and
`MCP_GATEWAY_KEY`, the key entered in the extension's settings. It then runs
the vendored [mcp-remote](https://github.com/punkpeye/mcp-remote) proxy in its
own process, as
`mcp-remote <url> --transport http-only --no-oauth --header 'Authorization:${MCP_GATEWAY_AUTHORIZATION}'`.
mcp-remote fills in that variable from the environment, so the key is never on
a command line, and with `--no-oauth` a wrong key ends in a 401 error instead
of a browser sign-in. Desktop's built-in Node.js cannot start a Node.js
subprocess, which is why the proxy runs in-process.

The build fills the placeholders in `manifest.template.json`: `{{NAME}}`,
`{{DISPLAY_NAME}}`, `{{DESCRIPTION}}`, `{{VERSION}}` (the version in
`package.json`) and `{{SERVER_URL}}`. The URL is fixed in the bundle, not a
setting: a bundle serves one server, and Desktop could keep a setting's
default from the first install after a rebuild changes it.

## Building

```sh
task mcp:mcpb APP=amazon NAME=amazon-orders TITLE="Amazon Orders"
```

- `APP`: the server's app name. The URL is `https://<APP>.mcp.${SECRET_DOMAIN}/mcp`.
- `NAME` (default `APP`): the extension's name and file name. Keep it: Desktop
  knows the extension by it (and the author, `home-ops`), so a rebuilt bundle
  with the same name replaces the installed one.
- `TITLE` (default `NAME` in title case): the name Desktop shows.

The task installs the dependencies from the lockfile (`npm ci --omit=dev`),
checks and packs the bundle with the pinned `@anthropic-ai/mcpb` and writes
`~/backups/home-ops/mcp/mcpb/<NAME>.mcpb` (`OUT_DIR=` to change). A bundle
holds the real URL, so it never goes into git. Building needs Node.js on the
build machine only (pinned in `.mise.toml`).

Bump `version` in `package.json` when this template or its lockfile changes,
so Desktop shows which build is installed.

## Installing

1. Copy the `.mcpb` to a folder on the desktop itself, such as Downloads.
   Desktop refuses to install from a network path, and `\\wsl.localhost\…` is
   one.
2. Open it in Claude Desktop. On macOS, double-click it. On Windows, where the
   app does not register `.mcpb` files, use Settings → Extensions (newer
   versions: Settings → Desktop app → Manage, next to Extensions) → Advanced
   settings → Install Extension…
3. Click Install, and paste the device's key from `mcp-client-keys` when asked
   for the MCP gateway key.
4. The extension is listed under Settings → Extensions, and its tools are
   available in new chats.

## Updating

- New key: open the extension under Settings → Extensions and enter the new
  key. Each extension keeps its own copy of the device's key.
- New build (template, mcp-remote or domain change): build it again and
  install the new file over the old one. Local extensions do not update
  themselves.
- Another MCP server: build one more bundle with its `APP` and install it the
  same way.

## Notes

- Logs: `~/Library/Logs/Claude/` on macOS, `%LOCALAPPDATA%\Claude\logs\` on
  Windows (`mcp-server-<name>.log`).
- The bundle is unsigned. Desktop installs it after a confirmation, unless an
  organization policy requires signed extensions or allows listed ones only.
- Installing Node.js on a desktop later changes nothing while "Use built-in
  Node.js for MCP" is on. With it off (Settings → Extensions → Advanced
  settings), Desktop runs the bundle on an installed Node.js 20.18.1 or newer
  (`compatibility.runtimes.node` in the manifest), and on its own when there
  is none.
- mcp-remote creates an empty `~/.mcp-auth/mcp-remote-v1` directory; with
  `--no-oauth` it stores nothing there.
