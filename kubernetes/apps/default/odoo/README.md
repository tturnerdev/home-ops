# Odoo Community

Odoo 19 Community at `https://odoo.${SECRET_DOMAIN}` (internal ingress only).
Test instance, with OCA modules for reporting, banking and dark mode.

## Image

`docker.io/library/odoo:19.0-20261215@sha256:0b0bac1f…`

The official `library/odoo` dated tags **are** the nightly builds — `odoo/docker`'s
`19.0/Dockerfile` installs
`nightly.odoo.com/19.0/nightly/deb/odoo_19.0.${ODOO_RELEASE}_all.deb`. So
`19.0-20261215` is the 2026-12-15 nightly of the 19.0 series.

**Why 19 and not 20.** Odoo 20.0 was released on 2026-09-17, two weeks after this
database was created. As of 2026-12-20 there are three reasons to stay:

- **The OCA modules are not merged for 20.0.** `account_financial_report`,
  `partner_statement`, `account_reconcile_oca`, `account_statement_import_sheet_file`
  and `date_range_account` are missing from the `20.0` branches, and `mis_builder` is
  there with `installable: False`. `init-addons` would fail closed on four of the
  pinned modules. Their migrations exist as open pull requests (they pass on a scratch
  Odoo 20), but a pull-request head is not something to pin: a force-push can make the
  commit unfetchable.
- **The database cannot be carried over.** Community has no major-version migration.
  OpenUpgrade's `20.0` branch has no migration script for any module yet (for 19 the
  `base` and `account` scripts landed five months after release), and Odoo's own
  upgrade service wants an Enterprise subscription code. Today the only way to 20 is a
  fresh database.
- **Odoo 20 Community adds nothing this instance needs.** Statements, reconciliation,
  statement import and dark mode are still not in core. 19.0 is supported until
  September 2028.

Revisit when these are all merged, ideally before real books start:

```sh
for p in account-financial-reporting/1584 account-financial-reporting/1598 mis-builder/842 \
         server-ux/1377 account-reconcile/1049 bank-statement-import/1032 bank-statement-import/1037; do
  gh api "repos/OCA/${p%/*}/pulls/${p#*/}" --jq '"\(.base.repo.name)#\(.number) merged=\(.merged)"'
done
```

Moving then means new pins from the `20.0` branches, and `scripts/odoo-setup.py` needs
Odoo 20's new `equity_retained` account type added to the Balance Sheet's equity rows
(in 20 the generic chart's `999998` has that type, and only `999999` is
`equity_unaffected`).

**Renovate is disabled for this image** (`.renovaterc.json5`). The nightly stream
carries schema and data changes and Odoo does not apply them by itself. To move to a
newer `19.0` dated tag:

1. Back up: `pg_dump -Fc odoo` from the CNPG primary.
2. Set the tag and the digest of its multi-arch index, and let Flux roll the pod.
3. Upgrade the database, then check:

   ```sh
   kubectl exec deploy/odoo -c app -- odoo -d odoo -u all --stop-after-init --no-http
   task odoo:check
   ```

   The upgrade runs beside the live server (about 30 seconds here; `/web/health` stays
   200 and the server reloads its registry when it finishes). uid 100 / gid 101 and
   `/etc/odoo/odoo.conf` were unchanged between the August and December builds, but
   see *Known issues* before assuming that of a later one.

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

## OCA modules

Community leaves out what an accounting evaluation needs first: financial statements,
a bank reconciliation screen, statement import and dark mode are all Enterprise. OCA
modules fill those gaps.

| What | Where | From |
| --- | --- | --- |
| Balance Sheet, Profit & Loss, Cash Flow Statement | Invoicing > Reporting > Statement Reports | `mis_builder` + templates created by `task odoo:setup` |
| General Ledger, Journal Ledger, Trial Balance, Open Items, Aged Partner Balance, VAT Report | Invoicing > Reporting > OCA accounting reports | `account_financial_report` |
| Taxes Balance | Invoicing > Reporting > Taxes Balance | `account_tax_balance` |
| Customer / vendor statements | a contact's Action menu, once enabled in Invoicing > Configuration > Settings | `partner_statement` |
| Bank reconciliation | Invoicing dashboard > bank journal > **Reconcile N Items** | `account_reconcile_oca` |
| Statement import (OFX/QFX, CSV, XLSX) | Invoicing dashboard > bank journal > **Import (OCA)** | `account_statement_import_ofx`, `_sheet_file`, `_sheet_file_xlsx` |
| Dark mode | user menu (top right) > **Dark Mode** | `web_dark_mode` |

The reports each have an on-screen view with drill-down, PDF and XLSX.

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
- **No Python packages are needed** by anything on the list (`ofxparse`, `chardet`,
  `openpyxl` and `xlrd` ship in the image). The image cannot `pip install` (PEP 668);
  a module that needs more means building an image from `containers/` instead, which
  is also the right move before relying on this for real books.
- On the path but not installed: `mis_builder_budget` (budget columns),
  `mis_builder_cash_flow` (a cash *forecast*: open receivables and payables by due
  date) and `account_statement_import_sheet_file_xls` (legacy `.xls`). Install them
  from Apps when wanted. `date_range_account` and
  `account_statement_import_file_reconcile_oca` install themselves.

### Setup: `task odoo:setup`

`task odoo:setup -- --install` on a database that does not have the modules yet (or
after adding one to `MODULES` in `scripts/odoo-setup.py`); plain `task odoo:setup`
afterwards. Safe to re-run: it adds what is missing and leaves the rest alone
(`-- --force` rewrites the statement styles and templates). It is needed again only
if the database is re-created. What it does, and why each step exists (all found the
hard way on 2026-12-20):

1. Installs the modules in the table.
2. Gives the admin user **Show Full Accounting Features**. In Community the Invoicing
   Administrator role does not include it, and without it Journal Entries, the Chart
   of Accounts and every report menu are hidden. Other users need it too: Settings >
   Users, in developer mode.
3. Leaves **one "Current Year Earnings" account**. Odoo 19's generic chart ships two
   (`999998 Accumulated Retained Earnings`, `999999 Profit or Loss Appropriation`),
   and with two the General Ledger and Trial Balance forms show only "can be computed
   only if selected company have only one unaffected earnings account". `999999`
   becomes a plain Equity account; the script refuses if it already has journal items.
4. Sets **Bank Feeds to "Import (OCA)"** on bank journals that have none. Only then
   does a journal's dashboard card offer the import; otherwise it shows "Bank Setup".
5. Creates **date ranges** (fiscal years, quarters, months from the previous fiscal
   year on; a daily job adds more) for the period picker in every report form.
6. Creates the **three statements** as MIS Builder templates. OCA's ready-made ones
   (`mis_template_financial_report`) are not ported to 19.0 yet
   (OCA/account-financial-reporting#1485), so these are built on Odoo's account types
   and follow whatever the chart of accounts contains. Edit them under Invoicing >
   Configuration > MIS Reporting.
7. Adds the **Statement Reports menu entries**. Their actions carry `active_id` in the
   context: without it the MIS widget fails with "Invalid ids list" on Odoo 19
   (OCA/mis-builder#809).

The statement styles set a text color wherever they set a background. A band with
only a background is unreadable in dark mode, where the theme turns the text light.

The Cash Flow Statement is the indirect method by account type (changes in current
assets and liabilities are operating, fixed and non-current assets investing,
non-current liabilities and equity financing). It always reconciles to the movement
on the bank and cash accounts; how meaningful the split is depends on accounts having
the right type.

### Using the reports

- Statements open on today's date; the Base date field above the table moves every
  column.
- Open Items and Aged Partner Balance need **Receivable** and/or **Payable Accounts
  Only** ticked ("Filter accounts" is required even though its hint says otherwise).
- An admin's first PDF on a new database opens Odoo's one-time "Configure your
  document layout" dialog.
- Known upstream bug: Trial Balance grouped by analytic account raises a `KeyError`
  (OCA/account-financial-reporting#1585).

### Banking

- **A statement file is matched to its journal by account number.** OFX/QFX files name
  the account, so the bank journal needs that number first (Invoicing > Configuration >
  Journals > Bank > Account Number); otherwise the import stops with "Could not find
  any bank account with number …". Importing the same file twice is refused.
- **CSV and XLSX need a column mapping** (Invoicing > Configuration > Statement Sheet
  Mappings), chosen in the import dialog or set as the journal's default. Set **Header
  lines skip count to 1** for a file whose first row is the header: CSV tolerates 0,
  XLSX then reads the header as a transaction ("time data 'Date' does not match
  format").
- **Reconcile N Items** appears on the journal card once it has statement lines that
  are not reconciled. It opens the statement lines on the left and the entry being
  built on the right: pick open invoices or bills under *Reconcile*, an account under
  *Manual operation*, or a reconciliation model button (Bank Fees, Internal
  Transfers), then **Reconcile**. Matching a line to an invoice marks the invoice
  paid.
- Bank feeds (`account_statement_import_online`) are not installed: its providers on
  19.0 are European (GoCardless, Ponto, Qonto) plus PayPal and Stripe; Plaid is an
  open pull request.

### Dark mode

Per user, stored on the server: the switch is in the user menu, and My Preferences
has "Device Dependent Dark Mode" to follow the browser instead.

### Changing the pins

1. Back up: `pg_dump -Fc odoo` from the CNPG primary.
2. Edit the SHA (and module names) in `OCA_ADDONS`. Never pin `reporting-engine`
   between `db1422a` and `d2682bc` (`report_xlsx` 19.0.1.0.3 broke XLSX export).
3. After the rollout, upgrade what changed, then check that every module is installed
   and every report still renders:

   ```sh
   kubectl exec deploy/odoo -c app -- odoo -d odoo -u account_financial_report,mis_builder --stop-after-init --no-http
   task odoo:check
   ```

To add a module, name it on its repository's line together with every OCA module it
depends on, add it to `MODULES` in `scripts/odoo-setup.py`, roll out, then
`task odoo:setup -- --install`. To remove one, uninstall it in Odoo **before** taking
it off the list.

Rehearse anything bigger than a pin bump on a copy of the database first; the
browser, not the API, is what finds the problems (every trap above passed its API
test).

## Agent access

AI agents and scripts use a dedicated internal user, `claude-agent` (same groups as
`admin`, plus Show Full Accounting Features), so what they do is attributed to it in
`create_uid`/`write_uid` and in the chatter. Its credentials are in
`agent-access.sops.yaml` next to this file, which is **not** applied to the cluster.

```sh
scripts/odoo-api.sh res.partner search_read '{"domain": [["customer_rank", ">", 0]], "fields": ["name"], "limit": 5}'
scripts/odoo-api.sh account.move create '{"vals_list": [{"move_type": "out_invoice", "partner_id": 7,
  "invoice_line_ids": [[0, 0, {"name": "Consulting", "quantity": 2, "price_unit": 150}]]}]}'   # -> [id], a draft
scripts/odoo-api.sh account.move action_post '{"ids": [42]}'
scripts/odoo-api.sh mis.report.instance compute '{"ids": [1]}'   # Balance Sheet as rows and columns
scripts/odoo-api.sh --doc account.move                            # its fields and callable methods
```

- This is Odoo 19's **JSON-2 API**: `POST /json/2/<model>/<method>` with
  `Authorization: bearer <key>`, arguments by name in a JSON body, `ids` for methods
  on records. One call is one transaction. Only public methods are callable. The
  older `/xmlrpc` and `/jsonrpc` endpoints still answer but log a deprecation warning
  on every call and are due to be removed.
- **Statements as data:** `mis.report.instance` / `compute` returns the three
  statements as a header and rows. The OCA ledgers expose no data method; for a
  trial balance use `account.move.line` / `formatted_read_group` grouped by
  `account_id`.
- **PDF and XLSX need a web session**, which takes the password, not the key:
  `/web/session/authenticate`, then `/report/pdf/…` (`scripts/odoo-setup.py` does this
  as `admin`).
- **Nothing stops a posted entry from being reset to draft** until a lock date is set.
  Community has the fields on the company (`fiscalyear_lock_date`, `hard_lock_date`,
  …) but no screen for them; the only closing tool in the menu is Invoicing >
  Accounting > Closing > Secure Entries (hashing). Set the dates over the API
  (`res.company` / `write`), or add OCA's `account_lock_date_update` for a wizard,
  before trusting an agent with real books.
- The key does not expire. To rotate: create a new key as `claude-agent`
  (Preferences > Account Security, or `res.users.apikeys` / `generate`), update the
  SOPS file, revoke the old one. To cut access at once, archive the user.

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
