from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from urllib.parse import quote

import streamlit as st

from domain.mana_motivation import Reaction, WeeklyReport
from domain.models import PlanItem, StudyResult, StudyTarget
from domain.time_rules import to_jst
from services.plan_version_status_service import PlanVersionStatus
from services.remaining_study_service import remaining_work
from ui.formatters import format_plan_item_work
from ui.plan_coverage import visible_plan_items
from ui.readiness import visible_today_items

START_TOPIC = "start_support"
START = "やってみる"
OTHER_TASK = "別の勉強にする"
ADJUST_START = "この予定を見直す"
_REPORT = re.compile(
    r"(?:先々週|先週|直近|最新)?(?:の)?(?:週(?:間|次)(?:学習)?レポート|学習レポート|レポート)"
    r"(?:が見たい|を?(?:見たい|見せて|見る|確認したい|確認して|読みたい|読ませて))?"
    r"(?:です|ください|くれる|もらえる)?"
)
_START = re.compile(
    r"(?:やる気|気力|モチベ(?:ーション)?)(?:が|も)?(?:出(?:てこ)?な|起きな|わかな|湧かな|な|上がらな)(?:い|く)"
    r"|(?:勉強|学習)(?:を|が|に)?(?:なかなか)?(?:始められ|はじめられ|取り[か掛]かれ|再開でき)(?:ない|なく)"
    r"|(?:勉強|学習)(?:(?:に|を)?手がつかない|が手につかない)|最初の一歩"
)
_BURDEN = re.compile(
    r"(?:予定|計画|学習量|勉強量)(?:が|は|の負担が).{0,8}(?:負担|多[いす過]|きつ|厳し|重[いす過]|無理|しんど|大変)"
    r"|(?:学習量|勉強量)を(?:減らし|見直し|軽くし)たい"
)
_WEEKDAYS = ("月", "火", "水", "木", "金", "土", "日")
_STATIC = Path(__file__).resolve().parents[1] / "static"


def wants_weekly_report(message: str) -> bool:
    return bool(_REPORT.fullmatch(message.removeprefix("/").strip("。!? ")))


def needs_adjustment(message: str) -> bool:
    return bool(_BURDEN.search(message))


def wants_start_support(message: str) -> bool:
    return not message.startswith("/") and bool(_START.search(message) or needs_adjustment(message))


def today_plan_items(
    status: PlanVersionStatus, items: list[PlanItem], targets: dict[int, StudyTarget],
    *, now: datetime,
) -> list[PlanItem]:
    if status.active_plan is None:
        return []
    today = visible_today_items(visible_plan_items(status.active_plan, items), targets.values(), now=now)
    next_plan = status.next_plan
    if next_plan is not None:
        boundary = to_jst(next_plan.effective_from).date()
        today = [
            item for item in today
            if (item.end_at <= next_plan.effective_from if item.end_at is not None
                else item.study_date is not None and item.study_date < boundary)
        ]
    return sorted(today, key=lambda item: (item.start_at or now, item.sequence_in_day or 0, item.id))


def today_work(
    items: list[PlanItem], targets: dict[int, StudyTarget], results: Mapping[int, StudyResult],
) -> list[tuple[PlanItem, PlanItem, StudyTarget]]:
    """Return the original schedule and its remaining work."""
    candidates = []
    for item in items:
        target = targets[item.study_target_id]
        result = results.get(item.id)
        work = remaining_work(item, target, result) if result is not None else item
        if work is not None and (work.range_start is None or work.range_start == target.next_position):
            candidates.append((item, work, target))
    return candidates


def small_step(work: PlanItem, target: StudyTarget) -> str:
    if work.range_start is not None:
        first = replace(work, range_end=work.range_start, review_minutes=0, work_description=None)
        return f"「{format_plan_item_work(item=first, target=target)}」から始めてみる？"
    return f"「{format_plan_item_work(item=work, target=target)}」を、まず少しだけやってみる？"


def render_reaction(reaction: Reaction, *, celebrate: bool = False) -> None:
    available = next((name for name in (reaction.image, "mana-avatar.png") if (_STATIC / name).is_file()), None)
    with st.container(horizontal=True, vertical_alignment="center", gap="small"):
        if available is not None:
            st.html(
                f'<img src="./app/static/{quote(available)}" width="66" '
                f'alt="" style="height: auto;">',
                width="content",
            )
        with st.container(gap="xxsmall"):
            st.text(reaction.name)
            if celebrate:
                st.caption(reaction.message)


def render_weekly_report(report: WeeklyReport) -> None:
    week = report.week
    st.markdown("**週間レポート**")
    st.caption(f"{week.start:%Y/%m/%d}〜{week.end:%Y/%m/%d}")
    label = "完了記録件数"
    days = f"学習日数 {week.study_days}日"
    completed = f"{label} {week.completions}件"
    if report.previous.study_days:
        days += f"（前週 {report.previous.study_days}日）"
        completed += f"（前週 {report.previous.completions}件）"
    st.text(f"{days}\n{completed}")
    high = max(1, max(week.daily_completions))
    bars = "".join(
        f'<div aria-label="{day}曜日 {count}件" role="listitem" class="mana-week-day">'
        '<div class="mana-week-column" aria-hidden="true">'
        f'<span>{count}</span><div class="mana-week-fill" style="height: {60 * count / high:.1f}px;"></div>'
        f'</div><span aria-hidden="true">{day}</span></div>'
        for day, count in zip(_WEEKDAYS, week.daily_completions, strict=True)
    )
    st.html(
        '<div aria-label="曜日別の完了記録件数" role="list" class="mana-week-chart">'
        f'{bars}</div>'
        """
        <style>
        .mana-week-chart {
            display: grid;
            grid-template-columns: repeat(7, minmax(0, 1fr));
            gap: 0.25rem;
            text-align: center;
            font-size: 0.75rem;
            margin: 0.25rem 0;
        }
        .mana-week-column {
            height: 5rem;
            display: flex;
            flex-direction: column;
            justify-content: flex-end;
            align-items: center;
            border-bottom: 1px solid #75819a;
        }
        .mana-week-fill {
            width: min(70%, 1.5rem);
            background: #5365d9;
            border-radius: 0.2rem 0.2rem 0 0;
        }
        </style>
        """
    )
    st.write(report.comment)
