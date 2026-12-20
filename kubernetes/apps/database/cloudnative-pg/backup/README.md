# CloudNativePG backups: health-gated nightlies and long-term keeps

Base backups of both CloudNativePG clusters (`postgres`, three instances, and
`immich`, one) go to the Ceph RGW bucket of the `cnpg-backups` claim through
the Barman Cloud plugin, next to the continuous WAL archive. This folder
decides when a base backup is taken, from which instance, and which backups
outlive the 30-day window.

| CronJob | When (Pacific) | What |
|---|---|---|
| `postgres-backup` | 03:00 | `backup_gate.py --cluster postgres`: health gate, then a Backup from a standby |
| `immich-backup` | 03:30 | `backup_gate.py --cluster immich`: one instance, so a Backup from the primary |
| `pg-backup-retention` | 04:30 | `backup_retention.py`: keep annotations from `policy.json` |
| `pg-backup-copy` | 05:00 | `backup_copy.sh`: mirror the bucket to the nas202 share `HomeOpsClusterBackup` |

The times stay clear of the daylight-saving changes, which happen at 02:00:
every job runs exactly once a night all year.

The clusters' ScheduledBackups (`postgres-daily`, `immich-daily`) are
suspended, not deleted: with `backupOwnerReference: self` they own the Backup
objects they made, and deleting them would garbage-collect those.

Alerts go to ntfy through Secret `pg-backup-ntfy` (key `NTFY_URL`), which all
three CronJobs read if it exists. Add it as `secret.sops.yaml` and list it in
`kustomization.yaml`. Until then, alerts only reach the job logs, and the
failed Jobs stay listed for inspection.

## Why a gate

With `target: prefer-standby`, CloudNativePG backs up from the first Ready
pod that is not the target primary, in pod-name order. It checks neither the
pod's timeline nor its WAL receiver nor its lag
([upstream issue 12187](https://github.com/cloudnative-pg/cloudnative-pg/issues/12187)).
In November 2026 a standby stranded on an abandoned timeline won that pick
for 26 nights: 26 backups of the same stale data, none of them restorable on
the live timeline history. CloudNativePG cannot be told which standby to use,
so the gate asks for a backup only when every standby is fit to take it, and
checks afterwards which one did.

## The nightly backup (`backup_gate.py`)

1. If a Backup of the cluster is still running (any phase but `completed` or
   `failed`), alert and stop.
2. The gate. A cluster with standbys must pass all of these:
   - `status.phase` is `Cluster in healthy state`;
   - `currentPrimary` equals `targetPrimary` (no switchover or failover
     under way);
   - `readyInstances` equals `spec.instances`, and the status lists
     `instances - 1` standbys;
   - each standby's `status.instancesReportedState[pod].timeLineID` equals
     `status.timelineID`;
   - on the primary's exporter (port 9187),
     `cnpg_pg_replication_streaming_replicas` is `instances - 1`, and each
     standby appears in `cnpg_pg_stat_replication_replay_diff_bytes` (label
     `application_name`) with at most `MAX_LAG_BYTES` (64 MiB);
   - on each standby's exporter, `cnpg_pg_replication_in_recovery` and
     `cnpg_pg_replication_is_wal_receiver_up` are 1.

   `cnpg_pg_replication_lag` is deliberately not used: it is the time since
   the last replayed transaction, so it grows on an idle database that is
   fully caught up. A single-instance cluster only needs the first three
   checks; its backup comes from the primary.
3. Passed: create Backup `<cluster>-daily-<UTC YYYYMMDDHHMMSS>` (the
   ScheduledBackups' naming), method `plugin`, target `prefer-standby` (the
   primary for a single instance), labeled `cnpg.io/cluster` and
   `home-ops/created-by: pg-backup-gate`, with the gate's result in the
   `home-ops/gate` annotation.
4. Failed: alert with every failed check and take no backup, with one
   exception. If the newest Backup labeled `home-ops/verified=true` is older
   than `FALLBACK_TO_PRIMARY_AFTER_HOURS` (30; 0 turns this off), or no
   verified Backup is on record at all, back up from the primary (target
   `primary`) and send a separate fallback alert. With nightly runs, 30 hours
   means one missed night: the first failed night is skipped (its alert says
   the next one falls back), a second failed night in a row backs up from
   the primary. The Backups the ScheduledBackups made carry no label; the
   last good one was labeled by hand at rollout.
5. Wait up to `BACKUP_TIMEOUT_SECONDS` (2 h) for the Backup to finish, then
   verify it: it completed; a standby backup ran on one of the standbys that
   passed the gate, not on the primary; a primary backup ran on the primary;
   and its timeline (the first 8 hex digits of `status.beginWal`, cross-checked
   with `status.pluginMetadata.timeline`) is the cluster's current
   `timelineID`. Label it `home-ops/verified=true` or `false`, with the reason
   in the `home-ops/verify-reason` annotation.

The job exits 0 only after a verified backup through the gate. Everything
else (a skipped, refused, failed, unverified or timed-out backup, a fallback,
or a crash) alerts and exits 1, so the Job shows as failed. `--dry-run` only
sends GET requests: it prints every check and the Backup it would create.

Backup objects can disappear: the plugin's
[issue 1115](https://github.com/cloudnative-pg/plugin-barman-cloud/issues/1115)
(open) lets a short catalog listing delete the Backup objects of backups that
are still in the bucket (the bucket itself is untouched). Losing the newest
verified Backup object can at worst bring the fallback to the primary
forward; losing all of them means alerts only.

| Variable | Default | Meaning |
|---|---|---|
| `MAX_LAG_BYTES` | 67108864 (64 MiB) | replay lag allowed per standby |
| `FALLBACK_TO_PRIMARY_AFTER_HOURS` | 30 | see step 4; 0 means never |
| `BACKUP_TIMEOUT_SECONDS` | 7200 | how long to wait for the Backup; the Job's `activeDeadlineSeconds` (9000) must stay above it |
| `POLL_INTERVAL_SECONDS` | 30 | how often to look at the Backup |
| `NTFY_URL` | unset | where alerts go; unset means log only |
| `K8S_API_URL` | unset | a plain-HTTP API URL (a `kubectl proxy`) for local runs; in a pod the service account is used |
| `METRICS_VIA_API_PROXY` | unset | `1`: read metrics through the API server's pod proxy (local runs; the CronJob's Role has no `pods/proxy`) |

## Retention (`backup_retention.py`, `policy.json`)

**The 30-day window.** Both ObjectStores (`postgres-backup` in
`../cluster/objectstore.yaml`, `immich-backup` in
`kubernetes/apps/default/immich/db/objectstore.yaml`) have
`retentionPolicy: 30d`. The plugin enforces it from the primary's sidecar
about every five minutes (`barman-cloud-backup-delete --retention-policy
"RECOVERY WINDOW OF 30 DAYS"`): it deletes the backups that are no longer
needed to reach any point in the last 30 days, except those carrying a
barman keep annotation. That gives 30 days of point-in-time recovery.

**Long-term keeps.** At 04:30 the retention job sets those annotations from
`policy.json`:

- per server, `weekly`, `monthly` and `yearly` counts (now 0, 12 and 5): the
  earliest valid backup of each of the newest N ISO weeks, months and years,
  counted back from the current one inclusive, by begin time in the policy's
  time zone (Pacific), is kept as `standalone`. These are calendar periods: a
  month without a valid backup still counts as one of the 12;
- `pins`: named backups (`server`, `backup_id` as barman names it, in UTC,
  `target` `full` or `standalone`, an optional `until` date through which the
  pin applies, and a `note` saying why);
- the strongest keep wins (full over standalone over none);
- keeps the policy does not ask for are released. Git is the source of
  truth: a keep made by hand with `barman-cloud-backup-keep` is released at
  the next 04:30 run unless `policy.json` pins it, so add the pin first.

A `standalone` backup can only be restored to its own end point (barman
keeps just the WAL between its start and end). A `full` one also keeps every
later WAL file, so every point after it stays restorable.

**Only valid backups count.** A backup is valid when its status is DONE and
it lies on the live timeline history: on the newest timeline, or on an older
one that it ended no later than that timeline's switch point. The job finds
the newest timeline the way PostgreSQL does, fetching `NNNNNNNN.history`
files from the WAL archive (`barman-cloud-wal-restore`) upward from the
highest timeline that holds a backup until one is missing, and compares LSNs
as 64-bit integers. On 2026-12-20 that marks the 26 backups of Nov 24 to
Dec 19 invalid: they are on timeline 17 and end at 198/6C000000, past the
point where timeline 18 branched off (198/6A0360E0).

**Safety rails.** A server is left untouched, and an alert sent, when its
backup list cannot be read or is empty, a history file or keep status cannot
be read, the history file for the highest backup timeline is missing, no
backup is valid, or more than `MAX_RELEASES_PER_RUN` (5) keeps would be
released. The newest valid backup is never released. New keeps are set before
old ones are released: a released backup that is past the window is deleted
within about five minutes. A pin that names a backup missing from the bucket
is reported as an error. `--dry-run` prints the plan and changes nothing;
`--as-of YYYY-MM-DD --dry-run` shows the plan for another day.

**Switching to 14 days plus 4 weekly backups:** set `retentionPolicy: 14d` on
both ObjectStores and `"weekly": 4` for both servers in `policy.json`, in the
same commit.

### The November 2026 pins and the WAL

The pins keep the last four good backups before the 2026-11-23 incident
(Nov 20-23) as `standalone` for good, and Nov 20 and Nov 23 as `full`
through 2027-01-31. They reproduce keeps applied by hand on 2026-12-20.

Barman removes WAL only when it deletes a backup, and then only WAL older
than the next remaining backup's start. Before removing any, it walks back
through the older backups: if it meets a `full` keep, or a backup with no
keep, it removes nothing. `standalone` keeps it walks past, protecting each
one's own begin-to-end WAL. It also never removes WAL on a timeline that
still holds a backup (other than the next backup's own timeline). So:

- **Until 2027-01-31** no WAL is removed at all, and any point from Nov 20
  to today stays restorable, including the timelines 18 to 20 between the
  incident and the first good backup afterwards (Dec 20), which no valid
  backup covers. With `standalone` keeps alone, deleting the stale Nov 24+
  backups as they leave the window would remove the timeline 17 WAL after
  Nov 22-23 that recovery from those backups needs.
- **From 2027-02-01** the two full pins have expired and the job turns them
  into `standalone` keeps. The next deletion of an expired daily backup then
  removes all WAL on timelines 18 to 20 (no backup lives on them) and the WAL
  on the current timeline older than the oldest backup still in the window,
  except each kept backup's own range. Points between the Nov 23 switch and
  the Dec 20 backup can no longer be reached. WAL on timelines 16 and 17
  stays as long as the pinned backups on them do, so points from Nov 20 to
  the switch remain restorable. To keep the whole window longer, move both
  `until` dates together; the cost is that no WAL is removed until then.

## The copy on nas202 (`backup_copy.sh`)

The bucket lives in the cluster's own Ceph, on the same three hosts as the
databases, so losing the cluster would lose the backups with it. At 05:00
`pg-backup-copy` mirrors the whole bucket (both servers' base backups, WAL,
history files and keep annotations) with rclone into the UniFi Drive share
`HomeOpsClusterBackup` on nas202, folder `cnpg-backups/`. The first copy
(2026-12-20, about 20 GB and 9,500 files) took six minutes; a night adds
the day's WAL and base backups.

- **Access.** rclone writes over SMB as the UniFi Drive user
  `home-ops-cluster`, which can reach this share and nothing else. Its login
  is the 1Password item `nas202-home-ops-backup` (vault Home-Ops Default),
  synced into Secret `pg-backup-smb` by `externalsecret.yaml`. Nothing is
  mounted on the nodes, and no other pod can reach the share. The nas202
  address comes from `cluster-secrets` (`SECRET_NAS202_IP`).
- **Deletions are held back.** A file the bucket no longer has, or a changed
  one, is moved to `cnpg-backups-deleted/<date>/` instead of being deleted,
  and those folders are removed after 30 days (`TRASH_DAYS`). A bad night
  in the bucket can be undone from nas202 for that long. The share's own
  UniFi Drive snapshots add to that.
- **It refuses to empty the copy.** It stops, with an alert, when it cannot
  write to the share, or when the bucket lists no base backups for either
  server. After the sync it checks that every file the bucket held when the
  sync started is on nas202 with the same size (rclone's "No common hash
  found" line there is expected: S3 and SMB share no checksum, so the check
  compares sizes).
- **Alerts.** The script alerts on every failure it sees. A pod that never
  starts (a missing Secret, say) cannot, so `postgres-backup`
  (`COPY_CRONJOB`) also alerts when this CronJob has not succeeded for 30
  hours.

**Restoring from the copy**, with the bucket gone: put the `cnpg-backups`
folder where rclone can serve it over S3 (a host that mounts the share, or
a copy of the folder), and serve its parent folder. `rclone serve s3` makes
each top-level folder a bucket, so that offers the bucket `cnpg-backups`:

```sh
rclone serve s3 /path/to/parent-of-cnpg-backups --addr :8080 --auth-key ACCESS,SECRET
```

Then use an ObjectStore with `destinationPath: s3://cnpg-backups/`,
`endpointURL: http://<that host>:8080` and those keys, and restore as below.

## Restoring

Always restore into a new cluster, never over the live one, with
`bootstrap.recovery` from the ObjectStore through the plugin:

```yaml
apiVersion: postgresql.cnpg.io/v1
kind: Cluster
metadata:
  name: postgres-restore
  namespace: database
spec:
  instances: 1
  imageName: ghcr.io/cloudnative-pg/postgresql:17.11-standard-trixie
  storage:
    storageClass: topolvm-thin-provisioner
    size: 40Gi
  bootstrap:
    recovery:
      source: origin
      recoveryTarget:
        backupID: 20261123T020000
        targetTime: "2026-12-01T12:00:00-08:00"
  externalClusters:
    - name: origin
      plugin:
        name: barman-cloud.cloudnative-pg.io
        parameters:
          barmanObjectName: postgres-backup
          serverName: postgres
```

Without a `plugins` section the restored cluster archives nothing and never
writes to the bucket. If it should archive, give it its own `serverName`,
never `postgres` or `immich`. For Immich, use `barmanObjectName:
immich-backup`, `serverName: immich` and its image.

- **A point in the last 30 days:** `targetTime` alone. CloudNativePG starts
  from the newest backup that ended before it.
- **An old monthly or yearly backup** (`standalone`): `backupID` plus
  `targetImmediate: true`. Only its own end point exists.
- **A point between Nov 23 and Dec 20, 2026:** `backupID: 20261123T020000`
  (or one of the other pinned backups) plus `targetTime`, while the full pins
  last (through 2027-01-31). The backup ID is needed because without one,
  CloudNativePG starts from the newest completed backup that ended before
  `targetTime`, whatever its timeline. For a target between Nov 24 and Dec 19
  that is one of the 26 stranded timeline 17 backups, and PostgreSQL refuses
  to recover from it ("requested timeline 21 is not a child of this server's
  history"). Those backups leave the bucket between about Dec 25 and Jan 19,
  as the window passes them; name the backup ID all the same. From Nov 23 the recovery replays timeline 17 to
  its switch point, then timelines 18, 19 and 20 as the newest history file
  lists them, up to the target.

## Running the scripts by hand

Both take `--dry-run`. From the repository root, with the cluster's
kubeconfig:

```sh
# Gate: through a kubectl proxy that refuses writes as well
kubectl proxy --port=8001 --reject-methods='^(POST|PUT|PATCH|DELETE)$' &
K8S_API_URL=http://127.0.0.1:8001 METRICS_VIA_API_PROXY=1 \
  python3 kubernetes/apps/database/cloudnative-pg/backup/backup_gate.py --cluster postgres --namespace database --dry-run
kill %1

# Retention: the sidecar image, through a port-forward to the RGW. The
# credentials go from the Secret into the container without being printed.
# On Docker Desktop the container reaches the port-forward as
# host.docker.internal; with Linux-native Docker use --network host and
# 127.0.0.1 instead.
kubectl -n rook-ceph port-forward svc/rook-ceph-rgw-ceph-objectstore 8080:80 &
docker run --rm --read-only --tmpfs /tmp:uid=26,gid=26 \
  --env-file <(kubectl -n database get secret cnpg-backups -o json | jq -r '.data | to_entries[] | "\(.key)=\(.value | @base64d)"') \
  -e HOME=/tmp -e AWS_DEFAULT_REGION=us-east-1 -e PYTHONDONTWRITEBYTECODE=1 \
  -e ENDPOINT_URL=http://host.docker.internal:8080 \
  -e DESTINATION_PATH=s3://cnpg-backups-3e423fc4-c680-4b68-88e6-67382d084def/ \
  -v "$PWD/kubernetes/apps/database/cloudnative-pg/backup:/app:ro" \
  --entrypoint /venv/bin/python3 ghcr.io/cloudnative-pg/plugin-barman-cloud-sidecar:v0.15.1 \
  -B /app/backup_retention.py --dry-run
kill %1
```

Once deployed, the same dry runs can run in the cluster from the CronJobs
(their `command` plus these `args`):

```sh
kubectl -n database create job pg-backup-retention-dry --from=cronjob/pg-backup-retention --dry-run=client -o json \
  | jq '.spec.template.spec.containers[0].args = ["--dry-run"]' | kubectl create -f -
kubectl -n database logs -f job/pg-backup-retention-dry
kubectl -n database delete job pg-backup-retention-dry
```

The tests (stdlib `unittest`, with captures from 2026-12-20 in
`tests/testdata/`) are not part of the ConfigMap:

```sh
cd kubernetes/apps/database/cloudnative-pg/backup && python3 -B -m unittest discover -s tests
```
