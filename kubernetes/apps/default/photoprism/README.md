# PhotoPrism

[PhotoPrism](https://www.photoprism.app/) (AGPL) indexes and browses the photo
library. One container (`docker.io/photoprism/photoprism`, release 261029) serves
the web app and the API at `prism.${SECRET_DOMAIN}` on `envoy-internal`, so on
the home network and VPN only. The index is the `photoprism` database on the
shared CloudNativePG cluster (PostgreSQL 17), which PhotoPrism supports only
experimentally (below). The originals stay on the TrueNAS NAS.

The pod runs `/opt/photoprism/bin/photoprism start` as uid/gid 568 instead of
the image's s6 `/init` entrypoint, which needs root. PhotoPrism's own Helm chart
does the same. As a result `PHOTOPRISM_UID`, `PHOTOPRISM_GID`,
`PHOTOPRISM_UMASK` and `PHOTOPRISM_INIT` have no effect, and nothing fixes file
ownership on start.

## Storage

| Path | Volume | Holds |
| --- | --- | --- |
| `/assets/storage` | PVC `photoprism-assets`, 80Gi `ceph-block` | users' uploads while they are imported, the storage serial |
| `/assets/config` | same | `settings.yml` (global UI and library settings), `options.yml`, keys |
| `/assets/cache` | same | thumbnails, ExifTool JSON, video cache |
| `/assets/sidecar` | same | YAML sidecars (each picture's metadata) and the JPEG previews of HEIC and RAW files, which the index uses as their primary files |
| `/photoprism/originals` | NFS share on the NAS, `/mnt/storage/media/photoprism` | the library |
| `/photoprism/backup` | NFS share on the NAS, `/mnt/storage/backups/photoprism` | PhotoPrism's scheduled backups: `postgres/` index dumps, `albums/` YAML files |
| `/photoprism/import` | `emptyDir`, 10Gi | unused |
| `/photoprism/temp` | `emptyDir`, 20Gi | zip downloads, conversions, `photoprism dl` |

Why it is laid out like this:

- **Originals on the NAS.** The library (about 338 GB in 55k files) already
  lives there, and on `ceph-block` it would take three times its size
  (replica 3). PhotoPrism writes into the share too: uploads are imported
  into it, and deleting a picture permanently removes its files.
- **Everything generated on Ceph.** Thumbnails, sidecars and config are many
  small files that PhotoPrism reads constantly. The cache can be rebuilt from
  the originals; the sidecars mostly too (see the cutover below for the ones
  worth keeping).
- **Backups on the NAS**, not on the volume they back up.
- **No import staging.** The upload dialog imports straight into the
  originals; nothing uses the import folder, so it is a pod-local `emptyDir`.

Both NFS shares must exist before the pod can start, writable by uid/gid 568
(NFS ignores `fsGroup`). The PVC carries
`kustomize.toolkit.fluxcd.io/prune: disabled`, so removing the app from git
leaves it in place.

`PHOTOPRISM_BACKUP_PATH` is only used if that directory exists and is writable
when the config loads; otherwise PhotoPrism silently falls back to
`/assets/storage/backup`. The NFS mount guarantees it. Do not drop the
variable either: the image's default, `/photoprism/storage/backups`, is a
world-writable directory inside the container, so backups would vanish with
the pod.

PhotoPrism records a few values in `/assets/config/options.yml` itself
(`FaceModel`, `NodeUUID`). Settings in that file override the environment, so
keep everything else in the HelmRelease.

## Database (experimental)

PostgreSQL support arrived in 261029 and is marked experimental:

> The database schema may still change without migrations, so you should not
> use it for a library you depend on, and you should keep backups of your
> originals and sidecar files.

The `init-db` initContainer runs before every start. It creates the
`photoprism` role and the database (owned by the role, ICU locale `und`, which
sorts names and titles like MariaDB) when they are missing, and otherwise only
re-applies the role's password from `secret.sops.yaml`. It never drops or
alters an existing database. The CNPG superuser comes from 1Password through
`externalsecret.yaml` and is never given to the app container.

Differences from MariaDB that show up in use: file and folder names must be
valid UTF-8 (other files are skipped by the indexer), and sorting follows the
database collation.

**Moving to another database** is done with `photoprism database transfer`,
which works between SQLite, MariaDB and PostgreSQL. An index backup
(`photoprism backup -i`) only restores into the same kind of database, so it
cannot replace the transfer. To move off PostgreSQL:

1. `flux suspend helmrelease photoprism -n default` and
   `kubectl -n default scale deploy/photoprism --replicas=0`: changes made
   during a transfer are missing from the target.
2. In a one-off pod with the same image and the same `PHOTOPRISM_DATABASE_*`
   environment as the app (the source is always the configured database), run
   `photoprism database transfer --target-driver mariadb --target-server
   <host>:3306 --target-name photoprism --target-user photoprism`, with the
   target password in `PHOTOPRISM_TRANSFER_PASSWORD`. A SQLite target is given
   with `--target-driver sqlite --target-dsn <file>` only. Use
   `/assets/storage/index.db`, where PhotoPrism looks for it by default, with
   the `photoprism-assets` volume mounted in the one-off pod. The file there
   now is the nearly empty SQLite index from before the move to PostgreSQL:
   delete it first or pass `--force`.
3. Change `PHOTOPRISM_DATABASE_*` in the HelmRelease (`mysql` for MariaDB, or
   `sqlite`), commit, then resume and scale up.

## Backups

- **Scheduled**, daily at 01:30 Pacific: an index dump (`pg_dump`, plain SQL)
  to `/photoprism/backup/postgres/<date>.sql` (the date is in UTC), keeping 7,
  and one YAML file per album under `/photoprism/backup/albums/`.
- **YAML sidecars** in `/assets/sidecar` record each picture's metadata as it
  changes. A fresh index of the originals reads them back.
- **CloudNativePG** backs up the whole cluster, `photoprism` included.
- **By hand**, e.g. before an upgrade:
  `kubectl -n default exec deploy/photoprism -- photoprism backup -i -f`.
  Without `-f` it refuses when today's dump already exists (the scheduled run
  makes one every night).

None of this covers the originals: they are only as safe as the share on the
NAS.

**Restoring the index:** `kubectl -n default exec deploy/photoprism --
photoprism restore -i -f` restores the newest dump in the backup folder (or
the file named as its argument) in a single transaction, so a failed restore
changes nothing, then migrates the schema. Restart the pod afterwards
(`kubectl -n default rollout restart deploy/photoprism`). Album files come
back with `photoprism restore -a`. A PostgreSQL dump only restores into
PostgreSQL.

## Upgrades

Releases are date tags (YYMMDD), so Renovate sees each as a major update. It
opens a PR and never merges it (`.renovaterc.json5`). Before merging:

1. Read the release notes, in particular any advice to run a complete rescan
   or a command after upgrading, and any change to the PostgreSQL support.
2. `kubectl -n default exec deploy/photoprism -- photoprism backup -i -f`,
   and check that the CNPG cluster's last backup succeeded.

A release migrates the index at its first start, one way. The HelmRelease
therefore never rolls back on its own (upgrade remediation is off), and its
35-minute timeout outlasts the 30-minute startup probe, so a migration is not
cut short. Going back means deploying the old tag and restoring the
pre-upgrade dump with that image's `photoprism restore -i -f <file>`; the dump
drops and recreates the tables it contains. (Not rehearsed.)

## Cutover from the old instance

The old PhotoPrism runs as a TrueNAS app on the NAS, with a MariaDB 11.3 index
and a thumbnail cache that grew to 459 GB (quality 100, thumbnails pre-rendered
up to 6448 px). This instance keeps the index but not the cache: the
thumbnails are rendered again at the defaults (quality 83, up to 1920 px
pre-rendered, larger ones on demand), estimated at 30-50 GB.

The old instance keeps running until it is retired by hand. Anything changed
there after the dump in step 2 does not carry over.

Rehearsed locally on 2026-11-28 with the 261029 image (a MariaDB 11.3 index
made by 261029, a dump, a restore into a second MariaDB, the transfer into an
already initialised PostgreSQL 17 database, the restart, `faces migrate`, a
complete rescan). Not rehearsed: an index from the old instance's older
release, and the NAS side of steps 2 and 3.

0. **Before:** both NFS shares exported to the nodes and owned by 568, and
   this app rolled out. The rollout grows `photoprism-assets` to 80Gi, lets
   Flux prune the empty `photoprism-originals` and `photoprism-import` PVCs,
   and starts the pod as uid 568 on a new, empty `photoprism` database
   (`fsGroup` gives it access to the files the root-run pod left). The
   originals share has to be the old instance's originals folder itself,
   because the index stores paths relative to it: check that a few paths the
   old instance shows exist on the share.
1. **Stop the new instance**, so the transfer replaces a database nobody
   writes to:

   ```sh
   flux suspend helmrelease photoprism -n default
   kubectl -n default scale deploy/photoprism --replicas=0
   ```

   Do this soon after the rollout. At 05:15 the scheduled index would start
   indexing the whole share into the empty database: the transfer replaces
   that index anyway (the thumbnails it renders are kept, as they are named
   after file hashes), but it means hours of reading over the NAS link.
2. **Dump the old index** on the NAS, live. `--single-transaction` takes a
   consistent snapshot without locking the old instance out. TrueNAS apps run
   in the NAS's own k3s, so this goes through `k3s kubectl exec` into the old
   MariaDB pod (namespace and pod name from `k3s kubectl get pods -A`); put
   the dump on the backups share:

   ```sh
   mkdir -p /mnt/storage/backups/photoprism/cutover
   k3s kubectl -n <namespace> exec <mariadb-pod> -- \
     mariadb-dump --single-transaction --skip-add-locks --skip-no-autocommit \
     -u <user> -p<password> <database> \
     > /mnt/storage/backups/photoprism/cutover/index.sql
   tail -1 /mnt/storage/backups/photoprism/cutover/index.sql   # "-- Dump completed on ..."
   ```

3. **Pack the old sidecar folder** into the same place, straight from the old
   PhotoPrism container. `photoprism config` there shows its `sidecar-path`
   (by default `<storage-path>/sidecar`) and `config-path`:

   ```sh
   k3s kubectl -n <namespace> exec <photoprism-pod> -- photoprism config | grep -E 'sidecar-path|config-path'
   k3s kubectl -n <namespace> exec <photoprism-pod> -- tar -C <sidecar-path> -cf - . \
     > /mnt/storage/backups/photoprism/cutover/sidecar.tar
   ```

   Global UI and library settings live in `settings.yml` in the old
   `config-path`, not in the database; copy it the same way if they are worth
   keeping (to `/assets/config/` in step 6). Never copy an old `options.yml`:
   it overrides the environment, and would bring back whatever it sets (the
   old thumbnail settings, for one).
4. **Load the dump into a throwaway MariaDB** in the cluster. The transfer
   migrates its source to the new release's schema before copying it, which
   is why it must not run against the old instance's live database.

   ```yaml
   apiVersion: v1
   kind: Pod
   metadata:
     name: photoprism-mariadb
     namespace: default
     labels: {app: photoprism-mariadb}
   spec:
     containers:
       - name: mariadb
         image: docker.io/library/mariadb:11.3
         args: ["--character-set-server=utf8mb4", "--collation-server=utf8mb4_unicode_ci"]
         env:
           - {name: MARIADB_ROOT_PASSWORD, value: "<throwaway password>"}
           - {name: MARIADB_DATABASE, value: photoprism}
         volumeMounts:
           - {name: data, mountPath: /var/lib/mysql}
           - {name: cutover, mountPath: /cutover, readOnly: true}
     volumes:
       - {name: data, emptyDir: {}}
       - name: cutover
         nfs: {server: "<NAS address, SECRET_NFS_IP>", path: /mnt/storage/backups/photoprism/cutover}
   ---
   apiVersion: v1
   kind: Service
   metadata:
     name: photoprism-mariadb
     namespace: default
   spec:
     selector: {app: photoprism-mariadb}
     ports: [{port: 3306}]
   ```

   Once its log says `ready for connections`:

   ```sh
   kubectl -n default exec photoprism-mariadb -- sh -c \
     'mariadb -uroot -p"$MARIADB_ROOT_PASSWORD" photoprism < /cutover/index.sql'
   ```

5. **Transfer** in a one-off pod whose configured database is the throwaway
   MariaDB; the target is the new database. `--force` is needed because the
   new instance has already initialised it (without it the transfer refuses
   and lists the tables it found). The command migrates the copy first, then
   creates the target schema and copies every table, users, passwords and
   settings included. If it fails, the target is emptied again; fix the cause
   and run it again.

   ```yaml
   apiVersion: v1
   kind: Pod
   metadata:
     name: photoprism-transfer
     namespace: default
   spec:
     restartPolicy: Never
     securityContext: {runAsNonRoot: true, runAsUser: 568, runAsGroup: 568}
     containers:
       - name: transfer
         image: docker.io/photoprism/photoprism:261029@sha256:9409cf8e5a6ebcbe3170d14537556cbc20997aaa307096d6eeedbfc5eeef6719
         command: ["/opt/photoprism/bin/photoprism"]
         args:
           - database
           - transfer
           - --target-driver=postgres
           - --target-server=postgres-rw.database.svc.cluster.local:5432
           - --target-name=photoprism
           - --target-user=photoprism
           - --force
         env:
           - {name: PHOTOPRISM_DATABASE_DRIVER, value: mysql}
           - {name: PHOTOPRISM_DATABASE_SERVER, value: "photoprism-mariadb:3306"}
           - {name: PHOTOPRISM_DATABASE_NAME, value: photoprism}
           - {name: PHOTOPRISM_DATABASE_USER, value: root}
           - {name: PHOTOPRISM_DATABASE_PASSWORD, value: "<throwaway password>"}
           # The target password, kept out of the process list
           - name: PHOTOPRISM_TRANSFER_PASSWORD
             valueFrom: {secretKeyRef: {name: photoprism-db-secret, key: DB_PASSWORD}}
   ```

   `kubectl -n default logs -f photoprism-transfer` ends with
   `transfer: copied <n> rows in <duration>`. A migration error in the log
   needs attention first (`--allow-failed-migrations` exists, but records the
   failed migrations as successful in the target).
6. **Copy the sidecars and fix ownership**, in a root pod that mounts the
   volume while the app is still scaled down:

   ```yaml
   apiVersion: v1
   kind: Pod
   metadata:
     name: photoprism-maint
     namespace: default
   spec:
     containers:
       - name: maint
         image: docker.io/photoprism/photoprism:261029@sha256:9409cf8e5a6ebcbe3170d14537556cbc20997aaa307096d6eeedbfc5eeef6719
         command: ["sleep", "infinity"]
         securityContext: {runAsUser: 0}
         volumeMounts:
           - {name: assets, mountPath: /assets}
           - {name: cutover, mountPath: /cutover, readOnly: true}
     volumes:
       - {name: assets, persistentVolumeClaim: {claimName: photoprism-assets}}
       - name: cutover
         nfs: {server: "<NAS address, SECRET_NFS_IP>", path: /mnt/storage/backups/photoprism/cutover}
   ```

   ```sh
   kubectl -n default exec photoprism-maint -- tar -C /assets/sidecar -xf /cutover/sidecar.tar
   kubectl -n default exec photoprism-maint -- chown -R 568:568 /assets
   ```

   The chown is the one-time fix for the files the old root-run pod left on
   the volume, and for what was just copied in. `fsGroup` cannot be relied on
   for that: it gave group 568 access to the old files at the first non-root
   rollout, but the kubelet only walks the volume again while the group of its
   root directory is wrong, so files added later keep their owner.
7. **Start the new instance** and clean up the helpers:

   ```sh
   kubectl -n default delete pod photoprism-maint photoprism-transfer photoprism-mariadb
   kubectl -n default delete service photoprism-mariadb
   kubectl -n default scale deploy/photoprism --replicas=1
   flux resume helmrelease photoprism -n default
   ```

   Sign in with the old instance's accounts. The transfer copied them with
   their passwords, and `PHOTOPRISM_ADMIN_PASSWORD` only applies to an admin
   account without one, so the 1Password value no longer works. Change a
   password with `kubectl -n default exec -it deploy/photoprism -- photoprism
   passwd <user>`.
8. **Move the faces to this release's model** (re-embeds every face, keeping
   names and assignments), then restart so the server loads the model the
   command recorded:

   ```sh
   kubectl -n default exec deploy/photoprism -- photoprism faces migrate --dry-run
   kubectl -n default exec deploy/photoprism -- photoprism faces migrate --yes
   kubectl -n default rollout restart deploy/photoprism
   ```

9. **Complete rescan**: Library → Index with "Complete Rescan" in the web app
   (it runs in the server, so closing the browser does not stop it), or
   `kubectl -n default exec deploy/photoprism -- photoprism index -f`. The cache
   starts empty, so this renders every thumbnail at the new settings; expect
   it to take many hours.
10. **Afterwards** delete `/mnt/storage/backups/photoprism/cutover` on the NAS:
    the dump holds the old accounts' password hashes. Retire the old app on
    the NAS when this instance has proved itself.

## Limits

- `/photoprism/temp` holds zip downloads while they are built. A download
  bigger than its 20Gi limit evicts the pod; raise the limit if that happens.
- Uploads are staged under `/assets/storage/users/` (up to PhotoPrism's
  5000 MB upload limit) before they are imported into the originals.
- Indexing reads the originals over the node's ~1 GbE link to the NAS, the
  link Plex streams over too. The pod prefers a node without Plex, but that is
  only weighed when it is scheduled; run complete rescans at quiet times.
