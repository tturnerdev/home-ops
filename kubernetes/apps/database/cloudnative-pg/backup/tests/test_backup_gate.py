"""Tests for backup_gate.py. Stdlib unittest; run from the backup folder:

    python3 -B -m unittest discover -s tests

testdata/ holds real captures from 2026-12-20 (pod IPs replaced with
documentation addresses): the postgres and immich Cluster objects, the
replication metrics of the primary and of a standby, and a completed Backup.
"""

import contextlib
import copy
import io
import json
import os
import sys
import unittest
from datetime import datetime, timedelta, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

import backup_gate as gate  # noqa: E402

MiB = 1 << 20
NOW = datetime(2026, 12, 21, 10, 0, 3, tzinfo=timezone.utc)


def testdata(name):
    with open(os.path.join(HERE, "testdata", name), encoding="utf-8") as handle:
        return handle.read()


def load(name):
    return json.loads(testdata(name))


def with_value(metrics, name, value, **labels):
    """A copy of parsed metrics with the matching series set to `value`
    (added when no series matches)."""
    out = copy.deepcopy(metrics)
    series, hit = [], False
    for found, old in out.get(name, []):
        if all(found.get(key) == want for key, want in labels.items()):
            series.append((found, value))
            hit = True
        else:
            series.append((found, old))
    if not hit:
        series.append((dict(labels), value))
    out[name] = series
    return out


def without(metrics, name, **labels):
    out = copy.deepcopy(metrics)
    out[name] = [(found, value) for found, value in out.get(name, [])
                 if not all(found.get(key) == want for key, want in labels.items())]
    return out


class MetricsParserTest(unittest.TestCase):
    def test_live_primary_capture(self):
        metrics = gate.parse_metrics(testdata("metrics-primary.txt"))
        self.assertEqual(gate.metric_values(metrics, gate.M_STREAMING), [2.0])
        self.assertEqual(gate.metric_values(metrics, gate.M_REPLAY_DIFF, application_name="postgres-1"), [0.0])
        self.assertEqual(gate.metric_values(metrics, gate.M_REPLAY_DIFF, application_name="postgres-2"), [0.0])
        self.assertEqual(gate.metric_values(metrics, gate.M_IN_RECOVERY), [0.0])
        labels = metrics[gate.M_REPLAY_DIFF][0][0]
        self.assertEqual(labels, {"application_name": "postgres-1", "client_addr": "192.0.2.11/32",
                                  "client_port": "37580", "usename": "streaming_replica"})
        nan = gate.metric_values(metrics, "cnpg_collector_pg_wal", value="volume_max")
        self.assertEqual(len(nan), 1)
        self.assertNotEqual(nan[0], nan[0])  # NaN
        self.assertEqual(gate.metric_values(metrics, "cnpg_collector_pg_wal", value="size"), [620756992.0])

    def test_live_standby_capture(self):
        metrics = gate.parse_metrics(testdata("metrics-standby.txt"))
        self.assertEqual(gate.metric_values(metrics, gate.M_IN_RECOVERY), [1.0])
        self.assertEqual(gate.metric_values(metrics, gate.M_RECEIVER_UP), [1.0])
        self.assertEqual(gate.metric_values(metrics, gate.M_STREAMING), [0.0])

    def test_escapes_commas_braces_and_timestamps(self):
        text = ('# HELP odd A metric with odd labels\n'
                'odd{a="x,y",b="say \\"hi\\"",c="C:\\\\tmp",d="two\\nlines",e="}{"} 1.5e+06 1797754594000\n'
                'trailing_comma{a="1",} 2\n'
                'empty{} -4\n'
                'inf{v="+"} +Inf\n'
                'ninf -Inf\n')
        metrics = gate.parse_metrics(text)
        self.assertEqual(metrics["odd"], [({"a": "x,y", "b": 'say "hi"', "c": "C:\\tmp", "d": "two\nlines",
                                             "e": "}{"}, 1.5e6)])
        self.assertEqual(metrics["trailing_comma"], [({"a": "1"}, 2.0)])
        self.assertEqual(metrics["empty"], [({}, -4.0)])
        self.assertEqual(metrics["inf"][0][1], float("inf"))
        self.assertEqual(metrics["ninf"][0][1], float("-inf"))

    def test_space_after_a_label_comma(self):
        metrics = gate.parse_metrics('m{a="1", b="2"}  3\n')
        self.assertEqual(metrics["m"], [({"a": "1", "b": "2"}, 3.0)])

    def test_malformed_lines_raise(self):
        for bad in ('m{a=1} 2', 'm{a="x} 2', '{a="b"} 1', 'm', 'm abc', 'm{1a="x"} 2'):
            with self.subTest(line=bad), self.assertRaises(ValueError):
                gate.parse_metrics(bad)

    def test_metric_values_filters_on_labels(self):
        metrics = gate.parse_metrics('r{app="a",x="1"} 5\nr{app="b",x="1"} 7\nr{app="a",x="2"} 9\n')
        self.assertEqual(gate.metric_values(metrics, "r", app="a"), [5.0, 9.0])
        self.assertEqual(gate.metric_values(metrics, "r", app="c"), [])
        self.assertEqual(gate.metric_values(metrics, "missing"), [])


class GateTest(unittest.TestCase):
    def setUp(self):
        self.cluster = load("cluster-postgres.json")
        self.primary = gate.parse_metrics(testdata("metrics-primary.txt"))
        self.standby = gate.parse_metrics(testdata("metrics-standby.txt"))

    def metrics(self, **override):
        found = {"postgres-5": self.primary, "postgres-1": self.standby, "postgres-2": self.standby}
        found.update({key.replace("_", "-"): value for key, value in override.items()})
        return found

    def evaluate(self, cluster=None, metrics=None, max_lag=64 * MiB):
        return gate.evaluate_gate(cluster or self.cluster, metrics or self.metrics(), max_lag)

    def assertReason(self, result, fragment):
        self.assertFalse(result.ok)
        self.assertTrue(any(fragment in reason for reason in result.reasons),
                        f"no reason contains {fragment!r}: {result.reasons}")

    def test_healthy_cluster_passes(self):
        result = self.evaluate()
        self.assertTrue(result.ok, result.reasons)
        self.assertEqual(result.primary, "postgres-5")
        self.assertEqual(result.standbys, ["postgres-1", "postgres-2"])
        self.assertEqual(result.timeline, 21)
        self.assertFalse(result.single_instance)
        self.assertEqual(result.reasons, [])

    def test_stranded_standby_on_an_old_timeline_fails(self):
        # The November 2026 incident: a standby following an abandoned
        # timeline, which the primary no longer streams to
        cluster = copy.deepcopy(self.cluster)
        cluster["status"]["instancesReportedState"]["postgres-2"]["timeLineID"] = 17
        primary = without(self.primary, gate.M_REPLAY_DIFF, application_name="postgres-2")
        primary = with_value(primary, gate.M_STREAMING, 1)
        result = self.evaluate(cluster, self.metrics(postgres_5=primary))
        self.assertReason(result, "standby postgres-2 reports timeline 17, the cluster is on 21")
        self.assertReason(result, "not in the primary's pg_stat_replication")
        self.assertReason(result, "streams to 1 standby(s), expected 2")

    def test_stranded_standby_fails_on_the_timeline_alone(self):
        cluster = copy.deepcopy(self.cluster)
        cluster["status"]["instancesReportedState"]["postgres-1"]["timeLineID"] = 17
        result = self.evaluate(cluster)
        self.assertEqual(len(result.reasons), 1, result.reasons)
        self.assertReason(result, "postgres-1 reports timeline 17")

    def test_lagging_standby_fails(self):
        primary = with_value(self.primary, gate.M_REPLAY_DIFF, 100 * MiB, application_name="postgres-2")
        result = self.evaluate(metrics=self.metrics(postgres_5=primary))
        self.assertReason(result, "standby postgres-2 replay lag 100.0 MiB is over the 64.0 MiB limit")

    def test_lag_at_the_limit_passes(self):
        primary = with_value(self.primary, gate.M_REPLAY_DIFF, 64 * MiB, application_name="postgres-2")
        self.assertTrue(self.evaluate(metrics=self.metrics(postgres_5=primary)).ok)

    def test_nan_lag_fails(self):
        primary = with_value(self.primary, gate.M_REPLAY_DIFF, float("nan"), application_name="postgres-1")
        self.assertReason(self.evaluate(metrics=self.metrics(postgres_5=primary)), "standby postgres-1 replay lag")

    def test_replication_lag_seconds_are_ignored(self):
        # Grows on an idle database that is fully caught up
        standby = with_value(self.standby, "cnpg_pg_replication_lag", 86400)
        self.assertTrue(self.evaluate(metrics=self.metrics(postgres_1=standby, postgres_2=standby)).ok)

    def test_standby_with_wal_receiver_down_fails(self):
        standby = with_value(self.standby, gate.M_RECEIVER_UP, 0)
        self.assertReason(self.evaluate(metrics=self.metrics(postgres_2=standby)),
                          "standby postgres-2 has its WAL receiver down")

    def test_standby_not_in_recovery_fails(self):
        standby = with_value(self.standby, gate.M_IN_RECOVERY, 0)
        self.assertReason(self.evaluate(metrics=self.metrics(postgres_1=standby)),
                          "standby postgres-1 is not in recovery")

    def test_missing_metric_fails(self):
        standby = without(self.standby, gate.M_RECEIVER_UP)
        self.assertReason(self.evaluate(metrics=self.metrics(postgres_1=standby)),
                          f"standby postgres-1: {gate.M_RECEIVER_UP} not found")

    def test_unreadable_metrics_fail(self):
        result = self.evaluate(metrics=self.metrics(postgres_5="could not read its metrics: timed out"))
        self.assertReason(result, "primary postgres-5: could not read its metrics: timed out")

    def test_pending_switchover_fails(self):
        cluster = copy.deepcopy(self.cluster)
        cluster["status"]["targetPrimary"] = "postgres-1"
        self.assertReason(self.evaluate(cluster), "differs from targetPrimary 'postgres-1'")

    def test_unhealthy_and_not_ready_fails(self):
        cluster = copy.deepcopy(self.cluster)
        cluster["status"]["phase"] = "Waiting for the instances to become active"
        cluster["status"]["readyInstances"] = 2
        result = self.evaluate(cluster)
        self.assertReason(result, "cluster phase is 'Waiting for the instances to become active'")
        self.assertReason(result, "2 of 3 instances ready")

    def test_missing_reported_state_is_not_a_vacuous_pass(self):
        cluster = copy.deepcopy(self.cluster)
        del cluster["status"]["instancesReportedState"]
        self.assertReason(self.evaluate(cluster), "reports 0 standby(s) (none), expected 2")

    def test_standby_claiming_to_be_primary_fails(self):
        cluster = copy.deepcopy(self.cluster)
        cluster["status"]["instancesReportedState"]["postgres-1"]["isPrimary"] = True
        self.assertReason(self.evaluate(cluster), "standby postgres-1 reports itself as a primary")

    def test_missing_timeline_fails(self):
        cluster = copy.deepcopy(self.cluster)
        del cluster["status"]["timelineID"]
        result = self.evaluate(cluster)
        self.assertReason(result, "no timelineID")
        self.assertReason(result, "standby postgres-1 reports timeline 21, the cluster is on None")

    def test_single_instance_needs_only_health(self):
        immich = load("cluster-immich.json")
        result = gate.evaluate_gate(immich, {}, 64 * MiB)
        self.assertTrue(result.ok, result.reasons)
        self.assertTrue(result.single_instance)
        self.assertEqual(result.primary, "immich-1")
        self.assertEqual(len(result.checks), 3)

    def test_single_instance_not_ready_fails(self):
        immich = load("cluster-immich.json")
        immich["status"]["readyInstances"] = 0
        immich["status"]["phase"] = "Setting up primary"
        result = gate.evaluate_gate(immich, {}, 64 * MiB)
        self.assertReason(result, "0 of 1 instances ready")
        self.assertReason(result, "cluster phase is 'Setting up primary'")


class DecideTest(unittest.TestCase):
    def setUp(self):
        self.cluster = load("cluster-postgres.json")
        metrics = {pod: gate.parse_metrics(testdata("metrics-primary.txt" if pod == "postgres-5"
                                                    else "metrics-standby.txt"))
                   for pod in ("postgres-5", "postgres-1", "postgres-2")}
        self.passed = gate.evaluate_gate(self.cluster, metrics, 64 * MiB)
        stranded = copy.deepcopy(self.cluster)
        stranded["status"]["instancesReportedState"]["postgres-1"]["timeLineID"] = 17
        self.failed = gate.evaluate_gate(stranded, metrics, 64 * MiB)
        assert self.passed.ok and not self.failed.ok

    def test_passed_gate_backs_up_a_standby(self):
        decision = gate.decide(self.passed, [], NOW, 168)
        self.assertEqual((decision.create, decision.target, decision.fallback), (True, "prefer-standby", False))

    def test_single_instance_backs_up_the_primary(self):
        single = gate.evaluate_gate(load("cluster-immich.json"), {}, 64 * MiB)
        decision = gate.decide(single, [], NOW, 168)
        self.assertEqual((decision.create, decision.target, decision.fallback), (True, "primary", False))

    def test_no_verified_backup_falls_back_to_the_primary(self):
        decision = gate.decide(self.failed, [], NOW, 30)
        self.assertEqual((decision.create, decision.target, decision.fallback), (True, "primary", True))
        self.assertIn("no verified backup", decision.note)

    def test_one_missed_night_then_the_primary(self):
        # Nightly at 03:00, the last verified backup finished at 03:01:
        # the next night is skipped, the one after falls back
        finished = NOW - timedelta(hours=24) + timedelta(minutes=1)
        first = gate.decide(self.failed, [("last", finished)], NOW, 30)
        self.assertFalse(first.create)
        self.assertIn("tomorrow night", first.note)
        second = gate.decide(self.failed, [("last", finished)], NOW + timedelta(hours=24), 30)
        self.assertEqual((second.create, second.target, second.fallback), (True, "primary", True))

    def test_recent_verified_backup_means_no_backup_tonight(self):
        verified = [("postgres-daily-a", NOW - timedelta(hours=100)), ("postgres-daily-b", NOW - timedelta(hours=30))]
        decision = gate.decide(self.failed, verified, NOW, 168)
        self.assertFalse(decision.create)
        self.assertIn("postgres-daily-b, is 30 h old", decision.note)

    def test_old_verified_backup_falls_back_to_the_primary(self):
        verified = [("postgres-daily-old", NOW - timedelta(hours=200))]
        decision = gate.decide(self.failed, verified, NOW, 168)
        self.assertEqual((decision.create, decision.target, decision.fallback), (True, "primary", True))
        self.assertIn("200 h old", decision.note)

    def test_fallback_starts_only_past_the_limit(self):
        at_limit = [("b", NOW - timedelta(hours=168))]
        self.assertFalse(gate.decide(self.failed, at_limit, NOW, 168).create)
        past = [("b", NOW - timedelta(hours=168, seconds=1))]
        self.assertTrue(gate.decide(self.failed, past, NOW, 168).create)

    def test_fallback_can_be_turned_off(self):
        verified = [("old", NOW - timedelta(days=30))]
        decision = gate.decide(self.failed, verified, NOW, 0)
        self.assertFalse(decision.create)
        self.assertIn("off", decision.note)

    def test_failed_single_instance_never_falls_back(self):
        immich = load("cluster-immich.json")
        immich["status"]["readyInstances"] = 0
        single = gate.evaluate_gate(immich, {}, 64 * MiB)
        verified = [("old", NOW - timedelta(days=30))]
        self.assertFalse(gate.decide(single, verified, NOW, 168).create)

    def test_verified_backups_come_from_the_label(self):
        backups = [
            {"metadata": {"name": "a", "labels": {gate.LABEL_VERIFIED: "true"}},
             "status": {"stoppedAt": "2026-12-20T10:00:49Z"}},
            {"metadata": {"name": "b", "labels": {gate.LABEL_VERIFIED: "false"}},
             "status": {"stoppedAt": "2026-12-21T10:00:49Z"}},
            {"metadata": {"name": "c", "creationTimestamp": "2026-12-19T10:00:00Z",
                          "labels": {gate.LABEL_VERIFIED: "true"}}, "status": {}},
            load("backup-postgres-20261220.json"),  # made by the ScheduledBackup: no label
        ]
        found = dict(gate.verified_backups(backups))
        self.assertEqual(set(found), {"a", "c"})
        self.assertEqual(found["a"], datetime(2026, 12, 20, 10, 0, 49, tzinfo=timezone.utc))


class VerifyTest(unittest.TestCase):
    def setUp(self):
        self.cluster = load("cluster-postgres.json")
        self.backup = load("backup-postgres-20261220.json")  # completed on postgres-1, timeline 21

    def verify(self, backup=None, cluster=None, target="prefer-standby", standbys=("postgres-1", "postgres-2")):
        return gate.verify_backup(backup or self.backup, cluster or self.cluster, target, "postgres-5", list(standbys))

    def test_completed_standby_backup_on_the_current_timeline_is_verified(self):
        ok, reason = self.verify()
        self.assertTrue(ok, reason)
        self.assertIn("20261220T020000 taken on postgres-1, timeline 21", reason)

    def test_backup_from_the_primary_is_not_verified_for_a_standby_target(self):
        backup = copy.deepcopy(self.backup)
        backup["status"]["instanceID"]["podName"] = "postgres-5"
        ok, reason = self.verify(backup)
        self.assertFalse(ok)
        self.assertIn("ran on the primary, postgres-5", reason)

    def test_backup_from_a_standby_outside_the_gate_is_not_verified(self):
        backup = copy.deepcopy(self.backup)
        backup["status"]["instanceID"]["podName"] = "postgres-3"
        ok, reason = self.verify(backup)
        self.assertFalse(ok)
        self.assertIn("postgres-3, which was not one of the standbys that passed", reason)

    def test_backup_on_another_timeline_is_not_verified(self):
        cluster = copy.deepcopy(self.cluster)
        cluster["status"]["timelineID"] = 22
        ok, reason = self.verify(cluster=cluster)
        self.assertFalse(ok)
        self.assertIn("on timeline 21, the cluster is on 22", reason)

    def test_plugin_timeline_is_cross_checked(self):
        backup = copy.deepcopy(self.backup)
        backup["status"]["pluginMetadata"]["timeline"] = "17"
        ok, reason = self.verify(backup)
        self.assertFalse(ok)
        self.assertIn("plugin's metadata says 17", reason)

    def test_failed_backup_is_not_verified(self):
        backup = copy.deepcopy(self.backup)
        backup["status"] = {"phase": "failed", "error": "can't execute backup"}
        ok, reason = self.verify(backup)
        self.assertFalse(ok)
        self.assertIn("phase failed: can't execute backup", reason)

    def test_bad_begin_wal_is_not_verified(self):
        backup = copy.deepcopy(self.backup)
        backup["status"]["beginWal"] = ""
        self.assertFalse(self.verify(backup)[0])

    def test_primary_target_must_run_on_the_primary(self):
        backup = copy.deepcopy(self.backup)
        backup["status"]["instanceID"]["podName"] = "postgres-5"
        self.assertTrue(self.verify(backup, target="primary", standbys=())[0])
        self.assertFalse(self.verify(target="primary", standbys=())[0])

    def test_wal_timeline(self):
        self.assertEqual(gate.wal_timeline("00000015000001B60000005F"), 21)
        self.assertEqual(gate.wal_timeline("00000011000001980000006B"), 17)
        self.assertIsNone(gate.wal_timeline("00000015000001B6"))
        self.assertIsNone(gate.wal_timeline(None))


class ManifestTest(unittest.TestCase):
    def test_name_uses_the_scheduled_backup_scheme_in_utc(self):
        self.assertEqual(gate.backup_name("postgres", NOW), "postgres-daily-20261221100003")
        pacific = NOW.astimezone(timezone(timedelta(hours=-8)))
        self.assertEqual(gate.backup_name("immich", pacific), "immich-daily-20261221100003")

    def test_manifest(self):
        manifest = gate.backup_manifest("postgres", "database", "postgres-daily-x", "prefer-standby", "passed")
        self.assertEqual(manifest["spec"], {"method": "plugin",
                                            "pluginConfiguration": {"name": "barman-cloud.cloudnative-pg.io"},
                                            "cluster": {"name": "postgres"}, "target": "prefer-standby"})
        self.assertEqual(manifest["metadata"]["labels"],
                         {"cnpg.io/cluster": "postgres", "home-ops/created-by": "pg-backup-gate"})
        self.assertEqual(manifest["metadata"]["namespace"], "database")


class FakeKube:
    """Stands in for gate.Kube: serves fixtures, records writes."""

    def __init__(self, cluster, backups=(), finish=None, phases=("running", "completed"), cronjob=None):
        self.cluster, self.backups, self.cronjob = cluster, list(backups), cronjob
        self.finish = finish or {}
        self.phases = list(phases)
        self.created, self.patches = [], []
        self.pods = [{"metadata": {"name": name}, "status": {"podIP": state.get("ip")}}
                     for name, state in (cluster["status"].get("instancesReportedState") or {}).items()]

    def get_cluster(self, namespace, name):
        return copy.deepcopy(self.cluster)

    def list_backups(self, namespace):
        return copy.deepcopy(self.backups)

    def list_pods(self, namespace, selector):
        return copy.deepcopy(self.pods)

    def get_cronjob(self, namespace, name):
        if isinstance(self.cronjob, Exception):
            raise self.cronjob
        return copy.deepcopy(self.cronjob)

    def create_backup(self, namespace, manifest):
        self.created.append(copy.deepcopy(manifest))
        return manifest

    def get_backup(self, namespace, name):
        phase = self.phases.pop(0) if len(self.phases) > 1 else self.phases[0]
        backup = copy.deepcopy(self.created[-1])
        backup["status"] = dict(self.finish, phase=phase) if phase == "completed" else {"phase": phase}
        return backup

    def patch_backup(self, namespace, name, patch):
        self.patches.append((name, patch))


class Clock:
    def __init__(self):
        self.now = 0.0

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


class RunTest(unittest.TestCase):
    def setUp(self):
        self.cluster = load("cluster-postgres.json")
        primary = gate.parse_metrics(testdata("metrics-primary.txt"))
        standby = gate.parse_metrics(testdata("metrics-standby.txt"))
        self.metrics = {"postgres-5": primary, "postgres-1": standby, "postgres-2": standby}
        self.finish = load("backup-postgres-20261220.json")["status"]
        self.alerts = []

    def notify(self, title, lines, priority="high", tags="warning"):
        self.alerts.append((title, "\n".join(lines), priority))

    def read_metrics(self, pod, ip):
        found = self.metrics[pod]
        if isinstance(found, Exception):
            raise found
        return found

    def run_gate(self, kube, dry_run=False, cluster="postgres", timeout=7200, copy_cronjob=None):
        opts = gate.Options(cluster=cluster, namespace="database", dry_run=dry_run, timeout=timeout,
                            copy_cronjob=copy_cronjob)
        clock, out = Clock(), io.StringIO()
        with contextlib.redirect_stdout(out):
            code = gate.run(opts, kube, self.read_metrics, self.notify, NOW, clock.sleep, clock.monotonic)
        return code, out.getvalue()

    def test_healthy_run_backs_up_a_standby_verifies_and_labels(self):
        kube = FakeKube(self.cluster, finish=self.finish)
        code, out = self.run_gate(kube)
        self.assertEqual(code, 0, out)
        self.assertEqual(self.alerts, [])
        (manifest,) = kube.created
        self.assertEqual(manifest["metadata"]["name"], "postgres-daily-20261221100003")
        self.assertEqual(manifest["spec"]["target"], "prefer-standby")
        self.assertIn("passed: standbys postgres-1, postgres-2 on timeline 21",
                      manifest["metadata"]["annotations"][gate.ANNOTATION_GATE])
        ((name, patch),) = kube.patches
        self.assertEqual(name, "postgres-daily-20261221100003")
        self.assertEqual(patch["metadata"]["labels"], {gate.LABEL_VERIFIED: "true"})
        self.assertIn("taken on postgres-1", patch["metadata"]["annotations"][gate.ANNOTATION_VERIFY_REASON])

    def test_dry_run_only_reads(self):
        kube = FakeKube(self.cluster, finish=self.finish)
        code, out = self.run_gate(kube, dry_run=True)
        self.assertEqual(code, 0)
        self.assertEqual((kube.created, kube.patches), ([], []))
        self.assertIn("[dry run] would create this Backup", out)
        self.assertIn('"target": "prefer-standby"', out)

    def test_stranded_standby_refuses_and_alerts(self):
        self.cluster["status"]["instancesReportedState"]["postgres-1"]["timeLineID"] = 17
        last_night = {"metadata": {"name": "postgres-daily-last", "labels": {gate.LABEL_VERIFIED: "true"}},
                      "spec": {"cluster": {"name": "postgres"}},
                      "status": {"phase": "completed", "stoppedAt": "2026-12-20T11:00:40Z"}}
        kube = FakeKube(self.cluster, backups=[last_night], finish=self.finish)
        code, out = self.run_gate(kube)
        self.assertEqual(code, 1)
        self.assertEqual(kube.created, [])
        ((title, text, _),) = self.alerts
        self.assertIn("refused", title)
        self.assertIn("postgres-1 reports timeline 17", text)
        self.assertIn("tomorrow night", text)

    def test_stranded_standby_without_a_verified_backup_falls_back(self):
        self.cluster["status"]["instancesReportedState"]["postgres-1"]["timeLineID"] = 17
        finish = copy.deepcopy(self.finish)
        finish["instanceID"]["podName"] = "postgres-5"
        kube = FakeKube(self.cluster, finish=finish)
        code, _ = self.run_gate(kube)
        self.assertEqual(code, 1)
        self.assertEqual(kube.created[0]["spec"]["target"], "primary")
        ((title, text, _),) = self.alerts
        self.assertIn("fallback", title)
        self.assertIn("no verified backup of this cluster on record", text)

    def test_unreadable_metrics_refuse(self):
        self.metrics["postgres-2"] = OSError("connection refused")
        code, _ = self.run_gate(FakeKube(self.cluster, finish=self.finish))
        self.assertEqual(code, 1)
        self.assertIn("could not read its metrics: connection refused", self.alerts[0][1])

    def test_running_backup_skips(self):
        running = {"metadata": {"name": "postgres-daily-20261220100000", "creationTimestamp": "2026-12-20T10:00:00Z"},
                   "spec": {"cluster": {"name": "postgres"}}, "status": {"phase": "running"}}
        other = {"metadata": {"name": "immich-daily-x"}, "spec": {"cluster": {"name": "immich"}},
                 "status": {"phase": "running"}}
        kube = FakeKube(self.cluster, backups=[running, other], finish=self.finish)
        code, _ = self.run_gate(kube)
        self.assertEqual(code, 1)
        self.assertEqual(kube.created, [])
        ((title, text, _),) = self.alerts
        self.assertIn("skipped", title)
        self.assertIn("postgres-daily-20261220100000: phase running", text)
        self.assertNotIn("immich-daily-x", text)

    def test_old_verified_backup_falls_back_to_the_primary(self):
        self.cluster["status"]["instancesReportedState"]["postgres-2"]["timeLineID"] = 17
        old = {"metadata": {"name": "postgres-daily-old", "labels": {gate.LABEL_VERIFIED: "true"}},
               "spec": {"cluster": {"name": "postgres"}},
               "status": {"phase": "completed", "stoppedAt": "2026-12-12T10:00:40Z"}}
        finish = copy.deepcopy(self.finish)
        finish["instanceID"]["podName"] = "postgres-5"
        kube = FakeKube(self.cluster, backups=[old], finish=finish)
        code, _ = self.run_gate(kube)
        self.assertEqual(code, 1)
        self.assertEqual(kube.created[0]["spec"]["target"], "primary")
        self.assertIn("fell back to the primary", kube.created[0]["metadata"]["annotations"][gate.ANNOTATION_GATE])
        self.assertEqual(kube.patches[0][1]["metadata"]["labels"], {gate.LABEL_VERIFIED: "true"})
        ((title, text, _),) = self.alerts
        self.assertIn("fallback", title)
        self.assertIn("216 h old", text)
        self.assertIn("verified", text)

    def test_backup_on_the_primary_is_labeled_unverified(self):
        finish = copy.deepcopy(self.finish)
        finish["instanceID"]["podName"] = "postgres-5"
        kube = FakeKube(self.cluster, finish=finish)
        code, _ = self.run_gate(kube)
        self.assertEqual(code, 1)
        self.assertEqual(kube.patches[0][1]["metadata"]["labels"], {gate.LABEL_VERIFIED: "false"})
        ((title, text, priority),) = self.alerts
        self.assertIn("not verified", title)
        self.assertEqual(priority, "urgent")

    def test_failed_backup_alerts(self):
        kube = FakeKube(self.cluster, finish={"error": "boom"}, phases=("running", "failed"))
        code, _ = self.run_gate(kube)
        self.assertEqual(code, 1)
        self.assertEqual(kube.patches[0][1]["metadata"]["labels"], {gate.LABEL_VERIFIED: "false"})
        self.assertIn("phase failed", self.alerts[0][1])

    def test_timeout_alerts(self):
        kube = FakeKube(self.cluster, finish=self.finish, phases=("running",))
        code, _ = self.run_gate(kube, timeout=600)
        self.assertEqual(code, 1)
        self.assertEqual(kube.patches[0][1]["metadata"]["labels"], {gate.LABEL_VERIFIED: "false"})
        self.assertIn("timed out", self.alerts[0][0])
        self.assertIn("still running after 600 s", self.alerts[0][1])

    def test_single_instance_backs_up_its_primary(self):
        immich = load("cluster-immich.json")
        finish = {"phase": "completed", "backupId": "20261221T103000", "beginWal": "000000010000000000000042",
                  "instanceID": {"podName": "immich-1"}, "pluginMetadata": {"timeline": "1"}}
        kube = FakeKube(immich, finish=finish)
        code, out = self.run_gate(kube, cluster="immich")
        self.assertEqual(code, 0, out)
        self.assertEqual(kube.created[0]["spec"]["target"], "primary")
        self.assertEqual(kube.patches[0][1]["metadata"]["labels"], {gate.LABEL_VERIFIED: "true"})


class KubeClientTest(unittest.TestCase):
    def test_dry_run_refuses_writes_before_any_request(self):
        kube = gate.Kube("http://127.0.0.1:9", dry_run=True)
        for call in (lambda: kube.create_backup("database", {}),
                     lambda: kube.patch_backup("database", "x", {})):
            with self.assertRaisesRegex(gate.KubeError, "dry run: refusing"):
                call()

    def test_metrics_through_the_api_proxy(self):
        class Proxy:
            path = None

            def get_text(self, path):
                Proxy.path = path
                return "cnpg_pg_replication_in_recovery 1\n"

        reader = gate.MetricsReader(Proxy(), "database", 9187, via_api_proxy=True)
        self.assertEqual(reader("postgres-1", None)[gate.M_IN_RECOVERY], [({}, 1.0)])
        self.assertEqual(Proxy.path, "/api/v1/namespaces/database/pods/postgres-1:9187/proxy/metrics")

    def test_notifier_dry_run_sends_nothing(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            gate.Notifier("http://127.0.0.1:9/topic", dry_run=True)("title", ["line"])
        self.assertIn("[dry run] not sent to ntfy", out.getvalue())


if __name__ == "__main__":
    unittest.main()


class CopyWatchTest(unittest.TestCase):
    """The postgres-backup run also watches the nas202 copy CronJob."""

    def cronjob(self, suspend=False, last=None, created="2026-12-01T00:00:00Z"):
        status = {"lastSuccessfulTime": last} if last else {}
        return {"metadata": {"name": "pg-backup-copy", "creationTimestamp": created},
                "spec": {"suspend": suspend}, "status": status}

    def test_fine_suspended_or_absent_say_nothing(self):
        self.assertIsNone(gate.copy_staleness(None, NOW, 30))
        self.assertIsNone(gate.copy_staleness(self.cronjob(suspend=True), NOW, 30))
        recent = (NOW - timedelta(hours=22)).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.assertIsNone(gate.copy_staleness(self.cronjob(last=recent), NOW, 30))
        new = (NOW - timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.assertIsNone(gate.copy_staleness(self.cronjob(created=new), NOW, 30))

    def test_old_success_or_none_at_all_is_stale(self):
        old = (NOW - timedelta(hours=46)).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.assertIn("46 h ago", gate.copy_staleness(self.cronjob(last=old), NOW, 30))
        self.assertIn("not succeeded once", gate.copy_staleness(self.cronjob(), NOW, 30))

    def test_a_stale_copy_alerts_without_changing_the_backup(self):
        harness = RunTest("test_healthy_run_backs_up_a_standby_verifies_and_labels")
        harness.setUp()
        old = (NOW - timedelta(hours=46)).strftime("%Y-%m-%dT%H:%M:%SZ")
        kube = FakeKube(harness.cluster, finish=harness.finish, cronjob=self.cronjob(last=old))
        code, _ = harness.run_gate(kube, copy_cronjob="pg-backup-copy")
        self.assertEqual(code, 0)
        self.assertEqual(len(kube.created), 1)
        ((title, text, _),) = harness.alerts
        self.assertIn("copy to nas202 is stale", title)
        self.assertIn("46 h ago", text)

    def test_an_unreadable_cronjob_alerts(self):
        harness = RunTest("test_healthy_run_backs_up_a_standby_verifies_and_labels")
        harness.setUp()
        kube = FakeKube(harness.cluster, finish=harness.finish,
                        cronjob=gate.KubeError("GET …: HTTP 403: forbidden"))
        code, _ = harness.run_gate(kube, copy_cronjob="pg-backup-copy")
        self.assertEqual(code, 0)
        self.assertIn("could not be read", harness.alerts[0][1])
