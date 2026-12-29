from __future__ import annotations

from collections import defaultdict
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta
from functools import partial
from pathlib import Path

from domain.enums import UnitType
from domain.time_rules import from_db_utc, to_jst
from repositories.reflection_repository import ReflectionRepository

MAX_FACTS = 8
PAGE_MILESTONE = 100
THEME_MILESTONE = 20
UNITS: dict[str, str] = {UnitType.PAGE: "ページ", UnitType.PROBLEM: "問", UnitType.WORD: "語", UnitType.SECTION: "節"}


@dataclass(frozen=True)
class Fact:
    fact_id: str
    kind: str
    day: str
    label: str
    value: int | None
    unit: str
    sources: tuple[int, ...]
    target_id: int | None = None
    corrected: bool = False
    user_reported: bool = False
    planned: int | None = None
    period_start: str | None = None
    previous: int | None = None
    event_key: str | None = None
    plan_version: int | None = None

    def payload(self) -> dict:
        fields = asdict(self)
        fields.pop("event_key")
        fields["sources"] = self.sources[:8]
        fields["source"] = "plan" if self.kind in {"context", "plan", "planned_time"} else "study_results"
        return {name: value for name, value in fields.items() if value is not None}

    def display(self) -> str:
        value = f"{self.value}{self.unit}"
        if self.kind == "plan":
            return f"{self.label} {self.value}/{self.planned}件"
        if self.kind == "comparison":
            end = date.fromisoformat(self.day) - timedelta(days=1)
            before = end - timedelta(days=7)
            return f"{self.label} {before - timedelta(days=6):%m/%d}〜{before:%m/%d} {self.previous}{self.unit} → {before + timedelta(days=1):%m/%d}〜{end:%m/%d} {value}"
        return f"{self.label} {value}"


def _spans(rows: list[dict], *, review: bool = False) -> list[tuple[int, int]]:
    spans = []
    for row in rows:
        start = row["range_start"]
        if start is None or bool(row["study_cycle"] and row["study_cycle"] > 1) != review:
            continue
        last = row["actual_end_position"]
        if last is None and row["status"] == "COMPLETED":
            last = row["range_end"]
        if last is not None and last >= start:
            spans.append((start, last))
    return spans


def _union_size(spans: list[tuple[int, int]]) -> int:
    end = None
    total = 0
    for first, last in sorted(spans):
        if end is None or first > end:
            total += last - first + 1
        elif last > end:
            total += last - end
        end = last if end is None else max(last, end)
    return total


def _day(row: dict) -> str:
    return row["study_date"] or to_jst(from_db_utc(row["start_at"])).date().isoformat()


def _intersect(intervals: list[tuple[int, int]], registered: list[tuple[int, int]]) -> list[tuple[int, int]]:
    return [(max(first, lower), min(last, upper)) for first, last in intervals
            for lower, upper in registered if first <= upper and lower <= last]


def _add_target_fact(facts: list[Fact], target_id: int, day: str, title: str,
                     default_sources: tuple[int, ...], default_corrected: bool,
                     kind: str, description: str, value: int, unit: str, **kwargs) -> None:
    facts.append(Fact(f"{target_id}-{kind}", kind, day, f"{title} · {description}", value, unit,
                      kwargs.pop("sources", default_sources), target_id,
                      kwargs.pop("corrected", default_corrected), **kwargs))


def collect_facts(path: Path, owner: str, day: date, now: datetime) -> tuple[Fact, ...]:
    rows = ReflectionRepository(path).facts(owner, day, now)
    current = defaultdict(list)
    history = defaultdict(list)
    for row in rows.today:
        if row["status"] != "NOT_DONE":
            current[row["target_id"]].append(row)
    for row in rows.history:
        history[row["target_id"]].append(row)
    stamp = day.isoformat()
    facts: list[Fact] = []
    for target_id, today in list(current.items())[:5]:
        target = today[0]
        past = history[target_id]
        title = target["title"][:60]
        sources = tuple(row["result_id"] for row in today)
        corrected = any(row["corrected"] for row in today)

        add = partial(_add_target_fact, facts, target_id, stamp, title, sources[:20], corrected)

        unit = UNITS.get(target["unit_type"])
        milestone = None
        if unit:
            registered = rows.ranges.get(target_id, [])

            earlier = _intersect(_spans(past), registered)
            latest = _intersect(_spans(today), registered)
            before, after = _union_size(earlier), _union_size(earlier + latest)
            if after > before:
                add("new_range", "初めて進めた範囲", after - before, unit)
            review = sum(bool(_spans([row], review=True)) for row in today)
            if review:
                add("review", "復習の記録", review, "件")
            if unit == "ページ" and before < PAGE_MILESTONE <= after:
                milestone = ("pages-100", "累計", PAGE_MILESTONE, unit)
            total = _union_size(registered)
            threshold = (total + 1) // 2
            if milestone is None and total >= 2 and before < threshold <= after:
                milestone = ("half", "現在の登録範囲の半分に到達", threshold, unit)
            if after == before and not review:
                add("records", "取り組んだ記録", len(today), "件")
        elif target["kind"] == "THEME":
            add("study_sessions", "取り組んだ記録", len(today), "件")
            before = len({_day(row) for row in past})
            if before < THEME_MILESTONE <= before + 1:
                milestone = ("study-days-20", "取り組んだ学習日", THEME_MILESTONE, "日")
        else:
            add("records", "取り組んだ記録", len(today), "件")
        measured = [row["actual_minutes"] for row in today if row["actual_minutes"] is not None]
        if measured:
            add("time", "記録のある学習時間", sum(measured), "分", user_reported=True)
        consecutive = day - timedelta(days=7)
        previous_start = day - timedelta(days=14)
        recent, previous = set(), set()
        for row in past:
            recorded = date.fromisoformat(_day(row))
            if consecutive <= recorded < day:
                recent.add(recorded)
            elif previous_start <= recorded < consecutive:
                previous.add(recorded)
        if recent and previous and recent != previous and len(recent) != len(previous):
            add("comparison", "学習日数", len(recent), "日", previous=len(previous),
                period_start=previous_start.isoformat(), sources=tuple(row["result_id"] for row in past
                    if _day(row) >= previous_start.isoformat())[:20],
                corrected=any(row["corrected"] for row in past if _day(row) >= previous_start.isoformat()))
        if milestone and target["archived_at"] is None:
            key, label, value, span_unit = milestone
            add("milestone", label, value, span_unit, event_key=f"{target_id}:{key}",
                sources=tuple(row["result_id"] for row in (today + past)[:20]),
                corrected=corrected or any(row["corrected"] for row in past))
    if rows.planned and rows.planned[0]:
        planned, completed, minutes, version = rows.planned
        facts.append(Fact("daily-plan", "plan", stamp, "予定の完了記録", completed, "件", (),
                          planned=planned, plan_version=version))
        if minutes is not None:
            facts.append(Fact("daily-planned-time", "planned_time", stamp, "予定時間", minutes, "分", (),
                              plan_version=version))
        for target_id, title in rows.planned_targets.items():
            if target_id not in current:
                facts.append(Fact(f"{target_id}-context", "context", stamp, title[:60], None, "", (),
                                  target_id=target_id, plan_version=version))
    facts.sort(key=lambda fact: {"milestone": 0, "new_range": 1, "study_sessions": 1, "records": 1,
                                "review": 1, "time": 2, "comparison": 3, "plan": 4, "planned_time": 5, "context": 4}[fact.kind])
    return tuple(facts[:MAX_FACTS])
