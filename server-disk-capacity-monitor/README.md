# Server Disk Capacity Monitor

Reads daily disk/inode snapshots (CSV) and capacity rules (JSON), prints one
line per alert that fired, ordered by date then rule id. Nothing is printed
for days on which no rule fires.

## Run it

Requires Python 3.9+. Standard library only — nothing to install.

```sh
python alerts.py disk_usage.csv rules.json
python alerts.py sample/disk_usage.csv sample/rules.json   # bundled example
python -m unittest test_alerts -v                          # 46 tests
```

The sample prints all four alert types (growth and inode divergence on
2026-09-03, utilization on 2026-09-04, days-to-full on 2026-09-05).
Alerts go to stdout; warnings about skipped rows/rules go to stderr, so the
output stays pipeable. An unusable file (missing column, invalid JSON,
unreadable path) exits with code 2 and a one-line error, no traceback.

## How I used the assistant

One main prompt: the full specification, asking for the tool, tests that
think about what goes wrong with real data, and this README. The assistant
proposed the edge-case list (exact boundaries, hysteresis re-arming, streaks
that stay active, zero/negative growth, missing days, duplicates, disk
resizes, malformed rows, rule-id ordering); I checked each proposed
behaviour against the specification wording before accepting it, and the
accepted decisions are encoded as named tests rather than left in chat.

## What the assistant got wrong, and what I changed

The obvious first implementation the assistant proposed used binary floats
and sorted rule ids as strings. Checking the boundaries showed both are
wrong: `58/200*100` is `28.999999999999996` as a float, so an exact 29%
utilization would miss a `>= 29%` rule; and string sorting puts rule `"10"`
before `"2"`. I changed all arithmetic to `Decimal` parsed from the original
text (JSON thresholds included) and made numeric ids sort by value. Both
cases are regression tests (`test_exact_boundary_not_lost_to_float_rounding`,
`test_output_ordered_by_date_then_numeric_rule_id`).

Two specification ambiguities also needed a decision, not just code.
`days_to_full` says "fires on the first day" and `inode_divergence` "after
being below the previous day", so both are edge-triggered: they fire when
the condition becomes true (including the first day it can be evaluated),
stay quiet while it holds, and can fire again after it clears — matching
how the other two rules avoid repeat alerts.

## Decisions for messy data (each covered by a test)

- Rows are sorted by host/date; a duplicate (host, date) row replaces the
  earlier one, so an exact duplicate cannot invent a zero-growth day.
- "Daily" means consecutive calendar days: a date gap breaks a growth
  streak and makes a days-to-full window unevaluable until enough
  consecutive days exist. Edge-triggered state is remembered across gaps,
  so a missing day alone never re-fires an alert.
- Each day uses its own `total_gb` (disk resizes count). `used_gb >
  total_gb` is kept; `total_gb <= 0` disables percentage rules that day but
  the row still feeds growth rules. An empty `inode_pct` disables only the
  inode rule that day.
- Malformed rows and invalid rules are skipped with a stderr warning;
  BOM, CRLF, blank lines, whitespace, reordered/extra columns are tolerated.

## Verification

Beyond the 46 unit/CLI tests, I cross-checked the tool against an
independent reimplementation of the four rules (written separately, using
exact `Fraction` arithmetic) on 300 randomized 20-day, two-host datasets
with shuffled row order; outputs matched exactly. The specification's own
example rows are also a test. What this does not prove: the ambiguous
policies above are my reading of the spec — they are documented here and in
test names so they can be challenged and changed in one place.
