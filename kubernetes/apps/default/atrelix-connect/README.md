# Atrelix Connect

Remote support: a web portal for technicians, a relay that every agent and
every technician's program connects to, and the Windows client package the
portal hands out. One process, one container, one volume. Portal at
`connect.${SECRET_DOMAIN_2}`, relay at `relay.connect.${SECRET_DOMAIN_2}:8041`.

## Shape

- One app-template pod, one container (`ghcr.io/atrelixtech/atrelix-connect`,
  private, pulled with `ghcr-pull`): non-root (uid 10001), read-only root fs,
  no capabilities. **Single replica, `strategy: Recreate`**: the live sessions
  are in the process and the database is a SQLite file on an RWO volume. A
  new version ends every live session for the seconds the restart takes;
  agents reconnect by themselves.
- Two doors, and they are different:

  | Port | What | How it is reached |
  |------|------|-------------------|
  | 8080 | Portal and API (plain HTTP, WebSocket for the live pages) | HTTPRoute on `envoy-external`; from the internet through the cloudflared tunnel, on the LAN straight to the gateway |
  | 8041 | Relay (its own TLS, pinned by every client to this installation's key) | `Service` of type LoadBalancer at **10.13.38.95** (Cilium LB-IPAM + L2); from the internet through one forwarded port on the UniFi gateway |

  The relay is not HTTP, so neither the gateways nor the tunnel can front
  it. Same model as `../rustdesk`.
- PVC `atrelix-connect` (10Gi, ceph-block) at `/data`: see *Data and backup*.
- `networkpolicy.yaml`: port 8080 takes connections from `envoy-external`'s
  proxies only, port 8041 from everybody.

## Who the visitor is

The server limits sign-in attempts per address, writes the address into its
audit log, and a Bridge activation "for me" admits it. Behind the gateways the
address comes from `X-Forwarded-For`, which Envoy appends to:

- from the internet: `<visitor>, <cloudflared pod>` (two proxies);
- on the LAN: `<visitor>` (one proxy; DSR keeps the real source address).

`Atrelix__ReverseProxy__Count: "2"` says how far back to go at most, and
`Atrelix__ReverseProxy__Networks: "10.42.0.0/16"` (the pod network) says whose
word counts, so going back stops at the first address that is no proxy. A LAN
visitor that writes its own `X-Forwarded-For` is still recorded with its real
address. If the pod network ever changes, change that value with it: a list
that cannot be read keeps the server from starting, and one that no longer
matches makes every visitor the gateway's pod.

## Name resolution and WAN exposure

Split horizon, same model as the other `${SECRET_DOMAIN_2}` apps.

**Portal, `connect.${SECRET_DOMAIN_2}`**

- LAN: unifi-dns publishes the HTTPRoute's host as a CNAME to
  `external.${SECRET_DOMAIN}`.
- WAN, kept by hand in Cloudflare (no cluster token covers this zone):
  1. a proxied CNAME to `<tunnel-id>.cfargotunnel.com`, plus the hostname rule
     in `../../network/external/cloudflared/configs/config.yaml`;
  2. a redirect rule of the zone for this host alone, plain `http` to `https`.
     The zone's "Always Use HTTPS" is off, and the tunnel hands every request
     to the gateway over TLS whatever the visitor used, so the server cannot
     tell the two apart. The portal has a sign-in.

**Relay, `relay.connect.${SECRET_DOMAIN_2}`**

- LAN: `dnsendpoint.yaml`, an A record to 10.13.38.95.
- WAN, kept by hand:
  1. Cloudflare DNS, zone of `${SECRET_DOMAIN_2}`: `CNAME relay.connect` to the
     name that the UniFi gateway's dynamic-DNS entry keeps at the WAN address,
     **DNS only (gray cloud)**. A proxied record carries HTTP only and breaks
     the relay.
  2. UniFi Network → Port Forwarding: `TCP 8041 → 10.13.38.95:8041`
     ("Atrelix Connect relay", on the WAN that has the public address).

  The record follows the WAN address by itself for as long as that
  dynamic-DNS entry works. If it stops, no agent outside the LAN finds the
  relay.

The relay's name is written into every installer, and an installed agent keeps
asking for it. Never change `Atrelix__Relay__Host` on a running installation:
move the DNS record instead.

## The switch

Done on 2026-12-31. `connect.${SECRET_DOMAIN_2}` was not a new name: since
2024 it had been a DNS-only CNAME to the hosted remote-support service that
Connect replaces. It only forwarded visitors to that service's own name, and
none of that service's agents used it. Until the owner's word the route here
carried `external-dns.kubernetes.io/controller: none`, the public record was
left alone, and the server was tested by address.

What the switch was, in this order:

1. Cloudflare: the `connect` record became a proxied CNAME to the tunnel, and
   the redirect rule for plain `http` was added.
2. UniFi: the port forward for the relay.
3. Cloudflare: the relay's record.
4. Here: the `none` line left the route, which got its Homepage tile.

Back, should it ever be needed: the old target stands in the comment of the
Cloudflare record (put it back as DNS only, and delete the redirect rule);
put `external-dns.kubernetes.io/controller: none` back on the route; disable
the port forward and delete the relay's record. The hosted service has a
name of its own, which the switch did not touch.

To test the route by address, whatever DNS says:

```sh
curl --resolve connect.<domain>:443:10.13.38.84 https://connect.<domain>/api/health
```

## The first start

The first administrator is `admin`. `app/secret.sops.yaml` holds its password
(`Atrelix__InitialAdminPassword`), which the server reads once, while its
database has no users:

```sh
sops -d kubernetes/apps/default/atrelix-connect/app/secret.sops.yaml
```

Once, after the first start:

1. Check that the pod got the tracker's addresses. The Secret is optional for
   the server, and a pod that started before the Secret existed runs without
   a tracker until it is restarted:

   ```sh
   kubectl exec -n default deploy/atrelix-connect -- sh -c 'echo ${#SENTRY_DSN}'   # a number above 0
   kubectl rollout restart -n default deploy/atrelix-connect                       # only if it says 0
   ```
2. Sign in at the portal as `admin`, change the password, and switch on a
   one-time password for the account.
3. **Copy the instance key off the cluster** (next section) before the first
   agent is installed.

**The image** is built by the workflow "Server image" of the product's
repository on every push that changes the product, with
`CLIENT_SELF_CONTAINED=true`, and pushed to the private package. The run's
summary names the tag (`sha-<short commit>`) and the digest that
`app/helmrelease.yaml` pins (*Upgrading*).

## Data and backup

Everything is in the claim, at `/data`:

| File | What it is | If it is lost |
|------|------------|---------------|
| `instance-key.pem` | The installation's private key. Every installed agent and every technician's program is pinned to its public half | **Every agent refuses the server.** There is no way back but to install each agent again |
| `Session.db` (+ `-wal`, `-shm`) | The database: sessions and their history, users, roles, the audit log, settings | Everything the portal shows |
| `Keys/` | The keys that protect sign-in cookies | Everybody is signed out once |
| `Toolbox/` | The shared toolbox | The uploaded tools |
| `Logs/` | The server's log file | History only |

Nothing in this app copies the claim. The owner decided on 2026-12-31
against a backup job of its own (a restore would be files put back by hand,
not a function of the product) and relies on the backups underneath: the
cluster's storage and the hypervisor. A copy of the instance key is in the
owner's password manager since the same day. To take another:

```sh
kubectl exec -n default deploy/atrelix-connect -- cat /data/instance-key.pem
```

That file is the identity of the installation: treat it like a private key
of a certificate authority. A copy of the three database files taken while
the server writes may not be a database; a backup job has to use SQLite's own
backup or stop the pod.

## Monitoring

Logs, metrics and traces go to the collector in `observability`
(`Atrelix__Telemetry__Otlp__Endpoint`), errors to the tracker's three projects
(`atrelix-connect-server`, `-client`, `-browser`), whose addresses come from
1Password as the Secret `atrelix-connect-reporting` (`SENTRY_DSN`,
`SENTRY_BROWSER_DSN`, `Atrelix__Telemetry__Sentry__ClientDsn`;
`app/externalsecret-reporting.yaml`). Agents, technicians' programs and the portal's pages
report through the server, never to the stack themselves. The environment is
`production`, which is what the stack's alerts for this app go by. An error
names its build: the release and `service.version` are the version and the
first seven characters of the image's commit, so `…@1.0.0.0+5105d40` is the
image `sha-5105d40`. An error also carries the trace id of its request, which
its log lines carry too. The
dashboard and the rules live in the monitoring repository
(`monitoring/app/atrelix-connect`). The console writes one line per entry
(`Logging__Console__*`), because the stack reads the console of every pod as
well; the server scrubs its console like its log.

Health: `GET /api/health` (200, or 503 with the failed check: `database`,
`relay`). The probes use it.

## Upgrading

Set the new tag and digest. Back up first: when a new version starts it adds
the tables and columns it brings, in place, and there is no way down. A
database a newer version has written to is not for an older one.

The monitoring stack asks the portal's health and the relay's port once a
minute (the checks named "Atrelix Connect" in the monitoring repository) and
alerts after three minutes without an answer. A restart is over well before
that. Say so to whoever keeps the stack before anything that takes longer.

A restart cuts the sessions in progress and signs nobody out. An agent tries
again 2 seconds after it lost the relay and waits longer after every attempt
that fails, up to 30 minutes: after a short restart the agents are back within
seconds. A client that connects with an older version is offered the new one
and upgrades when the person at the machine agrees; an upgrade never changes
the instance key, so nothing has to be installed again. The product's
`docs/DEPLOYMENT.md`, "Upgrading", lists what each version changes.
