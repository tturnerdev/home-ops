"""Tests for backup_retention.py. Stdlib unittest; run from the backup folder:

    python3 -B -m unittest discover -s tests

testdata/ holds real captures from 2026-12-20: the backup catalog of both
servers (barman-cloud-backup-list --format json, reduced to the fields used
here; immich's daily rows after Dec 1 have blank WAL fields) and postgres's
newest history file, 00000015.history (timeline 21).
"""

import contextlib
import copy
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

import backup_retention as ret  # noqa: E402

PACIFIC = ZoneInfo("America/Los_Angeles")
POLICY = os.path.join(os.path.dirname(HERE), "policy.json")
DEST = "s3://bucket-for-tests/"
GOOD_POSTGRES = ["20261120T020000", "20261121T020000", "20261122T020000", "20261123T020000", "20261220T020000"]
# What the bucket holds since the keeps applied by hand on 2026-12-20
HAND_KEEPS = {("postgres", "20261120T020000"): "full", ("postgres", "20261121T020000"): "standalone",
              ("postgres", "20261122T020000"): "standalone", ("postgres", "20261123T020000"): "full"}


def testdata(name):
    with open(os.path.join(HERE, "testdata", name), encoding="utf-8") as handle:
        return handle.read()


def rows(server):
    return [row for row in json.loads(testdata("catalog-2026-12-20.json")) if row["server"] == server]


def utc(*args):
    return datetime(*args, tzinfo=timezone.utc)


def backup(backup_id, when=None, timeline=21, status="DONE", end_xlog="1B6/60053048"):
    when = when or datetime.strptime(backup_id, "%Y%m%dT%H%M%S").replace(tzinfo=timezone.utc)
    return ret.Backup(backup_id, status, timeline, when, ret.parse_lsn(end_xlog) if end_xlog else None, end_xlog)


def at(when):
    """A valid backup whose ID matches its UTC begin time."""
    return backup(f"{when:%Y%m%dT%H%M%S}", when)


def quiet(function, *args, **kwargs):
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        result = function(*args, **kwargs)
    return result, out.getvalue()


class LsnTest(unittest.TestCase):
    def test_parse_and_format(self):
        self.assertEqual(ret.parse_lsn("198/6A0360E0"), 0x198_6A0360E0)
        self.assertEqual(ret.parse_lsn("0/3000028"), 0x3000028)
        self.assertEqual(ret.parse_lsn("FFFFFFFF/FFFFFFFF"), 2**64 - 1)
        self.assertEqual(ret.format_lsn(0x198_6A0360E0), "198/6A0360E0")
        self.assertEqual(ret.format_lsn(ret.parse_lsn("175/80000A0")), "175/80000A0")

    def test_compared_as_64_bit_integers_not_strings(self):
        self.assertGreater(ret.parse_lsn("198/6C000000"), ret.parse_lsn("198/6A0360E0"))
        self.assertGreater(ret.parse_lsn("10/0"), ret.parse_lsn("9/FFFFFFFF"))  # "10/0" < "9/..." as text
        self.assertGreater(ret.parse_lsn("175/170000A0"), ret.parse_lsn("175/80000A0"))  # likewise

    def test_bad_lsns(self):
        for bad in ("", "198", "198/", "/6A", "198/6A0360E0X", "123456789/0", "G/0"):
            with self.subTest(lsn=bad), self.assertRaises(ValueError):
                ret.parse_lsn(bad)


class SpansTest(unittest.TestCase):
    def test_spans(self):
        self.assertEqual(ret.spans([20, 6, 7, 8, 10, 11]), "6-8, 10-11, 20")
        self.assertEqual(ret.spans([]), "")


class HistoryTest(unittest.TestCase):
    def test_live_history_file(self):
        history = ret.parse_history(testdata("history-postgres-00000015.txt"))
        self.assertEqual(sorted(history), list(range(6, 21)))
        self.assertEqual(history[16], ret.parse_lsn("195/F2000000"))
        self.assertEqual(history[17], ret.parse_lsn("198/6A0360E0"))
        self.assertEqual(history[20], ret.parse_lsn("1B6/1A036D58"))

    def test_bad_line(self):
        with self.assertRaises(ValueError):
            ret.parse_history("17\n")
        with self.assertRaises(ValueError):
            ret.parse_history("x\t198/6A0360E0\treason\n")


class CatalogTest(unittest.TestCase):
    def test_captured_catalog(self):
        backups = ret.parse_catalog(testdata("catalog-2026-12-20.json"))
        self.assertEqual(len(backups), 52)
        first = next(b for b in backups if b.backup_id == "20261120T020000")
        self.assertEqual((first.status, first.timeline), ("DONE", 16))
        self.assertEqual(first.begin_time, utc(2026, 11, 20, 2, 0))
        self.assertEqual(first.end_lsn, ret.parse_lsn("194/6059838"))
        blank = next(b for b in backups if b.backup_id == "20261201T023000")
        self.assertEqual(blank.timeline, 1)
        self.assertIsNone(blank.end_lsn)
        self.assertEqual(blank.begin_time, utc(2026, 12, 1, 2, 30))

    def test_real_output_shape_prefers_begin_time_iso(self):
        text = json.dumps({"backups_list": [{
            "backup_id": "20261221T100000", "status": "DONE", "timeline": 21,
            "begin_time": "Mon Dec 21 10:00:00 2026", "begin_time_iso": "2026-12-21T10:00:00.123456+00:00",
            "begin_wal": "00000015000001B700000001", "end_xlog": "1B7/2000100"}]})
        (parsed,) = ret.parse_catalog(text)
        self.assertEqual(parsed.begin_time, utc(2026, 12, 21, 10, 0, 0, 123456))
        self.assertEqual(parsed.end_lsn, ret.parse_lsn("1B7/2000100"))

    def test_timeline_from_begin_wal_and_time_from_the_id(self):
        (parsed,) = ret.parse_catalog(json.dumps([{"backup_id": "20261221T100000", "status": "STARTED",
                                                   "begin_wal": "00000015000001B700000001"}]))
        self.assertEqual(parsed.timeline, 21)
        self.assertEqual(parsed.begin_time, utc(2026, 12, 21, 10, 0))

    def test_bad_catalogs(self):
        for bad in ('{"nope": []}', '[{"backup_id": "latest"}]', "not json"):
            with self.subTest(text=bad), self.assertRaises(ValueError):
                ret.parse_catalog(bad)


class ValidityTest(unittest.TestCase):
    def test_live_postgres_catalog(self):
        backups = ret.parse_catalog(json.dumps(rows("postgres")))
        history = ret.parse_history(testdata("history-postgres-00000015.txt"))
        verdicts = ret.classify(backups, 21, history)
        valid = sorted(bid for bid, (ok, _) in verdicts.items() if ok)
        self.assertEqual(valid, GOOD_POSTGRES)
        stale = [bid for bid, (ok, _) in verdicts.items() if not ok]
        self.assertEqual(len(stale), 26)
        self.assertEqual(stale[0], "20261124T020000")
        self.assertEqual(stale[-1], "20261219T020000")
        self.assertEqual(verdicts["20261124T020000"][1],
                         "ends at 198/6C000000, after timeline 17 ended at 198/6A0360E0: not on the live history")
        self.assertIn("before timeline 16 ended at 195/F2000000", verdicts["20261121T020000"][1])
        self.assertEqual(verdicts["20261220T020000"][1], "on the newest timeline, 21")

    def test_live_immich_catalog(self):
        backups = ret.parse_catalog(json.dumps(rows("immich")))
        verdicts = ret.classify(backups, 1, {})
        self.assertTrue(all(ok for ok, _ in verdicts.values()))
        self.assertEqual(len(verdicts), 21)

    def test_other_reasons_to_be_invalid(self):
        history = {16: ret.parse_lsn("195/F2000000"), 17: ret.parse_lsn("198/6A0360E0")}
        verdicts = ret.classify([
            backup("20261101T020000", status="FAILED"),
            backup("20261102T020000", timeline=None),
            backup("20261103T020000", timeline=18),  # a sibling timeline, not an ancestor
            backup("20261104T020000", timeline=17, end_xlog=""),
            backup("20261105T020000", timeline=17, end_xlog="198/6A0360E0"),  # ends exactly at the switch
        ], 21, history)
        self.assertEqual(verdicts["20261101T020000"], (False, "status FAILED"))
        self.assertFalse(verdicts["20261102T020000"][0])
        self.assertEqual(verdicts["20261103T020000"], (False, "timeline 18 is not in timeline 21's history"))
        self.assertFalse(verdicts["20261104T020000"][0])
        self.assertTrue(verdicts["20261105T020000"][0])


class FakeBarman:
    """Stands in for ret.Barman on top of the fixtures."""

    def __init__(self, catalogs=None, histories=None, keeps=None, fail=None):
        self.catalogs = catalogs if catalogs is not None else {
            "postgres": ret.parse_catalog(json.dumps(rows("postgres"))),
            "immich": ret.parse_catalog(json.dumps(rows("immich")))}
        self.histories = histories if histories is not None else {
            ("postgres", 21): testdata("history-postgres-00000015.txt")}
        self.keeps = dict(HAND_KEEPS if keeps is None else keeps)
        self.fail = fail or set()
        self.changes = []

    def list_backups(self, server):
        if "list" in self.fail:
            raise ret.BarmanError("barman-cloud-backup-list exited 4: boom")
        return copy.deepcopy(self.catalogs.get(server, []))

    def read_history(self, server, timeline):
        if "history" in self.fail:
            raise ret.BarmanError("barman-cloud-wal-restore exited 2: network down")
        return self.histories.get((server, timeline))

    def keep_status(self, server, backup_id):
        if "status" in self.fail:
            raise ret.BarmanError("barman-cloud-backup-keep exited 4: boom")
        return self.keeps.get((server, backup_id), ret.NOKEEP)

    def set_keep(self, server, backup_id, target):
        self.changes.append(("set", server, backup_id, target))
        self.keeps[(server, backup_id)] = target

    def release(self, server, backup_id):
        self.changes.append(("release", server, backup_id))
        self.keeps.pop((server, backup_id), None)


class FindLatestTimelineTest(unittest.TestCase):
    def test_newest_history_is_found_from_the_highest_backup_timeline(self):
        latest, history, source = ret.find_latest_timeline(FakeBarman(), "postgres", 21)
        self.assertEqual((latest, source), (21, "00000015.history"))
        self.assertEqual(history[17], ret.parse_lsn("198/6A0360E0"))

    def test_a_newer_timeline_without_backups_is_followed(self):
        barman = FakeBarman(histories={("postgres", 21): "20\t1B6/1A036D58\tx\n",
                                       ("postgres", 22): "20\t1B6/1A036D58\tx\n21\t1B9/0\ty\n"})
        latest, history, source = ret.find_latest_timeline(barman, "postgres", 21)
        self.assertEqual((latest, source, sorted(history)), (22, "00000016.history", [20, 21]))

    def test_timeline_1_has_no_history_file(self):
        self.assertEqual(ret.find_latest_timeline(FakeBarman(), "immich", 1), (1, {}, None))

    def test_missing_history_for_a_timeline_with_backups_is_an_error(self):
        with self.assertRaisesRegex(ret.BarmanError, "00000015.history is missing"):
            ret.find_latest_timeline(FakeBarman(histories={}), "postgres", 21)

    def test_read_failures_propagate(self):
        with self.assertRaises(ret.BarmanError):
            ret.find_latest_timeline(FakeBarman(fail={"history"}), "postgres", 21)


class GfsTest(unittest.TestCase):
    def picks(self, backups, today, weekly=0, monthly=0, yearly=0):
        return ret.gfs_picks(backups, PACIFIC, today, weekly, monthly, yearly)

    def test_month_boundary_is_local(self):
        # 2026-12-01 02:00 UTC is still November 30 in Los Angeles
        nov_30 = at(utc(2026, 12, 1, 2, 0))
        dec_1 = at(utc(2026, 12, 1, 10, 0))
        nov_15 = at(utc(2026, 11, 15, 10, 0))
        picks = self.picks([dec_1, nov_30, nov_15], date(2026, 12, 20), monthly=2)
        self.assertEqual(picks, {dec_1.backup_id: ["monthly 2026-12"], nov_15.backup_id: ["monthly 2026-11"]})
        picks = self.picks([dec_1, nov_30], date(2026, 12, 20), monthly=2)
        self.assertEqual(picks[nov_30.backup_id], ["monthly 2026-11"])

    def test_year_boundary_is_local(self):
        new_years_eve = at(utc(2027, 1, 1, 5, 0))  # 21:00 on Dec 31 in Los Angeles
        jan_1 = at(utc(2027, 1, 1, 10, 0))
        picks = self.picks([jan_1, new_years_eve], date(2027, 1, 15), yearly=2, monthly=2)
        self.assertEqual(picks[new_years_eve.backup_id], ["monthly 2026-12", "yearly 2026"])
        self.assertEqual(picks[jan_1.backup_id], ["monthly 2027-01", "yearly 2027"])

    def test_spring_forward(self):
        # 2027-03-14: 02:00 PST jumps to 03:00 PDT at 10:00 UTC
        before = at(utc(2027, 3, 14, 9, 30))   # 01:30 PST
        after = at(utc(2027, 3, 14, 10, 30))   # 03:30 PDT
        late_sunday = at(utc(2027, 3, 15, 6, 30))  # 23:30 PDT Sunday, Monday in UTC
        picks = self.picks([after, late_sunday, before], date(2027, 3, 16), weekly=2)
        self.assertEqual(picks, {before.backup_id: ["weekly 2027-W10"]})
        picks = self.picks([late_sunday], date(2027, 3, 16), weekly=2)
        self.assertEqual(picks, {late_sunday.backup_id: ["weekly 2027-W10"]})

    def test_fall_back(self):
        # 2027-11-07: 01:00-01:59 happens twice; 08:30 UTC is the first 01:30
        first = at(utc(2027, 11, 7, 8, 30))   # 01:30 PDT
        second = at(utc(2027, 11, 7, 9, 30))  # 01:30 PST
        picks = self.picks([second, first], date(2027, 11, 20), monthly=1)
        self.assertEqual(picks, {first.backup_id: ["monthly 2027-11"]})

    def test_iso_week_53_and_year_change(self):
        # 2026 has 53 ISO weeks: 2026-W53 runs Mon Dec 28 to Sun Jan 3
        jan_2 = at(utc(2027, 1, 2, 10, 0))
        dec_27 = at(utc(2026, 12, 27, 10, 0))  # Sunday of 2026-W52
        jan_4 = at(utc(2027, 1, 4, 10, 0))     # Monday of 2027-W01
        picks = self.picks([jan_4, jan_2, dec_27], date(2027, 1, 5), weekly=2)
        self.assertEqual(picks, {jan_4.backup_id: ["weekly 2027-W01"], jan_2.backup_id: ["weekly 2026-W53"]})

    def test_periods_count_back_from_the_current_one_inclusive(self):
        jan = at(utc(2027, 1, 10, 10, 0))
        feb = at(utc(2027, 2, 10, 10, 0))
        mar = at(utc(2027, 3, 2, 10, 0))
        picks = self.picks([jan, feb, mar], date(2027, 3, 10), monthly=2)
        self.assertEqual(set(picks), {feb.backup_id, mar.backup_id})
        # An empty month still counts as one of the N
        picks = self.picks([jan, mar], date(2027, 3, 10), monthly=2)
        self.assertEqual(set(picks), {mar.backup_id})

    def test_zero_keeps_nothing(self):
        self.assertEqual(self.picks([at(utc(2027, 1, 10, 10, 0))], date(2027, 1, 20)), {})

    def test_period_keys(self):
        keys = ret.period_keys(date(2027, 1, 5), 3, 14, 5)
        self.assertEqual(keys["weekly"], [(2027, 1), (2026, 53), (2026, 52)])
        self.assertEqual(keys["monthly"][:3], [(2027, 1), (2026, 12), (2026, 11)])
        self.assertEqual(keys["monthly"][-1], (2025, 12))
        self.assertEqual(keys["yearly"], [2027, 2026, 2025, 2024, 2023])

    def test_live_catalog_on_2026_12_20(self):
        postgres = ret.parse_catalog(json.dumps(rows("postgres")))
        valid = [b for b in postgres if b.backup_id in GOOD_POSTGRES]
        self.assertEqual(self.picks(valid, date(2026, 12, 20), monthly=12, yearly=5), {
            "20261120T020000": ["monthly 2026-11", "yearly 2026"],
            "20261220T020000": ["monthly 2026-12"]})
        immich = ret.parse_catalog(json.dumps(rows("immich")))
        # 20261201T023000 is 18:30 on Nov 30 in Los Angeles, so December's
        # earliest is 20261202T023000
        self.assertEqual(self.picks(immich, date(2026, 12, 20), monthly=12, yearly=5), {
            "20261130T224544": ["monthly 2026-11", "yearly 2026"],
            "20261202T023000": ["monthly 2026-12"]})


class PinsAndMergeTest(unittest.TestCase):
    def setUp(self):
        self.policy = ret.load_policy(POLICY)

    def test_until_is_inclusive(self):
        pins = [{"server": "postgres", "backup_id": "20261123T020000", "target": "full", "until": "2027-01-31",
                 "note": "x"}]
        active, expired = ret.pins_in_effect(pins, "postgres", date(2027, 1, 31))
        self.assertEqual(active, {"20261123T020000": [("full", "pin full through 2027-01-31")]})
        self.assertEqual(expired, [])
        active, expired = ret.pins_in_effect(pins, "postgres", date(2027, 2, 1))
        self.assertEqual((active, len(expired)), ({}, 1))

    def test_pins_of_other_servers_are_ignored(self):
        self.assertEqual(ret.pins_in_effect(self.policy["pins"], "immich", date(2026, 12, 20)), ({}, []))

    def test_strongest_wins(self):
        backups = [backup(bid) for bid in ("20261101T000000", "20261102T000000", "20261103T000000", "20261104T000000")]
        picks = {"20261101T000000": ["monthly 2026-11"], "20261102T000000": ["monthly 2026-11"]}
        pins = {"20261102T000000": [("full", "pin full")],
                "20261103T000000": [("full", "pin full"), ("standalone", "pin standalone")]}
        desired = ret.desired_keeps(backups, picks, pins)
        self.assertEqual(desired["20261101T000000"], ("standalone", ["monthly 2026-11"]))
        self.assertEqual(desired["20261102T000000"], ("full", ["monthly 2026-11", "pin full"]))
        self.assertEqual(desired["20261103T000000"][0], "full")
        self.assertEqual(desired["20261104T000000"], ("nokeep", []))

    def test_repo_policy_on_2026_12_20_and_after_the_full_pins_expire(self):
        backups = ret.parse_catalog(json.dumps(rows("postgres")))
        valid = [b for b in backups if b.backup_id in GOOD_POSTGRES]

        def want(today):
            picks = ret.gfs_picks(valid, PACIFIC, today, 0, 12, 5)
            pins, _ = ret.pins_in_effect(self.policy["pins"], "postgres", today)
            desired = ret.desired_keeps(backups, picks, pins)
            return {bid: target for bid, (target, _) in desired.items() if target != ret.NOKEEP}

        self.assertEqual(want(date(2026, 12, 20)), {
            "20261120T020000": "full", "20261121T020000": "standalone", "20261122T020000": "standalone",
            "20261123T020000": "full", "20261220T020000": "standalone"})
        self.assertEqual(want(date(2027, 1, 31))["20261123T020000"], "full")
        self.assertEqual(want(date(2027, 2, 1)), {
            "20261120T020000": "standalone", "20261121T020000": "standalone", "20261122T020000": "standalone",
            "20261123T020000": "standalone", "20261220T020000": "standalone"})


class PlanTest(unittest.TestCase):
    def test_sets_releases_and_the_newest_valid_backup(self):
        backups = [backup("20261101T000000"), backup("20261102T000000"), backup("20261103T000000"),
                   backup("20261104T000000"), backup("20261105T000000", status="FAILED"), backup("20261106T000000")]
        current = {"20261101T000000": "full", "20261102T000000": "nokeep", "20261103T000000": "standalone",
                   "20261104T000000": "standalone", "20261105T000000": "nokeep", "20261106T000000": "standalone"}
        desired = {"20261101T000000": ("standalone", ["pin standalone"]),  # full expired: a set
                   "20261102T000000": ("standalone", ["monthly 2026-11"]),
                   "20261103T000000": ("standalone", ["yearly 2026"]),     # unchanged
                   "20261104T000000": ("nokeep", []),                      # made by hand: released
                   "20261105T000000": ("full", ["pin full"]),              # not DONE: an error
                   "20261106T000000": ("nokeep", [])}                      # newest valid: held
        plan = ret.make_plan(backups, current, desired, newest_valid="20261106T000000")
        self.assertEqual([(bid, want, have) for bid, want, have, _ in plan.sets],
                         [("20261101T000000", "standalone", "full"), ("20261102T000000", "standalone", "nokeep")])
        self.assertEqual(plan.releases, [("20261104T000000", "standalone")])
        self.assertEqual(len(plan.held), 1)
        self.assertIn("20261106T000000", plan.held[0])
        self.assertEqual(len(plan.errors), 1)
        self.assertIn("status is FAILED", plan.errors[0])


class RunServerTest(unittest.TestCase):
    def setUp(self):
        self.policy = ret.load_policy(POLICY)

    def run_server(self, barman, server="postgres", today=date(2026, 12, 20), max_releases=5, dry_run=False):
        result, out = quiet(ret.run_server, server, self.policy["servers"][server], self.policy["pins"],
                            barman, PACIFIC, today, max_releases, dry_run)
        return result, out

    def test_postgres_on_2026_12_20_only_adds_the_december_monthly(self):
        barman = FakeBarman()
        result, out = self.run_server(barman)
        self.assertEqual(result.errors, [], out)
        self.assertFalse(result.aborted)
        self.assertEqual(barman.changes, [("set", "postgres", "20261220T020000", "standalone")])
        self.assertIn("31 backups; newest timeline 21", out)
        self.assertIn("5 valid, 26 not", out)

    def test_immich_on_2026_12_20(self):
        barman = FakeBarman()
        result, out = self.run_server(barman, "immich")
        self.assertEqual(result.errors, [], out)
        self.assertEqual(barman.changes, [("set", "immich", "20261130T224544", "standalone"),
                                          ("set", "immich", "20261202T023000", "standalone")])

    def test_dry_run_changes_nothing(self):
        barman = FakeBarman()
        result, out = self.run_server(barman, dry_run=True)
        self.assertEqual(barman.changes, [])
        self.assertIn("set     20261220T020000  nokeep -> standalone  (monthly 2026-12)", out)
        self.assertIn("[dry run] nothing changed", out)

    def test_full_pins_become_standalone_after_january(self):
        barman = FakeBarman(keeps={**HAND_KEEPS, ("postgres", "20261220T020000"): "standalone"})
        result, _ = self.run_server(barman, today=date(2027, 2, 1))
        self.assertEqual(result.errors, [])
        self.assertEqual(barman.changes, [("set", "postgres", "20261120T020000", "standalone"),
                                          ("set", "postgres", "20261123T020000", "standalone")])

    def test_hand_keeps_are_released_and_the_cap_holds(self):
        stale = ["20261124T020000", "20261125T020000", "20261126T020000", "20261127T020000",
                 "20261128T020000", "20261129T020000"]
        five = FakeBarman(keeps={**HAND_KEEPS, **{("postgres", bid): "standalone" for bid in stale[:5]}})
        result, _ = self.run_server(five)
        self.assertFalse(result.aborted)
        self.assertEqual([c for c in five.changes if c[0] == "release"],
                         [("release", "postgres", bid) for bid in stale[:5]])
        # Sets go first: the new keep exists before any old one is released
        self.assertEqual(five.changes[0], ("set", "postgres", "20261220T020000", "standalone"))
        six = FakeBarman(keeps={**HAND_KEEPS, **{("postgres", bid): "full" for bid in stale}})
        result, out = self.run_server(six)
        self.assertTrue(result.aborted)
        self.assertEqual(six.changes, [])
        self.assertIn("6 keeps would be released, more than MAX_RELEASES_PER_RUN (5)", result.errors[0])

    def test_newest_valid_backup_is_never_released(self):
        barman = FakeBarman()
        newest = at(utc(2026, 12, 21, 10, 0))
        barman.catalogs["postgres"].append(newest)
        barman.keeps[("postgres", newest.backup_id)] = "standalone"
        result, out = self.run_server(barman)
        self.assertEqual(result.errors, [])
        self.assertNotIn(("release", "postgres", newest.backup_id), barman.changes)
        self.assertIn("never released", out)

    def test_rails_abort_with_no_changes(self):
        cases = {
            "list": (FakeBarman(fail={"list"}), "could not list the backups"),
            "empty": (FakeBarman(catalogs={"postgres": []}), "the backup list is empty"),
            "history": (FakeBarman(fail={"history"}), "could not read the timeline history"),
            "missing history": (FakeBarman(histories={}), "00000015.history is missing"),
            "status": (FakeBarman(fail={"status"}), "could not read a keep status"),
            "no valid": (FakeBarman(catalogs={"postgres": [backup("20261124T020000", timeline=17,
                                                                  end_xlog="198/6C000000")]},
                                    histories={("postgres", tl): testdata("history-postgres-00000015.txt")
                                               for tl in range(17, 22)}),
                         "no backup is valid"),
        }
        for name, (barman, message) in cases.items():
            with self.subTest(rail=name):
                result, _ = self.run_server(barman)
                self.assertTrue(result.aborted)
                self.assertEqual(barman.changes, [])
                self.assertIn(message, result.errors[0])

    def test_missing_pinned_backup_is_reported(self):
        barman = FakeBarman()
        barman.catalogs["postgres"] = [b for b in barman.catalogs["postgres"] if b.backup_id != "20261121T020000"]
        result, _ = self.run_server(barman)
        self.assertFalse(result.aborted)
        self.assertEqual(result.errors, ["pinned backup 20261121T020000 is not in the bucket"])


class FakeCli:
    """Emulates the barman-cloud CLIs for the real ret.Barman class: argv in,
    CompletedProcess out, with barman 3.20.1's output and exit codes."""

    def __init__(self, keeps=None):
        self.keeps = dict(HAND_KEEPS if keeps is None else keeps)
        self.histories = {("postgres", "00000015.history"): testdata("history-postgres-00000015.txt")}
        self.calls = []

    def __call__(self, argv, **kwargs):
        self.calls.append(list(argv))
        tool, options, positional, args = argv[0], {}, [], list(argv[1:])
        while args:
            arg = args.pop(0)
            if arg in ("--endpoint-url", "--format", "--target"):
                options[arg] = args.pop(0)
            elif arg.startswith("-"):
                options[arg] = True
            else:
                positional.append(arg)
        if options.get("--endpoint-url") != "http://rgw.test:80" or positional[0] != DEST:
            # The keys would not match the ObjectStore's: fail like a wrong bucket path
            return subprocess.CompletedProcess(argv, 4, "", f"ERROR: unexpected destination {positional[0]!r}")
        server = positional[1]
        if tool == "barman-cloud-backup-list":
            listed = {"backups_list": rows(server)}
            return subprocess.CompletedProcess(argv, 0, json.dumps(listed), "")
        if tool == "barman-cloud-wal-restore":
            name, dest = positional[2], positional[3]
            if (server, name) not in self.histories:
                return subprocess.CompletedProcess(argv, 1, "", f"2026-12-20 12:00:00,000 [1] ERROR: WAL file {name}"
                                                                f" for server {server} does not exist\n")
            with open(dest, "w", encoding="utf-8") as handle:
                handle.write(self.histories[(server, name)])
            return subprocess.CompletedProcess(argv, 0, "", "")
        if tool == "barman-cloud-backup-keep":
            key = (server, positional[2])
            if "--status" in options:
                return subprocess.CompletedProcess(argv, 0, f"Keep: {self.keeps.get(key, 'nokeep')}\n", "")
            if "--release" in options:
                self.keeps.pop(key, None)
            else:
                self.keeps[key] = options["--target"]
            return subprocess.CompletedProcess(argv, 0, "", "")
        raise AssertionError(f"unexpected tool {tool}")


class BarmanCliTest(unittest.TestCase):
    def barman(self, runner, dry_run=False, workdir=None):
        return ret.Barman("http://rgw.test:80", DEST, dry_run, workdir or os.environ.get("TMPDIR", "/tmp"), runner)

    def test_argv_and_parsing(self):
        cli = FakeCli()
        barman = self.barman(cli)
        self.assertEqual(len(barman.list_backups("postgres")), 31)
        self.assertEqual(barman.keep_status("postgres", "20261120T020000"), "full")
        self.assertEqual(barman.keep_status("postgres", "20261220T020000"), "nokeep")
        barman.set_keep("postgres", "20261220T020000", "standalone")
        barman.release("postgres", "20261121T020000")
        self.assertEqual(cli.calls[0], ["barman-cloud-backup-list", "--endpoint-url", "http://rgw.test:80",
                                        "--format", "json", DEST, "postgres"])
        self.assertEqual(cli.calls[1], ["barman-cloud-backup-keep", "--endpoint-url", "http://rgw.test:80",
                                        "--status", DEST, "postgres", "20261120T020000"])
        self.assertEqual(cli.calls[3], ["barman-cloud-backup-keep", "--endpoint-url", "http://rgw.test:80",
                                        "--target", "standalone", DEST, "postgres", "20261220T020000"])
        self.assertEqual(cli.calls[4][3:], ["--release", DEST, "postgres", "20261121T020000"])

    def test_history_found_missing_and_failing(self):
        with tempfile.TemporaryDirectory() as workdir:
            barman = self.barman(FakeCli(), workdir=workdir)
            self.assertIn("198/6A0360E0", barman.read_history("postgres", 21))
            self.assertIsNone(barman.read_history("postgres", 22))

            def network_down(argv, **kwargs):
                return subprocess.CompletedProcess(argv, 2, "", "ERROR: Barman cloud WAL restore exception: timeout")

            with self.assertRaisesRegex(ret.BarmanError, "exited 2"):
                self.barman(network_down, workdir=workdir).read_history("postgres", 22)

            def other_failure(argv, **kwargs):
                return subprocess.CompletedProcess(argv, 1, "", "ERROR: something else")

            with self.assertRaises(ret.BarmanError):
                self.barman(other_failure, workdir=workdir).read_history("postgres", 22)

    def test_odd_status_output_and_failures(self):
        def runner(stdout, code=0):
            return lambda argv, **kwargs: subprocess.CompletedProcess(argv, code, stdout, "ERROR: boom")

        self.assertEqual(self.barman(runner("some warning\nKeep: standalone\n")).keep_status("p", "x"),
                         "standalone")
        for bad in (runner("Keep: FULL\n"), runner(""), runner("Keep: nokeep\n", code=4)):
            with self.assertRaises(ret.BarmanError):
                self.barman(bad).keep_status("p", "x")

    def test_dry_run_refuses_changes(self):
        cli = FakeCli()
        barman = self.barman(cli, dry_run=True)
        with self.assertRaisesRegex(ret.BarmanError, "dry run"):
            barman.set_keep("postgres", "20261220T020000", "standalone")
        with self.assertRaisesRegex(ret.BarmanError, "dry run"):
            barman.release("postgres", "20261121T020000")
        self.assertEqual(cli.calls, [])

    def test_missing_cli(self):
        def missing(argv, **kwargs):
            raise FileNotFoundError(argv[0])

        with self.assertRaisesRegex(ret.BarmanError, "sidecar image"):
            self.barman(missing).list_backups("postgres")


class PolicyTest(unittest.TestCase):
    def test_repo_policy(self):
        policy = ret.load_policy(POLICY)
        self.assertEqual(policy["servers"]["postgres"], {"weekly": 0, "monthly": 12, "yearly": 5})
        pins = {(p["backup_id"], p["target"], p.get("until")) for p in policy["pins"]}
        self.assertEqual(pins, {
            ("20261120T020000", "standalone", None), ("20261120T020000", "full", "2027-01-31"),
            ("20261121T020000", "standalone", None), ("20261122T020000", "standalone", None),
            ("20261123T020000", "standalone", None), ("20261123T020000", "full", "2027-01-31")})

    def test_problems_are_found(self):
        good = {"timezone": "America/Los_Angeles", "servers": {"postgres": {"weekly": 0, "monthly": 1, "yearly": 1}},
                "pins": [{"server": "postgres", "backup_id": "20261123T020000", "target": "full", "note": "why"}]}
        self.assertEqual(ret.validate_policy(good), [])
        cases = [
            ({"extra": 1}, "unknown key 'extra'"),
            ({"timezone": "Mars/Base"}, "not a known time zone"),
            ({"servers": {}}, "servers must be a non-empty object"),
            ({"servers": {"postgres": {"weekly": 0, "monthly": -1, "yearly": 1}}}, "monthly must be a whole number"),
            ({"servers": {"postgres": {"weekly": True, "monthly": 1, "yearly": 1}}}, "weekly must be a whole number"),
            ({"servers": {"postgres": {"monthly": 1, "yearly": 1, "daily": 7}}}, "unknown key 'daily'"),
        ]
        pin_cases = [
            ({"server": "other"}, "server 'other' is not under servers"),
            ({"backup_id": "latest"}, "backup_id 'latest'"),
            ({"target": "forever"}, "target must be full or standalone"),
            ({"until": "31/01/2027"}, "not a YYYY-MM-DD date"),
            ({"note": " "}, "a note saying why is required"),
            ({"unitl": "2027-01-31"}, "unknown key 'unitl'"),
        ]
        for change, message in cases + [({"pins": [dict(good["pins"][0], **pin)]}, msg) for pin, msg in pin_cases]:
            with self.subTest(message=message):
                problems = ret.validate_policy(dict(good, **change))
                self.assertTrue(any(message in problem for problem in problems), problems)


class MainTest(unittest.TestCase):
    def setUp(self):
        self.env = {key: os.environ.get(key) for key in ("ENDPOINT_URL", "DESTINATION_PATH", "NTFY_URL")}
        os.environ.update({"ENDPOINT_URL": "http://rgw.test:80", "DESTINATION_PATH": DEST})
        os.environ.pop("NTFY_URL", None)

    def tearDown(self):
        for key, value in self.env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def test_dry_run_end_to_end(self):
        cli = FakeCli()
        code, out = quiet(ret.main, ["--dry-run", "--as-of", "2026-12-20"], runner=cli)
        self.assertEqual(code, 0, out)
        self.assertEqual(cli.keeps, HAND_KEEPS)
        self.assertFalse(any("--target" in call or "--release" in call for call in cli.calls))
        self.assertIn("postgres: would 1 to set, 0 to release", out)
        self.assertIn("immich: would 2 to set, 0 to release", out)

    def test_live_run_end_to_end_then_nothing_left_to_do(self):
        cli = FakeCli()
        code, out = quiet(ret.main, [], runner=cli, today=date(2026, 12, 20))
        self.assertEqual(code, 0, out)
        self.assertEqual(cli.keeps[("postgres", "20261220T020000")], "standalone")
        self.assertEqual(cli.keeps[("immich", "20261202T023000")], "standalone")
        code, out = quiet(ret.main, ["--dry-run", "--as-of", "2026-12-20"], runner=cli)
        self.assertEqual(code, 0, out)
        self.assertIn("would 0 to set, 0 to release", out)

    def test_destination_is_passed_verbatim(self):
        os.environ["DESTINATION_PATH"] = DEST.rstrip("/")
        code, out = quiet(ret.main, ["--dry-run", "--as-of", "2026-12-20", "--server", "immich"], runner=FakeCli())
        self.assertEqual(code, 1)  # FakeCli insists on the exact ObjectStore path
        os.environ["DESTINATION_PATH"] = DEST + " "
        code, out = quiet(ret.main, ["--dry-run", "--as-of", "2026-12-20"], runner=FakeCli())
        self.assertEqual(code, 1)
        self.assertIn("whitespace", out)

    def test_errors_exit_1(self):
        cli = FakeCli()
        cli.histories.clear()
        code, out = quiet(ret.main, ["--dry-run", "--as-of", "2026-12-20", "--server", "postgres"], runner=cli)
        self.assertEqual(code, 1)
        self.assertIn("ABORTED postgres", out)
        self.assertIn("ALERT: pg-backup-retention: 1 problem(s)", out)

    def test_as_of_needs_dry_run(self):
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            ret.main(["--as-of", "2027-02-01"])


if __name__ == "__main__":
    unittest.main()
