# Immich

[Immich](https://immich.app) (AGPL-3.0) is a self-hosted photo and video
library: phone backup, timeline, albums and sharing, face recognition and
smart (CLIP) search. One app-template release in `default` runs three
Deployments, and Immich has its own PostgreSQL cluster in `database`:

| Component | Does | Address |
| --- | --- | --- |
| `immich-server` | API, web app and background jobs (metadata, thumbnails, video transcoding, library scans) | `immich-server.default.svc:2283` |
| `immich-machine-learning` | CLIP, faces and OCR on CPU; only the server calls it | `immich-machine-learning.default.svc:3003` |
| `immich-valkey` | job queue (Redis protocol), memory only | `immich-valkey.default.svc:6379` |
| CloudNativePG cluster `immich` | PostgreSQL 17 with VectorChord (`db/`) | `immich-rw.database.svc:5432` |

`ks.yaml` holds two Flux Kustomizations: `immich-db` (`db/`, applied into
`database`) and `immich` (`app/`), which waits until the database reports
Ready.

Once the first-run setup is done (below), the route
`photos.${SECRET_DOMAIN}` on `envoy-external` serves the internet through
the Cloudflare tunnel and the home network straight from the gateway
(split-horizon DNS), so phones use one address everywhere.

## What lives where

| Data | Where | Why there |
| --- | --- | --- |
| Originals uploaded to Immich (`upload/`, `library/`), profile pictures (`profile/`), Immich's database dumps (`backups/`) | NAS, NFS share `/mnt/storage/media/immich`, mounted at `/data` | Bulk data that grows with every phone. Uploads and the storage-template library stay on one filesystem because the template moves files by rename |
| Thumbnails and previews (`/data/thumbs`) | PVC `immich-thumbs`, 50Gi `ceph-block`, mounted over the share's `thumbs/` | Read on every page of the timeline, so on faster storage as Immich's custom-locations guide suggests |
| Transcoded videos (`/data/encoded-video`) | PVC `immich-encoded-video`, 60Gi `ceph-block`, mounted over `encoded-video/` | Same |
| Machine-learning models (`/cache`) | PVC `immich-ml-cache`, 10Gi `ceph-block` | About 0.75 GiB; downloads again on first use |
| PhotoPrism's originals | NAS `/mnt/storage/media/photoprism`, read-only at `/mnt/libraries/photoprism` | External library: indexed in place, PhotoPrism stays the owner |
| Old photo archive (with Canon CR2 RAW) | NAS `/mnt/storage/media/image/photo`, read-only at `/mnt/libraries/archive` | External library |
| Accounts, albums, faces, search vectors, file paths | CloudNativePG cluster `immich`, 10Gi `ceph-block` | Needs VectorChord and a superuser role (`db/cluster.yaml`); the shared `postgres` cluster has neither and is left alone |
| Job queue | Valkey, in memory | A restart drops queued jobs; they are re-queued from the admin pages |
| `/tmp` of the server and ML pods | `emptyDir`, 5Gi | The root filesystems are read-only |

- **Why not the shared Dragonfly for the queue:** Immich's queue library
  (BullMQ) needs Dragonfly's `--default_lua_flags=allow-undeclared-keys`,
  which locks the whole store for each script, so the job bursts of an
  import would queue up behind n8n, Paperless and Hudu (and theirs behind
  Immich's).
- **NFS:** the three exports are owned by uid/gid 568 and exported to the
  nodes only. All pods run as 568 because NFS ignores `fsGroup`. A pod does
  not start while one of its mounts fails.
- `thumbs/` and `encoded-video/` on the share are only mountpoints for the
  Ceph volumes; keep them empty on the NAS.
- `immich-thumbs` and `immich-encoded-video` carry
  `kustomize.toolkit.fluxcd.io/prune: disabled`: regenerating them means
  re-reading every original (about 500 GB) over NFS, so removing the app
  from git leaves them in place. The database cluster and its volume are
  pruned with `immich-db`; restore from the backups below.

## First run

On a fresh database the first account to sign up becomes the administrator.
That is why the app first ships **without** a route:

1. Roll out without the route. Flux applies `immich-db` first:
   CloudNativePG creates the database, its extensions and the superuser
   role, then takes the first base backup. Then `immich` starts; the
   server's first start migrates the database and loads the
   reverse-geocoding data, which takes a few minutes.

   ```sh
   kubectl -n database get cluster immich
   kubectl -n default get pods -l app.kubernetes.io/name=immich
   ```

2. `kubectl -n default port-forward svc/immich-server 2283:2283`, open
   `http://localhost:2283` and create the admin account.
3. Apply the configuration below, at least the job settings and the
   storage template, before adding libraries or phones.
4. Add the route (second commit). Then set **Administration → Settings →
   Server Settings → External Domain** to `https://photos.${SECRET_DOMAIN}`;
   shared links are built from it.
5. Create the family's accounts under **Administration → Users** (there is
   no self sign-up after the first account) and give each a storage label
   such as a first name, so their folders read `library/<label>/…` instead
   of a user ID.

## Configuration

The HelmRelease only sets what the processes need to start. Everything else
lives in the database and is changed under **Administration → Settings**:

- **Job Settings:** keep the concurrency at the defaults (thumbnails 3,
  metadata 5, smart search 2, face detection 2, video transcoding 1, OCR 1)
  or lower. These nodes have no GPU and are shared with everything else,
  and the first scan queues every asset for every stage: higher values only
  make the server and ML pods crowd their nodes. Immich's own docs warn
  never to go past the available cores. A queue can be paused under
  **Administration → Queues** if something else suffers.
- **Storage Template:** turn it on before the first phone backup, so
  Immich's own uploads are filed under `library/<storage label>/<year>/…`
  instead of `upload/<user ID>/…` (the default template,
  `{{y}}/{{y}}-{{MM}}-{{dd}}/{{filename}}`, is fine). Files in the external
  libraries are never moved.
- **External libraries** (**Administration → External Libraries**): create
  two, each owned by the user whose timeline should show them (a library
  belongs to one user; others see it through partner sharing or shared
  albums):
  - PhotoPrism, import path `/mnt/libraries/photoprism`
  - Archive, import path `/mnt/libraries/archive`

  A library can have several import paths, and they can be subfolders: to
  split the PhotoPrism library by person, give each owner a library whose
  import paths are their folders under `/mnt/libraries/photoprism/`. The
  owner cannot be changed later (it means deleting the library, which drops
  its assets' albums and face assignments), so decide before the first scan.

  Immich's default exclusion patterns already skip the usual NAS clutter.
  If the archive holds CR2 + JPEG pairs, both show up; an exclusion pattern
  such as `**/*.cr2` on that library hides the RAW half. The first scan
  reads every original once (metadata, thumbnails, ML), about 500 GB over
  NFS, and takes many hours.
- **External Library:** keep **Periodic Scanning** daily (midnight by
  default): a scan lists the folders and reads only new or changed files.
  Leave **Library watching** off: it relies on file-change notifications,
  which never arrive for changes made on the NAS. New PhotoPrism imports
  show up after the next scan, or at once with **Scan** on the library.
- **Integrity checks** (missing files, untracked files, checksums; all at
  03:00 by default): move them to a quiet hour, away from the night's Plex
  maintenance and download traffic. The checksum check re-reads Immich's
  own originals (uploads; the external libraries are skipped) at full NFS
  speed for up to an hour per run, a load that grows with every phone
  backup. A shorter time limit (say 15 minutes) spreads the pass over more
  nights, since each run continues where the last one stopped. Results
  appear under **Administration → Maintenance**.
- **Database Dump Settings:** leave on (daily at 02:00, keep 14); see
  Backups.

## Mobile app

- Server address `https://photos.${SECRET_DOMAIN}`, once the route exists.
- At home the name resolves straight to the gateway, so uploads have no
  size limit. Away from home they go through Cloudflare, which caps each
  request at 100 MB, and the app uploads one photo or video per request:
  larger videos fail while away and back up once the phone is home again.
- If large videos never upload, even at home, the phone is not using the
  home DNS: Android's Private DNS, iCloud Private Relay or a VPN can resolve
  the name through public DNS, which points at Cloudflare.

## Backups

- **Immich's database dumps:** daily at 02:00 (pod time, Pacific), 14 kept,
  as `.sql.gz` in `/data/backups`, which is on the NAS. They restore from
  **Administration → Maintenance**, or from **Restore from backup** on the
  welcome screen of an empty install. **Administration → Queues → Create
  job → Create Database Dump** makes one on demand.
- **CloudNativePG:** WAL archiving and a nightly base backup (03:30
  Pacific, CronJob `immich-backup`) to the Ceph RGW bucket of the shared
  cluster's `cnpg-backups` claim, folder `immich/`, through the Barman Cloud
  plugin (ObjectStore `immich-backup`): 30 days of point-in-time recovery
  into a new cluster (`bootstrap.recovery` from that ObjectStore), plus 12
  monthly and 5 yearly base backups. Details and restore steps:
  `kubernetes/apps/database/cloudnative-pg/backup/README.md`.
- **Files:** Immich backs up no files. On the share, `upload/`, `library/`
  and `profile/` hold the only copy of what phones uploaded and need the
  NAS's own snapshots or replication; `backups/` is worth keeping too.
  `thumbs/` and `encoded-video/` live on Ceph and can be regenerated
  (**Administration → Queues**, "Missing"). The external libraries belong
  to PhotoPrism and the archive and are backed up as such.

## Upgrades

Every Immich release migrates the database one way at start, and an image
older than the database refuses to run:

- Renovate opens one PR for both images (they must run the same version)
  and never merges it. Before merging, read the release notes (breaking
  changes, a newer VectorChord requirement) and check that last night's
  dump is there:
  `kubectl -n default exec deploy/immich-server -- ls -lt /data/backups`.
- The HelmRelease does not roll back on its own (upgrade remediation off,
  timeout 20 minutes, longer than the 15-minute startup probe), so a
  migration is never cut short; a failed upgrade stays failed and alerts.
- Going back means restoring the pre-upgrade dump with the old image, or
  recovering the database cluster to a point before the upgrade.
- The database image (`ghcr.io/tensorchord/cloudnative-vectorchord`,
  tagged `<postgres>-<vchord>`) gets its own PRs, PostgreSQL 17 only.
  Merging one restarts the single instance (a minute of downtime). Restart
  the server afterwards
  (`kubectl -n default rollout restart deploy/immich-server`): Immich
  updates the extension (`ALTER EXTENSION … UPDATE`, which is why its role
  is a superuser) and reindexes if needed only at start. Check that the new
  VectorChord version is within the range the running Immich supports
  (v3.4.2: `>=0.3, <2.0`).
- A PostgreSQL major upgrade is planned separately, as for the shared
  cluster; Renovate never offers one.
- Valkey (`docker.io/valkey/valkey`) PRs can be merged any time: a restart
  only drops queued jobs.

## Troubleshooting

- **Server exits at start with "Failed to read" or "Failed to write" a
  `.immich` file:** at every start Immich reads and rewrites a marker file
  in `upload/`, `library/`, `profile/`, `backups/`, `thumbs/` and
  `encoded-video/`, and stops if one is missing, which normally means a
  volume is not mounted where it should be. If a volume really is new (say
  `immich-thumbs` was recreated empty), create the empty `.immich` file on
  it as uid 568, start the server, then queue the "Missing" jobs for
  thumbnails or transcoding under **Administration → Queues**. For the
  folders on the share, create the file on the NAS.
- **Permission denied under `/data`:** the share has to be writable by
  uid/gid 568. NFS ignores `fsGroup`, and with root squash only the NAS can
  change ownership.
- **Photos in an external library cannot be deleted or edited:** the
  libraries are mounted read-only, so Immich cannot delete those files or
  write metadata sidecars next to them; albums, descriptions and faces
  stay in Immich's database only. Delete or change them in PhotoPrism or on
  the NAS: the next scan picks it up, and a file that disappeared goes to
  Immich's trash (30 days). A file moved to another folder comes back as a
  new asset, without its albums or edits.
- **Read-only file system errors:** the root filesystems are read-only (not
  something Immich documents, though common in Kubernetes deployments).
  Immich writes only under `/data` and `/tmp`, and the ML pod under `/cache`
  and `/tmp`; if an optional feature needs another path, give it a volume or
  set `readOnlyRootFilesystem: false` for that container.
- **Re-bootstrapping the database cluster from scratch:** WAL archiving
  refuses to write into a bucket folder that already holds another
  cluster's WAL, and `immich/` will. Point the new cluster at a fresh
  folder (`serverName` under the plugin's parameters in `db/cluster.yaml`)
  or recover from the old one instead of running initdb.
