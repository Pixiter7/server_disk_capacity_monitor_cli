#!/usr/bin/env python3
"""Tests for alerts.py. Run with:  python -m unittest test_alerts -v

The cases are grouped by rule, then by messy-input handling. Where the
specification leaves a behaviour open (missing days, duplicates, first-day
divergence, ...), the test name states the policy this tool implements, so
the tests double as the record of those decisions.
"""

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import alerts

HERE = Path(__file__).resolve().parent
HEADER = "date,host,used_gb,total_gb,inode_pct\n"


def run_tool(csv_text, rules):
    """Run the loaders + evaluator over in-memory inputs; return alert lines."""
    with tempfile.TemporaryDirectory() as tmp:
        csv_path = Path(tmp) / "disk_usage.csv"
        rules_path = Path(tmp) / "rules.json"
        csv_path.write_text(csv_text, encoding="utf-8")
        rules_path.write_text(json.dumps(rules), encoding="utf-8")
        snapshots = alerts.load_snapshots(str(csv_path))
        loaded_rules = alerts.load_rules(str(rules_path))
    return [str(alert) for alert in alerts.evaluate(snapshots, loaded_rules)]


def series(host, used_values, total=1000, inode=10, start_day=1):
    """CSV rows for one host on consecutive September days."""
    rows = []
    for offset, used in enumerate(used_values):
        rows.append(
            f"2026-09-{start_day + offset:02d},{host},{used},{total},{inode}"
        )
    return HEADER + "\n".join(rows) + "\n"


UTIL_RULE = {
    "id": "1", "host": "db", "type": "utilization_pct",
    "threshold_pct": 85, "hysteresis_pct": 3,
}
GROWTH_RULE = {
    "id": "2", "host": "app", "type": "daily_growth_gb",
    "min_delta_gb": 40, "streak_days": 2,
}
FULL_RULE = {
    "id": "3", "host": "db", "type": "days_to_full",
    "lookback_days": 2, "max_days_left": 5,
}
INODE_RULE = {
    "id": "4", "host": "app", "type": "inode_divergence", "min_gap_pct": 25,
}


class SpecExampleTests(unittest.TestCase):
    def test_rows_from_the_specification(self):
        # The example rows in the brief: db-prod-01 reaches 86.5% on
        # 2026-09-03; no other rule has enough data / a big enough gap.
        csv_text = (
            HEADER
            + "2026-09-01,db-prod-01,740,1000,62.0\n"
            + "2026-09-01,app-node-02,310,500,78.5\n"
            + "2026-09-02,db-prod-01,790,1000,64.0\n"
            + "2026-09-03,db-prod-01,865,1000,66.5\n"
        )
        rules = [
            {"id": "1", "host": "db-prod-01", "type": "utilization_pct",
             "threshold_pct": 85, "hysteresis_pct": 3},
            {"id": "2", "host": "app-node-02", "type": "daily_growth_gb",
             "min_delta_gb": 40, "streak_days": 2},
            {"id": "3", "host": "db-prod-01", "type": "days_to_full",
             "lookback_days": 4, "max_days_left": 5},
            {"id": "4", "host": "app-node-02", "type": "inode_divergence",
             "min_gap_pct": 25},
        ]
        self.assertEqual(
            run_tool(csv_text, rules),
            ["2026-09-03 1 db-prod-01 utilization_pct >= 85%"],
        )


class UtilizationTests(unittest.TestCase):
    def test_fires_on_the_day_threshold_is_reached_exactly(self):
        csv_text = series("db", [800, 849, 850, 900])
        self.assertEqual(
            run_tool(csv_text, [UTIL_RULE]),
            ["2026-09-03 1 db utilization_pct >= 85%"],
        )

    def test_first_observation_already_above_threshold_fires(self):
        self.assertEqual(
            run_tool(series("db", [900]), [UTIL_RULE]),
            ["2026-09-01 1 db utilization_pct >= 85%"],
        )

    def test_hysteresis_requires_dropping_strictly_below_the_band(self):
        # 85 fires; 82 is exactly threshold-hysteresis, so it does NOT
        # re-arm and the next 86 stays quiet; 81 re-arms, so 85 fires again.
        csv_text = series("db", [850, 900, 820, 860, 810, 850])
        self.assertEqual(
            run_tool(csv_text, [UTIL_RULE]),
            [
                "2026-09-01 1 db utilization_pct >= 85%",
                "2026-09-06 1 db utilization_pct >= 85%",
            ],
        )

    def test_zero_hysteresis_rearms_on_any_drop_below_threshold(self):
        rule = {**UTIL_RULE, "hysteresis_pct": 0}
        csv_text = series("db", [850, 849, 850])
        self.assertEqual(len(run_tool(csv_text, [rule])), 2)

    def test_missing_hysteresis_defaults_to_zero(self):
        rule = {k: v for k, v in UTIL_RULE.items() if k != "hysteresis_pct"}
        csv_text = series("db", [850, 849, 850])
        self.assertEqual(len(run_tool(csv_text, [rule])), 2)

    def test_exact_boundary_not_lost_to_float_rounding(self):
        # 58/200 is exactly 29%, but 58/200*100 == 28.999999999999996 in
        # binary floating point, so a float implementation would miss this.
        rule = {**UTIL_RULE, "threshold_pct": 29, "hysteresis_pct": 0}
        csv_text = HEADER + "2026-09-01,db,58,200,10\n"
        self.assertEqual(
            run_tool(csv_text, [rule]),
            ["2026-09-01 1 db utilization_pct >= 29%"],
        )

    def test_disk_resize_uses_each_days_own_total(self):
        # Same used_gb, but the disk shrinks from 1000 to 900 GB: 800/900
        # is 88.9%, so the alert fires on the resize day.
        csv_text = (
            HEADER
            + "2026-09-01,db,800,1000,10\n"
            + "2026-09-02,db,800,900,10\n"
        )
        self.assertEqual(
            run_tool(csv_text, [UTIL_RULE]),
            ["2026-09-02 1 db utilization_pct >= 85%"],
        )

    def test_used_above_total_still_fires(self):
        self.assertEqual(
            run_tool(series("db", [1050]), [UTIL_RULE]),
            ["2026-09-01 1 db utilization_pct >= 85%"],
        )

    def test_zero_total_day_is_skipped_and_state_is_kept(self):
        # Day 2 has no meaningful percentage; it must neither crash nor
        # re-arm the rule, so day 3 (still 90%) does not re-fire.
        csv_text = (
            HEADER
            + "2026-09-01,db,900,1000,10\n"
            + "2026-09-02,db,900,0,10\n"
            + "2026-09-03,db,900,1000,10\n"
        )
        self.assertEqual(
            run_tool(csv_text, [UTIL_RULE]),
            ["2026-09-01 1 db utilization_pct >= 85%"],
        )


class DailyGrowthTests(unittest.TestCase):
    def test_fires_when_streak_reaches_required_length(self):
        # Deltas: +30, +40 (exact minimum counts), +50 -> streak of 2 ends
        # on day 4. Day 5 (+60) keeps the streak active but must not re-fire.
        csv_text = series("app", [100, 130, 170, 220, 280], total=500)
        self.assertEqual(
            run_tool(csv_text, [GROWTH_RULE]),
            ["2026-09-04 2 app daily_growth_gb >= 40GB (2d)"],
        )

    def test_streak_can_fire_again_after_a_quiet_day(self):
        csv_text = series("app", [100, 150, 200, 210, 260, 310], total=500)
        self.assertEqual(
            run_tool(csv_text, [GROWTH_RULE]),
            [
                "2026-09-03 2 app daily_growth_gb >= 40GB (2d)",
                "2026-09-06 2 app daily_growth_gb >= 40GB (2d)",
            ],
        )

    def test_a_shrink_day_breaks_the_streak(self):
        # +50, -20 (cleanup), +50, +50 -> only the last pair completes.
        csv_text = series("app", [100, 150, 130, 180, 230], total=500)
        self.assertEqual(
            run_tool(csv_text, [GROWTH_RULE]),
            ["2026-09-05 2 app daily_growth_gb >= 40GB (2d)"],
        )

    def test_streak_of_one_fires_once_per_run_of_growth(self):
        rule = {**GROWTH_RULE, "streak_days": 1}
        csv_text = series("app", [100, 150, 200, 205, 260], total=500)
        self.assertEqual(
            run_tool(csv_text, [rule]),
            [
                "2026-09-02 2 app daily_growth_gb >= 40GB (1d)",
                "2026-09-05 2 app daily_growth_gb >= 40GB (1d)",
            ],
        )

    def test_missing_day_breaks_streak_and_gap_jump_is_not_daily(self):
        # +50 on day 2, then no day 3. The +100 jump into day 4 spans two
        # days, so it is not a daily increase; the streak restarts and only
        # completes on day 6.
        csv_text = (
            HEADER
            + "2026-09-01,app,100,500,10\n"
            + "2026-09-02,app,150,500,10\n"
            + "2026-09-04,app,250,500,10\n"
            + "2026-09-05,app,300,500,10\n"
            + "2026-09-06,app,350,500,10\n"
        )
        self.assertEqual(
            run_tool(csv_text, [GROWTH_RULE]),
            ["2026-09-06 2 app daily_growth_gb >= 40GB (2d)"],
        )

    def test_fractional_threshold_is_printed_without_trailing_zeros(self):
        rule = {**GROWTH_RULE, "min_delta_gb": 40.5, "streak_days": 1}
        csv_text = series("app", [100, 141], total=500)
        self.assertEqual(
            run_tool(csv_text, [rule]),
            ["2026-09-02 2 app daily_growth_gb >= 40.5GB (1d)"],
        )


class DaysToFullTests(unittest.TestCase):
    def test_fires_on_first_day_within_max_days_left(self):
        # Lookback 2: day 3 avg growth 50/day, remaining 250 -> exactly 5
        # days left, which counts (<=). Day 4 is still true but quiet.
        csv_text = series("db", [650, 700, 750, 800])
        self.assertEqual(
            run_tool(csv_text, [FULL_RULE]),
            ["2026-09-03 3 db days_to_full <= 5d (2d)"],
        )

    def test_just_outside_the_limit_does_not_fire(self):
        # Remaining 251 at 50/day is 5.02 days left: outside the limit.
        csv_text = series("db", [649, 699, 749])
        self.assertEqual(run_tool(csv_text, [FULL_RULE]), [])

    def test_needs_a_full_lookback_of_transitions(self):
        # Only one transition exists, so a 2-day lookback cannot evaluate,
        # however fast the disk is filling.
        csv_text = series("db", [500, 990])
        self.assertEqual(run_tool(csv_text, [FULL_RULE]), [])

    def test_zero_or_negative_growth_never_fires(self):
        # Nearly full but not growing: division by ~zero growth must not
        # produce an alert (the spec requires growth > 0).
        self.assertEqual(run_tool(series("db", [990, 990, 990]), [FULL_RULE]), [])
        self.assertEqual(run_tool(series("db", [990, 980, 970]), [FULL_RULE]), [])

    def test_refires_after_condition_clears(self):
        # Fires day 3; a cleanup on day 4 clears it; renewed growth fires
        # again on day 6 (avg 50/day, remaining 250 -> 5 days).
        csv_text = series("db", [650, 700, 750, 600, 700, 750])
        self.assertEqual(
            run_tool(csv_text, [FULL_RULE]),
            [
                "2026-09-03 3 db days_to_full <= 5d (2d)",
                "2026-09-06 3 db days_to_full <= 5d (2d)",
            ],
        )

    def test_average_uses_net_growth_over_the_window(self):
        # +100 then -50: average is 25/day, remaining 200 -> 8 days, quiet.
        csv_text = series("db", [750, 850, 800])
        self.assertEqual(run_tool(csv_text, [FULL_RULE]), [])

    def test_gap_in_window_is_unevaluable_until_consecutive_again(self):
        # Day 4's window spans the missing day 3, so no alert there even
        # though the jump is huge; days 4-6 are consecutive and fire day 6.
        csv_text = (
            HEADER
            + "2026-09-01,db,600,1000,10\n"
            + "2026-09-02,db,650,1000,10\n"
            + "2026-09-04,db,750,1000,10\n"
            + "2026-09-05,db,800,1000,10\n"
            + "2026-09-06,db,850,1000,10\n"
        )
        self.assertEqual(
            run_tool(csv_text, [FULL_RULE]),
            ["2026-09-06 3 db days_to_full <= 5d (2d)"],
        )

    def test_overfull_disk_with_growth_fires(self):
        # Remaining space is negative, so days-left is already <= limit.
        csv_text = series("db", [980, 1000, 1020])
        self.assertEqual(
            run_tool(csv_text, [FULL_RULE]),
            ["2026-09-03 3 db days_to_full <= 5d (2d)"],
        )


class InodeDivergenceTests(unittest.TestCase):
    def test_fires_on_crossing_and_refires_after_dropping_below(self):
        # Disk stays at 50%; inode 60 (gap 10), 75 (gap 25, exact: fires),
        # 80 (still above: quiet), 70 (gap 20: clears), 76 (gap 26: fires).
        rows = "".join(
            f"2026-09-0{day},app,250,500,{inode}\n"
            for day, inode in enumerate([60, 75, 80, 70, 76], start=1)
        )
        self.assertEqual(
            run_tool(HEADER + rows, [INODE_RULE]),
            [
                "2026-09-02 4 app inode_divergence >= 25%",
                "2026-09-05 4 app inode_divergence >= 25%",
            ],
        )

    def test_first_observation_already_diverged_fires(self):
        csv_text = HEADER + "2026-09-01,app,250,500,90\n"
        self.assertEqual(
            run_tool(csv_text, [INODE_RULE]),
            ["2026-09-01 4 app inode_divergence >= 25%"],
        )

    def test_missing_inode_value_keeps_previous_state(self):
        # Above, unknown, above: one alert, not two. The empty cell must
        # not crash the run or reset the edge trigger.
        csv_text = (
            HEADER
            + "2026-09-01,app,250,500,90\n"
            + "2026-09-02,app,250,500,\n"
            + "2026-09-03,app,250,500,90\n"
        )
        self.assertEqual(
            run_tool(csv_text, [INODE_RULE]),
            ["2026-09-01 4 app inode_divergence >= 25%"],
        )

    def test_gap_uses_each_days_disk_utilization(self):
        # Inode fixed at 80%; disk filling from 50% to 60% shrinks the gap
        # from 30 to 20, clearing the condition without inode movement.
        csv_text = (
            HEADER
            + "2026-09-01,app,250,500,80\n"
            + "2026-09-02,app,300,500,80\n"
            + "2026-09-03,app,250,500,80\n"
        )
        self.assertEqual(
            run_tool(csv_text, [INODE_RULE]),
            [
                "2026-09-01 4 app inode_divergence >= 25%",
                "2026-09-03 4 app inode_divergence >= 25%",
            ],
        )


class OrderingAndScopeTests(unittest.TestCase):
    def test_output_ordered_by_date_then_numeric_rule_id(self):
        # Ids "10" and "2" both fire on day 1; numeric order puts 2 first
        # (lexicographic order would wrongly put "10" first).
        rules = [
            {**UTIL_RULE, "id": "10"},
            {**UTIL_RULE, "id": "2"},
        ]
        self.assertEqual(
            run_tool(series("db", [900]), rules),
            [
                "2026-09-01 2 db utilization_pct >= 85%",
                "2026-09-01 10 db utilization_pct >= 85%",
            ],
        )

    def test_out_of_order_rows_are_sorted_before_evaluation(self):
        csv_text = (
            HEADER
            + "2026-09-03,app,200,500,10\n"
            + "2026-09-01,app,100,500,10\n"
            + "2026-09-02,app,150,500,10\n"
        )
        self.assertEqual(
            run_tool(csv_text, [GROWTH_RULE]),
            ["2026-09-03 2 app daily_growth_gb >= 40GB (2d)"],
        )

    def test_hosts_are_evaluated_independently(self):
        # app grows fast but the growth rule targets db, which is flat.
        csv_text = (
            HEADER
            + "2026-09-01,db,100,500,10\n2026-09-02,db,100,500,10\n"
            + "2026-09-03,db,100,500,10\n"
            + "2026-09-01,app,100,500,10\n2026-09-02,app,200,500,10\n"
            + "2026-09-03,app,300,500,10\n"
        )
        rule = {**GROWTH_RULE, "host": "db"}
        self.assertEqual(run_tool(csv_text, [rule]), [])

    def test_rule_for_absent_host_and_host_without_rules_are_quiet(self):
        csv_text = series("other", [990])
        self.assertEqual(run_tool(csv_text, [UTIL_RULE]), [])

    def test_several_rules_on_one_host_all_evaluate(self):
        csv_text = series("db", [650, 700, 750, 860])
        self.assertEqual(
            run_tool(csv_text, [UTIL_RULE, FULL_RULE]),
            [
                "2026-09-03 3 db days_to_full <= 5d (2d)",
                "2026-09-04 1 db utilization_pct >= 85%",
            ],
        )


class MessyInputTests(unittest.TestCase):
    def test_exact_duplicate_row_does_not_break_a_streak(self):
        csv_text = (
            HEADER
            + "2026-09-01,app,100,500,10\n"
            + "2026-09-02,app,150,500,10\n"
            + "2026-09-02,app,150,500,10\n"  # duplicate snapshot
            + "2026-09-03,app,200,500,10\n"
        )
        self.assertEqual(
            run_tool(csv_text, [GROWTH_RULE]),
            ["2026-09-03 2 app daily_growth_gb >= 40GB (2d)"],
        )

    def test_conflicting_duplicate_last_row_wins(self):
        # The corrected day-2 value (150, not 120) is what counts.
        csv_text = (
            HEADER
            + "2026-09-01,app,100,500,10\n"
            + "2026-09-02,app,120,500,10\n"
            + "2026-09-02,app,150,500,10\n"
            + "2026-09-03,app,200,500,10\n"
        )
        self.assertEqual(
            run_tool(csv_text, [GROWTH_RULE]),
            ["2026-09-03 2 app daily_growth_gb >= 40GB (2d)"],
        )

    def test_bom_crlf_whitespace_and_blank_lines_are_tolerated(self):
        csv_text = (
            "\ufeffdate,host,used_gb,total_gb,inode_pct\r\n"
            "\r\n"
            " 2026-09-01 , db , 900 , 1000 , 10 \r\n"
        )
        self.assertEqual(
            run_tool(csv_text, [UTIL_RULE]),
            ["2026-09-01 1 db utilization_pct >= 85%"],
        )

    def test_column_order_and_extra_columns_do_not_matter(self):
        csv_text = (
            "host,notes,date,inode_pct,total_gb,used_gb\n"
            "db,hello,2026-09-01,10,1000,900\n"
        )
        self.assertEqual(
            run_tool(csv_text, [UTIL_RULE]),
            ["2026-09-01 1 db utilization_pct >= 85%"],
        )

    def test_malformed_rows_are_skipped_not_fatal(self):
        csv_text = (
            HEADER
            + "not-a-date,db,900,1000,10\n"
            + "2026-09-01,db,lots,1000,10\n"
            + "2026-09-01,db,NaN,1000,10\n"
            + "2026-09-01,db,-5,1000,10\n"
            + "2026-09-02,,900,1000,10\n"
            + "2026-09-03,db,900,1000,10\n"
        )
        self.assertEqual(
            run_tool(csv_text, [UTIL_RULE]),
            ["2026-09-03 1 db utilization_pct >= 85%"],
        )

    def test_header_only_csv_and_empty_rules_print_nothing(self):
        self.assertEqual(run_tool(HEADER, [UTIL_RULE]), [])
        self.assertEqual(run_tool(series("db", [990]), []), [])

    def test_unknown_or_invalid_rules_are_skipped_others_still_run(self):
        rules = [
            {"id": "9", "host": "db", "type": "cpu_pct", "threshold_pct": 90},
            {"id": "8", "host": "db", "type": "daily_growth_gb",
             "min_delta_gb": 40, "streak_days": 0},
            {"host": "db", "type": "utilization_pct", "threshold_pct": 85},
            UTIL_RULE,
        ]
        self.assertEqual(
            run_tool(series("db", [900]), rules),
            ["2026-09-01 1 db utilization_pct >= 85%"],
        )

    def test_numeric_rule_fields_may_be_strings_and_id_may_be_a_number(self):
        rule = {
            "id": 7, "host": "db", "type": "utilization_pct",
            "threshold_pct": "85.5", "hysteresis_pct": "3",
        }
        self.assertEqual(
            run_tool(series("db", [860]), [rule]),
            ["2026-09-01 7 db utilization_pct >= 85.5%"],
        )


class CommandLineTests(unittest.TestCase):
    def run_cli(self, csv_text, rules_text):
        with tempfile.TemporaryDirectory() as tmp:
            csv_path = Path(tmp) / "disk_usage.csv"
            rules_path = Path(tmp) / "rules.json"
            csv_path.write_text(csv_text, encoding="utf-8")
            rules_path.write_text(rules_text, encoding="utf-8")
            return subprocess.run(
                [sys.executable, str(HERE / "alerts.py"),
                 str(csv_path), str(rules_path)],
                capture_output=True, text=True, timeout=30,
            )

    def test_end_to_end_all_four_rule_types(self):
        csv_text = (
            HEADER
            + "2026-09-01,db-prod-01,700,1000,62\n"
            + "2026-09-02,db-prod-01,760,1000,64\n"
            + "2026-09-03,db-prod-01,820,1000,66\n"
            + "2026-09-04,db-prod-01,880,1000,68\n"
            + "2026-09-01,app-node-02,200,500,60\n"
            + "2026-09-02,app-node-02,250,500,70\n"
            + "2026-09-03,app-node-02,300,500,90\n"
        )
        rules = [
            {"id": "1", "host": "db-prod-01", "type": "utilization_pct",
             "threshold_pct": 85, "hysteresis_pct": 3},
            {"id": "2", "host": "app-node-02", "type": "daily_growth_gb",
             "min_delta_gb": 40, "streak_days": 2},
            {"id": "3", "host": "db-prod-01", "type": "days_to_full",
             "lookback_days": 2, "max_days_left": 5},
            {"id": "4", "host": "app-node-02", "type": "inode_divergence",
             "min_gap_pct": 25},
        ]
        result = self.run_cli(csv_text, json.dumps(rules))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            result.stdout.splitlines(),
            [
                # app: gap 70-50=20 on day 2, 90-60=30 on day 3 -> fires;
                # growth +50,+50 completes the streak on day 3 too.
                "2026-09-03 2 app-node-02 daily_growth_gb >= 40GB (2d)",
                "2026-09-03 3 db-prod-01 days_to_full <= 5d (2d)",
                "2026-09-03 4 app-node-02 inode_divergence >= 25%",
                "2026-09-04 1 db-prod-01 utilization_pct >= 85%",
            ],
        )

    def test_no_alerts_means_no_stdout(self):
        result = self.run_cli(series("db", [100]), json.dumps([UTIL_RULE]))
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout, "")

    def test_warnings_go_to_stderr_not_stdout(self):
        csv_text = HEADER + "bad,db,900,1000,10\n2026-09-01,db,900,1000,10\n"
        result = self.run_cli(csv_text, json.dumps([UTIL_RULE]))
        self.assertEqual(result.returncode, 0)
        self.assertEqual(
            result.stdout, "2026-09-01 1 db utilization_pct >= 85%\n"
        )
        self.assertIn("warning", result.stderr)

    def test_missing_column_is_a_clean_error(self):
        result = self.run_cli("date,host,used_gb\n2026-09-01,db,1\n", "[]")
        self.assertEqual(result.returncode, 2)
        self.assertEqual(result.stdout, "")
        self.assertIn("missing required column", result.stderr)
        self.assertNotIn("Traceback", result.stderr)

    def test_invalid_json_and_missing_file_are_clean_errors(self):
        result = self.run_cli(HEADER, "{not json")
        self.assertEqual(result.returncode, 2)
        self.assertNotIn("Traceback", result.stderr)

        result = subprocess.run(
            [sys.executable, str(HERE / "alerts.py"),
             "does-not-exist.csv", "also-missing.json"],
            capture_output=True, text=True, timeout=30, cwd=HERE,
        )
        self.assertEqual(result.returncode, 2)
        self.assertNotIn("Traceback", result.stderr)


if __name__ == "__main__":
    unittest.main()
