#!/usr/bin/env python3
"""Nightly CloudNativePG base backup behind a health gate.

Run by the postgres-backup and immich-backup CronJobs; README.md in this
folder has the whole picture. A ScheduledBackup with the default
prefer-standby target backs up from whichever standby CloudNativePG picks,
even one stranded on an abandoned timeline: in November 2026 that produced
26 nightly backups of the same stale data. This script asks for a backup only
after the Cluster status and the instances' own metrics show that every
standby is on the cluster's timeline, streaming and caught up:

1. Skip (and alert) while an earlier Backup of the cluster is still running.
2. The gate. A cluster with standbys passes when it is healthy, no switchover
   is pending, every instance is ready, every standby reports the cluster's
   timeline, the primary streams to every standby with a replay lag of at
   most MAX_LAG_BYTES, and every standby is in recovery with its WAL
   receiver up. A single-instance cluster only needs to be healthy, ready and
   without a pending switchover; its backup comes from the primary.
3. Passed: create a Backup with target prefer-standby. Failed: alert and take
   no backup, unless the newest verified backup is older than
   FALLBACK_TO_PRIMARY_AFTER_HOURS (default 30, 0 turns the fallback off) or
   there is no verified backup at all: then the backup comes from the
   primary, with its own alert. With nightly runs, 30 hours means one missed
   night: the first failed night is skipped, a second one in a row falls
   back.
4. Wait for the Backup to finish, check that it ran where it should and on
   the cluster's current timeline, and label it home-ops/verified=true or
   false, with the reason in an annotation.

With COPY_CRONJOB set (postgres-backup only), it also alerts when that
CronJob, the nightly copy of the bucket to nas202, has not succeeded within
COPY_STALE_HOURS: the copy's own script alerts on its failures, but nothing
runs when its pod cannot start because the NFS share failed to mount. That
alert never changes the backup's outcome.

Exits 0 only for a verified backup taken through the gate. Everything else
alerts through ntfy (NTFY_URL) and exits 1. --dry-run sends GET requests
only: it prints every decision and the Backup it would create, and creates,
patches and pushes nothing. Stdlib only.

Local dry run through a kubectl proxy (README.md):
  K8S_API_URL=http://127.0.0.1:8001 METRICS_VIA_API_PROXY=1 \
    python3 backup_gate.py --cluster postgres --namespace database --dry-run
"""

import argparse
import json
import math
import os
import re
import ssl
import sys
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timezone

API = "postgresql.cnpg.io/v1"
PLUGIN = "barman-cloud.cloudnative-pg.io"
HEALTHY_PHASE = "Cluster in healthy state"
TERMINAL_PHASES = ("completed", "failed")
SA_DIR = "/var/run/secrets/kubernetes.io/serviceaccount"

LABEL_CLUSTER = "cnpg.io/cluster"
LABEL_CREATED_BY = "home-ops/created-by"
CREATED_BY = "pg-backup-gate"
LABEL_VERIFIED = "home-ops/verified"
ANNOTATION_GATE = "home-ops/gate"
ANNOTATION_VERIFY_REASON = "home-ops/verify-reason"

M_STREAMING = "cnpg_pg_replication_streaming_replicas"
M_REPLAY_DIFF = "cnpg_pg_stat_replication_replay_diff_bytes"
M_IN_RECOVERY = "cnpg_pg_replication_in_recovery"
M_RECEIVER_UP = "cnpg_pg_replication_is_wal_receiver_up"
# Deliberately unused: cnpg_pg_replication_lag is the time since the last
# replayed transaction, so it grows on an idle database that is fully caught up.


def log(*parts):
    print(*parts, flush=True)


# --- Prometheus text format -------------------------------------------------

_METRIC_NAME = re.compile(r"[a-zA-Z_:][a-zA-Z0-9_:]*")
_LABEL_NAME = re.compile(r"[a-zA-Z_][a-zA-Z0-9_]*")
_ESCAPES = {"n": "\n", '"': '"', "\\": "\\"}


def parse_metrics(text):
    """Parse the Prometheus text exposition format into
    {metric name: [(labels dict, float value), ...]}. Comments and blank lines
    are skipped; a trailing timestamp is ignored."""
    metrics = {}
    for number, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        match = _METRIC_NAME.match(line)
        if not match:
            raise ValueError(f"metrics line {number}: no metric name: {raw!r}")
        name, pos, labels = match.group(0), match.end(), {}
        if line.startswith("{", pos):
            labels, pos = _parse_labels(line, pos + 1, number)
        fields = line[pos:].split()
        if not fields:
            raise ValueError(f"metrics line {number}: no value: {raw!r}")
        try:
            value = float(fields[0])  # also takes NaN, +Inf and -Inf
        except ValueError:
            raise ValueError(f"metrics line {number}: bad value {fields[0]!r}") from None
        metrics.setdefault(name, []).append((labels, value))
    return metrics


def _parse_labels(line, pos, number):
    labels = {}
    while True:
        while pos < len(line) and line[pos] in " \t,":
            pos += 1
        if line.startswith("}", pos):
            return labels, pos + 1
        match = _LABEL_NAME.match(line, pos)
        if not match:
            raise ValueError(f"metrics line {number}: bad label at column {pos + 1}")
        key, pos = match.group(0), match.end()
        while pos < len(line) and line[pos] in " \t":
            pos += 1
        if not line.startswith('="', pos):
            raise ValueError(f"metrics line {number}: label {key} has no quoted value")
        pos += 2
        value = []
        while True:
            if pos >= len(line):
                raise ValueError(f"metrics line {number}: unterminated label value")
            char = line[pos]
            if char == "\\" and pos + 1 < len(line):
                value.append(_ESCAPES.get(line[pos + 1], "\\" + line[pos + 1]))
                pos += 2
            elif char == '"':
                pos += 1
                break
            else:
                value.append(char)
                pos += 1
        labels[key] = "".join(value)


def metric_values(metrics, name, **labels):
    """Values of every series of `name` whose labels include `labels`."""
    return [value for series, value in metrics.get(name, [])
            if all(series.get(key) == want for key, want in labels.items())]


def fmt_number(value):
    if math.isnan(value) or math.isinf(value):
        return str(value)
    return str(int(value)) if value == int(value) else f"{value:g}"


def fmt_bytes(value):
    if math.isnan(value) or math.isinf(value):
        return str(value)
    for unit, size in (("GiB", 1 << 30), ("MiB", 1 << 20), ("KiB", 1 << 10)):
        if abs(value) >= size:
            return f"{value / size:.1f} {unit}"
    return f"{value:.0f} B"


# --- The gate ---------------------------------------------------------------

@dataclass
class Gate:
    ok: bool
    single_instance: bool
    primary: str | None
    standbys: list
    timeline: int | None
    checks: list = field(default_factory=list)  # (passed, text) in check order

    @property
    def reasons(self):
        return [text for passed, text in self.checks if not passed]


def topology(cluster):
    """(primary, standbys, instances) as the Cluster object reports them."""
    status = cluster.get("status") or {}
    primary = status.get("currentPrimary") or None
    reported = status.get("instancesReportedState") or {}
    standbys = sorted(pod for pod in reported if pod != primary)
    instances = int((cluster.get("spec") or {}).get("instances") or 0)
    return primary, standbys, instances


def evaluate_gate(cluster, metrics, max_lag_bytes):
    """Run every check and return a Gate. `metrics` maps a pod name to its
    parsed metrics, or to a string saying why they could not be read."""
    status = cluster.get("status") or {}
    primary, standbys, instances = topology(cluster)
    single = instances == 1
    timeline = status.get("timelineID")
    checks = []

    def check(passed, text):
        checks.append((bool(passed), text))

    phase = status.get("phase")
    check(phase == HEALTHY_PHASE, f"cluster phase is {phase!r}"
          + ("" if phase == HEALTHY_PHASE else f", not {HEALTHY_PHASE!r}"))
    target = status.get("targetPrimary")
    if primary and primary == target:
        check(True, f"primary {primary}, no switchover pending")
    else:
        check(False, f"currentPrimary {primary!r} differs from targetPrimary {target!r}:"
                     " a switchover or failover is in progress")
    ready = status.get("readyInstances")
    check(ready == instances and instances > 0, f"{ready} of {instances} instances ready")

    if not single:
        reported = status.get("instancesReportedState") or {}
        check(len(standbys) == instances - 1,
              f"the cluster reports {len(standbys)} standby(s) ({', '.join(standbys) or 'none'}),"
              f" expected {instances - 1}")
        if not isinstance(timeline, int):
            check(False, f"the cluster status has no timelineID ({timeline!r})")
        for pod in standbys:
            state = reported.get(pod) or {}
            pod_timeline = state.get("timeLineID")
            if state.get("isPrimary"):
                check(False, f"standby {pod} reports itself as a primary")
            elif isinstance(timeline, int) and pod_timeline == timeline:
                check(True, f"standby {pod} reports timeline {pod_timeline}, the cluster's")
            else:
                check(False, f"standby {pod} reports timeline {pod_timeline}, the cluster is on"
                             f" {timeline}: it is not following the current primary")
        check_primary_metrics(check, primary, standbys, instances, metrics.get(primary), max_lag_bytes)
        for pod in standbys:
            check_standby_metrics(check, pod, metrics.get(pod))

    gate = Gate(ok=all(passed for passed, _ in checks), single_instance=single, primary=primary,
                standbys=standbys, timeline=timeline if isinstance(timeline, int) else None,
                checks=checks)
    return gate


def check_primary_metrics(check, primary, standbys, instances, metrics, max_lag_bytes):
    if not primary:
        return  # already failed above
    if not isinstance(metrics, dict):
        check(False, f"primary {primary}: {metrics or 'metrics not read'}")
        return
    values = metric_values(metrics, M_STREAMING)
    if len(values) != 1:
        check(False, f"primary {primary}: {M_STREAMING} not found in its metrics")
    else:
        count = values[0]
        check(count == instances - 1,
              f"primary {primary} streams to {fmt_number(count)} standby(s), expected {instances - 1}")
    for pod in standbys:
        lags = metric_values(metrics, M_REPLAY_DIFF, application_name=pod)
        if not lags:
            check(False, f"standby {pod} is not in the primary's pg_stat_replication: it is not streaming")
            continue
        lag = max(lags)
        if lag <= max_lag_bytes:
            check(True, f"standby {pod} replay lag {fmt_bytes(lag)} (limit {fmt_bytes(max_lag_bytes)})")
        else:
            check(False, f"standby {pod} replay lag {fmt_bytes(lag)} is over the"
                         f" {fmt_bytes(max_lag_bytes)} limit (MAX_LAG_BYTES)")


def check_standby_metrics(check, pod, metrics):
    if not isinstance(metrics, dict):
        check(False, f"standby {pod}: {metrics or 'metrics not read'}")
        return
    for name, good, bad in ((M_IN_RECOVERY, "is in recovery", "is not in recovery"),
                            (M_RECEIVER_UP, "has its WAL receiver up", "has its WAL receiver down")):
        values = metric_values(metrics, name)
        if len(values) != 1:
            check(False, f"standby {pod}: {name} not found in its metrics")
        elif values[0] == 1:
            check(True, f"standby {pod} {good}")
        else:
            check(False, f"standby {pod} {bad} ({name} = {fmt_number(values[0])})")


# --- What to do about it ----------------------------------------------------

@dataclass
class Decision:
    create: bool
    target: str | None  # "prefer-standby" or "primary"
    fallback: bool
    note: str


def decide(gate, verified, now, fallback_hours):
    """`verified` lists (backup name, finished at) for this cluster's
    verified backups."""
    if gate.ok and gate.single_instance:
        return Decision(True, "primary", False,
                        f"single-instance cluster: backing up its only instance, {gate.primary}")
    if gate.ok:
        return Decision(True, "prefer-standby", False,
                        f"every check passed: backing up from a standby ({', '.join(gate.standbys)})")
    if gate.single_instance:
        return Decision(False, None, False, "No backup was taken.")
    if fallback_hours <= 0:
        return Decision(False, None, False, "No backup was taken; the fallback to the primary is off"
                                            " (FALLBACK_TO_PRIMARY_AFTER_HOURS=0).")
    if not verified:
        # Nothing on record to measure a missed night against (the labels are
        # new, or the plugin dropped the Backup objects): back up rather than
        # risk going without
        return Decision(True, "primary", True,
                        "There is no verified backup of this cluster on record: backing up from the"
                        " primary instead.")
    name, finished = max(verified, key=lambda item: item[1])
    age = (now - finished).total_seconds() / 3600
    if age > fallback_hours:
        return Decision(True, "primary", True,
                        f"The newest verified backup, {name}, is {age:.0f} h old, more than"
                        f" FALLBACK_TO_PRIMARY_AFTER_HOURS ({fallback_hours:g} h): backing up from"
                        " the primary instead.")
    return Decision(False, None, False,
                    f"No backup was taken. The newest verified backup, {name}, is {age:.0f} h old."
                    f" If the check still fails once it is over {fallback_hours:g} h old (normally"
                    " tomorrow night), the backup will come from the primary.")


def parse_time(text):
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def backup_cluster(backup):
    return ((backup.get("spec") or {}).get("cluster") or {}).get("name")


def backup_phase(backup):
    return (backup.get("status") or {}).get("phase")


def running_backups(backups):
    return [backup for backup in backups if backup_phase(backup) not in TERMINAL_PHASES]


def verified_backups(backups):
    found = []
    for backup in backups:
        meta = backup.get("metadata") or {}
        if (meta.get("labels") or {}).get(LABEL_VERIFIED) != "true":
            continue
        status = backup.get("status") or {}
        when = (parse_time(status.get("stoppedAt")) or parse_time(status.get("startedAt"))
                or parse_time(meta.get("creationTimestamp")))
        if when:
            found.append((meta.get("name"), when))
    return found


def backup_name(cluster, now):
    """The naming scheme of the ScheduledBackups this replaces, in UTC."""
    return f"{cluster}-daily-{now.astimezone(timezone.utc):%Y%m%d%H%M%S}"


def backup_manifest(cluster, namespace, name, target, gate_note):
    return {
        "apiVersion": API,
        "kind": "Backup",
        "metadata": {
            "name": name,
            "namespace": namespace,
            "labels": {LABEL_CLUSTER: cluster, LABEL_CREATED_BY: CREATED_BY},
            "annotations": {ANNOTATION_GATE: gate_note[:1000]},
        },
        "spec": {
            "method": "plugin",
            "pluginConfiguration": {"name": PLUGIN},
            "cluster": {"name": cluster},
            "target": target,
        },
    }


def wal_timeline(wal):
    """The timeline of a WAL segment name: its first 8 hex digits."""
    if isinstance(wal, str) and re.fullmatch(r"[0-9A-Fa-f]{24}", wal):
        return int(wal[:8], 16)
    return None


def verify_backup(backup, cluster_now, target, primary, gate_standbys):
    """(verified, reason) for a finished Backup."""
    status = backup.get("status") or {}
    phase = status.get("phase")
    if phase != "completed":
        return False, f"the backup ended in phase {phase or 'unset'}: {status.get('error') or 'no error given'}"
    reasons = []
    pod = (status.get("instanceID") or {}).get("podName")
    current_primary = (cluster_now.get("status") or {}).get("currentPrimary")
    if target == "prefer-standby":
        if not pod:
            reasons.append("the backup does not say which instance took it")
        elif pod in (primary, current_primary):
            reasons.append(f"it ran on the primary, {pod}, not on a standby")
        elif pod not in gate_standbys:
            reasons.append(f"it ran on {pod}, which was not one of the standbys that passed the gate"
                           f" ({', '.join(gate_standbys) or 'none'})")
    elif pod != primary:
        reasons.append(f"it ran on {pod or 'an unknown instance'}, not on the primary, {primary}")
    begin_wal = status.get("beginWal")
    backup_tl = wal_timeline(begin_wal)
    cluster_tl = (cluster_now.get("status") or {}).get("timelineID")
    # The plugin also records the timeline, as a decimal string: a cross-check
    plugin_tl = str((status.get("pluginMetadata") or {}).get("timeline") or "")
    if backup_tl is None:
        reasons.append(f"its beginWal {begin_wal!r} is not a WAL segment name")
    elif backup_tl != cluster_tl:
        reasons.append(f"it is on timeline {backup_tl}, the cluster is on {cluster_tl}")
    elif plugin_tl and plugin_tl != str(backup_tl):
        reasons.append(f"its beginWal says timeline {backup_tl}, the plugin's metadata says {plugin_tl}")
    if reasons:
        return False, "; ".join(reasons)
    return True, (f"backup {status.get('backupId')} taken on {pod}, timeline {backup_tl},"
                  " the cluster's current one")


# --- Kubernetes API, metrics and ntfy ----------------------------------------

class KubeError(Exception):
    pass


class Kube:
    """A minimal Kubernetes API client: the pod's service account, or a plain
    HTTP base URL such as a `kubectl proxy` (K8S_API_URL, no token). In a dry
    run it refuses anything but GET."""

    def __init__(self, base_url=None, dry_run=False, timeout=30):
        self.dry_run, self.timeout = dry_run, timeout
        if base_url:
            self.base, self.token_file, self.context = base_url.rstrip("/"), None, None
            return
        host = os.environ.get("KUBERNETES_SERVICE_HOST")
        if not host:
            raise KubeError("not running in a pod: set K8S_API_URL, for example to a kubectl proxy")
        if ":" in host:
            host = f"[{host}]"
        self.base = f"https://{host}:{os.environ.get('KUBERNETES_SERVICE_PORT', '443')}"
        self.token_file = os.path.join(SA_DIR, "token")
        self.context = ssl.create_default_context(cafile=os.path.join(SA_DIR, "ca.crt"))

    def call(self, method, path, body=None, content_type="application/json", accept="application/json"):
        if self.dry_run and method != "GET":
            raise KubeError(f"dry run: refusing to send {method} {path}")
        headers = {"Accept": accept}
        if self.token_file:
            # Read on every call: the projected token is rotated during long runs
            with open(self.token_file, encoding="utf-8") as handle:
                headers["Authorization"] = "Bearer " + handle.read().strip()
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = content_type
        request = urllib.request.Request(self.base + path, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=self.timeout, context=self.context) as response:
                return response.read()
        except urllib.error.HTTPError as err:
            detail = err.read()[:500].decode(errors="replace")
            raise KubeError(f"{method} {path}: HTTP {err.code}: {detail}") from None
        except (urllib.error.URLError, OSError) as err:
            raise KubeError(f"{method} {path}: {err}") from None

    def json(self, method, path, body=None, content_type="application/json"):
        raw = self.call(method, path, body, content_type)
        return json.loads(raw) if raw else {}

    def get_cluster(self, namespace, name):
        return self.json("GET", f"/apis/{API}/namespaces/{namespace}/clusters/{name}")

    def list_backups(self, namespace):
        return self.json("GET", f"/apis/{API}/namespaces/{namespace}/backups").get("items") or []

    def get_backup(self, namespace, name):
        return self.json("GET", f"/apis/{API}/namespaces/{namespace}/backups/{name}")

    def create_backup(self, namespace, manifest):
        return self.json("POST", f"/apis/{API}/namespaces/{namespace}/backups", manifest)

    def patch_backup(self, namespace, name, patch):
        return self.json("PATCH", f"/apis/{API}/namespaces/{namespace}/backups/{name}", patch,
                         "application/merge-patch+json")

    def get_cronjob(self, namespace, name):
        """The CronJob, or None when it does not exist."""
        try:
            return self.json("GET", f"/apis/batch/v1/namespaces/{namespace}/cronjobs/{name}")
        except KubeError as err:
            if " HTTP 404:" in str(err):
                return None
            raise

    def list_pods(self, namespace, selector):
        query = urllib.parse.urlencode({"labelSelector": selector})
        return self.json("GET", f"/api/v1/namespaces/{namespace}/pods?{query}").get("items") or []

    def get_text(self, path):
        return self.call("GET", path, accept="text/plain").decode("utf-8", errors="replace")


class MetricsReader:
    """Reads an instance's metrics exporter: straight from the pod IP in the
    cluster, or through the API server's pod proxy (METRICS_VIA_API_PROXY,
    for local runs; needs get on pods/proxy, which the CronJob's Role lacks)."""

    def __init__(self, kube, namespace, port, via_api_proxy, timeout=15):
        self.kube, self.namespace, self.port = kube, namespace, port
        self.via_api_proxy, self.timeout = via_api_proxy, timeout

    def __call__(self, pod, ip):
        if self.via_api_proxy:
            text = self.kube.get_text(f"/api/v1/namespaces/{self.namespace}/pods/{pod}:{self.port}/proxy/metrics")
        else:
            if not ip:
                raise KubeError(f"pod {pod} has no IP")
            host = f"[{ip}]" if ":" in ip else ip
            with urllib.request.urlopen(f"http://{host}:{self.port}/metrics", timeout=self.timeout) as response:
                text = response.read().decode("utf-8", errors="replace")
        return parse_metrics(text)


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
        # The title is an HTTP header: keep it ASCII
        title = title.encode("ascii", "replace").decode()
        request = urllib.request.Request(self.url, data=text.encode(),
                                         headers={"Title": title, "Priority": priority, "Tags": tags})
        try:
            urllib.request.urlopen(request, timeout=15).close()
            log("alert sent to ntfy")
        except Exception as err:  # noqa: BLE001 - a lost alert must not hide the job's own result
            print(f"ntfy push failed: {err}", file=sys.stderr, flush=True)


# --- The run ------------------------------------------------------------------

@dataclass
class Options:
    cluster: str
    namespace: str
    dry_run: bool = False
    max_lag_bytes: int = 64 << 20
    fallback_hours: float = 30
    timeout: int = 7200
    interval: int = 30
    copy_cronjob: str | None = None
    copy_stale_hours: float = 30


def copy_staleness(cronjob, now, stale_hours):
    """Why the copy CronJob looks stale, or None while it is fine, suspended
    or not deployed."""
    if not cronjob or (cronjob.get("spec") or {}).get("suspend"):
        return None
    last = parse_time((cronjob.get("status") or {}).get("lastSuccessfulTime"))
    if last is None:
        created = parse_time((cronjob.get("metadata") or {}).get("creationTimestamp"))
        if created and (now - created).total_seconds() / 3600 > stale_hours:
            return f"it has not succeeded once since it was created ({created:%Y-%m-%d %H:%M} UTC)"
        return None
    age = (now - last).total_seconds() / 3600
    if age > stale_hours:
        return f"its last success was {age:.0f} h ago ({last:%Y-%m-%d %H:%M} UTC), over {stale_hours:g} h"
    return None


def check_copy(opts, kube, notify, now):
    try:
        reason = copy_staleness(kube.get_cronjob(opts.namespace, opts.copy_cronjob), now,
                                opts.copy_stale_hours)
    except KubeError as err:
        reason = f"it could not be read: {err}"
    if reason is None:
        log(f"copy check: CronJob {opts.copy_cronjob} is fine (or suspended)")
        return
    notify("Postgres backup copy to nas202 is stale", [
        f"CronJob {opts.namespace}/{opts.copy_cronjob}: {reason}.",
        "If its pod cannot start, the nas202 NFS share probably failed to mount: see"
        f" `kubectl -n {opts.namespace} get jobs` and `kubectl -n {opts.namespace} describe pod`"
        " for its newest Job.",
    ])


def wait_for_backup(kube, namespace, name, timeout, interval, sleep=time.sleep, monotonic=time.monotonic):
    """Poll the Backup until its phase is final. Returns (backup, timed_out)."""
    deadline, last, backup = monotonic() + timeout, object(), None
    while True:
        try:
            backup = kube.get_backup(namespace, name)
            phase = backup_phase(backup)
            if phase != last:
                log(f"backup {name}: phase {phase or '(not set yet)'}")
                last = phase
            if phase in TERMINAL_PHASES:
                return backup, False
        except KubeError as err:
            log(f"backup {name}: could not read it, retrying: {err}")
        if monotonic() >= deadline:
            return backup, True
        sleep(interval)


def run(opts, kube, read_metrics, notify, now, sleep=time.sleep, monotonic=time.monotonic):
    cluster_name, namespace = opts.cluster, opts.namespace
    where = f"{namespace}/{cluster_name}"
    log(f"{now:%Y-%m-%d %H:%M:%S} UTC: nightly backup of cluster {where}"
        + (" (dry run: GET requests only)" if opts.dry_run else ""))

    if opts.copy_cronjob:
        check_copy(opts, kube, notify, now)

    cluster = kube.get_cluster(namespace, cluster_name)
    backups = [b for b in kube.list_backups(namespace) if backup_cluster(b) == cluster_name]

    running = running_backups(backups)
    if running:
        lines = [f"{(b.get('metadata') or {}).get('name')}: phase {backup_phase(b) or 'not set'},"
                 f" created {(b.get('metadata') or {}).get('creationTimestamp')}" for b in running]
        notify(f"{cluster_name} backup skipped: an earlier backup is still running", [
            *lines, "",
            "No new backup was started. If one of these is stuck, look at it with"
            f" `kubectl -n {namespace} describe backup NAME` and delete it.",
        ])
        return 1

    primary, standbys, instances = topology(cluster)
    metrics = {}
    if instances > 1:
        pods = kube.list_pods(namespace, f"{LABEL_CLUSTER}={cluster_name}")
        ips = {(p.get("metadata") or {}).get("name"): (p.get("status") or {}).get("podIP") for p in pods}
        for pod in ([primary] if primary else []) + standbys:
            try:
                metrics[pod] = read_metrics(pod, ips.get(pod))
            except Exception as err:  # noqa: BLE001 - becomes a failed check
                metrics[pod] = f"could not read its metrics: {err}"

    gate = evaluate_gate(cluster, metrics, opts.max_lag_bytes)
    log("health gate:")
    for passed, text in gate.checks:
        log(f"  {'PASS' if passed else 'FAIL'}  {text}")
    decision = decide(gate, verified_backups(backups), now, opts.fallback_hours)
    log(decision.note)

    if not decision.create:
        notify(f"{cluster_name} backup refused: the cluster failed the health gate",
               [*gate.reasons, "", decision.note,
                f"Look at it with `kubectl -n {namespace} get cluster {cluster_name} -o yaml`."])
        return 1

    name = backup_name(cluster_name, now)
    if gate.ok and gate.single_instance:
        gate_note = f"passed: single instance {primary}, backed up from the primary"
    elif gate.ok:
        gate_note = f"passed: standbys {', '.join(standbys)} on timeline {gate.timeline}"
    else:
        gate_note = "failed, fell back to the primary: " + "; ".join(gate.reasons)
    manifest = backup_manifest(cluster_name, namespace, name, decision.target, gate_note)

    if opts.dry_run:
        log("[dry run] would create this Backup:")
        log(json.dumps(manifest, indent=2))
        expected = (f"one of the standbys that passed ({', '.join(standbys)})"
                    if decision.target == "prefer-standby" else f"the primary, {primary}")
        log(f"[dry run] would then wait up to {opts.timeout} s for it to finish, check that it ran on"
            f" {expected} and on the cluster's timeline, label it {LABEL_VERIFIED}=true or false,"
            " and alert unless it is verified")
        if decision.fallback:
            notify(f"{cluster_name}: backing up from the primary (fallback)", [*gate.reasons, "", decision.note])
        return 0 if gate.ok else 1

    kube.create_backup(namespace, manifest)
    log(f"created Backup {name} (target {decision.target}); waiting up to {opts.timeout} s")
    backup, timed_out = wait_for_backup(kube, namespace, name, opts.timeout, opts.interval, sleep, monotonic)
    if timed_out:
        verified = False
        reason = f"still {backup_phase(backup or {}) or 'not started'} after {opts.timeout} s"
    else:
        cluster_now = kube.get_cluster(namespace, cluster_name)
        verified, reason = verify_backup(backup, cluster_now, decision.target, primary, standbys)
    log(f"backup {name}: {'verified' if verified else 'NOT verified'}: {reason}")

    patch_error = None
    try:
        kube.patch_backup(namespace, name, {"metadata": {
            "labels": {LABEL_VERIFIED: "true" if verified else "false"},
            "annotations": {ANNOTATION_VERIFY_REASON: reason[:1000]},
        }})
    except KubeError as err:
        patch_error = f"Could not label the Backup: {err}"
        log(patch_error)

    result = f"Backup {name}: {'verified' if verified else 'NOT verified'}: {reason}"
    if decision.fallback:
        notify(f"{cluster_name}: backed up from the primary (fallback)",
               [*gate.reasons, "", decision.note, result, *([patch_error] if patch_error else [])])
        return 1
    if not verified:
        notify(f"{cluster_name} backup {'timed out' if timed_out else 'not verified'}",
               [result, *([patch_error] if patch_error else []), "",
                f"Look at it with `kubectl -n {namespace} describe backup {name}`."],
               priority="urgent", tags="rotating_light")
        return 1
    if patch_error:
        notify(f"{cluster_name} backup verified but not labeled", [result, patch_error])
        return 1
    log("ok")
    return 0


def env_number(name, default, kind=int):
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return kind(raw)
    except ValueError:
        raise SystemExit(f"{name} must be a number, got {raw!r}") from None


def default_namespace():
    try:
        with open(os.path.join(SA_DIR, "namespace"), encoding="utf-8") as handle:
            return handle.read().strip()
    except OSError:
        return "database"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--cluster", required=True, help="CloudNativePG Cluster name")
    parser.add_argument("--namespace", default=None, help="default: the pod's namespace, else database")
    parser.add_argument("--dry-run", action="store_true",
                        help="print every decision; create, patch and push nothing")
    args = parser.parse_args(argv)
    opts = Options(
        cluster=args.cluster,
        namespace=args.namespace or default_namespace(),
        dry_run=args.dry_run,
        max_lag_bytes=env_number("MAX_LAG_BYTES", 64 << 20),
        fallback_hours=env_number("FALLBACK_TO_PRIMARY_AFTER_HOURS", 30, float),
        timeout=env_number("BACKUP_TIMEOUT_SECONDS", 7200),
        interval=env_number("POLL_INTERVAL_SECONDS", 30),
        copy_cronjob=os.environ.get("COPY_CRONJOB", "").strip() or None,
        copy_stale_hours=env_number("COPY_STALE_HOURS", 30, float),
    )
    notify = Notifier(os.environ.get("NTFY_URL", "").strip(), args.dry_run)
    try:
        kube = Kube(os.environ.get("K8S_API_URL", "").strip() or None, dry_run=args.dry_run)
        via_proxy = os.environ.get("METRICS_VIA_API_PROXY", "").strip().lower() in ("1", "true", "yes")
        reader = MetricsReader(kube, opts.namespace, env_number("METRICS_PORT", 9187), via_proxy)
        return run(opts, kube, reader, notify, datetime.now(timezone.utc))
    except Exception as err:  # noqa: BLE001 - every failure has to reach ntfy
        traceback.print_exc()
        notify(f"{opts.cluster} backup job failed", [f"{type(err).__name__}: {err}",
               "No backup was verified tonight. The job log has the details."],
               priority="urgent", tags="rotating_light")
        return 1


if __name__ == "__main__":
    sys.exit(main())
