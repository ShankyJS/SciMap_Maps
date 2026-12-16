#!/usr/bin/env python3
"""Compare two cleaned termination runs row by row, offline and privately.

Inputs are two directories holding the scientific run's cleaned CSVs
(``nih_terminations_clean.csv`` and ``nsf_terminations_clean.csv``). The
comparator matches exact identity keys only:

* NIH: ``(grant_id, subgrant_id)``; a null ``subgrant_id`` is the parent award.
  ``full_award_number`` is a compared field, so a revised award number is a
  change to the same record, not a removal plus an addition.
* NSF: ``(grant_id, date_status)``; ``date_status`` must be
  ``termination_date`` or ``reinstatement_date``; the event ``date`` is a
  compared field.

Rows whose identity is malformed, whose key appears more than once on either
side, or whose compared values cannot be parsed are flagged and never paired.
"Only in baseline" / "only in candidate" describe the two compared inputs; they
are not claims that an award was issued or deleted.

Funding fields move on many rows every week, so funding-only differences are
summarised as counts and a distribution; the rows listed individually are
membership, award-number, status and date changes.

This command is read-only and offline, and the daily workflow does not run it.
Real comparisons write keys and values only to a new private ``--output``
directory. ``termination_grant_diff.py`` reuses the field list and row reader
for the public release comparison described in
``docs/daily-termination-operations.md``.

``--demo`` runs the bundled synthetic fixtures, whose IDs and values are
fictitious.
"""

from __future__ import annotations

import argparse
import csv
import json
import re
import statistics
import sys
from dataclasses import dataclass, field
from datetime import date
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from pathlib import Path

SCHEMA_VERSION = 1
NULL_TOKENS = frozenset({"", "NA"})
CENT = Decimal("0.01")
DATE_PATTERN = re.compile(r"^\d{4}-\d{2}-\d{2}$")
# A number-like ID spelled as a float/exponent was re-serialised by a numeric
# reader (e.g. 2412345 -> 2.412345e+06); matching it would be a guess.
NUMERIC_RESERIALISED = re.compile(r"^[+-]?\d+(\.\d*)?[eE][+-]?\d+$|^[+-]?\d+\.\d*$")
DEMO_DIR = Path(__file__).with_name("fixtures") / "row-comparison-demo"


@dataclass(frozen=True)
class Field:
    name: str
    kind: str  # text | date | money
    group: str  # award_number | status | date | funding


@dataclass(frozen=True)
class AgencySpec:
    agency: str
    filename: str
    key: tuple[str, str]
    fields: tuple[Field, ...]
    loss_field: str
    allowed_kinds: frozenset[str] | None = None  # allowed values of the second key part

    @property
    def required_columns(self) -> tuple[str, ...]:
        return self.key + tuple(f.name for f in self.fields)


AGENCIES = (
    AgencySpec(
        agency="NIH",
        filename="nih_terminations_clean.csv",
        key=("grant_id", "subgrant_id"),
        fields=(
            Field("full_award_number", "text", "award_number"),
            Field("current_status", "text", "status"),
            Field("earliest_date_impacted", "date", "date"),
            Field("latest_date_impacted", "date", "date"),
            Field("date_reinstated", "date", "date"),
            Field("obligated_at_disruption", "money", "funding"),
            Field("spent_at_disruption", "money", "funding"),
            Field("current_loss", "money", "funding"),
        ),
        loss_field="current_loss",
    ),
    AgencySpec(
        agency="NSF",
        filename="nsf_terminations_clean.csv",
        key=("grant_id", "date_status"),
        fields=(
            Field("date", "date", "date"),
            Field("status", "text", "status"),
            Field("total_loss", "money", "funding"),
        ),
        loss_field="total_loss",
        allowed_kinds=frozenset({"termination_date", "reinstatement_date"}),
    ),
)


class InputUnavailable(Exception):
    """The agency comparison cannot run; the reason is reported, never hidden."""


@dataclass
class Row:
    number: int  # 1-based data row number in the CSV (header excluded)
    key: tuple[str, str | None] | None = None
    values: dict[str, object] = field(default_factory=dict)
    problems: list[str] = field(default_factory=list)


def _parse_value(kind: str, raw: str) -> object:
    if raw in NULL_TOKENS:
        return None
    if kind == "text":
        return raw
    if kind == "date":
        if not DATE_PATTERN.match(raw):
            raise ValueError("not an ISO date")
        return date.fromisoformat(raw)
    try:
        value = Decimal(raw)
    except InvalidOperation as error:
        raise ValueError("not a number") from error
    if not value.is_finite():
        raise ValueError("not a finite number")
    return value.quantize(CENT, rounding=ROUND_HALF_UP)


def _identity(spec: AgencySpec, record: dict[str, str]) -> tuple[tuple[str, str | None] | None, list[str]]:
    grant_id = record["grant_id"]
    second_name = spec.key[1]
    second = record[second_name]
    problems = []
    if grant_id in NULL_TOKENS:
        problems.append("missing grant_id")
    elif grant_id != grant_id.strip():
        problems.append("grant_id has surrounding whitespace")
    elif NUMERIC_RESERIALISED.match(grant_id):
        problems.append("grant_id looks numerically re-serialised")
    if second in NULL_TOKENS:
        if spec.allowed_kinds is not None:
            problems.append(f"missing {second_name}")
        second_value = None
    else:
        second_value = second
        if second != second.strip():
            problems.append(f"{second_name} has surrounding whitespace")
        elif spec.allowed_kinds is not None and second not in spec.allowed_kinds:
            problems.append(f"unknown {second_name}")
    return (None if problems else (grant_id, second_value)), problems


def read_rows(spec: AgencySpec, path: Path, side: str) -> list[Row]:
    if not path.is_file():
        raise InputUnavailable(f"{side} {spec.filename} is missing")
    with path.open(encoding="utf-8-sig", newline="") as handle:
        reader = csv.reader(handle)
        header = next(reader, None)
        if header is None:
            raise InputUnavailable(f"{side} {spec.filename} is empty")
        if len(set(header)) != len(header):
            raise InputUnavailable(f"{side} {spec.filename} has duplicate column names")
        missing = [name for name in spec.required_columns if name not in header]
        if missing:
            raise InputUnavailable(f"{side} {spec.filename} lacks required columns: {', '.join(missing)}")
        rows = []
        for number, cells in enumerate(reader, start=1):
            row = Row(number)
            if len(cells) != len(header):
                row.problems.append(f"has {len(cells)} cells, header has {len(header)}")
                rows.append(row)
                continue
            record = dict(zip(header, cells))
            row.key, row.problems = _identity(spec, record)
            for item in spec.fields:
                try:
                    row.values[item.name] = _parse_value(item.kind, record[item.name])
                except ValueError as error:
                    row.problems.append(f"invalid {item.name}: {error}")
            rows.append(row)
    return rows


def _render(value: object) -> str | None:
    if value is None:
        return None
    if isinstance(value, Decimal):
        return f"{value:.2f}"
    return str(value)


def _key_json(spec: AgencySpec, key: tuple[str, str | None]) -> dict[str, str | None]:
    return {spec.key[0]: key[0], spec.key[1]: key[1]}


def _group(rows: list[Row]) -> dict[tuple[str, str | None], list[Row]]:
    groups: dict[tuple[str, str | None], list[Row]] = {}
    for row in rows:
        if row.key is not None:
            groups.setdefault(row.key, []).append(row)
    return groups


def _label(changes: list[dict]) -> str:
    groups = {change["group"] for change in changes}
    reinstatement = next((c for c in changes if c["field"] == "date_reinstated"), None)
    if reinstatement and reinstatement["before"] is None:
        return "reinstated"
    if reinstatement and reinstatement["after"] is None:
        return "reinstatement cleared"
    labels = {"award_number": "award number revised", "status": "status changed", "date": "date changed"}
    return "; ".join(labels[g] for g in ("award_number", "status", "date") if g in groups)


def _membership_reason(spec: AgencySpec, key, side: str, only_other: set) -> str | None:
    if spec.agency == "NSF" and key[1] == "reinstatement_date":
        return "reinstatement event row"
    if spec.agency == "NIH":
        grant_id, subgrant_id = key
        parent = (grant_id, None)
        if side == "baseline" and subgrant_id is not None and parent in only_other:
            return "parent row only in candidate; the pipeline keeps the parent and drops its subawards"
        if side == "candidate" and subgrant_id is not None and parent in only_other:
            return "parent row only in baseline; subawards are kept when no parent row is present"
    return None


def compare_agency(spec: AgencySpec, baseline_dir: Path | None, candidate_dir: Path) -> dict:
    candidate_rows = read_rows(spec, candidate_dir / spec.filename, "candidate")
    result: dict = {
        "agency": spec.agency,
        "key": list(spec.key),
        "fields": [f.name for f in spec.fields],
    }
    try:
        if baseline_dir is None or not baseline_dir.is_dir():
            raise InputUnavailable("baseline input directory is missing")
        baseline_rows = read_rows(spec, baseline_dir / spec.filename, "baseline")
    except InputUnavailable as error:
        result.update(status="not_available", reason=str(error), counts={"candidate_rows": len(candidate_rows)})
        return result

    sides = {"baseline": baseline_rows, "candidate": candidate_rows}
    groups = {side: _group(rows) for side, rows in sides.items()}
    flagged: list[dict] = []
    for side, rows in sides.items():
        for row in rows:
            if row.key is None:
                flagged.append({"reason": "malformed identity: " + "; ".join(row.problems),
                                "side": side, "row": row.number, "key": None})

    changed: list[dict] = []
    funding_only: list[dict] = []
    unchanged = 0
    only = {"baseline": [], "candidate": []}
    deltas = []  # loss-field movement across every matched pair
    flagged_rows = {side: sum(1 for row in rows if row.key is None) for side, rows in sides.items()}

    for key in sorted(set(groups["baseline"]) | set(groups["candidate"]), key=lambda k: (k[0], k[1] or "")):
        old = groups["baseline"].get(key, [])
        new = groups["candidate"].get(key, [])
        reasons = []
        for side, members in (("baseline", old), ("candidate", new)):
            if len(members) > 1:
                reasons.append(f"duplicate key in {side} ({len(members)} rows)")
            for row in members:
                reasons += [f"{side} row {row.number}: {problem}" for problem in row.problems]
        if reasons:
            flagged.append({"reason": "; ".join(reasons), "side": None, "row": None,
                            "key": _key_json(spec, key)})
            flagged_rows["baseline"] += len(old)
            flagged_rows["candidate"] += len(new)
            continue
        if not old or not new:
            only["candidate" if new else "baseline"].append(key)
            continue
        before, after = old[0].values, new[0].values
        if None not in (before[spec.loss_field], after[spec.loss_field]) and before[spec.loss_field] != after[spec.loss_field]:
            deltas.append(after[spec.loss_field] - before[spec.loss_field])
        changes = [
            {"field": f.name, "group": f.group, "before": _render(before[f.name]), "after": _render(after[f.name]),
             "delta": (_render(after[f.name] - before[f.name])
                       if f.kind == "money" and before[f.name] is not None and after[f.name] is not None else None)}
            for f in spec.fields if before[f.name] != after[f.name]
        ]
        if not changes:
            unchanged += 1
            continue
        item = {"key": _key_json(spec, key), "changes": changes}
        if all(change["group"] == "funding" for change in changes):
            funding_only.append(item)
        else:
            item["label"] = _label(changes)
            item["changes"] = [c for c in changes if c["group"] != "funding"]
            item["funding_also_changed"] = any(c["group"] == "funding" for c in changes)
            changed.append(item)

    membership = []
    only_sets = {side: set(keys) for side, keys in only.items()}
    for side in ("baseline", "candidate"):
        other = "candidate" if side == "baseline" else "baseline"
        for key in only[side]:
            row = groups[side][key][0]
            reason = _membership_reason(spec, key, side, only_sets[other])
            membership.append({
                "side": side,
                "label": f"only in {side}",
                "key": _key_json(spec, key),
                "values": {f.name: _render(row.values[f.name]) for f in spec.fields if f.group != "funding"},
                **({"reason": reason} if reason else {}),
            })

    funding_fields: dict[str, int] = {}
    for item in funding_only:
        for change in item["changes"]:
            funding_fields[change["field"]] = funding_fields.get(change["field"], 0) + 1
    funding = {
        "funding_only_rows": len(funding_only),
        "changed_field_counts": dict(sorted(funding_fields.items())),
        "loss_field": spec.loss_field,
        "loss_changes_all_matched": {
            "rows": len(deltas),
            "up": sum(1 for d in deltas if d > 0),
            "down": sum(1 for d in deltas if d < 0),
            "median_abs_delta": _render(statistics.median(abs(d) for d in deltas)) if deltas else None,
            "max_abs_delta": _render(max(abs(d) for d in deltas)) if deltas else None,
        },
    }

    counts = {
        "baseline_rows": len(baseline_rows),
        "candidate_rows": len(candidate_rows),
        "matched": unchanged + len(changed) + len(funding_only),
        "unchanged": unchanged,
        "listed_changes": len(changed),
        "funding_only": len(funding_only),
        "only_in_baseline": len(only["baseline"]),
        "only_in_candidate": len(only["candidate"]),
        "flagged_baseline_rows": flagged_rows["baseline"],
        "flagged_candidate_rows": flagged_rows["candidate"],
    }
    for side in ("baseline", "candidate"):
        accounted = counts["matched"] + counts[f"only_in_{side}"] + counts[f"flagged_{side}_rows"]
        if accounted != counts[f"{side}_rows"]:  # pragma: no cover - conservation guard
            raise AssertionError(f"{spec.agency} {side} rows do not reconcile: {accounted} != {counts[f'{side}_rows']}")
    result.update(
        status="compared",
        counts=counts,
        coverage_complete=not any(f["key"] is None for f in flagged),
        membership=membership,
        changes=changed,
        flagged=flagged,
        funding=funding,
    )
    return result


def compare(baseline_dir: Path | None, candidate_dir: Path, synthetic: bool = False) -> dict:
    if not candidate_dir.is_dir():
        raise SystemExit(f"candidate directory not found: {candidate_dir}")
    report = {
        "schema_version": SCHEMA_VERSION,
        "synthetic": synthetic,
        "baseline": str(baseline_dir) if baseline_dir else None,
        "candidate": str(candidate_dir),
        "agencies": {},
    }
    for spec in AGENCIES:
        try:
            report["agencies"][spec.agency] = compare_agency(spec, baseline_dir, candidate_dir)
        except InputUnavailable as error:
            raise SystemExit(f"candidate input unusable: {error}") from None
    return report


def _key_text(key: dict | None) -> str:
    if key is None:
        return "(no usable key)"
    first, second = key.items()
    return f"{first[1]} / {second[1] if second[1] is not None else 'parent'}"


def _money(text: str | None) -> str:
    if text is None:
        return "-"
    value = Decimal(text)
    return f"{'-' if value < 0 else ''}${abs(value):,.2f}"


def _rows(count: int) -> str:
    return f"{count} row{'' if count == 1 else 's'}"


def format_text(report: dict) -> str:
    lines = ["SCIMaP private row comparison (offline)"]
    if report["synthetic"]:
        lines.append("SYNTHETIC DEMO - fictitious IDs and values; not a real weekly comparison.")
    lines += [
        f"Baseline:  {report['baseline'] or '(none)'}",
        f"Candidate: {report['candidate']}",
        "'Only in baseline/candidate' means present in one compared input only; not a new or deleted award.",
    ]
    for agency, result in report["agencies"].items():
        key = ", ".join(result["key"])
        lines += ["", f"{agency}  key ({key})"]
        if result["status"] != "compared":
            lines.append(f"  NOT AVAILABLE: {result['reason']} (this is not 'no changes')")
            continue
        c = result["counts"]
        lines.append(f"  rows: baseline {c['baseline_rows']}, candidate {c['candidate_rows']}")
        lines.append(
            f"  matched {c['matched']} (unchanged {c['unchanged']}, listed changes {c['listed_changes']}, "
            f"funding-only {c['funding_only']}); only in baseline {c['only_in_baseline']}; "
            f"only in candidate {c['only_in_candidate']}; flagged rows {c['flagged_baseline_rows']} baseline / "
            f"{c['flagged_candidate_rows']} candidate"
        )
        if not result["coverage_complete"]:
            lines.append("  Coverage incomplete: some rows have no usable key, so one-sided rows may be affected.")
        lines.append("  Listed changes (membership, award number, status, date):")
        if not result["membership"] and not result["changes"]:
            lines.append("    none")
        for item in result["membership"]:
            reason = f"  [{item['reason']}]" if "reason" in item else ""
            lines.append(f"    {item['label']:<22} {_key_text(item['key'])}{reason}")
        for item in result["changes"]:
            detail = "; ".join(f"{ch['field']} {ch['before'] or '(none)'} -> {ch['after'] or '(none)'}"
                               for ch in item["changes"])
            extra = " (+ funding)" if item["funding_also_changed"] else ""
            lines.append(f"    {item['label']:<22} {_key_text(item['key'])}  {detail}{extra}")
        lines.append("  Flagged, not compared (no guessed pairing):")
        if not result["flagged"]:
            lines.append("    none")
        for item in result["flagged"]:
            where = _key_text(item["key"]) if item["key"] else f"{item['side']} row {item['row']}"
            lines.append(f"    {where}: {item['reason']}")
        f = result["funding"]
        loss = f["loss_changes_all_matched"]
        fields = ", ".join(f"{name} {count}" for name, count in f["changed_field_counts"].items()) or "none"
        lines.append(f"  Funding-only changes: {_rows(f['funding_only_rows'])}, not listed (fields: {fields})")
        lines.append(
            f"  All matched rows: {f['loss_field']} moved on {_rows(loss['rows'])}: up {loss['up']}, down {loss['down']}, "
            f"median |change| {_money(loss['median_abs_delta'])}, max |change| {_money(loss['max_abs_delta'])}"
        )
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--demo", action="store_true", help="compare the bundled synthetic fixtures and print the result")
    parser.add_argument("--baseline", type=Path, help="directory with the previous validated cleaned CSVs")
    parser.add_argument("--candidate", type=Path, help="directory with the candidate cleaned CSVs")
    parser.add_argument("--output", type=Path,
                        help="new private directory for row-comparison.txt/.json (required unless --demo)")
    args = parser.parse_args(argv)

    if args.demo:
        if args.baseline or args.candidate:
            parser.error("--demo uses the bundled synthetic fixtures; do not pass --baseline/--candidate")
        baseline, candidate = DEMO_DIR / "baseline", DEMO_DIR / "candidate"
    else:
        if not args.candidate or not args.output:
            parser.error("--candidate and --output are required unless --demo is given")
        baseline, candidate = args.baseline, args.candidate
    if args.output and args.output.exists():
        parser.error(f"refusing to overwrite existing output: {args.output}")

    report = compare(baseline, candidate, synthetic=args.demo)
    if args.demo:
        repo = Path(__file__).resolve().parent.parent
        report["baseline"] = str(baseline.resolve().relative_to(repo))
        report["candidate"] = str(candidate.resolve().relative_to(repo))
    text = format_text(report)
    if args.output:
        args.output.mkdir(parents=True)
        (args.output / "row-comparison.txt").write_text(text, encoding="utf-8")
        (args.output / "row-comparison.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    if args.demo:
        sys.stdout.write(text)
    else:
        # Real keys and values stay in the private output directory, not in logs.
        for agency, result in report["agencies"].items():
            summary = result["counts"] if result["status"] == "compared" else result["reason"]
            print(f"{agency}: {result['status']}: {json.dumps(summary)}")
        print(f"wrote {args.output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
