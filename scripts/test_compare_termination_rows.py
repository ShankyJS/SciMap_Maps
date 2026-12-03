"""Tests for the offline row comparator. Every ID and value here is fictitious."""

import contextlib
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).parent))
import compare_termination_rows as rows  # noqa: E402

NIH_HEADER = ("grant_id,subgrant_id,full_award_number,current_status,earliest_date_impacted,"
              "latest_date_impacted,date_reinstated,obligated_at_disruption,spent_at_disruption,current_loss")
NSF_HEADER = "grant_id,date_status,date,status,total_loss"


def nih(grant="SYN-A", sub="NA", award="SYNTH-1-A-01", status="terminated", earliest="2025-04-04",
        latest="2025-04-04", reinstated="NA", obligated="100000", spent="40000", loss="60000"):
    return ",".join((grant, sub, award, status, earliest, latest, reinstated, obligated, spent, loss))


def nsf(grant="SYN-N", kind="termination_date", when="2025-04-18", status="terminated", loss="50000"):
    return ",".join((grant, kind, when, status, loss))


class ComparatorCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)

    def write(self, side, nih_rows=None, nsf_rows=None, nih_header=NIH_HEADER, nsf_header=NSF_HEADER):
        directory = self.root / side
        directory.mkdir(exist_ok=True)
        if nih_rows is not None:
            (directory / "nih_terminations_clean.csv").write_text("\n".join([nih_header, *nih_rows]) + "\n")
        if nsf_rows is not None:
            (directory / "nsf_terminations_clean.csv").write_text("\n".join([nsf_header, *nsf_rows]) + "\n")
        return directory

    def run_pair(self, old_nih=(), new_nih=(), old_nsf=(), new_nsf=()):
        baseline = self.write("baseline", list(old_nih), list(old_nsf))
        candidate = self.write("candidate", list(new_nih), list(new_nsf))
        return rows.compare(baseline, candidate)["agencies"]

    def assertReconciles(self, result):
        c = result["counts"]
        for side in ("baseline", "candidate"):
            self.assertEqual(c["matched"] + c[f"only_in_{side}"] + c[f"flagged_{side}_rows"], c[f"{side}_rows"])


class NihTests(ComparatorCase):
    def test_award_number_revision_is_a_change_not_remove_plus_add(self):
        result = self.run_pair([nih(award="SYNTH-1-A-01")], [nih(award="SYNTH-1-A-02")])["NIH"]
        self.assertEqual(result["counts"]["only_in_baseline"], 0)
        self.assertEqual(result["counts"]["only_in_candidate"], 0)
        [change] = result["changes"]
        self.assertEqual(change["label"], "award number revised")
        self.assertEqual(change["changes"], [{"field": "full_award_number", "group": "award_number",
                                              "before": "SYNTH-1-A-01", "after": "SYNTH-1-A-02", "delta": None}])

    def test_row_without_award_number_is_still_keyed_and_its_removal_reported(self):
        result = self.run_pair([nih(grant="SYN-A", award="NA"), nih(grant="SYN-B")], [nih(grant="SYN-B")])["NIH"]
        self.assertEqual([m["key"] for m in result["membership"]], [{"grant_id": "SYN-A", "subgrant_id": None}])
        self.assertEqual(result["membership"][0]["label"], "only in baseline")
        self.assertTrue(result["coverage_complete"])

    def test_reinstatement_listed_with_status(self):
        result = self.run_pair([nih()], [nih(status="reinstated", reinstated="2026-10-14")])["NIH"]
        [change] = result["changes"]
        self.assertEqual(change["label"], "reinstated")
        self.assertEqual({c["field"] for c in change["changes"]}, {"current_status", "date_reinstated"})

    def test_cleared_reinstatement_is_labelled(self):
        result = self.run_pair([nih(reinstated="2026-10-14")], [nih()])["NIH"]
        self.assertEqual(result["changes"][0]["label"], "reinstatement cleared")

    def test_funding_only_noise_is_summarised_not_listed(self):
        old = [nih(grant=f"SYN-{i}", spent="40000", loss="60000") for i in range(5)]
        new = [nih(grant=f"SYN-{i}", spent=str(40000 + 1000 * i), loss=str(60000 - 1000 * i)) for i in range(5)]
        result = self.run_pair(old, new)["NIH"]
        self.assertEqual(result["changes"], [])
        self.assertEqual(result["counts"]["funding_only"], 4)
        self.assertEqual(result["counts"]["unchanged"], 1)
        loss = result["funding"]["loss_changes_all_matched"]
        self.assertEqual((loss["rows"], loss["up"], loss["down"]), (4, 0, 4))
        self.assertEqual((loss["median_abs_delta"], loss["max_abs_delta"]), ("2500.00", "4000.00"))

    def test_date_change_with_funding_is_listed_and_notes_funding(self):
        result = self.run_pair([nih()], [nih(latest="2026-10-09", spent="41000", loss="59000")])["NIH"]
        [change] = result["changes"]
        self.assertEqual(change["label"], "date changed")
        self.assertEqual([c["field"] for c in change["changes"]], ["latest_date_impacted"])
        self.assertTrue(change["funding_also_changed"])

    def test_numeric_spelling_and_sub_cent_residue_are_not_changes(self):
        result = self.run_pair([nih(obligated="1.25e+05", spent="40000.004", loss="85000")],
                               [nih(obligated="125000.00", spent="40000.001", loss="8.5e4")])["NIH"]
        self.assertEqual(result["counts"]["unchanged"], 1)

    def test_null_differs_from_zero(self):
        result = self.run_pair([nih(obligated="NA")], [nih(obligated="0")])["NIH"]
        self.assertEqual(result["counts"]["funding_only"], 1)

    def test_parent_replacing_subawards_carries_pipeline_reason(self):
        result = self.run_pair([nih(sub="SUB-1"), nih(sub="SUB-2")], [nih()])["NIH"]
        reasons = {(m["side"], m["key"]["subgrant_id"]): m.get("reason") for m in result["membership"]}
        self.assertIn("pipeline keeps the parent", reasons[("baseline", "SUB-1")])
        self.assertIn("pipeline keeps the parent", reasons[("baseline", "SUB-2")])
        self.assertIsNone(reasons[("candidate", None)])

    def test_duplicate_key_on_either_side_is_flagged_never_paired(self):
        for old, new in (([nih(), nih(award="SYNTH-1-A-02")], [nih()]),
                         ([nih()], [nih(), nih(award="SYNTH-1-A-02")])):
            with self.subTest(old=old, new=new):
                result = self.run_pair(old, new)["NIH"]
                self.assertEqual(result["counts"]["matched"], 0)
                self.assertEqual(result["membership"], [])
                [flag] = result["flagged"]
                self.assertIn("duplicate key", flag["reason"])
                self.assertReconciles(result)

    def test_malformed_identities_are_flagged(self):
        result = self.run_pair([nih(grant="SYN-OK")], [
            nih(grant="SYN-OK"), nih(grant="NA"), nih(grant=" SYN-PAD"), nih(grant="9.99e+06"), nih(grant="SYN-X", sub=" S"),
        ])["NIH"]
        reasons = sorted(flag["reason"] for flag in result["flagged"])
        self.assertEqual(len(reasons), 4)
        self.assertTrue(any("missing grant_id" in r for r in reasons))
        self.assertTrue(any("numerically re-serialised" in r for r in reasons))
        self.assertTrue(any("grant_id has surrounding whitespace" in r for r in reasons))
        self.assertTrue(any("subgrant_id has surrounding whitespace" in r for r in reasons))
        self.assertFalse(result["coverage_complete"])
        self.assertEqual(result["counts"]["only_in_candidate"], 0)
        self.assertReconciles(result)

    def test_invalid_value_blocks_the_key_instead_of_reporting_a_removal(self):
        for bad in (nih(loss="NaN"), nih(latest="10/09/2026"), nih(spent="unknown")):
            with self.subTest(bad=bad):
                result = self.run_pair([nih()], [bad])["NIH"]
                self.assertEqual(result["membership"], [])
                [flag] = result["flagged"]
                self.assertIn("candidate row 1: invalid", flag["reason"])
                self.assertReconciles(result)

    def test_short_row_is_flagged(self):
        result = self.run_pair([nih()], [nih(), "SYN-B,NA"])["NIH"]
        self.assertIn("has 2 cells", result["flagged"][0]["reason"])


class NsfTests(ComparatorCase):
    def test_new_reinstatement_event_row_is_membership_with_reason(self):
        result = self.run_pair(old_nsf=[nsf()], new_nsf=[nsf(), nsf(kind="reinstatement_date", when="2026-10-16",
                                                                    loss="-50000")])["NSF"]
        [member] = result["membership"]
        self.assertEqual((member["label"], member["reason"]), ("only in candidate", "reinstatement event row"))
        self.assertEqual(result["counts"]["unchanged"], 1)

    def test_event_date_move_is_a_date_change(self):
        result = self.run_pair(old_nsf=[nsf(when="2025-05-02")], new_nsf=[nsf(when="2025-05-09")])["NSF"]
        [change] = result["changes"]
        self.assertEqual((change["label"], change["changes"][0]["field"]), ("date changed", "date"))

    def test_unknown_event_kind_and_duplicates_are_flagged(self):
        result = self.run_pair(old_nsf=[nsf(), nsf()], new_nsf=[nsf(), nsf(grant="SYN-M", kind="suspension_date")])["NSF"]
        reasons = [flag["reason"] for flag in result["flagged"]]
        self.assertTrue(any("unknown date_status" in r for r in reasons))
        self.assertTrue(any("duplicate key in baseline (2 rows)" in r for r in reasons))
        self.assertReconciles(result)

    def test_funding_only(self):
        result = self.run_pair(old_nsf=[nsf()], new_nsf=[nsf(loss="48500")])["NSF"]
        self.assertEqual(result["counts"]["funding_only"], 1)
        self.assertEqual(result["changes"], [])


class AvailabilityTests(ComparatorCase):
    def test_missing_baseline_directory_is_not_available_not_no_change(self):
        candidate = self.write("candidate", [nih()], [nsf()])
        report = rows.compare(self.root / "absent", candidate)
        for agency in ("NIH", "NSF"):
            self.assertEqual(report["agencies"][agency]["status"], "not_available")
            self.assertIn("baseline input directory is missing", report["agencies"][agency]["reason"])
        self.assertIn("NOT AVAILABLE", rows.format_text(report))

    def test_missing_baseline_file_or_columns_is_incompatible_per_agency(self):
        self.write("baseline", nih_rows=["SYN-A,NA"], nih_header="grant_id,subgrant_id")
        candidate = self.write("candidate", [nih()], [nsf()])
        agencies = rows.compare(self.root / "baseline", candidate)["agencies"]
        self.assertIn("lacks required columns: full_award_number", agencies["NIH"]["reason"])
        self.assertIn("baseline nsf_terminations_clean.csv is missing", agencies["NSF"]["reason"])

    def test_duplicate_header_is_incompatible(self):
        self.write("baseline", [nih()], [nsf()], nsf_header=NSF_HEADER + ",status")
        candidate = self.write("candidate", [nih()], [nsf()])
        agencies = rows.compare(self.root / "baseline", candidate)["agencies"]
        self.assertEqual(agencies["NIH"]["status"], "compared")
        self.assertIn("duplicate column names", agencies["NSF"]["reason"])

    def test_unusable_candidate_fails(self):
        baseline = self.write("baseline", [nih()], [nsf()])
        candidate = self.write("candidate", [nih()])
        with self.assertRaises(SystemExit):
            rows.compare(baseline, candidate)


class CommandTests(ComparatorCase):
    def test_demo_command_prints_labelled_synthetic_result(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(rows.main(["--demo"]), 0)
        text = out.getvalue()
        self.assertIn("SYNTHETIC DEMO", text)
        self.assertIn("award number revised   SYN-NIH-0001 / parent", text)
        self.assertIn("only in candidate      SYN-NSF-0002 / reinstatement_date  [reinstatement event row]", text)
        self.assertIn("Funding-only changes: 4 rows", text)

    def test_real_run_requires_private_output_and_keeps_keys_out_of_stdout(self):
        baseline = self.write("baseline", [nih(grant="SYN-SECRET-1")], [nsf()])
        candidate = self.write("candidate", [nih(grant="SYN-SECRET-1", award="SYNTH-1-A-02")], [nsf()])
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            rows.main(["--baseline", str(baseline), "--candidate", str(candidate)])
        output = self.root / "private-out"
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rows.main(["--baseline", str(baseline), "--candidate", str(candidate), "--output", str(output)])
        self.assertNotIn("SYN-SECRET-1", out.getvalue())
        report = json.loads((output / "row-comparison.json").read_text())
        self.assertFalse(report["synthetic"])
        self.assertEqual(report["agencies"]["NIH"]["changes"][0]["key"]["grant_id"], "SYN-SECRET-1")
        self.assertNotIn("SYNTHETIC", (output / "row-comparison.txt").read_text())
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            rows.main(["--baseline", str(baseline), "--candidate", str(candidate), "--output", str(output)])


if __name__ == "__main__":
    unittest.main()
