# MCP servers

[Model Context Protocol](https://modelcontextprotocol.io) servers that AI
clients call over Streamable HTTP. Every server runs in the `mcp` namespace
and follows the same pattern, with two ways in:

- **LAN and VPN**: `https://<app>.mcp.${SECRET_DOMAIN}/mcp`, for Claude Code
  and Claude Desktop extensions, with a client key per device.
- **Public, for claude.ai custom connectors**:
  `https://<app>-mcp.${SECRET_DOMAIN}/mcp`, through the Cloudflare tunnel,
  answered only for Anthropic's connector source ranges, and signed in with
  OAuth that only the server's owner can approve ([Public
  access](#public-access-claudeai-custom-connectors)).

## How it works

- **Listener**: envoy-internal has a listener of its own for MCP servers,
  `https-mcp` for `*.mcp.${SECRET_DOMAIN}`
  (`kubernetes/apps/network/envoy-gateway/app/envoy.yaml`), with its own
  wildcard certificate (`kubernetes/apps/cert-manager/cert-manager/tls`; the
  main wildcard covers a single label, not `<app>.mcp.`). It takes routes
  from this namespace only, and envoy-internal is not behind the tunnel, so
  nothing on it is reachable from the internet. Both https listeners report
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
- **NetworkPolicy** `envoy-only` (`networkpolicy.yaml`): pods in `mcp`
  accept connections from the two gateways' proxy pods only (envoy-internal,
  and envoy-external for the public routes), so nothing in the cluster can
  call a server's Service directly and skip the gateway's checks. Egress
  stays open.
- **Sign-in pods**: a server whose sign-in needs a person runs it in a
  one-off pod beside the server (`task mcp:login`), never in the server's
  own pod. When the sign-in needs a browser window, the pod gets a screen
  as a sidecar: `ghcr.io/tturnerdev/browser-display`, built from
  `containers/browser-display`. It is shared by every server, pulled only
  when a sign-in runs, and stops with the pod.
- **DNS** needs no work: the UniFi external-dns instance publishes each
  route's hostname as an A record to envoy-internal, and k8s-gateway answers
  VPN clients. The Cloudflare instance only reads envoy-external's routes, so
  the `<app>.mcp.` names never reach public DNS; it publishes the public
  `<app>-mcp.` names as proxied CNAMEs to the tunnel.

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
9. For claude.ai: only a server that signs clients in with OAuth itself
   (amazon) or behind netbox's OAuth gateway. Include
   `../../../../components/mcp-public` in `app/kustomization.yaml` and set
   `MCP_PORT` (the port of the OAuth endpoints and `/mcp`) next to `APP` in
   `ks.yaml`; the Service must be named `APP` (app-template's default). See
   [Public access](#public-access-claudeai-custom-connectors).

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
- **Claude Desktop** can add a server's public URL as a custom connector,
  like claude.ai (below): connectors connect from Anthropic's cloud, which
  cannot reach a LAN-only name. Or each server gets a Desktop extension
  of its own, on the LAN name, built from [`clients/mcpb-bridge`](../../../clients/mcpb-bridge/README.md)
  with `task mcp:mcpb APP=<app>`. The extension runs on Desktop's built-in
  Node.js with its dependencies inside it, so the desktop needs no Node.js,
  and Desktop keeps the device's key encrypted. A `claude_desktop_config.json`
  entry that runs `npx mcp-remote` still works on a desktop with Node.js 20
  or newer installed.

## Public access (claude.ai custom connectors)

claude.ai (and Claude Desktop and mobile, which share its connectors) reaches
a server at `https://<app>-mcp.${SECRET_DOMAIN}/mcp`. One label under the
domain, so Cloudflare's certificate covers it: `<app>.mcp.` would not.

- **Path**: Cloudflare → the tunnel's `*.${SECRET_DOMAIN}` rule →
  envoy-external → the server's Service. The routes come from
  `kubernetes/components/mcp-public`; the Cloudflare external-dns instance
  publishes the name.
- **Source ranges**: the SecurityPolicy `<app>-public` lets only
  `160.79.104.0/21` and `153.61.208.0/20`, Anthropic's published connector
  source ranges, reach the server; everyone else gets 403 from Envoy. The
  client address comes from `X-Forwarded-For`, trusting one hop
  (cloudflared): Cloudflare appends the real address, so a client cannot
  claim one of those ranges with a header of its own. A device on the LAN
  that connects to envoy-external directly can, but still has to sign in.
  Update the list there if Anthropic changes its ranges.
- **Sign-in pages**: `/authorize` and `/oauth/consent` (route
  `<app>-public-sign-in`) answer from anywhere, since the browser that opens
  them is yours, wherever you are. Nothing on them works without the
  server's secret.
- **OAuth**: claude.ai registers itself (dynamic client registration), sends
  your browser to the server's consent page and gets tokens once you enter
  the server's secret there. Only the owner of the secret can approve a
  connector; anyone else who adds the URL gets as far as that page. An
  access token lasts an hour, a refresh token 90 days (it rotates on use).
  Approved clients and token hashes persist on the server's volume, so a
  restart keeps connectors signed in.

### Connecting claude.ai

1. Read the server's secret:

   ```sh
   # amazon
   sops --decrypt --extract '["stringData"]["AMAZON_ORDERS_MCP_TOKEN"]' \
     kubernetes/apps/mcp/amazon/app/secret.sops.yaml
   # netbox
   sops --decrypt --extract '["stringData"]["GATEWAY_SECRET"]' \
     kubernetes/apps/mcp/netbox/app/secret.sops.yaml
   ```

2. In claude.ai: Settings → Connectors → Add custom connector, with the URL
   `https://<app>-mcp.<domain>/mcp` and no client ID or secret.
3. Connect: a page from the server opens. Check that it names Claude and
   sends you back to claude.ai, enter the secret and allow it.

Only approve a request you just started yourself: the page looks the same
for anyone's claude.ai connector, and approving one connects that account.

### Disconnecting connectors

Changing a server's secret does not end what was approved with it: the
tokens stay valid. To disconnect every connector, delete the server's client
file and stop the process in the same command, so it cannot write the file
back from memory; the container restarts with no clients, and each connector
signs in again:

```sh
kubectl -n mcp exec deploy/amazon -c app -- sh -c 'rm -f /home/app/.config/amazonorders/mcp-oauth.json; kill 1'
kubectl -n mcp exec deploy/netbox -c gateway -- sh -c 'rm -f /state/oauth.json; kill 1'
```

Change the secret as well if it may be known to someone else (for amazon,
`AMAZON_ORDERS_MCP_TOKEN` and `credential` together; for netbox,
`GATEWAY_SECRET` and `credential`).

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
- `AMAZON_ORDERS_MCP_PUBLIC_URL` (`https://amazon-mcp.${SECRET_DOMAIN}`)
  turns on the server's own OAuth for claude.ai, upstream's [remote
  clients](https://amazon-orders-mcp.readthedocs.io/remote.html) setup: the
  token above is the secret its consent page asks for, and still works as a
  bearer token, so the LAN route is unchanged. Approved clients and token
  hashes go to `mcp-oauth.json` on the volume. Upstream accepts any
  redirect URI a client registers; the consent page names where it sends
  you back, so read it before allowing.
- The `amazon` volume (1Gi `ceph-block`, not backed up) holds `config.yml`,
  the session, `cookies.json`, and the OAuth clients, `mcp-oauth.json`; a
  sign-in recreates the session, and connectors sign in again.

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

## netbox

[netbox-mcp-server-extended](https://github.com/thomaschristory/netbox-mcp-server-extended)
(Apache-2.0) for the NetBox in `apps/default/netbox`: NetBox Labs'
[netbox-mcp-server](https://github.com/netboxlabs/netbox-mcp-server) (read,
search, change log) plus create, update and delete tools whose default is a
dry run. LAN: `https://netbox.mcp.${SECRET_DOMAIN}/mcp`; claude.ai:
`https://netbox-mcp.${SECRET_DOMAIN}/mcp`. The Flux Kustomization is
`mcp/netbox-mcp` (NetBox's own is `default/netbox`; it does not wait for
it: the tools answer 403 until NetBox's setup Job has created their user);
the HelmRelease, Deployment and Service are `netbox` in `mcp`.

One pod, two containers, both from the server's image:

- `app`, the server, listening on `127.0.0.1:8000` only and requiring
  `MCP_AUTH_TOKEN`. [`app/server/live_types.py`](netbox/app/server/live_types.py),
  mounted from a ConfigMap, starts it and puts every object type NetBox has
  on its list, where the server alone lacks NetBox's newest types and those
  of plugins. It looks for new ones every minute, so the rows of a new
  custom object type need no restart. It reaches NetBox at
  `http://netbox.default.svc.cluster.local:8080` (a name NetBox's
  `ALLOWED_HOSTS` lists) as the NetBox user `claude-mcp`.
- `gateway`, the OAuth front door on port 8080, which the Service and both
  routes point at: [`app/gateway/oauth_gateway.py`](netbox/app/gateway/oauth_gateway.py),
  mounted from a ConfigMap and run by the image's Python. The server has no
  OAuth of its own, so the gateway is the authorization server claude.ai
  signs in to, with the same model as amazon: dynamic registration, a
  consent page that takes the secret (`GATEWAY_SECRET`), and the secret
  working as a bearer token (which the LAN route's `HTTPRouteFilter`
  sends). It adds an allowlist: a client may only register claude.ai's and
  claude.com's callback (`GATEWAY_REDIRECT_URIS` changes the list). It
  checks the token on every request to `/mcp` and proxies it to the server
  with `MCP_AUTH_TOKEN` in its place. Clients and token hashes go to the
  `netbox-oauth` volume. `/livez` and `/readyz` (the server accepts
  connections) are its probes.

`app/secret.sops.yaml` holds `NETBOX_TOKEN`, `MCP_AUTH_TOKEN`,
`GATEWAY_SECRET` and `credential` (`Bearer <GATEWAY_SECRET>`; change the
two together).

### NetBox's side

In `apps/default/netbox`, all in the same Flux Kustomization as NetBox:

- The Job `netbox-mcp-setup` runs
  [`mcp/setup_mcp_user.py`](../default/netbox/app/mcp/setup_mcp_user.py)
  with NetBox's image and database. It creates or corrects the user
  `claude-mcp` (API only, no password), its one v2 token
  (`mcp-token.sops.yaml`, the same value as `NETBOX_TOKEN` here: write
  enabled, no expiry, usable from the pod network `10.42.0.0/16` only) and
  the dry-run script module. Flux replaces and so re-runs
  the Job when either script or NetBox's image changes. After a token
  change, change both secrets and delete the Job:
  `kubectl -n default delete job netbox-mcp-setup` (Flux creates it again
  within 30 minutes, or at `flux reconcile ks netbox -n default --with-source`).
- `claude-mcp` is a superuser: the tools may read, change and delete all of
  NetBox's data. That includes accounts, permissions and API tokens, and
  stored credentials such as webhook secrets, data source logins, wireless
  PSKs and IKE pre-shared keys. Object permissions could not cover it: the
  rows of each custom object type (the Custom Objects plugin) are an object
  type of their own, which a permission would have to list after the fact.
  So whatever opens this server (a client key, `GATEWAY_SECRET`, a signed-in
  claude.ai connector) is as good as an admin login to NetBox.
- The dry runs: the write tools default to `dry_run=True`, which runs the
  script `netbox_mcp_server_extended.MCPWriteValidator` with `commit=false`
  through NetBox's RQ worker (the `worker` container of NetBox's pod, on the
  default queue): NetBox applies the change with its REST serializers and
  rolls it back. The script,
  [`mcp/netbox_mcp_server_extended.py`](../default/netbox/app/mcp/netbox_mcp_server_extended.py),
  is mounted from the ConfigMap `netbox-mcp-validator` over the scripts
  volume in NetBox's `app` and `worker` containers. A valid dry run is not a
  permission check (the script works in the database directly); the real
  write still is.

### The fork, reviewed

Reviewed at v1.2.1.post4 (commit `801beac`), the image pinned here: the
image's app layer, `uv.lock` and the script are identical to that tag, every
installed package matches the lock, and the server code makes no calls but
to NetBox. Things to know:

- **Dry-run deletes could destroy files (fixed locally).** On NetBox
  4.7.7, deleting an image attachment or a device type with images deletes
  the image files in `delete()` itself, and deleting a job cancels its RQ
  job, outside the transaction the dry run rolls back. Upstream's script
  therefore deleted the file for real on a dry run (reproduced against
  NetBox 4.7.7: the row came back, the file did not). The vendored copy
  switches file and job deletion off during a dry-run delete; it is the one
  change, marked `home-ops` in the file. Keep it when updating the copy, and
  drop it once upstream fixes this.
- **Its README's permission constraint does not work.** It suggests
  `{"name": "MCP Write Validator"}` for the run permission, but NetBox
  stores the class name (`MCPWriteValidator`); the setup uses
  `{"module__file_path": "netbox_mcp_server_extended.py", "name": "MCPWriteValidator"}`.
- **Releases are unreviewed.** A weekly workflow rebases the fork onto
  each new upstream tag, force-pushes `main` and publishes a release and
  image, with no person in between; `CODEOWNERS` still names NetBox Labs
  staff, who have no part in the fork. Renovate opens a PR for each release
  (`.renovaterc.json5`, never merged unattended): read the diff before
  merging, and update the vendored script in the same PR if it changed.
- **The validator reaches past permissions.** It resolves any model by name
  and runs with the database's full access, so a dry run shows the name of
  an object its token cannot read, and judges changes its token may not
  make. Through the MCP tools it only sees the object types the server
  lists, and the real writes are still checked. While `claude-mcp` is a
  superuser this changes nothing; it would if its rights were narrowed.
- **Custom scripts end with NetBox 5.0.** NetBox deprecates them in 4.7 and
  removes them in 5.0; dry runs stop working there until the fork moves to
  their replacement (its issue #39). Hold NetBox at 4.x until then, or use
  the write tools with `dry_run=False` only.
