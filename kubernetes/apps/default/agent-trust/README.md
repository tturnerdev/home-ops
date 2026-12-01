# agent-trust sync

A CronJob that keeps the agent credential bundles in
[atrelixtech/agent-trust](https://github.com/atrelixtech/agent-trust) in step with 1Password.
That repo's README explains the bundles, the policy and the tool.

Every 30 minutes it clones the repo, reads the two `Agents` vaults (Atrelix and family), rebuilds
any bundle whose items or grants changed, and pushes `bundles/`. An unchanged run makes one
1Password call per vault and pushes nothing.

## Run it now

```sh
kubectl -n default create job --from=cronjob/agent-trust-sync agent-trust-sync-manual
kubectl -n default logs job/agent-trust-sync-manual
kubectl -n default delete job agent-trust-sync-manual
```

The log lists each agent, its variable names and whether its bundle changed. It never prints a value.

## When a run fails

It exits non-zero, pushes nothing and posts to the ntfy topic the dario alerts use. Agents keep
working from the last bundles. The log names the cause; the usual ones are a tagged item whose
title is not a variable name, and a 1Password token that was rotated or revoked.

## The secret

`app/secret.sops.yaml` holds three values:

| Key | What it is | Where it comes from |
|---|---|---|
| `AGENT_TRUST_TOKEN_WORK` | Read-only service-account token for the Atrelix `Agents` vault | 1Password, Atrelix account |
| `AGENT_TRUST_TOKEN_FAMILY` | Read-only service-account token for the family `Agents` vault | 1Password, family account |
| `AGENT_TRUST_DEPLOY_KEY` | Private half of the deploy key "home-ops agent-trust-sync", with write access to the repo | GitHub, repo settings, Deploy keys |

To replace one, edit the file with `sops kubernetes/apps/default/agent-trust/app/secret.sops.yaml`
and commit. Rotating a 1Password token on 1password.com keeps its permissions; a new deploy key
needs "Allow write access".

## The image

`ghcr.io/atrelixtech/agent-trust`, built on the self-hosted runner by the repo's `Image` workflow
whenever the tool or the Dockerfile changes. It is pinned by digest in `app/cronjob.yaml`. A new
build does nothing here until that line is changed, which is the review step for code that handles
the tokens.
