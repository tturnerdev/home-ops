# Observability: the stack behind the portal

Homepage (`apps/default/homepage`) shows the summary, Grafana the detail. Both
read one stack:

| Part | Job | Keeps |
|---|---|---|
| kube-prometheus-stack | Metrics, alert rules and Alertmanager; two copies on two nodes | 30 days, 40 GiB each |
| loki | Logs of every pod, and logs apps send | 30 days, 20 GiB |
| tempo | Traces apps send, turned into request rate, errors and duration | 72 hours, 5 GiB |
| glitchtip | Errors and crashes of apps, grouped into issues with their stack traces; in a Postgres of its own | 90 days |
| alloy | One per node: reads pod logs, takes OTLP and browser reports from apps | |
| blackbox-exporter | Asks websites, ports, certificates and pings | |
| snmp-exporter | Asks switches, access points and the gateway | |
| grafana | Dashboards, from Git; what is made in the UI is kept in Postgres | |
| portal | Rules and dashboards that tie it together | |

## Where things are

This repository is public, so it holds only what is generic. Whatever names a
machine, a site or a client is in the private repository `atrelix-monitor`,
directory `monitoring/`: scrape targets, checks, host and app alert rules, and
the dashboards about them. `portal/ks.yaml` applies both. To watch something
new, start with the README there.

`portal/app/rules/status.yaml` boils every check down to one series,
`portal:up{name, check, kind, client}`. Homepage, the dashboards and the
`CheckDown` alert read only that, so a new check shows up in all three without
another edit.

## Alerts

Alertmanager posts to the ntfy topic Flux already uses
(`flux-system/flux-alerts-ntfy`, read through external-secrets). Critical
alerts repeat every 12 hours, warnings every 24. A check that has not worked
once in 7 days raises no alert; the Services dashboard lists it.

Critical alerts also go out by email, through the relay n8n uses
(`kube-prometheus-stack/app/email-secret.yaml`). The subject starts with
`[Monitoring]`. Warnings stay on ntfy.

## Production only

Only production deployments report here. Development and test report to a stack
of their own, outside this repository. An app's default addresses are therefore
that stack's or none at all, and only its production deployment sets the ones
below, together with `deployment.environment.name=production`.

Alloy enforces it for OTLP and browser reports: data that names any other
environment is dropped; data that names none is taken. GlitchTip has no such
filter; there, a production DSN belongs in the production deployment alone.

## Sending an app's traces, metrics and logs

OTLP, without a key, from inside the cluster or the LAN and VPN only:

- in the cluster: `http://alloy.observability.svc.cluster.local:4318` (HTTP) or
  `:4317` (gRPC)
- from the LAN: `https://otlp.<domain>` (HTTP)
- from a server elsewhere that is in the tailnet:
  `http://home-ops-otlp.<tailnet>:4318` (HTTP), see
  [Servers outside the LAN](#servers-outside-the-lan)

Most SDKs need three variables: `OTEL_EXPORTER_OTLP_ENDPOINT`,
`OTEL_SERVICE_NAME` and
`OTEL_RESOURCE_ATTRIBUTES=deployment.environment.name=production`.

What an app writes to its console needs nothing: Alloy reads it from every pod.
It is stored as it stands, so an app has to leave a secret out where it writes
the line, not only in its SDK or exporter.

The gateway writes down every address it is asked for. One of a signing link is
a key to a document, and one with a ticket downloads an installer of Connect, so
Alloy takes both out of the lines about these two apps (`stage.match` in
`loki.process "pods"`, `alloy/app/config/config.alloy`).

## Servers outside the LAN

The collector and GlitchTip each have an address of their own in the tailnet. A
second Service in the app's `helmrelease.yaml` (`service.tailnet`) asks for it
with `tailscale.com/expose`, and the Tailscale operator makes the device and a
small proxy pod in `network`. The server that reports has to be in the tailnet
itself. It needs no subnet route and should accept none: one for its own network
can cut it off.

This is the way for every server outside the LAN. Give another app such an
address only when one needs it, with that one port: every device the tailnet's
policy lets through can use it. To take it away, delete the Service.

## Sending an app's errors

Sentry protocol, from inside the cluster or the LAN and VPN only. The app's
Sentry SDK is given the DSN of its project; GlitchTip shows it under Settings,
Projects. The DSN names one of three addresses:

- in the cluster: `http://<key>@glitchtip.observability.svc.cluster.local:8000/<id>`
- from the LAN: `https://<key>@glitchtip.<domain>/<id>`
- from a server elsewhere: `http://<key>@home-ops-glitchtip.<tailnet>:8000/<id>`

The DSNs are kept in the 1Password item `glitchtip-dsns`, a field for each
project. An app in the cluster reads its own through an ExternalSecret named
`<app>-reporting`, and has to start without that Secret, too (`optional: true`);
`default/workflow-console/app` is an example.

GlitchTip replaces the values of fields named like a password, a token or a
cookie before it stores a report (`GLITCHTIP_PII_SCRUB_DEFAULT`). That is the
second net: an app must not send them in the first place.

A new issue is announced on the same ntfy topic as the alerts, by an alert each
project has. GlitchTip sends no mail; the text of one is in the pod's log.

It takes no sign-ups. Sign in as `admin@glitchtip.internal`; the first password
is in Git, encrypted:

```sh
sops -d kubernetes/apps/observability/glitchtip/app/secret.sops.yaml
```

A password changed in GlitchTip stays changed.

## What a browser reports

A page sends nothing here itself: neither address is public. It sends to its own
app's server, which passes the report on, sets the app's name and environment,
and limits size and rate:

- errors, as Sentry envelopes: to GlitchTip, `/api/<id>/envelope/`
- page loads, web vitals and browser traces from the Grafana Faro SDK: to
  `http://alloy.observability.svc.cluster.local:12347/collect`

## Signing in to Grafana

User `admin`. The first password is in Git, encrypted:

```sh
sops -d kubernetes/apps/observability/grafana/app/secret.sops.yaml
```

A password changed in Grafana stays changed.
