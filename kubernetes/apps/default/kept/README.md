# Kept

[Kept](https://github.com/keptinventory/kept) (AGPL-3.0) is a home inventory:
rooms, boxes and things, with photos, receipts, warranties and printed QR
labels. One Node.js container serves the web app, the API and the background
jobs at `https://kept.${SECRET_DOMAIN}`, for the home network and the VPN only
(`envoy-internal`).

Every label carries that address (`https://kept.${SECRET_DOMAIN}/l/<code>`).
If the hostname ever changes, keep the old one routed and listed in
`KEPT_EXTRA_ADDRESSES`, or the printed labels stop opening.

**Backups are not switched on yet.** The NFS share described below still has to
be made, so the HelmRelease leaves out the `backups` volume, `KEPT_BACKUP_DIR`
and `KEPT_BACKUP_TIME`. Until they are there, nothing saves Kept's data.

## How it starts

One image takes three steps at every start of the pod:

1. `kept bootstrap` makes the four database roles and the extensions, as the
   PostgreSQL superuser. It changes nothing that is already right.
2. `kept migrate` applies new migrations. It first saves the database to the
   backup repository, and migrates nothing if that fails.
3. The app starts. When the database goes away, the app stays up without
   serving, and recovers on its own.

If the database is not there yet (after a power cut, say), `bootstrap` fails
and is retried until it is.

## Storage

| Where | Volume | Holds |
| --- | --- | --- |
| database `kept` | its own CloudNativePG cluster, `kept` in namespace `database`, 5Gi `ceph-block` | everything except the files |
| `/data` | PVC `kept-data`, 20Gi `ceph-block` | photos, receipts and documents |
| `/backups` | NFS share on the NAS, `/mnt/storage/backups/kept` | the backup repository |
| `/tmp` | `emptyDir`, 1Gi | scratch space |

The NFS share has to exist before the first rollout, owned by uid and gid
10001 with mode 0700 (NFS ignores `fsGroup`). The pod does not start while the
mount fails. With the wrong owner it does start, but every backup fails with
`restic_failed`.

`db/cluster.yaml` says why Kept is not on the shared PostgreSQL cluster.

Taking Kept out of git leaves the cluster and the PVC in place. To delete the
data as well, delete `cluster/kept` in `database` and `pvc/kept-data` in
`default` by hand.

## First run

1. Open the address. The setup code is `KEPT_SETUP_CODE` in
   `app/secret.sops.yaml`; the pod also prints it in its log until setup is
   done.
2. The first account is the instance admin. Leave **Let anyone with the
   address create an account** off: people join through invites.
3. **Admin → Backups → Run now**, and wait for it to succeed. A manual run
   that fails raises no alert.
4. **Admin → Status → Recovery kit**: download it and keep it in the password
   manager. It holds the keys, which the backup deliberately leaves out.
5. **Settings → Me → Notifications**: turn on push or another channel. No mail
   server is configured, so this is how backup alerts reach anyone.

## Configuration

The HelmRelease sets what the process needs to start; the rest is in **Admin →
Settings**. Off on purpose: open sign-up, the update check (Renovate does
that) and barcode lookup. As shipped, Kept connects to nothing but its
database.

Kept refuses to contact addresses on the home network until **Admin → Settings
→ Allow private addresses** is on. A local AI gateway, Paperless-ngx or ntfy
server needs it.

`app/secret.sops.yaml` holds the keys and passwords:

- `KEPT_SECRET_KEY` seals the secret values in the database, such as AI keys.
  Change it only with `kept admin rotate-key`, never by editing the file.
- `KEPT_BACKUP_PASSWORD` opens the backup repository. A new one does not open
  the old repository.
- The passwords of `kept_owner` and of the superuser are in `app/` and in
  `db/`, because a pod cannot read a Secret from another namespace. Change
  both copies together.

## Backups

Every night at 08:30 UTC, Kept saves the database and the files, as of the
same moment, to an encrypted [restic](https://restic.net) repository on the
NAS. It keeps 7 daily, 4 weekly and 6 monthly snapshots, and the last 3 from
before an upgrade. **Admin → Status** alerts when a nightly run fails, when the
newest backup is older than 36 hours, and when a disk is 85% full.

It also asks for a restore drill every 30 days. The drill restores the newest
backup into a scratch database, compares every table, and leaves the live data
alone:

```sh
kubectl -n database exec kept-1 -c postgres -- psql \
  -c 'CREATE DATABASE kept_drill OWNER kept_owner'
kubectl -n database exec kept-1 -c postgres -- psql -d kept_drill -c \
  'CREATE EXTENSION pg_trgm; CREATE EXTENSION unaccent; CREATE EXTENSION vector; ALTER SCHEMA public OWNER TO kept_owner'
kubectl -n default exec deploy/kept -c app -- sh -c \
  'kept admin backup drill --into "${KEPT_OWNER_DATABASE_URL%/*}/kept_drill"'
kubectl -n database exec kept-1 -c postgres -- psql -c 'DROP DATABASE kept_drill'
```

`kept-1` is the database pod;
`kubectl -n database get pods -l cnpg.io/cluster=kept` shows its current name.

## Restore

A restore goes into an empty database beside the live one, and the two then
trade names. The files go back into `/data`.

```sh
flux suspend helmrelease kept -n default

# 1. Pick a snapshot by its date
kubectl -n default exec deploy/kept -c app -- kept admin backup --list

# 2. Make an empty database
kubectl -n database exec kept-1 -c postgres -- psql \
  -c 'CREATE DATABASE kept_restored OWNER kept_owner'
kubectl -n database exec kept-1 -c postgres -- psql -d kept_restored -c \
  'CREATE EXTENSION pg_trgm; CREATE EXTENSION unaccent; CREATE EXTENSION vector; ALTER SCHEMA public OWNER TO kept_owner'

# 3. Restore into it. Go on only if it says "Verified"
kubectl -n default exec deploy/kept -c app -- sh -c \
  'KEPT_OWNER_DATABASE_URL="${KEPT_OWNER_DATABASE_URL%/*}/kept_restored" kept admin restore <snapshot>'

# 4. Trade names while Kept is stopped
kubectl -n default scale deploy/kept --replicas=0
kubectl -n default wait --for=delete pod -l app.kubernetes.io/name=kept --timeout=90s
kubectl -n database exec kept-1 -c postgres -- psql \
  -c 'ALTER DATABASE kept RENAME TO kept_before_restore' \
  -c 'ALTER DATABASE kept_restored RENAME TO kept'
kubectl -n default scale deploy/kept --replicas=1

flux resume helmrelease kept -n default
```

Drop `kept_before_restore` once everything is there.

**After losing the volumes**, Flux builds an empty Kept that shows its setup
page. Leave the setup alone and follow the same steps. (Upstream restores
straight into the new `kept` database; here `kept migrate` has already filled
it.) Pick the snapshot by its date, because the newest one may be of the empty
Kept.

**When Kept cannot start because its database is damaged**, set that database
aside first. Kept then starts empty, and the steps above work:

```sh
kubectl -n default scale deploy/kept --replicas=0
kubectl -n default wait --for=delete pod -l app.kubernetes.io/name=kept --timeout=90s
kubectl -n database exec kept-1 -c postgres -- psql \
  -c 'ALTER DATABASE kept RENAME TO kept_damaged' \
  -c 'CREATE DATABASE kept OWNER kept_owner'
kubectl -n default scale deploy/kept --replicas=1
```

## Upgrades

Upstream releases often, at times several versions a week.

- Read the release notes before merging. A change to upstream's `compose.yaml`
  has to be carried over here by hand.
- Going back **one** release works by reverting the image tag: the older
  version runs on the newer database. Further back, Kept refuses to start;
  restore the `pre_upgrade` snapshot instead.
- PostgreSQL stays on 18 until a Kept image brings the `pg_dump` of a newer
  major version. The move is then a new cluster and a restore.

## Connecting other things

- **AI**: **Settings → AI**. The named providers need only a key. A gateway of
  your own works through its OpenAI-compatible address (**Advanced →
  OpenAI-compatible**); Kept has no setting for an Anthropic base URL.
- **AI clients (MCP)**: `https://kept.${SECRET_DOMAIN}/mcp`, with a token from
  **Settings → Connections**. Each location also has to allow it (**Location
  settings → What to track → Connect ChatGPT or Claude**). Clients cannot
  delete anything. Connectors that call from the internet, such as claude.ai's,
  cannot reach this address.
- **Home Assistant** (2026.10 or later): the HACS custom repository
  `keptinventory/kept-homeassistant`, with a token from **Settings →
  Connections**.
- **Homebox**: **Settings → Import**, with the backup ZIP of Homebox 0.26.1 or
  later. Old Homebox labels keep working in Kept. If the items link to
  Paperless-ngx, connect that first.
- **Paperless-ngx** (2.16 or later): **Location settings → Paperless**, with
  its address and an API token.

## Troubleshooting

- **Forgotten password**: without mail, only the server can reset it. This
  prints a link that is valid for an hour:

  ```sh
  kubectl -n default exec deploy/kept -c app -- kept admin reset-password <email>
  ```

- **"Too many requests" at sign-in**: five attempts a minute from one address.
- **Backups fail after a crash because the repository is locked**:
  `kept admin backup unlock` in the pod removes the stale lock.
- **A photo has no preview**: Kept makes none above 40 megapixels, but keeps
  the original. Files over 25 MB are refused (`KEPT_MAX_FILE_MB`).
