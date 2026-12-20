# MCP servers

[Model Context Protocol](https://modelcontextprotocol.io) servers that AI
clients (Claude Code, Claude Desktop) call over Streamable HTTP at
`https://<app>.mcp.${SECRET_DOMAIN}/mcp`, from the home network and the VPN
only. Every server runs in the `mcp` namespace and follows the same pattern.

## How it works

- **Listener**: envoy-internal has a listener of its own for MCP servers,
  `https-mcp` for `*.mcp.${SECRET_DOMAIN}`
  (`kubernetes/apps/network/envoy-gateway/app/envoy.yaml`), with its own
  wildcard certificate (`kubernetes/apps/cert-manager/cert-manager/tls`; the
  main wildcard covers a single label, not `<app>.mcp.`). It takes routes
  from this namespace only, and envoy-internal is not behind the tunnel, so
  nothing here is reachable from the internet. Both https listeners report
  `OverlappingTLSConfig` (`OverlappingHostnames`, since `https` has no
  hostname): informational, as neither certificate covers the other's names,
  so HTTP/2 connections cannot be reused across them.
- **Client keys**: the SecurityPolicy `mcp` (`envoy-gateway/app/mcp.yaml`)
  requires a key on every request on that listener, sent as
  `Authorization: Bearer <key>`. Each client device has its own key in the
  SOPS Secret `mcp-client-keys` (client id → key), so one device can be
  revoked alone. Envoy answers 401 without a valid key, removes the key
  before the request reaches the server and passes the client id in
  `x-mcp-client`.
- **Server credentials**: a server that insists on a credential of its own
  gets it from an Envoy Gateway `HTTPRouteFilter` (`credentialInjection`) on
  its route, which runs after the key check. Clients only ever hold their
  gateway key.
- **NetworkPolicy** `envoy-internal-only` (`networkpolicy.yaml`): pods in
  `mcp` accept connections from envoy-internal's proxy pods only, so nothing
  in the cluster can call a server's Service directly and skip the key check.
  Egress stays open.
- **Sign-in pods**: a server whose sign-in needs a person runs it in a
  one-off pod beside the server (`task mcp:login`), never in the server's
  own pod. When the sign-in needs a browser window, the pod gets a screen
  as a sidecar: `ghcr.io/tturnerdev/browser-display`, built from
  `containers/browser-display`. It is shared by every server, pulled only
  when a sign-in runs, and stops with the pod.
- **DNS** needs no work: the UniFi external-dns instance publishes each
  route's hostname as an A record to envoy-internal, and k8s-gateway answers
  VPN clients. The Cloudflare instance only reads envoy-external's routes, so
  these names never reach public DNS.

## Adding an MCP server

1. Pick an image that serves Streamable HTTP itself, on a non-loopback
   address. A stdio-only server needs a stdio-to-HTTP bridge, built into an
   image of its own rather than added in the pod.
2. Add `<app>/ks.yaml` (`targetNamespace: mcp`) and `<app>/app/`; amazon's
   files are the template.
3. Route it on the MCP listener only: parentRef `envoy-internal` in
   `network`, `sectionName: https-mcp`, hostname
   `{{ .Release.Name }}.mcp.${SECRET_DOMAIN}`.
4. Only if the server wants its own credential: an `HTTPRouteFilter` with
   `credentialInjection` (see `amazon/app/httproutefilter.yaml`) whose Secret
   key `credential` holds the whole header value (`Bearer <token>`),
   referenced from the route rule's `filters` as an `ExtensionRef`. Never give
   that token to clients.
5. Add `./<app>/ks.yaml` to `kustomization.yaml` here.
6. Renovate: add the folder to list B ("Auto-merge less critical apps" in
   `.renovaterc.json5`) if its updates may merge unattended; anything else
   gets PRs.
7. If its sign-in is interactive, add a suspended `login` cronjob controller
   whose container sets `LOGIN_COMMAND` (see amazon); `task mcp:login
   APP=<app>` then works for it as well. If the sign-in can happen in a
   browser window, also give that controller the `display` sidecar and set
   `BROWSER_LOGIN_COMMAND` and `DISPLAY` on its container (amazon again; the
   contract is in `containers/browser-display/README.md`). `task mcp:login
   APP=<app> -- --browser` then shows the window in a browser tab here.
8. For Claude Desktop, build its extension with `task mcp:mcpb APP=<app>`
   (see [Clients](#clients)).

## Adding or revoking a client

The keys live in
`kubernetes/apps/network/envoy-gateway/app/mcp-client-keys.sops.yaml`, one
entry per client device:

```sh
sops kubernetes/apps/network/envoy-gateway/app/mcp-client-keys.sops.yaml
```

Add an entry with a fresh random key (for instance
`python3 -c 'import secrets; print(secrets.token_urlsafe(32))'`), or delete
one to revoke that device, then commit and push. Envoy Gateway watches the
Secret, so the change takes effect as soon as Flux applies it, without a
restart. A key works for every MCP server.

## Clients

A client connects to `https://<app>.mcp.${SECRET_DOMAIN}/mcp` and sends its
device's key as `Authorization: Bearer <key>`. One key per device serves
every server: Claude Code's server entries can share one headers helper, and
each Desktop extension asks for the same key.

- **Claude Code** speaks Streamable HTTP itself. A `headersHelper` (a
  command that prints `{"Authorization": "Bearer <key>"}`) keeps the key out
  of `~/.claude.json`:

  ```sh
  claude mcp add-json --scope user amazon-orders \
    '{"type":"http","url":"https://amazon.mcp.<domain>/mcp","headersHelper":"/path/to/print-headers"}'
  ```

  `--header "Authorization: Bearer <key>"` works too, with the key stored in
  the config.
- **Claude Desktop** cannot add these servers as custom connectors
  (Settings → Connectors): connectors connect from Anthropic's cloud, which
  cannot reach a LAN-only name. Instead each server gets a Desktop extension
  of its own, built from [`clients/mcpb-bridge`](../../../clients/mcpb-bridge/README.md)
  with `task mcp:mcpb APP=<app>`. The extension runs on Desktop's built-in
  Node.js with its dependencies inside it, so the desktop needs no Node.js,
  and Desktop keeps the device's key encrypted. A `claude_desktop_config.json`
  entry that runs `npx mcp-remote` still works on a desktop with Node.js 20
  or newer installed.

## amazon

[amazon-orders-mcp](https://github.com/alexdlaird/amazon-orders-mcp) (MIT):
Amazon orders, tracking, invoices, transactions, gift cards and Prime
payments as MCP tools, read through the Amazon session saved on its volume.
It runs upstream's Docker Hub image, `docker.io/alexdlaird/amazon-orders-mcp`:
the plain version tag for the server and `<version>-login` for sign-in, from
the same release and always bumped together. Renovate merges minor and patch
releases unattended (list B): the server scrapes Amazon's website, and
upstream ships its fixes as patch releases.

- The server is stateless Streamable HTTP on port 8000. `GET /health`
  answers without a token and without calling Amazon (the probes use it).
- Off loopback the server requires its own bearer token.
  `app/secret.sops.yaml` holds it twice: `AMAZON_ORDERS_MCP_TOKEN` for the
  pod and `credential` (`Bearer <token>`) for the gateway to inject. Change
  both together; Reloader restarts the pod.
- The `amazon` volume (1Gi `ceph-block`, not backed up) holds `config.yml`
  and the session, `cookies.json`; a sign-in recreates it.

### Signing in

The server never opens a browser, so sign in from a terminal:

```sh
task mcp:login APP=amazon
```

The task creates a Job from the suspended CronJob `amazon-login`, waits for
its pod and runs `amazon-orders login` in it. That pod runs upstream's
`-login` image, which carries the Chromium amazon-orders needs to clear
Amazon's JavaScript challenges, on the server's node (the volume is RWO).
The prompts (email, password, one-time code) are amazon-orders' own; nothing
typed is stored, only the session. The task deletes the Job when it exits, and
the pod gives up by itself after 30 minutes.

After a successful sign-in, the task also restarts the server
(`deployment/<app>`, a few seconds), so it starts from the new session.
amazon-orders-mcp 3.0.4 keeps a session Amazon rejected in memory: its tools
switch to a newer saved session on their own, but `check_session` keeps
reporting the old one as signed out until the server restarts. The task
first deletes the sign-in pod, so the volume is free on whichever node the new
server pod lands on.

Amazon sessions lapse. The tools then say the account is signed out and
suggest `amazon-orders login`; here that means running the task again.

Another Amazon account (each with its own sign-in) gets a name of its own:

```sh
task mcp:login -- AMAZON_ACCOUNT=<name>
```

Its session goes to `accounts/<name>/` on the volume, `check_session` lists
it, and every tool then takes `account: <name>` (the default account needs
none). `AMAZON_DOMAIN=<site>` signs in another Amazon site the same way.
Amazon Business accounts are not supported upstream (consumer accounts
only).

#### Signing in by hand, in a browser

Amazon sometimes answers a scripted sign-in with a challenge that only a
person can clear. The terminal sign-in then stops, usually with
`Timed out after 30 seconds waiting for Amazon to answer the sign-in page in
the browser`. In that case, sign in on Amazon's own page instead:

```sh
task mcp:login -- --browser
```

1. The task forwards the sign-in pod's screen to <http://localhost:6080>
   and opens it in your browser. The screen is blank at first. Under WSL,
   Windows' browser reaches it at the same address.
2. Press Enter in the terminal. A Chromium window opens on that screen at
   Amazon's sign-in page (`amazon-orders login --browser`).
3. Sign in there as you would anywhere: email, password, puzzle,
   one-time code. To paste, put the text in the clipboard box in the
   screen's side menu, then press Ctrl+V in the page.
4. Once Amazon shows you signed in, the browser closes, the session is
   saved and the task ends.

amazon-orders waits 5 minutes for the sign-in to finish; run the task again
if that runs out. `MCP_LOGIN_PORT=<port>` serves the screen on another local
port. It works for every account: `task mcp:login -- --browser
AMAZON_ACCOUNT=<name>`.
