#!/usr/bin/env python3
"""Module and accounting setup for the Odoo Community instance (kubernetes/apps/default/odoo).

Community ships no financial statements, no bank reconciliation screen, no
statement import and no dark mode. The OCA modules that the pod's init-addons
container unpacks supply them; this script installs them and builds the three
statements on top of MIS Builder. It talks to the running server as the admin
user, over the routes the web client uses.

  ODOO_PW=... odoo-setup.py <base_url> setup [--install] [--force]
  ODOO_PW=... odoo-setup.py <base_url> check [--out DIR] [--date YYYY-MM-DD]

setup is safe to re-run; it only adds what is missing:
  1. (--install) the modules in MODULES, with whatever they depend on.
  2. "Show Full Accounting Features" for the admin user. Without it Community
     hides Journal Entries, the Chart of Accounts and every report menu.
  3. Exactly one "Current Year Earnings" account, which the OCA ledgers require
     (see single_unaffected_earnings_account).
  4. Bank Feeds "Import (OCA)" on bank journals that have none, so their
     dashboard card offers the statement import.
  5. Date ranges (fiscal years, quarters, months) for the report forms.
  6. MIS Builder styles and three statement templates built on Odoo's account
     types, so they follow any chart of accounts: "Profit & Loss", "Balance
     Sheet" and "Cash Flow Statement" (indirect method), with one ready-to-open
     report of each.
  7. Menu entries under Invoicing > Reporting > Statement Reports that open
     those three reports directly.
  --force rewrites the styles and the three templates, discarding edits made to
  them in Odoo.

check fails if a module in MODULES is not installed, or if any report does not
come back as a PDF, XLSX and HTML file from the report routes. Run it after
bumping the Odoo image or an OCA pin.

Environment: ODOO_PW (required), ODOO_DB (default odoo), ODOO_LOGIN (default admin).
"""
import argparse
import calendar
import datetime
import http.cookiejar
import json
import os
import re
import sys
import tempfile
import urllib.parse
import urllib.request

MODULES = [
    # reporting
    "account_financial_report",  # GL, trial balance, open items, aged balance, journal ledger, tax report
    "mis_builder",               # report builder behind the three statements
    "partner_statement",         # customer/vendor statements
    "account_tax_balance",       # tax balances per tax
    # banking
    "account_reconcile_oca",                    # the bank reconciliation screen
    "account_statement_import_ofx",             # statement files: OFX / QFX
    "account_statement_import_sheet_file",      # ... CSV, through a column mapping
    "account_statement_import_sheet_file_xlsx",  # ... and XLSX
    # interface
    "web_dark_mode",             # Dark Mode switch in the user menu
]

PL_TYPES = ("income", "income_other", "expense", "expense_other", "expense_depreciation", "expense_direct_cost")
HEAD = "AccountingNone"  # a row with a label and no figures


def dom(*types):
    if len(types) == 1:
        return "[('account_type', '=', '%s')]" % types[0]
    return "[('account_type', 'in', (%s))]" % ", ".join("'%s'" % t for t in types)


# (name, label, expression, style, expand accounts)
# bal = debit - credit; p = movement in the period, i/e = balance at its start/end.
PL_KPIS = [
    ("revenue", "Revenue", "-balp" + dom("income"), "section", True),
    ("cost_of_revenue", "Cost of Revenue", "balp" + dom("expense_direct_cost"), "section", True),
    ("gross_profit", "Gross Profit", "revenue - cost_of_revenue", "total", False),
    ("operating_expenses", "Operating Expenses", "balp" + dom("expense"), "section", True),
    ("depreciation", "Depreciation", "balp" + dom("expense_depreciation"), "section", True),
    ("operating_income", "Operating Income", "gross_profit - operating_expenses - depreciation", "total", False),
    ("other_income", "Other Income", "-balp" + dom("income_other"), "section", True),
    ("other_expenses", "Other Expenses", "balp" + dom("expense_other"), "section", True),
    ("net_profit", "Net Profit", "operating_income + other_income - other_expenses", "header", False),
]

BS_KPIS = [
    ("h_assets", "ASSETS", HEAD, "header", False),
    ("cash", "Bank and Cash Accounts", "bale" + dom("asset_cash"), "line", True),
    ("receivables", "Receivables", "bale" + dom("asset_receivable"), "line", True),
    ("current_assets", "Current Assets", "bale" + dom("asset_current"), "line", True),
    ("prepayments", "Prepayments", "bale" + dom("asset_prepayments"), "line", True),
    ("total_current_assets", "Total Current Assets", "cash + receivables + current_assets + prepayments", "total", False),
    ("fixed_assets", "Fixed Assets", "bale" + dom("asset_fixed"), "line", True),
    ("noncurrent_assets", "Non-current Assets", "bale" + dom("asset_non_current"), "line", True),
    ("total_assets", "Total Assets", "total_current_assets + fixed_assets + noncurrent_assets", "total", False),
    ("h_liabilities", "LIABILITIES", HEAD, "header", False),
    ("payables", "Payables", "-bale" + dom("liability_payable"), "line", True),
    ("credit_cards", "Credit Cards", "-bale" + dom("liability_credit_card"), "line", True),
    ("current_liabilities", "Current Liabilities", "-bale" + dom("liability_current"), "line", True),
    ("total_current_liabilities", "Total Current Liabilities", "payables + credit_cards + current_liabilities", "total", False),
    ("noncurrent_liabilities", "Non-current Liabilities", "-bale" + dom("liability_non_current"), "line", True),
    ("total_liabilities", "Total Liabilities", "total_current_liabilities + noncurrent_liabilities", "total", False),
    ("h_equity", "EQUITY", HEAD, "header", False),
    ("equity", "Equity Accounts", "-bale" + dom("equity"), "line", True),
    # In `e` mode MIS Builder sums accounts that do not carry an initial balance
    # (profit and loss, and Odoo 19's equity_unaffected) from the start of the
    # fiscal year; `u` mode is everything on those accounts before that date.
    ("current_year_earnings", "Current Year Earnings", "-bale" + dom(*PL_TYPES), "line", False),
    ("current_year_allocated", "Current Year Allocated Earnings", "-bale" + dom("equity_unaffected"), "line", True),
    ("previous_years_earnings", "Previous Years Unallocated Earnings", "-balu" + dom(*PL_TYPES, "equity_unaffected"), "line", False),
    ("total_equity", "Total Equity", "equity + current_year_earnings + current_year_allocated + previous_years_earnings", "total", False),
    ("total_liabilities_equity", "TOTAL LIABILITIES AND EQUITY", "total_liabilities + total_equity", "header", False),
]

# Indirect method, classified by account type. Every account type other than
# cash appears exactly once, so the net change always equals the movement on
# the bank and cash accounts.
CF_KPIS = [
    ("h_operating", "OPERATING ACTIVITIES", HEAD, "header", False),
    ("net_profit", "Net Profit", "-balp" + dom(*PL_TYPES), "line", False),
    ("depreciation", "Depreciation", "balp" + dom("expense_depreciation"), "line", False),
    ("chg_receivables", "Change in Receivables", "-balp" + dom("asset_receivable"), "line", False),
    ("chg_current_assets", "Change in Other Current Assets", "-balp" + dom("asset_current"), "line", True),
    ("chg_prepayments", "Change in Prepayments", "-balp" + dom("asset_prepayments"), "line", False),
    ("chg_payables", "Change in Payables", "-balp" + dom("liability_payable"), "line", False),
    ("chg_credit_cards", "Change in Credit Cards", "-balp" + dom("liability_credit_card"), "line", False),
    ("chg_current_liabilities", "Change in Other Current Liabilities", "-balp" + dom("liability_current"), "line", True),
    ("cash_operating", "Net Cash from Operating Activities",
     "net_profit + depreciation + chg_receivables + chg_current_assets + chg_prepayments + chg_payables + chg_credit_cards + chg_current_liabilities",
     "total", False),
    ("h_investing", "INVESTING ACTIVITIES", HEAD, "header", False),
    ("fixed_assets", "Purchase and Sale of Fixed Assets",
     "-balp" + dom("asset_fixed") + " - balp" + dom("expense_depreciation"), "line", False),
    ("chg_noncurrent_assets", "Change in Non-current Assets", "-balp" + dom("asset_non_current"), "line", True),
    ("cash_investing", "Net Cash from Investing Activities", "fixed_assets + chg_noncurrent_assets", "total", False),
    ("h_financing", "FINANCING ACTIVITIES", HEAD, "header", False),
    ("chg_noncurrent_liabilities", "Change in Non-current Liabilities", "-balp" + dom("liability_non_current"), "line", True),
    ("chg_equity", "Equity Contributions and Distributions", "-balp" + dom("equity", "equity_unaffected"), "line", True),
    ("cash_financing", "Net Cash from Financing Activities", "chg_noncurrent_liabilities + chg_equity", "total", False),
    ("net_change", "NET CHANGE IN CASH", "cash_operating + cash_investing + cash_financing", "header", False),
    ("cash_begin", "Cash at Beginning of Period", "bali" + dom("asset_cash"), "line", False),
    ("cash_end", "Cash at End of Period", "bale" + dom("asset_cash"), "total", False),
]

STYLES = {
    # report default: two decimals, rows without any posting are left out
    "base": {"name": "Statements: default", "dp_inherit": False, "dp": 2, "hide_empty_inherit": False, "hide_empty": True},
    "section": {"name": "Statements: section", "font_weight_inherit": False, "font_weight": "bold"},
    "line": {"name": "Statements: line", "indent_level_inherit": False, "indent_level": 1},
    # No text color here: it has to follow the theme (web_dark_mode).
    "account": {"name": "Statements: account detail", "indent_level_inherit": False, "indent_level": 2,
                "font_size_inherit": False, "font_size": "small", "color_inherit": True, "color": False},
    # A band always carries its own text color, or dark mode puts light text on it.
    "total": {"name": "Statements: total", "font_weight_inherit": False, "font_weight": "bold",
              "background_color_inherit": False, "background_color": "#F1F3F4",
              "color_inherit": False, "color": "#1F2328",
              "hide_empty_inherit": False, "hide_empty": False},
    "header": {"name": "Statements: heading", "font_weight_inherit": False, "font_weight": "bold",
               "background_color_inherit": False, "background_color": "#DADCE0",
               "color_inherit": False, "color": "#1F2328",
               "hide_empty_inherit": False, "hide_empty": False},
}

THIS_AND_LAST_YEAR = [{"name": "This Year", "type": "y", "offset": 0}, {"name": "Last Year", "type": "y", "offset": -1}]
# (template and report name, rows, columns, comparison column, menu sequence)
STATEMENTS = [
    ("Balance Sheet", BS_KPIS,
     [{"name": "As of", "type": "d", "offset": 0}, {"name": "End of Last Year", "type": "y", "offset": -1}], None, 10),
    ("Profit & Loss", PL_KPIS, THIS_AND_LAST_YEAR, ("Change", "Last Year", "This Year"), 20),
    ("Cash Flow Statement", CF_KPIS, THIS_AND_LAST_YEAR, None, 30),
]


class Odoo:
    """Browser-style session. (/jsonrpc and /xmlrpc are deprecated from Odoo 19 on.)"""

    def __init__(self, url, db, login, password):
        self.url = url.rstrip("/")
        self.http = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
        session = self._post("/web/session/authenticate", {"db": db, "login": login, "password": password})
        self.uid = session.get("uid")
        if not self.uid:
            raise SystemExit("login rejected")
        self.context = session.get("user_context", {})
        self.version = session.get("server_version")

    def _post(self, path, params):
        body = json.dumps({"jsonrpc": "2.0", "method": "call", "id": 1, "params": params}).encode()
        req = urllib.request.Request(self.url + path, body, {"Content-Type": "application/json"})
        with self.http.open(req, timeout=1800) as resp:
            out = json.loads(resp.read().decode())
        if out.get("error"):
            data = out["error"].get("data", {})
            raise RuntimeError("%s: %s" % (data.get("name"), data.get("message") or out["error"]))
        return out.get("result")

    def __call__(self, model, method, *args, **kwargs):
        kwargs.setdefault("context", self.context)
        return self._post("/web/dataset/call_kw/%s/%s" % (model, method),
                          {"model": model, "method": method, "args": list(args), "kwargs": kwargs})

    def ref(self, xmlid):
        module, name = xmlid.split(".")
        rows = self("ir.model.data", "search_read", [("module", "=", module), ("name", "=", name)], fields=["res_id"])
        if not rows:
            raise SystemExit("missing record %s" % xmlid)
        return rows[0]["res_id"]

    def get_or_create(self, model, domain, vals, update=False):
        ids = self(model, "search", domain, limit=1)
        if ids:
            if update:
                self(model, "write", ids, vals)
            return ids[0], False
        return self(model, "create", vals), True


# --- setup -------------------------------------------------------------------

def install(o):
    o("ir.module.module", "update_list")
    rows = o("ir.module.module", "search_read", [("name", "in", MODULES)], fields=["name", "state"])
    missing = [m for m in MODULES if m not in {r["name"] for r in rows}]
    if missing:
        raise SystemExit("not on the addons path: %s" % ", ".join(missing))
    print("modules:", ", ".join("%s=%s" % (r["name"], r["state"]) for r in rows))
    todo = [r["id"] for r in rows if r["state"] != "installed"]
    if todo:
        o("ir.module.module", "button_immediate_install", todo)
        rows = o("ir.module.module", "search_read", [("name", "in", MODULES)], fields=["name", "state"])
        bad = [r["name"] for r in rows if r["state"] != "installed"]
        if bad:
            raise SystemExit("install did not complete for: %s" % ", ".join(bad))
        print("installed:", ", ".join(r["name"] for r in rows))


def grant_accounting_features(o):
    gid = o.ref("account.group_account_user")
    user = o("res.users", "read", [o.uid], fields=["login", "group_ids"])[0]
    if gid in user["group_ids"]:
        print("%s already has Show Full Accounting Features" % user["login"])
        return
    o("res.users", "write", [o.uid], {"group_ids": [(4, gid)]})
    print("granted Show Full Accounting Features to", user["login"])


def single_unaffected_earnings_account(o):
    """Leave exactly one account of type "Current Year Earnings".

    Odoo 19's generic chart ships two (999998 Accumulated Retained Earnings and
    999999 Profit or Loss Appropriation). The OCA General Ledger and Trial
    Balance forms show only "can be computed only if selected company have only
    one unaffected earnings account" in that case. Odoo itself uses the first
    one by code, so that one is kept; the others become plain equity accounts,
    and only while they have no journal items.
    """
    rows = o("account.account", "search_read", [("account_type", "=", "equity_unaffected")],
             fields=["code", "name"], order="code")
    if len(rows) <= 1:
        print("unaffected earnings account:", rows[0]["code"] if rows else "none yet")
        return
    keep, extra = rows[0], rows[1:]
    for acc in extra:
        used = o("account.move.line", "search_count", [("account_id", "=", acc["id"])])
        if used:
            raise SystemExit("account %s %s has %d journal items; decide its type by hand"
                             % (acc["code"], acc["name"], used))
        o("account.account", "write", [acc["id"]], {"account_type": "equity"})
        print("account %s %s: Current Year Earnings -> Equity" % (acc["code"], acc["name"]))
    print("unaffected earnings account:", keep["code"], keep["name"])


def enable_statement_import(o):
    """Offer the statement import on bank journals.

    A journal's dashboard card shows "Import (OCA)" only when its Bank Feeds
    setting says so; a new journal has "Undefined Yet" and shows "Bank Setup".
    """
    field = o("account.journal", "fields_get", ["bank_statements_source"], attributes=["selection"])
    choices = [value for value, _label in field.get("bank_statements_source", {}).get("selection", [])]
    if "file_import_oca" not in choices:
        print("statement import module not installed; bank journals left alone")
        return
    ids = o("account.journal", "search", [("type", "=", "bank"), ("bank_statements_source", "=", "undefined")])
    if ids:
        o("account.journal", "write", ids, {"bank_statements_source": "file_import_oca"})
    print("bank journals switched to Import (OCA):", len(ids))


def build_date_ranges(o):
    """Fiscal year, quarter and month ranges for the report forms' period picker.

    They start with the previous fiscal year, and the date_range module's daily
    job keeps adding them up to a year ahead.
    """
    company_id = o("res.users", "read", [o.uid], fields=["company_id"])[0]["company_id"][0]
    company = o("res.company", "read", [company_id], fields=["fiscalyear_last_day", "fiscalyear_last_month"])[0]
    month, day = int(company["fiscalyear_last_month"]), company["fiscalyear_last_day"]

    def fy_end(year):
        return datetime.date(year, month, min(day, calendar.monthrange(year, month)[1]))

    today = datetime.date.today()
    end = fy_end(today.year) if fy_end(today.year) >= today else fy_end(today.year + 1)
    start = fy_end(end.year - 2) + datetime.timedelta(days=1)  # first day of the previous fiscal year
    types = [  # name, unit (dateutil rrule: 0 years, 1 months), length, range name
        ("Fiscal Year", "0", 1, "'FY %s' % date_end.strftime('%Y')"),
        ("Quarter", "1", 3, "'%s - %s' % (date_start.strftime('%b'), date_end.strftime('%b %Y'))"),
        ("Month", "1", 1, "date_start.strftime('%b %Y')"),
    ]
    for name, unit, length, expr in types:
        _, created = o.get_or_create("date.range.type", [("name", "=", name)], {
            "name": name, "unit_of_time": unit, "duration_count": length, "name_expr": expr,
            "autogeneration_date_start": start.isoformat(), "autogeneration_count": 1, "autogeneration_unit": "0"})
        print("date range type %r %s" % (name, "created" if created else "exists"))
    o("date.range.type", "autogenerate_ranges")
    print("date ranges:", o("date.range", "search_count", []))


def build_template(o, name, kpis, styles, force):
    ids = o("mis.report", "search", [("name", "=", name)], limit=1)
    if ids and not force:
        print("template %r exists, left alone" % name)
        return ids[0]
    if ids:
        report_id = ids[0]
        o("mis.report.kpi", "unlink", o("mis.report.kpi", "search", [("report_id", "=", report_id)]))
        o("mis.report", "write", [report_id], {"style_id": styles["base"]})
    else:
        report_id = o("mis.report", "create", {"name": name, "style_id": styles["base"]})
    for seq, (kname, label, expr, style, expand) in enumerate(kpis, start=1):
        o("mis.report.kpi", "create", {
            "report_id": report_id, "name": kname, "description": label, "expression": expr,
            "sequence": seq * 10, "type": "num", "compare_method": "pct",
            # balances at a date do not add up across columns; movements do
            "accumulation_method": "none" if name == "Balance Sheet" else "sum",
            "style_id": styles[style], "auto_expand_accounts": expand,
            "auto_expand_accounts_style_id": styles["account"] if expand else False,
        })
    print("template %r written with %d rows" % (name, len(kpis)))
    return report_id


def build_instance(o, name, report_id, periods, compare=None):
    ids = o("mis.report.instance", "search", [("name", "=", name), ("temporary", "=", False)], limit=1)
    if ids:
        print("report %r exists, left alone" % name)
        return ids[0]
    inst = o("mis.report.instance", "create", {
        "name": name, "report_id": report_id, "target_move": "posted",
        "display_columns_description": True, "widget_show_pivot_date": True,
        # columns move with the report's base date (today unless changed on screen)
        "period_ids": [(0, 0, dict(p, mode="relative", source="actuals", duration=1, sequence=(i + 1) * 10))
                       for i, p in enumerate(periods)],
    })
    if compare:
        rows = o("mis.report.instance.period", "search_read", [("report_instance_id", "=", inst)], fields=["name"])
        by_name = {r["name"]: r["id"] for r in rows}
        o("mis.report.instance.period", "create", {
            "report_instance_id": inst, "name": compare[0], "mode": "none", "source": "cmpcol",
            "source_cmpcol_from_id": by_name[compare[1]], "source_cmpcol_to_id": by_name[compare[2]], "sequence": 90,
        })
    print("report %r created" % name)
    return inst


def build_menu(o, label, instance_id, sequence):
    view_id = o.ref("mis_builder.mis_report_instance_result_view_form")
    parent = o.ref("account.account_reports_legal_statements_menu")
    # active_id in the context is required: on Odoo 19 the MIS report widget only
    # finds its report there (OCA/mis-builder#809), and a plain res_id action
    # fails with "Invalid ids list". Harmless once that fix is merged.
    context = "{'active_model': 'mis.report.instance', 'active_id': %d, 'active_ids': [%d]}" % (instance_id, instance_id)
    action, _ = o.get_or_create(
        "ir.actions.act_window",
        [("res_model", "=", "mis.report.instance"), ("res_id", "=", instance_id), ("view_id", "=", view_id)],
        {"name": label, "res_model": "mis.report.instance", "res_id": instance_id, "view_mode": "form",
         "view_id": view_id, "target": "current", "context": context}, update=True)
    _, created = o.get_or_create(
        "ir.ui.menu", [("parent_id", "=", parent), ("name", "=", label)],
        {"name": label, "parent_id": parent, "sequence": sequence, "action": "ir.actions.act_window,%d" % action})
    print("menu Statement Reports > %s %s" % (label, "created" if created else "exists"))


def setup(o, args):
    if args.install:
        install(o)
    grant_accounting_features(o)
    single_unaffected_earnings_account(o)
    enable_statement_import(o)
    build_date_ranges(o)
    styles = {key: o.get_or_create("mis.report.style", [("name", "=", vals["name"])], vals, update=args.force)[0]
              for key, vals in STYLES.items()}
    for name, kpis, periods, compare, sequence in STATEMENTS:
        template = build_template(o, name, kpis, styles, args.force)
        build_menu(o, name, build_instance(o, name, template, periods, compare), sequence)


# --- check -------------------------------------------------------------------

SIGNATURE = {"pdf": b"%PDF", "xlsx": b"PK\x03\x04", "html": b"<"}


def fetch(o, results, out_dir, name, action, kind):
    """Download one rendering from the URL the web client would build for it."""
    url = "%s/report/%s/%s" % (o.url, kind, action["report_name"])
    context = dict(action.get("context") or {})
    if action.get("data"):
        url += "?options=%s&context=%s" % (urllib.parse.quote(json.dumps(action["data"])),
                                           urllib.parse.quote(json.dumps(context)))
    elif context.get("active_ids"):
        url += "/" + ",".join(str(i) for i in context["active_ids"])
    row = {"report": name, "kind": kind}
    try:
        resp = o.http.open(url, timeout=600)
        body = resp.read()
        row.update(status=resp.status, bytes=len(body))
        row["ok"] = resp.status == 200 and body.lstrip()[:4].startswith(SIGNATURE[kind]) and len(body) > 800
        path = os.path.join(out_dir, "%s.%s" % (re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_"), kind))
        with open(path, "wb") as fh:
            fh.write(body)
    except Exception as exc:  # noqa: BLE001 - report every failure, keep going
        row.update(ok=False, error=str(exc)[:300])
    results.append(row)


def check(o, args):
    rows = o("ir.module.module", "search_read", [("name", "in", MODULES)], fields=["name", "state"])
    state = {r["name"]: r["state"] for r in rows}
    not_installed = ["%s (%s)" % (m, state.get(m, "not on the addons path")) for m in MODULES if state.get(m) != "installed"]
    print("%d of %d modules installed" % (len(MODULES) - len(not_installed), len(MODULES)))
    as_of = datetime.date.fromisoformat(args.date) if args.date else datetime.date.today()
    first, last = as_of.replace(month=1, day=1).isoformat(), as_of.replace(month=12, day=31).isoformat()
    out_dir = args.out or tempfile.mkdtemp(prefix="odoo-check-")
    os.makedirs(out_dir, exist_ok=True)
    # An admin's first print on a new database opens the "configure your document
    # layout" dialog instead of the report; this is how the client skips it after.
    ctx = dict(o.context, discard_logo_check=True)
    results = []

    def wizard(name, model, vals):
        wid = o(model, "create", vals, context=ctx)
        for kind in ("pdf", "xlsx", "html"):
            # the form's View button opens the same report as the PDF one, as HTML
            button = "button_export_xlsx" if kind == "xlsx" else "button_export_pdf"
            fetch(o, results, out_dir, name, o(model, button, [wid], context=ctx), kind)

    # In the forms, Open Items and Aged Partner Balance fill "Filter accounts"
    # (required) when Receivable / Payable accounts only is ticked.
    partner_accounts = o("account.account", "search", [
        ("reconcile", "=", True), ("account_type", "in", ["asset_receivable", "liability_payable"])])
    year = {"date_from": first, "date_to": last}
    wizard("Trial Balance", "trial.balance.report.wizard", year)
    wizard("General Ledger", "general.ledger.report.wizard", year)
    wizard("Journal Ledger", "journal.ledger.report.wizard",
           dict(year, journal_ids=[(6, 0, o("account.journal", "search", []))]))
    wizard("Open Items", "open.items.report.wizard",
           {"date_at": as_of.isoformat(), "account_ids": [(6, 0, partner_accounts)]})
    wizard("Aged Partner Balance", "aged.partner.balance.report.wizard",
           {"date_at": as_of.isoformat(), "show_move_line_details": True, "account_ids": [(6, 0, partner_accounts)]})
    wizard("Tax Report", "vat.report.wizard", dict(year, based_on="taxgroups", tax_detail=True))

    instances = o("mis.report.instance", "search_read", [("temporary", "=", False)], fields=["name"])
    for inst in instances:
        active = {"active_model": "mis.report.instance", "active_id": inst["id"], "active_ids": [inst["id"]]}
        for kind, method in (("pdf", "print_pdf"), ("xlsx", "export_xls")):
            action = o("mis.report.instance", method, [inst["id"]], context=dict(ctx, **active))
            action["context"] = dict(action.get("context") or {}, **active)
            fetch(o, results, out_dir, inst["name"], action, kind)
    wanted = {name for name, *_ in STATEMENTS}
    for name in sorted(wanted - {i["name"] for i in instances}):
        results.append({"report": name, "kind": "-", "ok": False, "error": "no such MIS report; run setup"})

    for row in results:
        print("%-4s %-22s %-4s %7s bytes  %s" % ("ok" if row["ok"] else "FAIL", row["report"], row["kind"],
                                                 row.get("bytes", "-"), row.get("error", "")))
    bad = sum(1 for row in results if not row["ok"])
    print("%d of %d renderings ok; files in %s" % (len(results) - bad, len(results), out_dir))
    if not_installed:
        print("not installed: " + ", ".join(not_installed))
    if bad or not_installed:
        raise SystemExit(1)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("base_url", help="for example https://odoo.example.com")
    sub = parser.add_subparsers(dest="command", required=True)
    p_setup = sub.add_parser("setup", help="install the modules and configure the reports")
    p_setup.add_argument("--install", action="store_true", help="update the Apps list and install the modules first")
    p_setup.add_argument("--force", action="store_true", help="rewrite the statement styles and templates")
    p_check = sub.add_parser("check", help="verify the modules are installed and every report renders")
    p_check.add_argument("--out", help="directory for the downloaded files (default: a new temporary one)")
    p_check.add_argument("--date", help="as-of date, YYYY-MM-DD (default: today)")
    args = parser.parse_args()
    if not os.environ.get("ODOO_PW"):
        parser.error("set ODOO_PW to the admin password")
    o = Odoo(args.base_url, os.environ.get("ODOO_DB", "odoo"), os.environ.get("ODOO_LOGIN", "admin"), os.environ["ODOO_PW"])
    print("connected to %s as uid %s (Odoo %s)" % (o.url, o.uid, o.version))
    {"setup": setup, "check": check}[args.command](o, args)


if __name__ == "__main__":
    sys.dont_write_bytecode = True
    main()
