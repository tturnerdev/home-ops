#!/usr/bin/env python3
"""Long-term keeps for the CloudNativePG base backups in the object store.

Run by the pg-backup-retention CronJob in the Barman Cloud plugin's sidecar
image, which ships the barman-cloud CLIs called here; README.md in this
folder has the whole picture. Each ObjectStore deletes the backups that fall
out of its retentionPolicy (30 days), except those with a barman "keep"
annotation. This script decides which backups carry one, from policy.json:

- grandfather-father-son: the earliest valid backup of each of the newest N
  weeks, months and years (calendar periods in the policy's time zone,
  counted back from the current one), kept as "standalone";
- pins: named backups kept as "standalone" or "full", optionally through a
  local date ("until");
- the strongest keep wins (full > standalone > none), and keeps that the
  policy does not ask for are released: git is the source of truth, so a
  keep made by hand is released at the next run unless policy.json pins it.

A backup is valid when its status is DONE and it lies on the live timeline
history: on the newest timeline, or on an older one that it ended no later
than that timeline's switch point in the newest NNNNNNNN.history file. The
backups a stranded standby made in November 2026 fail that test.

Safety rails: a server is left untouched, and an alert sent, when its backup
list cannot be read or is empty, a history file or keep status cannot be
read, the history file of the highest backup timeline is missing, no backup
is valid, or more than MAX_RELEASES_PER_RUN keeps would be released. The
newest valid backup is never released, and new keeps are set before old ones
are released. --dry-run prints the plan and changes nothing; --as-of DATE
(dry run only) plans as if today were DATE. Any error ends in an ntfy alert
(NTFY_URL) and exit code 1. Stdlib only, plus the barman-cloud CLIs.
"""

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import traceback
import urllib.request
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

FULL, STANDALONE, NOKEEP = "full", "standalone", "nokeep"
STRENGTH = {NOKEEP: 0, STANDALONE: 1, FULL: 2}
BACKUP_ID = re.compile(r"\d{8}T\d{6}")
LSN = re.compile(r"([0-9A-Fa-f]{1,8})/([0-9A-Fa-f]{1,8})")
PERIODS = ("weekly", "monthly", "yearly")


def log(*parts):
    print(*parts, flush=True)


# --- Catalog, LSNs and timeline history ---------------------------------------

@dataclass
class Backup:
    backup_id: str
    status: str
    timeline: int | None
    begin_time: datetime  # UTC
    end_lsn: int | None
    end_xlog: str


def parse_lsn(text):
    """'198/6A0360E0' -> 64-bit integer."""
    match = LSN.fullmatch(text.strip())
    if not match:
        raise ValueError(f"not an LSN: {text!r}")
    return (int(match.group(1), 16) << 32) | int(match.group(2), 16)


def format_lsn(value):
    return f"{value >> 32:X}/{value & 0xFFFFFFFF:X}"


def wal_timeline(wal):
    if isinstance(wal, str) and re.fullmatch(r"[0-9A-Fa-f]{24}", wal):
        return int(wal[:8], 16)
    return None


def backup_time(row):
    """The backup's begin time in UTC: begin_time_iso, else the ctime()
    begin_time (written in the sidecar's zone, UTC), else the backup ID."""
    iso = row.get("begin_time_iso")
    if iso:
        parsed = datetime.fromisoformat(iso)
        return (parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)).astimezone(timezone.utc)
    text = row.get("begin_time")
    if text:
        return datetime.strptime(" ".join(text.split()), "%a %b %d %H:%M:%S %Y").replace(tzinfo=timezone.utc)
    return datetime.strptime(row["backup_id"], "%Y%m%dT%H%M%S").replace(tzinfo=timezone.utc)


def parse_catalog(text):
    """barman-cloud-backup-list --format json output ({"backups_list": [...]},
    or a bare list) -> [Backup]."""
    data = json.loads(text)
    rows = data.get("backups_list") if isinstance(data, dict) else data
    if not isinstance(rows, list):
        raise ValueError("no backups_list array")
    backups = []
    for row in rows:
        backup_id = row.get("backup_id")
        if not isinstance(backup_id, str) or not BACKUP_ID.fullmatch(backup_id):
            raise ValueError(f"bad backup_id {backup_id!r}")
        timeline = row.get("timeline")
        if not isinstance(timeline, int) or isinstance(timeline, bool):
            timeline = wal_timeline(row.get("begin_wal"))
        end_xlog = row.get("end_xlog") or ""
        try:
            end_lsn = parse_lsn(end_xlog) if end_xlog else None
        except ValueError:
            end_lsn = None  # cannot be validated: classify() marks it invalid
        backups.append(Backup(backup_id, str(row.get("status") or ""), timeline, backup_time(row),
                              end_lsn, end_xlog))
    return sorted(backups, key=lambda b: b.backup_id)


def parse_history(text):
    """A PostgreSQL NNNNNNNN.history file -> {timeline: LSN where it ended},
    one entry per ancestor of timeline NNNNNNNN. Lines read
    'parentTLI<TAB>switchpoint<TAB>reason'; '#' starts a comment."""
    switchpoints = {}
    for number, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        fields = line.split()
        if len(fields) < 2 or not fields[0].isdigit():
            raise ValueError(f"history line {number} is not 'timeline switchpoint reason': {raw!r}")
        switchpoints[int(fields[0])] = parse_lsn(fields[1])
    return switchpoints


def spans(numbers):
    """[6, 7, 8, 10] -> '6-8, 10'."""
    out, numbers = [], sorted(numbers)
    for number in numbers:
        if out and number == out[-1][1] + 1:
            out[-1][1] = number
        else:
            out.append([number, number])
    return ", ".join(str(a) if a == b else f"{a}-{b}" for a, b in out)


def classify(backups, latest_timeline, history):
    """{backup_id: (valid, reason)}."""
    verdicts = {}
    for backup in backups:
        tl = backup.timeline
        if backup.status != "DONE":
            verdicts[backup.backup_id] = (False, f"status {backup.status or 'unknown'}")
        elif tl is None:
            verdicts[backup.backup_id] = (False, "its timeline is unknown")
        elif tl == latest_timeline:
            verdicts[backup.backup_id] = (True, f"on the newest timeline, {tl}")
        elif tl not in history:
            verdicts[backup.backup_id] = (False, f"timeline {tl} is not in timeline {latest_timeline}'s history")
        elif backup.end_lsn is None:
            verdicts[backup.backup_id] = (False, f"its end LSN {backup.end_xlog!r} is unreadable")
        elif backup.end_lsn <= history[tl]:
            verdicts[backup.backup_id] = (True, f"ends at {backup.end_xlog}, before timeline {tl}"
                                                f" ended at {format_lsn(history[tl])}")
        else:
            verdicts[backup.backup_id] = (False, f"ends at {backup.end_xlog}, after timeline {tl} ended at"
                                                 f" {format_lsn(history[tl])}: not on the live history")
    return verdicts


# --- What to keep -------------------------------------------------------------

def period_keys(today, weekly, monthly, yearly):
    """The newest N ISO weeks, months and years, counted back from the period
    that contains `today`, inclusive."""
    monday = today - timedelta(days=today.weekday())
    weeks = [tuple((monday - timedelta(weeks=i)).isocalendar())[:2] for i in range(weekly)]
    months, year, month = [], today.year, today.month
    for _ in range(monthly):
        months.append((year, month))
        year, month = (year - 1, 12) if month == 1 else (year, month - 1)
    years = [today.year - i for i in range(yearly)]
    return {"weekly": weeks, "monthly": months, "yearly": years}


def _period_of(kind, day):
    if kind == "weekly":
        return tuple(day.isocalendar())[:2]
    if kind == "monthly":
        return (day.year, day.month)
    return day.year


def _period_name(kind, key):
    if kind == "weekly":
        return f"{key[0]}-W{key[1]:02d}"
    if kind == "monthly":
        return f"{key[0]}-{key[1]:02d}"
    return str(key)


def gfs_picks(valid, tz, today, weekly, monthly, yearly):
    """{backup_id: ["monthly 2026-12", ...]}: the earliest valid backup of
    each wanted period, bucketed by its begin time in `tz`."""
    wanted = period_keys(today, weekly, monthly, yearly)
    picks = {}
    for kind in PERIODS:
        keys, earliest = set(wanted[kind]), {}
        for backup in valid:
            key = _period_of(kind, backup.begin_time.astimezone(tz).date())
            if key in keys and (key not in earliest or backup.begin_time < earliest[key].begin_time):
                earliest[key] = backup
        for key in sorted(earliest):
            picks.setdefault(earliest[key].backup_id, []).append(f"{kind} {_period_name(kind, key)}")
    return picks


def pins_in_effect(pins, server, today):
    """({backup_id: [(target, why), ...]}, [expired pins]) for one server. A
    pin applies through its `until` date, inclusive."""
    active, expired = {}, []
    for pin in pins:
        if pin["server"] != server:
            continue
        until = pin.get("until")
        if until and today > date.fromisoformat(until):
            expired.append(pin)
            continue
        why = f"pin {pin['target']}" + (f" through {until}" if until else "")
        active.setdefault(pin["backup_id"], []).append((pin["target"], why))
    return active, expired


def desired_keeps(backups, picks, pins):
    """{backup_id: (target, [why])}: the strongest of what GFS and the pins ask for."""
    desired = {}
    for backup in backups:
        target, why = NOKEEP, []
        for reason in picks.get(backup.backup_id, []):
            target = max(target, STANDALONE, key=STRENGTH.get)
            why.append(reason)
        for pin_target, reason in pins.get(backup.backup_id, []):
            target = max(target, pin_target, key=STRENGTH.get)
            why.append(reason)
        desired[backup.backup_id] = (target, why)
    return desired


@dataclass
class Plan:
    sets: list = field(default_factory=list)      # (backup_id, target, current, why)
    releases: list = field(default_factory=list)  # (backup_id, current)
    held: list = field(default_factory=list)      # notes on keeps left alone
    errors: list = field(default_factory=list)


def make_plan(backups, current, desired, newest_valid):
    plan = Plan()
    for backup in backups:
        bid = backup.backup_id
        want, why = desired[bid]
        have = current[bid]
        if want != NOKEEP and want != have:
            if backup.status != "DONE":
                plan.errors.append(f"{bid}: the policy keeps it ({', '.join(why)}), but its status is"
                                   f" {backup.status} and barman only keeps DONE backups")
            else:
                plan.sets.append((bid, want, have, why))
        elif want == NOKEEP and have != NOKEEP:
            if bid == newest_valid:
                plan.held.append(f"{bid}: its {have} keep stays: it is the newest valid backup,"
                                 " which is never released")
            else:
                plan.releases.append((bid, have))
    return plan


# --- barman-cloud CLIs --------------------------------------------------------

class BarmanError(Exception):
    pass


class Barman:
    """Runs the barman-cloud CLIs of the sidecar image. In a dry run it
    refuses to change a keep."""

    TIMEOUT = 600

    def __init__(self, endpoint, destination, dry_run, workdir, runner=subprocess.run):
        self.endpoint, self.destination = endpoint, destination
        self.dry_run, self.workdir, self.runner = dry_run, workdir, runner

    def _run(self, tool, *args):
        argv = [tool, "--endpoint-url", self.endpoint, *args]
        try:
            return self.runner(argv, capture_output=True, text=True, timeout=self.TIMEOUT, check=False)
        except FileNotFoundError:
            raise BarmanError(f"{tool} not found: run this in the Barman Cloud plugin's sidecar image") from None
        except subprocess.TimeoutExpired:
            raise BarmanError(f"{tool} timed out after {self.TIMEOUT} s") from None

    @staticmethod
    def _failed(what, proc):
        lines = (proc.stderr or proc.stdout or "").strip().splitlines()
        return BarmanError(f"{what} exited {proc.returncode}: {lines[-1] if lines else 'no output'}")

    def list_backups(self, server):
        proc = self._run("barman-cloud-backup-list", "--format", "json", self.destination, server)
        if proc.returncode != 0:
            raise self._failed("barman-cloud-backup-list", proc)
        try:
            return parse_catalog(proc.stdout)
        except (ValueError, KeyError, TypeError, AttributeError) as err:
            raise BarmanError(f"barman-cloud-backup-list printed something unreadable: {err}") from None

    def read_history(self, server, timeline):
        """The text of NNNNNNNN.history, or None when the archive has no such file."""
        name = f"{timeline:08X}.history"
        dest = os.path.join(self.workdir, f"{server}-{name}")
        proc = self._run("barman-cloud-wal-restore", self.destination, server, name, dest)
        if proc.returncode == 0:
            with open(dest, encoding="utf-8", errors="replace") as handle:
                return handle.read()
        # Exit code 1 (OperationErrorExit) with this message is barman's "not in
        # the archive"; anything else (2 network, 3 usage, 4 other) is a failure
        if proc.returncode == 1 and "does not exist" in (proc.stderr or ""):
            return None
        raise self._failed(f"barman-cloud-wal-restore {name}", proc)

    def keep_status(self, server, backup_id):
        proc = self._run("barman-cloud-backup-keep", "--status", self.destination, server, backup_id)
        if proc.returncode != 0:
            raise self._failed(f"barman-cloud-backup-keep --status {backup_id}", proc)
        match = re.search(r"^Keep: (\S+)\s*$", proc.stdout or "", re.MULTILINE)
        if not match or match.group(1) not in STRENGTH:
            raise BarmanError(f"unexpected keep status for {backup_id}: {(proc.stdout or '').strip()!r}")
        return match.group(1)

    def set_keep(self, server, backup_id, target):
        # Writes base/<id>/annotations/keep, replacing any earlier target:
        # going from full to standalone needs no --release first
        self._change(f"--target {target}", ["--target", target], server, backup_id)

    def release(self, server, backup_id):
        self._change("--release", ["--release"], server, backup_id)

    def _change(self, what, flags, server, backup_id):
        if self.dry_run:
            raise BarmanError(f"dry run: refusing to run barman-cloud-backup-keep {what}")
        proc = self._run("barman-cloud-backup-keep", *flags, self.destination, server, backup_id)
        if proc.returncode != 0:
            raise self._failed(f"barman-cloud-backup-keep {what} {backup_id}", proc)


def find_latest_timeline(barman, server, highest):
    """Probe the archive's history files upward from the highest timeline that
    holds a backup until one is missing, as PostgreSQL itself finds the newest
    timeline. Returns (newest timeline, its history, the file read or None)."""
    latest, history, source = highest, {}, None
    timeline = max(highest, 2)  # timeline 1 has no history file
    for _ in range(1000):
        text = barman.read_history(server, timeline)
        if text is None:
            break
        latest, history, source = timeline, parse_history(text), f"{timeline:08X}.history"
        timeline += 1
    else:
        raise BarmanError("more than 1000 history files: giving up")
    if highest >= 2 and source is None:
        raise BarmanError(f"{highest:08X}.history is missing although backups exist on timeline {highest}")
    return latest, history, source


# --- One server -----------------------------------------------------------------

@dataclass
class ServerResult:
    server: str
    errors: list = field(default_factory=list)
    aborted: bool = False
    set_count: int = 0
    released: int = 0
    planned: str = ""


def run_server(server, settings, pins, barman, tz, today, max_releases, dry_run):
    result = ServerResult(server)
    log(f"\n== {server} (weekly {settings['weekly']}, monthly {settings['monthly']},"
        f" yearly {settings['yearly']})")

    def abort(message):
        result.errors.append(message)
        result.aborted = True
        log(f"ABORTED {server}: {message}. Nothing was changed for this server.")
        return result

    try:
        backups = barman.list_backups(server)
    except BarmanError as err:
        return abort(f"could not list the backups: {err}")
    if not backups:
        return abort("the backup list is empty")
    timelines = [b.timeline for b in backups if b.timeline]
    if not timelines:
        return abort("no backup has a known timeline")
    try:
        latest, history, source = find_latest_timeline(barman, server, max(timelines))
    except (BarmanError, ValueError) as err:
        return abort(f"could not read the timeline history: {err}")

    verdicts = classify(backups, latest, history)
    valid = [b for b in backups if verdicts[b.backup_id][0]]
    log(f"{len(backups)} backups; newest timeline {latest}"
        + (f" ({source} lists timelines {spans(history)})" if source else " (no history file)")
        + f"; {len(valid)} valid, {len(backups) - len(valid)} not")
    if not valid:
        return abort("no backup is valid")

    picks = gfs_picks(valid, tz, today, settings["weekly"], settings["monthly"], settings["yearly"])
    pinned, expired = pins_in_effect(pins, server, today)
    for pin in expired:
        log(f"pin expired on {pin['until']}: {pin['backup_id']} {pin['target']}")
    known = {b.backup_id for b in backups}
    for bid in sorted(set(pinned) - known):
        result.errors.append(f"pinned backup {bid} is not in the bucket")
    desired = desired_keeps(backups, picks, pinned)

    current = {}
    for backup in backups:
        try:
            current[backup.backup_id] = barman.keep_status(server, backup.backup_id)
        except BarmanError as err:
            return abort(f"could not read a keep status: {err}")

    newest_valid = max(valid, key=lambda b: (b.begin_time, b.backup_id)).backup_id
    plan = make_plan(backups, current, desired, newest_valid)
    result.errors.extend(plan.errors)

    for backup in backups:
        ok, reason = verdicts[backup.backup_id]
        want, why = desired[backup.backup_id]
        local = backup.begin_time.astimezone(tz)
        notes = ([] if ok else [reason]) + ([", ".join(why)] if why else [])
        log(f"  {backup.backup_id}  {local:%Y-%m-%d %H:%M %Z}  TL{backup.timeline}  "
            f"{'valid  ' if ok else 'INVALID'}  keep {current[backup.backup_id]:<10} -> {want:<10}  "
            f"{' | '.join(notes)}".rstrip())
    for note in plan.held:
        log(f"  note: {note}")
    for error in plan.errors:
        log(f"  error: {error}")

    result.planned = f"{len(plan.sets)} to set, {len(plan.releases)} to release"
    log(f"plan: {result.planned}")
    for bid, target, have, why in plan.sets:
        log(f"  set     {bid}  {have} -> {target}  ({', '.join(why)})")
    for bid, have in plan.releases:
        log(f"  release {bid}  {have} -> nokeep  (the policy does not keep it)")
    if len(plan.releases) > max_releases:
        return abort(f"{len(plan.releases)} keeps would be released, more than MAX_RELEASES_PER_RUN"
                     f" ({max_releases}). Check policy.json and the history file, or raise the limit for one run")
    if dry_run:
        log("[dry run] nothing changed")
        return result

    # Sets first: an interrupted run never leaves a wanted backup unkept
    for bid, target, have, _ in plan.sets:
        try:
            barman.set_keep(server, bid, target)
            now = barman.keep_status(server, bid)
            if now != target:
                raise BarmanError(f"--status says {now!r} afterwards")
            result.set_count += 1
            log(f"set {bid}: {have} -> {target}")
        except BarmanError as err:
            result.errors.append(f"could not keep {bid} as {target}: {err}")
    for bid, have in plan.releases:
        try:
            barman.release(server, bid)
            now = barman.keep_status(server, bid)
            if now != NOKEEP:
                raise BarmanError(f"--status says {now!r} afterwards")
            result.released += 1
            log(f"released {bid} (was {have})")
        except BarmanError as err:
            result.errors.append(f"could not release {bid}: {err}")
    return result


# --- Policy, alerts and main ------------------------------------------------------

class PolicyError(Exception):
    pass


def validate_policy(policy):
    """A list of problems; empty when the policy is usable."""
    if not isinstance(policy, dict):
        return ["the policy is not a JSON object"]
    problems = [f"unknown key {key!r}" for key in sorted(set(policy) - {"timezone", "servers", "pins"})]
    try:
        ZoneInfo(str(policy.get("timezone")))
    except Exception:  # noqa: BLE001 - zoneinfo raises several kinds
        problems.append(f"timezone {policy.get('timezone')!r} is not a known time zone")
    servers = policy.get("servers")
    if not isinstance(servers, dict) or not servers:
        problems.append("servers must be a non-empty object")
        servers = {}
    for name, settings in servers.items():
        if not isinstance(settings, dict):
            problems.append(f"servers.{name} must be an object")
            continue
        problems += [f"servers.{name}: unknown key {key!r}" for key in sorted(set(settings) - set(PERIODS))]
        for kind in PERIODS:
            count = settings.get(kind)
            if not isinstance(count, int) or isinstance(count, bool) or count < 0:
                problems.append(f"servers.{name}.{kind} must be a whole number >= 0, got {count!r}")
    pins = policy.get("pins", [])
    if not isinstance(pins, list):
        return problems + ["pins must be a list"]
    for index, pin in enumerate(pins):
        where = f"pins[{index}]"
        if not isinstance(pin, dict):
            problems.append(f"{where} must be an object")
            continue
        problems += [f"{where}: unknown key {key!r}"
                     for key in sorted(set(pin) - {"server", "backup_id", "target", "until", "note"})]
        if pin.get("server") not in servers:
            problems.append(f"{where}: server {pin.get('server')!r} is not under servers")
        if not isinstance(pin.get("backup_id"), str) or not BACKUP_ID.fullmatch(pin["backup_id"]):
            problems.append(f"{where}: backup_id {pin.get('backup_id')!r} is not like 20261123T020000")
        if pin.get("target") not in (FULL, STANDALONE):
            problems.append(f"{where}: target must be full or standalone, got {pin.get('target')!r}")
        if "until" in pin:
            try:
                date.fromisoformat(pin["until"])
            except (TypeError, ValueError):
                problems.append(f"{where}: until {pin['until']!r} is not a YYYY-MM-DD date")
        if not isinstance(pin.get("note"), str) or not pin["note"].strip():
            problems.append(f"{where}: a note saying why is required")
    return problems


def load_policy(path):
    with open(path, encoding="utf-8") as handle:
        policy = json.load(handle)
    problems = validate_policy(policy)
    if problems:
        raise PolicyError(f"{path}: " + "; ".join(problems))
    policy.setdefault("pins", [])
    return policy


class Notifier:
    """Posts an alert to ntfy. Always logs it; sends nothing in a dry run or
    without NTFY_URL. A failed push is logged, never raised."""

    def __init__(self, url, dry_run):
        self.url, self.dry_run = url, dry_run

    def __call__(self, title, lines, priority="high", tags="warning"):
        text = "\n".join(lines)
        log(f"ALERT: {title}\n{text}")
        if self.dry_run:
            log("[dry run] not sent to ntfy")
            return
        if not self.url:
            print("NTFY_URL is not set: the alert above was only logged", file=sys.stderr, flush=True)
            return
        request = urllib.request.Request(self.url, data=text.encode(), headers={
            "Title": title.encode("ascii", "replace").decode(), "Priority": priority, "Tags": tags})
        try:
            urllib.request.urlopen(request, timeout=15).close()
            log("alert sent to ntfy")
        except Exception as err:  # noqa: BLE001 - a lost alert must not hide the job's own result
            print(f"ntfy push failed: {err}", file=sys.stderr, flush=True)


def env_int(name, default):
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        raise SystemExit(f"{name} must be a whole number, got {raw!r}") from None


def main(argv=None, runner=subprocess.run, today=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--policy", default=os.path.join(os.path.dirname(os.path.abspath(__file__)), "policy.json"))
    parser.add_argument("--server", action="append", help="only this barman server (repeatable)")
    parser.add_argument("--dry-run", action="store_true", help="print the plan; change nothing")
    parser.add_argument("--as-of", type=date.fromisoformat, metavar="YYYY-MM-DD",
                        help="with --dry-run: plan as if today, in the policy's time zone, were this date")
    args = parser.parse_args(argv)
    if args.as_of and not args.dry_run:
        parser.error("--as-of only works with --dry-run")
    notify = Notifier(os.environ.get("NTFY_URL", "").strip(), args.dry_run)

    try:
        policy = load_policy(args.policy)
        endpoint = os.environ.get("ENDPOINT_URL", "")
        # Used verbatim, never normalized: barman builds the object keys of the
        # keep annotations by joining strings onto the URL's path (a path of
        # "prefix/" gives "prefix//<server>/base/..."), so this must be the
        # ObjectStores' destinationPath character for character, trailing slash
        # included. Otherwise the keeps land under other keys, and the plugin's
        # retention, which uses destinationPath as written, never sees them.
        destination = os.environ.get("DESTINATION_PATH", "")
        if not endpoint or not destination:
            raise PolicyError("ENDPOINT_URL and DESTINATION_PATH must be set (the ObjectStores' values)")
        if destination != destination.strip() or endpoint != endpoint.strip():
            raise PolicyError("ENDPOINT_URL or DESTINATION_PATH has leading or trailing whitespace")
        max_releases = env_int("MAX_RELEASES_PER_RUN", 5)
        tz = ZoneInfo(policy["timezone"])
        today = args.as_of or today or datetime.now(tz).date()
        servers = args.server or list(policy["servers"])
        unknown = [name for name in servers if name not in policy["servers"]]
        if unknown:
            raise PolicyError(f"not in policy.json: {', '.join(unknown)}")
        log(f"policy {args.policy}; today is {today} in {policy['timezone']}"
            + (" (--as-of)" if args.as_of else "") + ("; dry run" if args.dry_run else ""))
        with tempfile.TemporaryDirectory(prefix="pg-backup-retention-") as workdir:
            barman = Barman(endpoint, destination, args.dry_run, workdir, runner)
            results = [run_server(name, policy["servers"][name], policy["pins"], barman, tz, today,
                                  max_releases, args.dry_run) for name in servers]
    except PolicyError as err:
        notify("pg-backup-retention: bad configuration", [str(err), "Nothing was changed."])
        return 1
    except Exception as err:  # noqa: BLE001 - every failure has to reach ntfy
        traceback.print_exc()
        notify("pg-backup-retention failed", [f"{type(err).__name__}: {err}", "The job log has the details."],
               priority="urgent", tags="rotating_light")
        return 1

    log("\nsummary:")
    for result in results:
        if result.aborted:
            log(f"  {result.server}: aborted, nothing changed")
        elif args.dry_run:
            log(f"  {result.server}: would {result.planned}")
        else:
            log(f"  {result.server}: {result.set_count} set, {result.released} released")
    errors = [f"{result.server}: {error}" for result in results for error in result.errors]
    if errors:
        notify(f"pg-backup-retention: {len(errors)} problem(s)", [*errors, "", "The job log has the details."])
        return 1
    log("ok")
    return 0


if __name__ == "__main__":
    sys.exit(main())
