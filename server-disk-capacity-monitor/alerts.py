#!/usr/bin/env python3
"""Server disk capacity monitor.

Reads daily disk/inode snapshots (CSV) and capacity rules (JSON) and prints
one line per alert that fired, ordered by date then rule id:

    python alerts.py disk_usage.csv rules.json

Only the Python standard library is used (Python 3.9+); nothing to install.

Design decisions for messy real-world data (also covered by tests):

* Rows may be out of order; they are sorted by host, then date.
* A duplicate (host, date) row replaces the earlier one ("last wins"), so an
  exact duplicate cannot invent a zero-growth day and a corrected snapshot
  supersedes the original.
* Blank lines, a UTF-8 BOM, surrounding whitespace and CRLF endings are
  tolerated. A malformed row (bad date, non-numeric or non-finite number,
  empty host, negative used_gb) is skipped with a warning on stderr; alerts
  still go to stdout. A missing required CSV column, an unreadable file or
  invalid JSON is a hard error (exit 2), because guessing would be worse.
* total_gb <= 0 makes percentages undefined for that day, but the row is kept
  so used_gb-based growth rules can still use it. used_gb > total_gb is kept
  as-is (utilization above 100%, negative remaining space).
* A missing/empty inode_pct only disables inode_divergence for that day.
* "Daily" means consecutive calendar days. A gap in dates breaks a
  daily_growth_gb streak and makes a days_to_full window unevaluable until
  enough consecutive days exist again; a jump across a gap is not a daily
  increase. Edge-triggered state (utilization hysteresis, days_to_full,
  inode_divergence) is remembered across gaps, so an alert does not re-fire
  merely because a day of data is missing.
* days_to_full and inode_divergence are edge-triggered: they fire on the
  first day the condition becomes true (including the first day it can be
  evaluated / first observation), stay quiet while it remains true, and can
  fire again after it has been false.
* All arithmetic uses Decimal, parsed from the original text, so an exact
  boundary hit (e.g. 58/200 = 29%) is not lost to binary floating point
  (58/200*100 == 28.999999999999996 as a float).
* Rule ids sort numerically when they are numbers ("2" before "10") and
  lexicographically otherwise. An invalid rule (unknown type, missing or
  out-of-range field) is skipped with a warning on stderr.
"""

from __future__ import annotations

import argparse
import csv
import json
import sys
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation

REQUIRED_COLUMNS = ("date", "host", "used_gb", "total_gb", "inode_pct")
ONE_DAY = timedelta(days=1)


@dataclass(frozen=True)
class Snapshot:
    day: date
    host: str
    used_gb: Decimal
    total_gb: Decimal
    inode_pct: Decimal | None  # None when the cell was empty

    @property
    def utilization_pct(self) -> Decimal | None:
        """Disk utilization %, or None when total_gb makes it undefined."""
        if self.total_gb <= 0:
            return None
        return self.used_gb * 100 / self.total_gb


@dataclass(frozen=True)
class Alert:
    day: date
    rule_id: str
    rule_index: int  # position in the rules file; stable tie-breaker
    host: str
    message: str  # the part after "date id host "

    def sort_key(self):
        return (self.day, _id_sort_key(self.rule_id), self.rule_index)

    def __str__(self) -> str:
        return f"{self.day.isoformat()} {self.rule_id} {self.host} {self.message}"


def _id_sort_key(rule_id: str):
    """Numeric ids sort by value, before any non-numeric ids."""
    try:
        return (0, Decimal(rule_id), rule_id)
    except InvalidOperation:
        return (1, Decimal(0), rule_id)


def _fmt(value: Decimal) -> str:
    """Format a Decimal without trailing zeros: 85.0 -> '85', 85.50 -> '85.5'."""
    text = format(value.normalize(), "f")
    return "0" if text in ("-0", "") else text


def _parse_decimal(raw, field: str) -> Decimal:
    """Parse a finite Decimal from CSV/JSON input, raising ValueError."""
    if isinstance(raw, bool) or raw is None:
        raise ValueError(f"{field} is missing")
    text = str(raw).strip().rstrip("%").strip()
    if not text:
        raise ValueError(f"{field} is empty")
    try:
        value = Decimal(text)
    except InvalidOperation:
        raise ValueError(f"{field} is not a number: {raw!r}") from None
    if not value.is_finite():  # Decimal happily parses 'NaN' / 'Infinity'
        raise ValueError(f"{field} is not finite: {raw!r}")
    return value


def _parse_positive_int(raw, field: str) -> int:
    value = _parse_decimal(raw, field)
    if value != value.to_integral_value() or value < 1:
        raise ValueError(f"{field} must be a positive integer: {raw!r}")
    return int(value)


def warn(message: str) -> None:
    print(f"warning: {message}", file=sys.stderr)


# --------------------------------------------------------------------------
# Input loading
# --------------------------------------------------------------------------

def load_snapshots(path: str) -> dict[str, list[Snapshot]]:
    """Load the CSV into {host: [snapshots sorted by date]}.

    Raises ValueError/OSError for problems that make the whole file unusable;
    individual bad rows are skipped with a warning.
    """
    by_host_date: dict[tuple[str, date], Snapshot] = {}
    # utf-8-sig strips a BOM; newline="" is what the csv module asks for.
    with open(path, newline="", encoding="utf-8-sig") as handle:
        reader = csv.DictReader(handle)
        if reader.fieldnames is None:
            raise ValueError(f"{path}: file is empty, expected a header row")
        # Tolerate " date , host , ..." style headers.
        reader.fieldnames = [(name or "").strip() for name in reader.fieldnames]
        missing = [c for c in REQUIRED_COLUMNS if c not in reader.fieldnames]
        if missing:
            raise ValueError(
                f"{path}: missing required column(s): {', '.join(missing)}"
            )
        for line_no, row in enumerate(reader, start=2):
            if row is None or all(
                value is None or str(value).strip() == ""
                for value in row.values()
            ):
                continue  # blank line
            try:
                snapshot = _parse_row(row)
            except ValueError as exc:
                warn(f"{path}:{line_no}: skipping row ({exc})")
                continue
            # Last row wins for a duplicated (host, date).
            by_host_date[(snapshot.host, snapshot.day)] = snapshot

    by_host: dict[str, list[Snapshot]] = {}
    for snapshot in by_host_date.values():
        by_host.setdefault(snapshot.host, []).append(snapshot)
    for snapshots in by_host.values():
        snapshots.sort(key=lambda s: s.day)
    return by_host


def _parse_row(row: dict) -> Snapshot:
    host = str(row.get("host") or "").strip()
    if not host:
        raise ValueError("host is empty")
    raw_day = str(row.get("date") or "").strip()
    try:
        day = date.fromisoformat(raw_day)
    except ValueError:
        raise ValueError(f"date is not YYYY-MM-DD: {raw_day!r}") from None
    used_gb = _parse_decimal(row.get("used_gb"), "used_gb")
    if used_gb < 0:
        raise ValueError(f"used_gb is negative: {used_gb}")
    total_gb = _parse_decimal(row.get("total_gb"), "total_gb")
    raw_inode = row.get("inode_pct")
    if raw_inode is None or str(raw_inode).strip() == "":
        inode_pct = None
    else:
        inode_pct = _parse_decimal(raw_inode, "inode_pct")
    return Snapshot(day, host, used_gb, total_gb, inode_pct)


def load_rules(path: str) -> list[dict]:
    """Load and validate the JSON rules file; bad rules are skipped."""
    with open(path, encoding="utf-8-sig") as handle:
        # parse_float=Decimal keeps thresholds like 85.5 exact.
        data = json.load(handle, parse_float=Decimal)
    if isinstance(data, dict) and isinstance(data.get("rules"), list):
        data = data["rules"]
    if not isinstance(data, list):
        raise ValueError(f"{path}: expected a JSON list of rules")

    rules = []
    for index, raw in enumerate(data):
        try:
            rules.append(_validate_rule(raw, index))
        except ValueError as exc:
            warn(f"{path}: skipping rule #{index + 1} ({exc})")
    return rules


def _validate_rule(raw, index: int) -> dict:
    if not isinstance(raw, dict):
        raise ValueError("rule is not a JSON object")
    if raw.get("id") is None or str(raw["id"]).strip() == "":
        raise ValueError("rule has no id")
    host = str(raw.get("host") or "").strip()
    if not host:
        raise ValueError("rule has no host")
    rule = {
        "id": str(raw["id"]).strip(),
        "host": host,
        "type": str(raw.get("type") or "").strip(),
        "index": index,
    }
    kind = rule["type"]
    if kind == "utilization_pct":
        rule["threshold_pct"] = _parse_decimal(
            raw.get("threshold_pct"), "threshold_pct"
        )
        hysteresis = raw.get("hysteresis_pct", 0)
        rule["hysteresis_pct"] = _parse_decimal(hysteresis, "hysteresis_pct")
        if rule["hysteresis_pct"] < 0:
            raise ValueError("hysteresis_pct must not be negative")
    elif kind == "daily_growth_gb":
        rule["min_delta_gb"] = _parse_decimal(
            raw.get("min_delta_gb"), "min_delta_gb"
        )
        rule["streak_days"] = _parse_positive_int(
            raw.get("streak_days"), "streak_days"
        )
    elif kind == "days_to_full":
        rule["lookback_days"] = _parse_positive_int(
            raw.get("lookback_days"), "lookback_days"
        )
        rule["max_days_left"] = _parse_decimal(
            raw.get("max_days_left"), "max_days_left"
        )
    elif kind == "inode_divergence":
        rule["min_gap_pct"] = _parse_decimal(raw.get("min_gap_pct"), "min_gap_pct")
    else:
        raise ValueError(f"unknown rule type: {kind!r}")
    return rule


# --------------------------------------------------------------------------
# Rule evaluation. Each evaluator takes one host's date-sorted snapshots and
# yields Alerts. State is per rule, so several rules may target one host.
# --------------------------------------------------------------------------

def _eval_utilization(rule, snapshots):
    threshold = rule["threshold_pct"]
    rearm_below = threshold - rule["hysteresis_pct"]
    armed = True
    for snap in snapshots:
        util = snap.utilization_pct
        if util is None:
            continue  # undefined that day; keep the armed/disarmed state
        if armed and util >= threshold:
            yield Alert(
                snap.day, rule["id"], rule["index"], snap.host,
                f"utilization_pct >= {_fmt(threshold)}%",
            )
            armed = False
        elif not armed and util < rearm_below:
            # Strictly below: sitting exactly on threshold-hysteresis does
            # not re-arm the rule.
            armed = True


def _eval_daily_growth(rule, snapshots):
    min_delta = rule["min_delta_gb"]
    streak_needed = rule["streak_days"]
    streak = 0  # consecutive qualifying daily increases ending yesterday
    previous = None
    for snap in snapshots:
        if previous is not None and snap.day - previous.day == ONE_DAY:
            delta = snap.used_gb - previous.used_gb
            if delta >= min_delta:
                streak += 1
                # Fire only on the day the streak first reaches the required
                # length, not on every later day it stays active.
                if streak == streak_needed:
                    yield Alert(
                        snap.day, rule["id"], rule["index"], snap.host,
                        f"daily_growth_gb >= {_fmt(min_delta)}GB "
                        f"({streak_needed}d)",
                    )
            else:
                streak = 0
        else:
            # First snapshot, or a gap: no daily increase can be claimed.
            streak = 0
        previous = snap


def _eval_days_to_full(rule, snapshots):
    lookback = rule["lookback_days"]
    max_days_left = rule["max_days_left"]
    was_true = False  # condition state on the last evaluable day
    for i, snap in enumerate(snapshots):
        if i < lookback:
            continue  # not enough transitions yet
        window = snapshots[i - lookback : i + 1]
        if any(
            later.day - earlier.day != ONE_DAY
            for earlier, later in zip(window, window[1:])
        ):
            continue  # a gap inside the window: not evaluable today
        # Average daily growth over the lookback transitions. The deltas
        # telescope, but summing them keeps the meaning explicit.
        growth = sum(
            later.used_gb - earlier.used_gb
            for earlier, later in zip(window, window[1:])
        )
        if snap.total_gb <= 0:
            continue
        remaining = snap.total_gb - snap.used_gb
        # remaining / (growth/lookback) <= max_days_left, rearranged to
        # avoid a division (and any rounding) in the comparison.
        condition = growth > 0 and remaining * lookback <= max_days_left * growth
        if condition and not was_true:
            yield Alert(
                snap.day, rule["id"], rule["index"], snap.host,
                f"days_to_full <= {_fmt(max_days_left)}d ({lookback}d)",
            )
        was_true = condition


def _eval_inode_divergence(rule, snapshots):
    min_gap = rule["min_gap_pct"]
    was_above = False  # gap state on the last day it could be measured
    for snap in snapshots:
        util = snap.utilization_pct
        if util is None or snap.inode_pct is None:
            continue  # unmeasurable that day; keep the previous state
        above = (snap.inode_pct - util) >= min_gap
        if above and not was_above:
            yield Alert(
                snap.day, rule["id"], rule["index"], snap.host,
                f"inode_divergence >= {_fmt(min_gap)}%",
            )
        was_above = above


_EVALUATORS = {
    "utilization_pct": _eval_utilization,
    "daily_growth_gb": _eval_daily_growth,
    "days_to_full": _eval_days_to_full,
    "inode_divergence": _eval_inode_divergence,
}


def evaluate(snapshots_by_host: dict, rules: list[dict]) -> list[Alert]:
    alerts: list[Alert] = []
    for rule in rules:
        snapshots = snapshots_by_host.get(rule["host"], [])
        alerts.extend(_EVALUATORS[rule["type"]](rule, snapshots))
    alerts.sort(key=Alert.sort_key)
    return alerts


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="Print disk-capacity alerts that fired, one per line."
    )
    parser.add_argument("disk_usage_csv", help="CSV of daily snapshots")
    parser.add_argument("rules_json", help="JSON list of alert rules")
    args = parser.parse_args(argv)

    try:
        snapshots_by_host = load_snapshots(args.disk_usage_csv)
        rules = load_rules(args.rules_json)
    except (OSError, ValueError) as exc:
        # json.JSONDecodeError is a ValueError; keep the message, drop the
        # traceback. Nothing is printed to stdout in this case.
        print(f"error: {exc}", file=sys.stderr)
        return 2

    for alert in evaluate(snapshots_by_host, rules):
        print(alert)
    return 0


if __name__ == "__main__":
    sys.exit(main())
