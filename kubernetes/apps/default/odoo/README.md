# Odoo Community

Odoo 19 Community at `https://odoo.${SECRET_DOMAIN}` (internal ingress only).
Test instance.

## Image

`docker.io/library/odoo:19.0-20260817@sha256:f99ffac9…`

The official `library/odoo` dated tags **are** the nightly builds — `odoo/docker`'s
`19.0/Dockerfile` installs
`nightly.odoo.com/19.0/nightly/deb/odoo_19.0.${ODOO_RELEASE}_all.deb`. So
`19.0-20260817` is the 2026-08-17 nightly of the 19.0 series, which was the newest
published image at deploy time. There is no `master`/20.0 image; the true master
stream (`19.5a1`) would need a custom build with no upgrade path.

Stable fallback, a one-line swap: `"18.0-20260817"` — but see the PGDATABASE note
below first.

**Renovate is disabled for this image** (`.renovaterc.json5`). The nightly stream
carries schema changes and Odoo does not auto-migrate; a bump needs
`odoo -u all --stop-after-init` after a backup.

## Bootstrap

Two init containers, and the design hinges on one rule: **never leave an existing
database empty.**

1. `init-db-role` (postgres image) creates only the PostgreSQL role.
2. `init-db-schema` (odoo image) runs `odoo db init odoo --username admin --password …`
   if — and only if — the database does not already exist.

Step 2 is what keeps the admin password out of Odoo's hands: `base`'s
`res_users_data.xml` hardcodes `admin`/`admin` and does **not** randomize it, and
`odoo db init` is the only supported way to set it non-interactively at creation
time. `--force` is never used (it drops the database).

It also does not reintroduce the trap below, because `odoo db init` leaves a
**fully initialized** database — the app container's `DatabaseExists` path then finds
`is_initialized()` true and loads normally, in ~0.2s with 0 queries.

`odoo/cli/server.py` `main()` calls `_create_empty_database(db)` and, *on success*,
sets `config['init']['base'] = True`. That flag is what makes `preload_registries()`
run with `update_module=True` and actually install `base`. If the database already
exists, `DatabaseExists` is raised *before* the assignment, so `init` is never set
and `modules/loading.py` does a bare `return` after logging one ERROR — the process
exits 0 and the pod sits **Running and Ready serving an empty registry forever**.

So `init-db-role` creates only:

```sql
CREATE ROLE odoo LOGIN CREATEDB;
```

and the database is created *and initialized together* by `odoo db init`
(`ENCODING 'unicode' LC_COLLATE 'C' TEMPLATE template0`, plus `CREATE EXTENSION
pg_trgm`). Every later boot swallows `DatabaseExists` and skips module loading —
idempotent.

This is why the house's usual `ghcr.io/onedr0p/postgres-init` is **not** used here:
it would create an *empty* database, which is precisely the broken state. The role
keeps `CREATEDB` because `odoo db init` runs as that role.

The role also must not be named `postgres`: `check_postgres_user()` does
`sys.exit(1)` when `db_user == 'postgres'`. The CNPG superuser is used exactly once,
by the initContainer.

Detect the broken state with
`SELECT to_regclass('public.ir_module_module') IS NOT NULL;` on the `odoo` database;
recover with a one-shot `odoo -d odoo -i base --stop-after-init`.

## Configuration

Everything is env vars — no `odoo.conf` ConfigMap. The stock `/etc/odoo/odoo.conf`
supplies `data_dir` and `addons_path`, and env outranks the file
(ChainMap: runtime > CLI > env > file > defaults).

Two families:

- **`PG*`** (libpq) for the database. There is no `ODOO_DB_HOST`. `entrypoint.sh`'s
  `check_config` returns early only when the named `PG*` var is set; with all of them
  set it appends no CLI args at all. `PGDATABASE` binding to `-d` is **19.0+ only** —
  on 18.x and older it is silently ignored and the pod boots to the database manager.
- **`ODOO_<DEST>`** for every other option (`odoo/tools/config.py`:
  `self.env_name = 'ODOO_' + self.dest.upper()`). Undocumented but covered by
  upstream CI. `ODOO_LIST_DB: "false"` is the DEST boolean, not inverted, and
  disables `/web/database/manager`.

`enableServiceLinks: false` matters here: a Service named `odoo-http` would inject
`ODOO_HTTP_PORT=tcp://10.43.x.y:8069` and Odoo would fail to parse it as an int.

## Networking

One container port, one Service port, one ingress path.

With `workers = 0` nothing binds the gevent port 8072 — `GeventServer` is only
constructed under `odoo.evented` or by `PreforkServer.long_polling_spawn()`. The
threaded server's `RequestHandler.make_environ()` injects `environ['socket']`
unconditionally, so `/websocket` is served in-thread on **8069**. Most Odoo/nginx
tutorials say otherwise because they assume `workers > 0`.

**Raising `ODOO_WORKERS` above 0 requires** a second Service port (`8072`), a second
ingress path `/websocket -> 8072`, and an explicit `MALLOC_ARENA_MAX=2`.

The 3600s proxy timeouts are required or the bus websocket is torn down every idle
minute (nginx defaults to 60s). `proxy-body-size` is already `0` globally.

## Memory

The 3Gi container limit is the design, not a guess. Odoo applies
`limit_memory_hard` (2560 MiB) as `RLIMIT_AS` in the first statement of
`ThreadedServer.start()`, and RSS ≤ VMS always — so a hard VMS cap strictly below
the cgroup ceiling makes the kernel raise `MemoryError` synchronously at
`mmap`/`brk` instead of OOMKilling the pod. **Keep hard < container limit** if you
change either.

In threaded mode the *soft* limit triggers a `SIGHUP`/`_reexec` — a full ~30s server
restart, not a graceful worker recycle. A pod that appears to restart itself
periodically with no OOMKill is this.

## First login

Username **`admin`**, password = `ADMIN_LOGIN_PASSWORD` from `secret.sops.yaml`:

```
sops -d kubernetes/apps/default/odoo/app/secret.sops.yaml | yq -r .stringData.ADMIN_LOGIN_PASSWORD
```

That key is read **only** on the boot that creates the database. Changing it later has
no effect — change the password in the UI instead.

Note this host is reachable from the whole tailnet, not only the LAN: the `home-lan`
Tailscale connector advertises 10.13.32.0/21, which contains the internal ingress VIP.

Then, in Settings → Technical → System Parameters:

| Parameter | Value |
| --- | --- |
| `web.base.url` | `https://odoo.${SECRET_DOMAIN}` |
| `web.base.url.freeze` | `True` |
| `report.url` | `http://localhost:8069` |

## Financial reports

Community has no financial statements: Invoicing > Reporting holds only Invoice
Analysis, and the Statement, Partner and Tax folders are empty (`account_reports`
is Enterprise). OCA modules fill the gap:

| Report | Where (Invoicing > Reporting) | From |
| --- | --- | --- |
| Balance Sheet, Profit & Loss, Cash Flow Statement | Statement Reports | `mis_builder` + templates created by `task odoo:reports` |
| General Ledger, Journal Ledger, Trial Balance, Open Items, Aged Partner Balance, VAT Report | OCA accounting reports | `account_financial_report` |
| Taxes Balance | Taxes Balance | `account_tax_balance` |
| Customer / vendor statements | a contact's Action menu, once enabled in Invoicing > Configuration > Settings | `partner_statement` |

Each has an on-screen view with drill-down, PDF and XLSX.

### Delivery

`init-addons` unpacks the modules named in its `OCA_ADDONS` list into an emptyDir at
`/mnt/extra-addons` (the stock `odoo.conf` addons path), which the app container
mounts read-only. One line per OCA repository: `<repo> <commit> <module>...`. Only the
modules named are unpacked, and being on the path is not being installed.

- **Pins are full commit SHAs** on the repositories' `19.0` branches. Nothing updates
  them automatically, on purpose: new module code against a database that was not
  upgraded breaks views.
- **The pod needs GitHub only when it is created.** `.pins` holds a hash of the list,
  so a restart on the same node skips the download. A commit or module that does not
  exist fails the init container, and Odoo never starts without its modules.
- **No Python packages are needed** by anything on the list. The image cannot
  `pip install` (PEP 668); a module that needs one means building an image from
  `containers/` instead, which is also the right move before relying on this for real
  books.
- On the path but not installed: `mis_builder_budget` (budget columns) and
  `mis_builder_cash_flow` (a cash *forecast*: open receivables and payables by due
  date). Install them from Apps when wanted. `date_range_account` installs itself.

### Setup: `task odoo:reports`

`task odoo:reports -- --install` on a database that does not have the modules yet;
plain `task odoo:reports` afterwards. Safe to re-run: it adds what is missing and
leaves the rest alone (`-- --force` rewrites the three statement templates). It is
needed again only if the database is re-created. What it does, and why each step
exists (all found the hard way on 2026-12-20):

1. Installs the four modules in the table.
2. Gives the admin user **Show Full Accounting Features**. In Community the Invoicing
   Administrator role does not include it, and without it Journal Entries, the Chart
   of Accounts and every report menu are hidden. Other users need it too: Settings >
   Users, in developer mode.
3. Leaves **one "Current Year Earnings" account**. Odoo 19's generic chart ships two
   (`999998 Accumulated Retained Earnings`, `999999 Profit or Loss Appropriation`),
   and with two the General Ledger and Trial Balance forms show only "can be computed
   only if selected company have only one unaffected earnings account". `999999`
   becomes a plain Equity account; the script refuses if it already has journal items.
4. Creates **date ranges** (fiscal years, quarters, months from the previous fiscal
   year on; a daily job adds more) for the period picker in every report form.
5. Creates the **three statements** as MIS Builder templates. OCA's ready-made ones
   (`mis_template_financial_report`) are not ported to 19.0 yet
   (OCA/account-financial-reporting#1485), so these are built on Odoo's account types
   and follow whatever the chart of accounts contains. Edit them under Invoicing >
   Configuration > MIS Reporting.
6. Adds the **Statement Reports menu entries**. Their actions carry `active_id` in the
   context: without it the MIS widget fails with "Invalid ids list" on Odoo 19
   (OCA/mis-builder#809).

The Cash Flow Statement is the indirect method by account type (changes in current
assets and liabilities are operating, fixed and non-current assets investing,
non-current liabilities and equity financing). It always reconciles to the movement
on the bank and cash accounts; how meaningful the split is depends on accounts having
the right type.

Using them:

- Statements open on today's date; the Base date field above the table moves every
  column.
- Open Items and Aged Partner Balance need **Receivable** and/or **Payable Accounts
  Only** ticked ("Filter accounts" is required even though its hint says otherwise).
- An admin's first PDF on a new database opens Odoo's one-time "Configure your
  document layout" dialog.
- Known upstream bug: Trial Balance grouped by analytic account raises a `KeyError`
  (OCA/account-financial-reporting#1585).

### Changing the pins

1. Back up: `pg_dump -Fc odoo` from the CNPG primary.
2. Edit the SHA (and module names) in `OCA_ADDONS`. Never pin `reporting-engine`
   between `db1422a` and `d2682bc` (`report_xlsx` 19.0.1.0.3 broke XLSX export).
3. After the rollout, upgrade what changed, then check every report still renders:

   ```sh
   kubectl exec deploy/odoo -c app -- odoo -d odoo -u account_financial_report,mis_builder --stop-after-init --no-http
   task odoo:reports-check
   ```

To add a module, name it on its repository's line together with every OCA module it
depends on, roll out, then install it from Apps (Update Apps List first, in developer
mode). To remove one, uninstall it in Odoo **before** taking it off the list.

## Probes

Readiness and startup use `/web/health`; **liveness is a bare `tcpSocket` on 8069**, and
that difference is deliberate. `Registry.new()` holds a process-wide lock for the whole
of a module install, and every request — `/web/health` included — blocks behind it; with
`ODOO_WORKERS=0` there is no second process to answer. An HTTP liveness probe would race
installing an app from the Apps screen against its own `failureThreshold`, and losing
that race means a SIGKILL mid-install: modules stranded in state `to install`, every
later module operation raising `UserError`, and `ir.cron` skipping the database
entirely — with no automatic recovery (`button_reset_state` has no UI action).

`ThreadedServer` binds the socket for the process lifetime, so a hung or dead process is
still caught. Readiness on `/web/health` still pulls the pod out of the Service while an
install is in flight.

`report.url` keeps wkhtmltopdf fetching report assets in-pod instead of hairpinning
out to the ingress VIP and inheriting its timeouts.

Smoke test: print a quotation to PDF (wkhtmltopdf) and open Discuss (the in-thread
websocket through the ingress).

## Secrets

`odoo-secret` is SOPS today because the cluster's 1Password Connect token can read
items but not create them. `externalsecret-app.yaml` is the staged 1Password
replacement — see its header. `odoo-cnpg-secret` (the CNPG superuser, for the
initContainer only) is already an ExternalSecret.

## Known issues

- odoo/docker#562 — "Apps don't appear on homepage after installing" on Odoo 19
  images, open since 2025-10-09 against the 20250930/20251008 builds. Check it
  before debugging the manifest if installed apps don't show in the home menu.
- odoo/docker#576 — missing PyJWT makes `l10n_be_intervat` log an ERROR. Benign.
- uid 100 / gid 101 is a base-image property, not an Odoo constant (odoo:17.0 on
  jammy is uid 101). Re-check `/etc/passwd` on any tag whose base image changes, or
  `fsGroup` drift gives EACCES on `/var/lib/odoo/sessions` and a CrashLoop.
