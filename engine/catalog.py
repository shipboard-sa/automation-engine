"""
Purpose: History tier rules: which signal paths a history writer should keep, and how.
Version: v1 (2026-12-12) - first public release
Scope: PRODUCTION on one boat; offered as is - see the warning in README.md.
Architecture: rules engine (spec/Engine-Design.md).
Invocation: imported by the engine; run with python -m engine.
"""
from __future__ import annotations

import fnmatch
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

TIERS = ("raw30", "forever", "rollup", "state", "none")
_KEYS = {"match", "tier", "period", "note"}
DEFAULT_PATHS = Path(__file__).resolve().parents[2] / "signalk" / "signalk-paths.txt"
STATE_CHANGES_PER_DAY = 24


@dataclass(frozen=True)
class HistoryRule:
    match: str
    tier: str
    period: float | None
    note: str = ""

    def matches(self, path: str) -> bool:
        return glob_match(self.match.split("."), path.split("."))


def glob_match(pat: list[str], segs: list[str]) -> bool:
    if not pat:
        return not segs
    if pat[0] == "**":
        return any(glob_match(pat[1:], segs[i:]) for i in range(len(segs) + 1))
    return bool(segs) and fnmatch.fnmatchcase(segs[0], pat[0]) and glob_match(pat[1:], segs[1:])


def parse_rules(raw: Any, problems: list[str]) -> list[HistoryRule]:
    from .conditions import duration
    out: list[HistoryRule] = []
    if raw is None:
        return out
    if not isinstance(raw, list):
        problems.append("signals.yml history: must be a list of {match, tier, period} rules")
        return out
    for i, r in enumerate(raw, 1):
        where = f"signals.yml history rule {i}"
        if not isinstance(r, dict) or "match" not in r or "tier" not in r:
            problems.append(f"{where}: needs match + tier")
            continue
        if set(r) - _KEYS:
            problems.append(f"{where}: unknown key(s) {sorted(set(r) - _KEYS)}")
        if r["tier"] not in TIERS:
            problems.append(f"{where}: tier {r['tier']!r} not one of {TIERS}")
            continue
        try:
            period = duration(r["period"]) if r.get("period") is not None else None
        except ValueError as e:
            problems.append(f"{where}: {e}")
            continue
        if r["tier"] in ("raw30", "forever", "rollup") and not period:
            problems.append(f"{where}: tier {r['tier']} needs a period")
            continue
        out.append(HistoryRule(str(r["match"]), r["tier"], period, str(r.get("note", ""))))
    return out


def tier_for(rules: list[HistoryRule], path: str) -> tuple[str, float | None, int | None]:
    for i, r in enumerate(rules, 1):
        if r.matches(path):
            return r.tier, r.period, i
    return "none", None, None


def rows_per_day(tier: str, period: float | None) -> tuple[float, float]:
    if tier in ("raw30", "forever"):
        return 86400 / period, 1440
    if tier == "rollup":
        return 0, 1440
    if tier == "state":
        return STATE_CHANGES_PER_DAY, 0
    return 0, 0


def report(rules: list[HistoryRule], paths: Iterable[str]) -> dict:
    tiers: dict[str, list[str]] = {t: [] for t in TIERS}
    unmatched: list[str] = []
    raw = {t: 0.0 for t in TIERS}
    roll = 0.0
    per_rule: dict[int, int] = {}
    for p in paths:
        t, period, i = tier_for(rules, p)
        tiers[t].append(p)
        if i is None:
            unmatched.append(p)
        else:
            per_rule[i] = per_rule.get(i, 0) + 1
        r, ru = rows_per_day(t, period)
        raw[t] += r
        roll += ru
    return {"tiers": tiers, "unmatched": unmatched, "raw_rows_day": raw, "rollup_rows_day": roll,
            "per_rule": per_rule}


def print_report(rules: list[HistoryRule], paths: list[str], out=print, bytes_per_row: float = 8.0) -> None:
    rep = report(rules, paths)
    out(f"{len(paths)} paths, {len(rules)} history rules")
    for t in TIERS:
        out(f"  {t:<8} {len(rep['tiers'][t]):4} paths   raw rows/day {rep['raw_rows_day'][t]:>12,.0f}")
    out(f"  1-min rollup rows/day (all kept tiers): {rep['rollup_rows_day']:,.0f}")
    fr = rep["raw_rows_day"]["forever"]
    out(f"  forever tier grows {fr * 365:,.0f} rows/year (~{fr * 365 * bytes_per_row / 1e9:.1f} GB/yr at "
        f"{bytes_per_row:g} B/row compressed - to be measured by OQ-074)")
    out(f"  raw30 window holds {rep['raw_rows_day']['raw30'] * 30:,.0f} rows")
    out(f"  unmatched (=> none, check these): {len(rep['unmatched'])}")
    for p in rep["unmatched"][:40]:
        out(f"    {p}")
    unused = [f"{i}: {r.match}" for i, r in enumerate(rules, 1) if i not in rep["per_rule"]]
    if unused:
        out(f"  rules matching nothing in this list: {len(unused)} (fine for pending feeds)")
        for u in unused:
            out(f"    {u}")


def read_paths(file: str | Path = DEFAULT_PATHS) -> list[str]:
    return [ln.split()[0] for ln in Path(file).read_text(encoding="utf-8").splitlines() if ln.strip()]
