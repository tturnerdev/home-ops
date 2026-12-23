# Observability: the stack behind the portal

Homepage (`apps/default/homepage`) shows the summary, Grafana the detail. Both
read one stack:

| Part | Job | Keeps |
|---|---|---|
| kube-prometheus-stack | Metrics, alert rules and Alertmanager; two copies on two nodes | 30 days, 40 GiB each |
| loki | Logs of every pod, and logs apps send | 30 days, 20 GiB |
| tempo | Traces apps send, turned into request rate, errors and duration | 72 hours, 5 GiB |
| alloy | One per node: reads pod logs, takes OTLP from apps | |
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

## Sending an app's traces, metrics and logs

OTLP, without a key, from inside the cluster or the LAN and VPN only:

- in the cluster: `http://alloy.observability.svc.cluster.local:4318` (HTTP) or
  `:4317` (gRPC)
- from the LAN: `https://otlp.<domain>` (HTTP)

Most SDKs need two variables, `OTEL_EXPORTER_OTLP_ENDPOINT` and
`OTEL_SERVICE_NAME`.

## Signing in to Grafana

User `admin`. The first password is in Git, encrypted:

```sh
sops -d kubernetes/apps/observability/grafana/app/secret.sops.yaml
```

A password changed in Grafana stays changed.
