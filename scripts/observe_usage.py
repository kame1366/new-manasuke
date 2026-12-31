#!/usr/bin/env python3
"""Read-only, local Manasuke research observer. Python 3.10+, stdlib only."""
from __future__ import annotations

import argparse
import csv
import hashlib
import hmac
import html
import json
import os
import sqlite3
import statistics
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass, asdict
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path

JST = timezone(timedelta(hours=9), "JST")
UTC = timezone.utc
MODES = ("DETAILED", "DAILY_TARGET", "UNSPECIFIED")
OUTCOMES = ("COMPLETED", "PARTIAL", "NOT_DONE")
ATTEMPT_STATES = ("SUCCEEDED", "FAILED", "ABANDONED", "IN_PROGRESS")
OPS = ("INITIAL", "REPLAN_NOW", "REPLAN_TOMORROW")
CHAT_STATES = ("reserved", "succeeded", "incomplete", "empty", "failed", "timeout")
EVENTS = (
    "onboarding_open", "target_form_open", "target_saved", "time_settings_saved",
    "plan_requested", "plan_previewed", "plan_applied", "plan_generation_failed",
    "record_open", "record_saved", "record_corrected",
    "mana_open", "mana_help_requested", "mana_help_action_opened",
    "reflection_offered", "reflection_started_manual", "reflection_started_offer",
    "reflection_completed", "reflection_skipped", "reflection_memory_allowed",
    "reflection_memory_declined", "reflection_next_action_chosen",
    "theme_completion_confirmed", "theme_continue_selected",
)
EVENT_TABLE = "manasuke_research_events_v1"
# Only these columns, never passwords, sessions, titles, notes, memo,
# conversation/prompts, raw JSON snapshots or calendar contents.
SPECS = {
    "participants": ("id created_at planning_data_version planning_time_mode",
                     "last_chat_reflection_offer_date last_mana_report_week daily_target_minutes weekend_target_minutes"),
    "study_targets": ("id participant_id kind created_at updated_at archived_at",
                      "continue_after_time_goal use_auto_estimate study_cadence completed_at completed_plan_item_id deadline_date"),
    "plans": ("id participant_id version_no created_at effective_from horizon_end "
              "source_planning_data_version planning_time_mode cleared_at", "daily_target_minutes weekend_target_minutes"),
    "plan_items": ("id plan_id study_target_id start_at end_at study_date origin "
                   "is_cancelled cancelled_at carried_from_plan_item_id planned_minutes created_at",
                   "review_minutes study_cycle continued_from_plan_item_id"),
    "study_results": ("id participant_id plan_item_id study_target_id status "
                      "actual_minutes created_at updated_at", "time_feeling actual_end_position"),
    "plan_generation_attempts": ("id participant_id operation_type status stage "
                                 "started_at updated_at completed_at resulting_plan_id", ""),
    "study_result_revisions": ("study_result_id revised_at", ""),
    "plan_item_adjustments": ("plan_item_id adjustment_type created_at", ""),
    "plan_feasibility_snapshots": ("attempt_id phase aggregate_shortage_minutes "
                                  "strict_set_feasible created_at", "id"),
    "plan_goal_decisions": ("attempt_id mode decision_source individually_feasible created_at", "individual_shortage_minutes"),
    "plan_feasibility_deadline_snapshots": ("snapshot_id cumulative_shortage_minutes feasible", ""),
    "ai_interactions": ("participant_id attempt_id operation_type created_at status",
                        "request_status id prompt_version error_type usage_json"),
    "chat_ai_usage": ("participant_id reserved_at status input_tokens output_tokens", ""),
    "plan_item_reasons": ("plan_item_id", ""),
    "goals": ("id participant_id study_target_id goal_type created_at updated_at", "archived_at target_minutes deadline_is_date_only importance"),
    "learning_policies": ("participant_id study_target_id policy_priority normal_sessions_per_week "
                          "normal_minutes minimum_sessions_per_week minimum_minutes created_at updated_at", ""),
    "available_times": ("participant_id", ""),
    "busy_events": ("participant_id", ""),
    "extra_available_times": ("participant_id", ""),
    "study_target_ranges": ("study_target_id", ""),
    "goal_ranges": ("goal_id", ""),
    "mana_reactions": ("participant_id reaction_id celebrate_on", ""),
    "withdrawn_study_results": ("participant_id withdrawn_at", ""),
    "independent_material_results": ("study_result_id", ""),
    "reflection_presentations": ("participant_id kind study_day", ""),
    "reflection_preferences": ("participant_id enabled revision", ""),
    "reflection_summaries": ("participant_id study_day target_id version updated_at", ""),
    "reflection_insights": ("id participant_id target_id version updated_at", ""),
    "reflection_forgotten_sessions": ("participant_id", ""),
    "plan_reflection_methods": ("plan_item_id insight_id insight_version participant_id", ""),
    EVENT_TABLE: ("event_id participant_id event_name occurred_at flow_id", ""),
}
CORE = {"participants", "study_targets", "plans", "plan_items",
        "study_results", "plan_generation_attempts"}
LINKS = {"plan_items": "plan_id",
         "study_result_revisions": "study_result_id",
         "plan_item_adjustments": "plan_item_id",
         "plan_feasibility_snapshots": "attempt_id",
         "plan_goal_decisions": "attempt_id",
         "plan_item_reasons": "plan_item_id",
         "independent_material_results": "study_result_id",
         "study_target_ranges": "study_target_id",
         "goal_ranges": "goal_id",
         "plan_reflection_methods": "plan_item_id",
         "plan_feasibility_deadline_snapshots": "snapshot_id"}


class ObserverError(Exception):
    """Safe error with no source-row content."""


def stamp(value, field: str) -> datetime:
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if dt.tzinfo is None or dt.utcoffset() is None:
            raise ValueError
        return dt.astimezone(JST)
    except (ValueError, TypeError, AttributeError, OverflowError):
        raise ObserverError(f"日時形式が不正です: {field}（値は非表示）") from None


def opt_stamp(value, field):
    return None if value is None else stamp(value, field)


def day(value, field):
    try:
        return date.fromisoformat(value)
    except (ValueError, TypeError):
        raise ObserverError(f"日付形式が不正です: {field}（値は非表示）") from None


def nonnegative(value, field, *, nullable=False):
    if value is None and nullable:
        return None
    if type(value) is not int or value < 0:
        raise ObserverError(f"数値形式が不正です: {field}（値は非表示）")
    return value


def chunks(values, size=400):
    values = list(values)
    for i in range(0, len(values), size):
        yield values[i:i+size]


def quote_identifier(s):
    # Identifiers originate only from static SPECS.
    return '"' + s.replace('"', '""') + '"'


class Reader:
    def __init__(self, path: Path):
        if not path.is_file():
            raise ObserverError("SQLite DBファイルが存在しません。")
        self.conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)
        self.conn.row_factory = sqlite3.Row
        self.available = {}
        self.missing = {}
        try:
            self.conn.execute("PRAGMA query_only=ON")
            self.conn.execute("PRAGMA trusted_schema=OFF")
            self.conn.execute("BEGIN")
            tables = {r[0] for r in self.conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")}
            for name, (req, opt) in SPECS.items():
                columns = ({r[1] for r in self.conn.execute(
                    f"PRAGMA table_info({quote_identifier(name)})")}
                    if name in tables else set())
                lacking = set(req.split()) - columns
                if lacking:
                    self.missing[name] = ("テーブルなし" if name not in tables
                                          else "必須列なし: " + ", ".join(sorted(lacking)))
                else:
                    self.available[name] = req.split() + [c for c in opt.split() if c in columns]
            bad = sorted(CORE & self.missing.keys())
            if bad:
                raise ObserverError("非対応の中核スキーマ: " + "; ".join(
                    n + " (" + self.missing[n] + ")" for n in bad))
        except BaseException:
            self.conn.close()
            raise

    def read(self, table, keys=None):
        if table not in self.available:
            return None
        field = "id" if table == "participants" else LINKS.get(table, "participant_id")
        columns = ", ".join(map(quote_identifier, self.available[table]))
        base = f"SELECT {columns} FROM {quote_identifier(table)}"
        if keys is None:
            if table != "participants":
                raise ObserverError("内部エラー: コホート条件なし")
            return [dict(r) for r in self.conn.execute(base)]
        result = []
        for batch in chunks(keys):
            marks = ",".join("?" for _ in batch)
            result.extend(dict(r) for r in self.conn.execute(
                f"{base} WHERE {quote_identifier(field)} IN ({marks})", batch))
        return result

    def close(self):
        self.conn.close()  # read-only transaction ends; never commits a write


def load_data(path, cohort=None):
    reader = Reader(path)
    try:
        data = {}
        data["participants"] = reader.read("participants", cohort)
        uids = {r["id"] for r in data["participants"]}
        for t in SPECS:
            if t == "participants" or t in LINKS:
                continue
            data[t] = reader.read(t, uids)
        data["plan_items"] = reader.read("plan_items", {r["id"] for r in data["plans"]})
        link_ids = {
            "plan_items": {r["id"] for r in data["plan_items"]},
            "study_results": {r["id"] for r in data["study_results"]},
            "plan_generation_attempts": {r["id"] for r in data["plan_generation_attempts"]},
            "study_targets": {r["id"] for r in data["study_targets"]},
            "goals": {r["id"] for r in data["goals"] or ()},
        }
        for t, link in LINKS.items():
            if t == "plan_items":
                continue
            if link == "snapshot_id":
                # Parent rows may be unavailable on earlier schemas.
                ids = {r["id"] for r in data.get("plan_feasibility_snapshots") or () if "id" in r}
                data[t] = reader.read(t, ids) if "id" in reader.available.get("plan_feasibility_snapshots", []) else None
                continue
            base = {"plan_id": "plans", "plan_item_id": "plan_items",
                    "study_result_id": "study_results", "attempt_id": "plan_generation_attempts",
                    "study_target_id": "study_targets", "goal_id": "goals"}[link]
            data[t] = reader.read(t, link_ids[base])
        return data, reader.available, reader.missing
    finally:
        reader.close()


@dataclass
class Metric:
    section: str
    metric: str
    value: str
    numerator: str = ""
    denominator: str = ""
    unit: str = ""
    note: str = ""


class Report:
    def __init__(self, k):
        self.k = k
        self.metrics = []

    def missing(self, section, name, note):
        self.metrics.append(Metric(section, name, "未計測", note=note))

    def hidden(self, section, name, unit, note):
        self.metrics.append(Metric(section, name, "非表示", unit=unit, note=note))

    def total(self, section, name, values, eligible, unit="件", note=""):
        """values: (participant, nonnegative amount), eligible: participant set."""
        data = [(u, x) for u, x in values if u in eligible]
        positive = {u for u, x in data if x > 0}
        if (eligible and len(eligible) < self.k) or 0 < len(positive) < self.k:
            self.hidden(section, name, unit, note)
            return
        self.metrics.append(Metric(section, name, str(sum(x for _, x in data)),
                                   unit=unit, note=note))

    def size(self, section, name, eligible, note=""):
        if eligible and len(eligible) < self.k:
            self.hidden(section, name, "人", note)
        else:
            self.metrics.append(Metric(section, name, str(len(eligible)), unit="人", note=note))

    def ratio(self, section, name, rows, note=""):
        """rows: sequence of (participant, boolean); units may be people or DB records."""
        rows = list(rows)
        users = {u for u, _ in rows}
        yes = {u for u, b in rows if b}
        no = {u for u, b in rows if not b}
        if not rows:
            self.missing(section, name, "分母0 / " + note)
            return
        if len(users) < self.k or 0 < len(yes) < self.k or 0 < len(no) < self.k:
            self.hidden(section, name, "%", note)
            return
        n = sum(bool(b) for _, b in rows)
        self.metrics.append(Metric(section, name, f"{100*n/len(rows):.1f}",
                                   str(n), str(len(rows)), "%", note))

    def median(self, section, name, rows, unit, note=""):
        rows = list(rows)
        if not rows:
            self.missing(section, name, "有効値なし / " + note)
        elif len({u for u, _ in rows}) < self.k:
            self.hidden(section, name, unit, note)
        else:
            self.metrics.append(Metric(section, name, f"{statistics.median(v for _, v in rows):.1f}",
                                       denominator=str(len(rows)), unit=unit, note=note))


class Analysis:
    def __init__(self, data, available, missing, start, end, k, now):
        self.d = data
        self.available = available
        self.missing = missing
        self.start = start
        self.end = end
        self.now = now
        self.lo = datetime.combine(start, time.min, JST)
        self.hi = min(datetime.combine(end + timedelta(days=1), time.min, JST), now + timedelta(microseconds=1))
        self.r = Report(k)
        self.events = defaultdict(Counter)  # (participant, JST date) -> controlled event names only
        self.quality = Counter()
        self.part = {p["id"]: p for p in data["participants"]}
        self.joined = {u: stamp(p["created_at"], "participants.created_at") for u, p in self.part.items()}
        self.users = {u for u, t in self.joined.items() if t < self.hi}
        self.targets = self.owned("study_targets")
        self.plans = self.owned("plans")
        self.attempts = self.owned("plan_generation_attempts")
        self.items = {}
        for i in data["plan_items"]:
            p, t = self.plans.get(i["plan_id"]), self.targets.get(i["study_target_id"])
            if not p or not t or p["participant_id"] != t["participant_id"]:
                if any(raw["id"] == i["plan_id"] and raw["participant_id"] not in self.users
                       for raw in data["plans"]):
                    continue
                self.quality["学習項目の所有関係不整合"] += 1
                continue
            self.items[i["id"]] = dict(i, participant_id=p["participant_id"])
        self.results = {}
        for x in data["study_results"]:
            i = self.items.get(x["plan_item_id"])
            if (not i or i["participant_id"] != x["participant_id"]
                    or i["study_target_id"] != x["study_target_id"]):
                if x["participant_id"] in self.users:
                    self.quality["学習記録の所有関係不整合"] += 1
                continue
            if x["plan_item_id"] in self.results:
                raise ObserverError("学習記録が同一plan_itemに重複しています。")
            self.results[x["plan_item_id"]] = x
        self.result_ids = {x["id"]: x for x in self.results.values()}
        self.plan_times = {}
        self.by_user = defaultdict(list)
        self.items_by_plan = defaultdict(list)
        for p in self.plans.values():
            dates = tuple(opt_stamp(p[f], f"plans.{f}") for f in
                          ("created_at", "effective_from", "horizon_end", "cleared_at"))
            created, effective, horizon, _ = dates
            if created is None or effective is None or horizon is None or effective >= horizon:
                raise ObserverError("plans の有効期間が不正です。")
            self.plan_times[p["id"]] = dates
            self.by_user[p["participant_id"]].append(p)
        for i in self.items.values():
            self.items_by_plan[i["plan_id"]].append(i)
        self.move_children = defaultdict(list)
        for i in self.items.values():
            if i["origin"] == "USER_CREATED" and i["carried_from_plan_item_id"] is not None:
                source = self.items.get(i["carried_from_plan_item_id"])
                if source and source["participant_id"] == i["participant_id"]:
                    self.move_children[source["id"]].append(i)
        self.record_dates = defaultdict(set)
        self.validate_snapshot()

    def validate_snapshot(self):
        # A declared backup time cannot precede rows already present in that backup.
        # Effective dates/deadlines may legitimately be in the future; not checked.
        fields = {
            "participants": ("created_at",), "study_targets": ("created_at", "updated_at", "archived_at"),
            "plans": ("created_at", "cleared_at"), "plan_items": ("created_at", "cancelled_at"),
            "study_results": ("created_at", "updated_at"),
            "plan_generation_attempts": ("started_at", "updated_at", "completed_at"),
            "study_result_revisions": ("revised_at",), "plan_item_adjustments": ("created_at",),
            "plan_feasibility_snapshots": ("created_at",), "plan_goal_decisions": ("created_at",),
            "ai_interactions": ("created_at",), "chat_ai_usage": ("reserved_at",),
            "withdrawn_study_results": ("withdrawn_at",),
            "reflection_summaries": ("updated_at",), "reflection_insights": ("updated_at",),
            "learning_policies": ("created_at", "updated_at"), "goals": ("created_at", "updated_at", "archived_at"),
            EVENT_TABLE: ("occurred_at",),
        }
        # Live snapshot starts just after the clock was sampled; tolerate a small race.
        limit = self.now + timedelta(seconds=5)
        for table, columns in fields.items():
            for row in self.d.get(table) or ():
                for field in columns:
                    dt = opt_stamp(row.get(field), table + "." + field)
                    if dt is not None and dt > limit:
                        raise ObserverError("DB行の保存日時が指定取得時点より後です。バックアップ取得日時を確認してください。")

    def owned(self, name):
        return {x["id"]: x for x in self.d[name] if x["participant_id"] in self.users}

    def inside(self, dt):
        return self.lo <= dt < self.hi

    def emit(self, u, dt, name):
        if u in self.users and self.inside(dt) and dt >= self.joined[u]:
            self.events[(u, dt.date())][name] += 1

    def optional(self, table):
        return self.d.get(table) is not None

    def active_plan(self, u, at):
        # Select latest *started* version first; expired latest does not revive older one.
        candidates = []
        for p in self.by_user[u]:
            created, effective, _, cleared = self.plan_times[p["id"]]
            if created <= at and effective <= at and (cleared is None or cleared > at):
                candidates.append(p)
        p = max(candidates, key=lambda row: row["version_no"], default=None)
        if p is None or at >= self.plan_times[p["id"]][2]:
            return None
        return p

    def item_anchor(self, i):
        if i["study_date"] is not None:
            d = day(i["study_date"], "plan_items.study_date")
            # Daily task has no exact scheduled time: use end-of-day selection.
            return d, datetime.combine(d + timedelta(days=1), time.min, JST) - timedelta(microseconds=1)
        if i["start_at"] is None or i["end_at"] is None:
            raise ObserverError("plan_itemsの予定日時/日付が欠落しています。")
        st, en = stamp(i["start_at"], "plan_items.start_at"), stamp(i["end_at"], "plan_items.end_at")
        if st >= en:
            raise ObserverError("plan_items の時間区間が不正です。")
        return st.date(), st

    def cancelled_before(self, i, at):
        cancelled = opt_stamp(i["cancelled_at"], "plan_items.cancelled_at")
        if bool(i["is_cancelled"]) != (cancelled is not None):
            raise ObserverError("plan_itemsの取消状態が不整合です。")
        return cancelled is not None and cancelled <= at

    def due_items(self):
        due = []
        for i in self.items.values():
            u = i["participant_id"]
            d, at = self.item_anchor(i)
            if not self.start <= d <= self.end or d >= self.now.date():
                continue
            # Exclude item rows not yet created at their estimated observation time.
            if stamp(i["created_at"], "plan_items.created_at") > at:
                self.quality["予定時点より後に作成された項目（予定集計対象外）"] += 1
                continue
            p = self.active_plan(u, at)
            if p is None or p["id"] != i["plan_id"] or self.cancelled_before(i, at):
                continue
            t = self.targets[i["study_target_id"]]
            archived = opt_stamp(t["archived_at"], "study_targets.archived_at")
            if archived is not None and archived <= at:
                continue
            if any(stamp(c["created_at"], "plan_items.created_at") <= at
                   and not self.cancelled_before(c, at) for c in self.move_children[i["id"]]):
                continue
            due.append((u, d, i, self.results.get(i["id"])))
        return due

    def run(self):
        r, U = self.r, self.users
        r.size("01 対象", "期間終了までに作成された対象アカウント", U,
               "DBに現存する全アカウント。削除済みのアカウントは復元不可。")
        newcomers = {u for u in U if self.inside(self.joined[u])}
        r.size("01 対象", "期間内の新規アカウント", newcomers, "削除済みは復元不可。")
        for u in newcomers:
            self.emit(u, self.joined[u], "account_created")
        for name, rows, field, event in (
                ("study_targets", self.targets.values(), "created_at", "target_created"),
                ("study_targets", self.targets.values(), "updated_at", "target_latest_update"),
                ("plans", self.plans.values(), "created_at", "plan_created"),
                ("plans", self.plans.values(), "cleared_at", "plan_version_cleared"),
                ("plan_generation_attempts", self.attempts.values(), "started_at", "attempt_started"),
                ("study_results", self.results.values(), "created_at", "record_created")):
            for row in rows:
                dt = opt_stamp(row[field], name + "." + field)
                if dt is not None:
                    self.emit(row["participant_id"], dt, event)
        for x in self.results.values():
            u = x["participant_id"]
            dt = stamp(x["created_at"], "study_results.created_at")
            if dt >= self.joined[u] and dt <= self.now:
                self.record_dates[u].add(dt.date())
            if x["status"] not in OUTCOMES:
                self.quality["未知の学習記録状態"] += 1
        for x in self.attempts.values():
            u = x["participant_id"]
            dt = stamp(x["started_at"], "attempt.started_at")
            if x["operation_type"] in OPS:
                self.emit(u, dt, "attempt_" + x["operation_type"].lower())
            if x["status"] not in ATTEMPT_STATES:
                self.quality["未知の計画試行状態"] += 1
        for table, parent, field, key, name in (
                ("study_result_revisions", self.result_ids, "revised_at", "study_result_id", "record_revised"),
                ("plan_item_adjustments", self.items, "created_at", "plan_item_id", "item_adjusted")):
            if self.optional(table):
                for x in self.d[table]:
                    row = parent.get(x[key])
                    if not row:
                        continue
                    if table == "plan_item_adjustments":
                        name = {"USER_EDIT": "item_user_edit", "SCHEDULE_REMAINING": "item_rescheduled",
                                "PROGRESS_SYNC": "item_progress_sync"}.get(x["adjustment_type"], "item_adjusted_other")
                    self.emit(row["participant_id"], stamp(x[field], table + "." + field), name)
        self.funnel(newcomers)
        self.planning()
        self.task_metrics()
        self.continuation()
        self.ai_metrics()
        self.reflection()
        self.latest_features()
        self.activity()
        return r

    def funnel(self, newcomers):
        r = self.r
        s = "02 初回導線（期間内の新規作成者）"
        by_target = defaultdict(list)
        by_attempt = defaultdict(list)
        by_result = defaultdict(list)
        for t in self.targets.values():
            by_target[t["participant_id"]].append(stamp(t["created_at"], "study_targets.created_at"))
        for a in self.attempts.values():
            by_attempt[a["participant_id"]].append(a)
        for x in self.results.values():
            by_result[x["participant_id"]].append(stamp(x["created_at"], "study_results.created_at"))
        reached = [set() for _ in range(4)]
        elapsed_to_plan = []
        for u in newcomers:
            ts = [t for t in by_target[u] if self.joined[u] <= t < self.hi]
            if not ts:
                continue
            first = min(ts)
            reached[0].add(u)
            ats = [a for a in by_attempt[u] if first <= stamp(a["started_at"], "attempt.started_at") < self.hi]
            if not ats:
                continue
            reached[1].add(u)
            saved = []
            for a in ats:
                p = self.plans.get(a["resulting_plan_id"])
                if a["status"] == "SUCCEEDED" and p and p["participant_id"] == u:
                    pc = self.plan_times[p["id"]][0]
                    if stamp(a["started_at"], "attempt.started_at") <= pc < self.hi:
                        saved.append(pc)
            if not saved:
                continue
            reached[2].add(u)
            elapsed_to_plan.append((u, (min(saved) - self.joined[u]).total_seconds() / 60))
            if any(min(saved) <= d < self.hi for d in by_result[u]):
                reached[3].add(u)
        for label, members in zip(("学習内容登録", "計画試行", "計画保存成功", "最初の記録作成"), reached):
            r.ratio(s, label, ((u, u in members) for u in newcomers),
                    "分母=期間内新規作成者。DB現存行の時系列で到達を推定。画面遷移とは異なる。")
        for name, previous, following in (
                ("学習内容登録から計画試行", reached[0], reached[1]),
                ("計画試行から保存成功", reached[1], reached[2]),
                ("計画保存から記録作成", reached[2], reached[3])):
            r.ratio(s, name, ((u, u in following) for u in previous),
                    "分母=期間内に前段階に到達した新規者。期間終了による打切りを含む。")
        r.median(s, "アカウント作成から計画保存までの経過時間", elapsed_to_plan, "分",
                 "期間内到達者のみ。アプリ内の滞在時間や操作時間ではない。")
        for offset in (1, 3, 7):
            eligible = {u for u in newcomers if self.joined[u].date()+timedelta(days=offset) <= self.end
                        and self.joined[u].date()+timedelta(days=offset) < self.now.date()}
            r.ratio(s, f"登録日+{offset}日に記録作成", ((u, self.joined[u].date()+timedelta(days=offset)
                in self.record_dates[u]) for u in eligible),
                "分母=当該日を観察し終えた新規者。アプリ起動・学習継続そのものではない。")

    def planning(self):
        r, U = self.r, self.users
        s = "03 計画・再計画"
        attempts = [x for x in self.attempts.values() if self.inside(stamp(x["started_at"], "attempt.started_at"))]
        for op in OPS:
            selected = [x for x in attempts if x["operation_type"] == op]
            r.total(s, op + " 試行", ((x["participant_id"], 1) for x in selected), U, note="試行開始日で集計。")
        for status in ATTEMPT_STATES:
            r.ratio(s, status + " 割合", ((x["participant_id"], x["status"] == status) for x in attempts),
                    "分母=期間中に開始された試行（現在の状態）。進行中を失敗にしない。")
        for stage in ("FEASIBILITY", "AWAITING_GOAL_DECISION", "AI_PLANNING", "SCHEDULING"):
            unfinished = [x for x in attempts if x["status"] != "SUCCEEDED"]
            r.ratio(s, "成功以外の試行の最終段階: " + stage,
                    ((x["participant_id"], x["stage"] == stage) for x in unfinished),
                    "分母=期間開始試行のうち現在成功以外。進行中・中断・失敗を含む。最終stageであって原因ではない。")
        durations = []
        for x in attempts:
            a, b = stamp(x["started_at"], "attempt.started_at"), opt_stamp(x["completed_at"], "attempt.completed_at")
            if x["status"] == "SUCCEEDED" and b is not None and b >= a:
                durations.append((x["participant_id"], (b-a).total_seconds()))
        r.median(s, "成功計画試行の所要時間 中央値", durations, "秒", "開始〜完了。AI処理だけの時間ではない。")
        for mode in MODES:
            r.ratio(s, "現在の設定: " + mode, ((u, self.part[u]["planning_time_mode"] == mode) for u in U),
                    "分母=対象者。期間終了時ではなく分析実行時の値。NULLは別扱い。")
        r.ratio(s, "現在の設定モード未設定", ((u, self.part[u]["planning_time_mode"] is None) for u in U),
                "分母=対象者。現在値。")
        for mode in MODES:
            selected = [p for p in self.plans.values() if self.inside(self.plan_times[p["id"]][0])]
            r.ratio(s, "保存計画のモード: " + mode,
                    ((p["participant_id"], p["planning_time_mode"] == mode) for p in selected),
                    "分母=期間内に保存された計画版。利用者数ではない。")
        current = [(u, self.active_plan(u, self.now)) for u in U]
        r.ratio(s, "現在、適用中の計画がある", ((u, p is not None) for u, p in current),
                "現在時点の適用版。期限切れ最新版から旧版へ戻さない。")
        r.ratio(s, "現在の適用版で設定と計画版が不一致", ((u, p["source_planning_data_version"]
                    != self.part[u]["planning_data_version"]) for u, p in current if p),
                "分母=現在適用中の計画がある人。版不一致は計画破綻そのものではない。")
        a_ids = {x["id"]: x["participant_id"] for x in attempts}
        if self.optional("plan_feasibility_snapshots"):
            base = [x for x in self.d["plan_feasibility_snapshots"]
                    if x["attempt_id"] in a_ids and x["phase"] == "BASELINE_ALL_STRICT"]
            r.ratio(s, "初期の実現可能性判定で時間不足", ((a_ids[x["attempt_id"]],
                    x["aggregate_shortage_minutes"] > 0 or x["strict_set_feasible"] == 0) for x in base),
                    "分母=期間内開始試行のBASELINE_ALL_STRICT保存行。未判定は分母外。")
            if self.optional("plan_feasibility_deadline_snapshots"):
                snapshots = {x["id"]: a_ids[x["attempt_id"]] for x in base if "id" in x}
                deadlines = [x for x in self.d["plan_feasibility_deadline_snapshots"] if x["snapshot_id"] in snapshots]
                r.ratio(s, "期限別の初期実現可能性判定で不足",
                        ((snapshots[x["snapshot_id"]], x["cumulative_shortage_minutes"] > 0 or x["feasible"] == 0) for x in deadlines),
                        "分母=初期判定に保存された期限別行。個々の期限は出力しない。")
        else:
            r.missing(s, "実現可能性判定", "対応テーブルなし/列不足")
        if self.optional("plan_goal_decisions"):
            rows = [x for x in self.d["plan_goal_decisions"] if x["attempt_id"] in a_ids]
            r.ratio(s, "目標判断 BEST_EFFORT", ((a_ids[x["attempt_id"]], x["mode"] == "BEST_EFFORT") for x in rows),
                    "分母=期間内開始試行の目標判断行。ユーザーが選んだとは限らない。")
        else:
            r.missing(s, "目標判断", "対応テーブルなし/列不足")

    def task_metrics(self):
        r, U = self.r, self.users
        s = "04 学習記録・予定との比較"
        due = self.due_items()
        for u, d, i, x in due:
            counters = self.events[(u, d)]
            counters["due_item"] += 1
            if x is not None:
                counters["due_recorded"] += 1
                if x["status"] == "COMPLETED":
                    counters["due_completed"] += 1
        r.total(s, "観測対象の予定項目", ((u, 1) for u, _, _, _ in due), U,
                note="DB行単位の推定。時刻指定は開始時、日単位は終日時点の適用版。")
        for state in (*OUTCOMES, "UNRECORDED", "OTHER"):
            def category(x):
                return "UNRECORDED" if x is None else (x["status"] if x["status"] in OUTCOMES else "OTHER")
            r.ratio(s, "予定項目: " + state,
                    ((u, category(x) == state) for u, _, _, x in due),
                    "分母=観測対象予定行。現在の記録状態。未記録と未実施は別。後日記録・修正を含む。")
        r.ratio(s, "予定項目の記録入力率", ((u, x is not None) for u, _, _, x in due),
                "分母=観測対象予定行。達成率とは別。")
        recorded = [(u, x) for u, _, _, x in due if x is not None and x["status"] in OUTCOMES]
        r.ratio(s, "記録済み予定の完了割合", ((u, x["status"] == "COMPLETED") for u, x in recorded),
                "分母=状態が判明した記録済み予定行。未記録を完了扱い/未実施扱いしない。")
        r.total(s, "観測予定の計画分数", ((u, nonnegative(i["planned_minutes"], "planned_minutes"))
                for u, _, i, _ in due), U, unit="分", note="予定行の合計。現在DBでの予定内容。")
        if "daily_target_minutes" in self.available["plans"]:
            daily_minutes = Counter()
            for u, d, i, _ in due:
                p = self.plans[i["plan_id"]]
                if p["planning_time_mode"] == "DAILY_TARGET":
                    daily_minutes[(u, d, p["id"])] += i["planned_minutes"]
            comparisons = []
            deltas = []
            for (u, d, pid), count in daily_minutes.items():
                p = self.plans[pid]
                if d.weekday() >= 5 and "weekend_target_minutes" not in self.available["plans"]:
                    continue  # don't assume legacy weekday settings for weekends
                target = p.get("weekend_target_minutes") if d.weekday() >= 5 else p["daily_target_minutes"]
                if target is None and d.weekday() >= 5:
                    target = p["daily_target_minutes"]  # same fallback as domain/time_rules.py
                if target is not None and target > 0:
                    comparisons.append((u, count > target))
                    deltas.append((u, count - target))
            r.ratio(s, "日別目標時間を超える計画版日", comparisons,
                    "分母=DAILY_TARGETの観測予定が1行以上ある計画版×日（目標分数あり）。現在の予定から推定。")
            r.median(s, "日別の計画分数－目標分数 中央値", deltas, "分",
                     "同上。負値は目標より少ない。対象時間や調整理由は別途確認。")
        else:
            r.missing(s, "日別目標時間との比較", "daily_target_minutes列なし。")
        minutes = []
        for u, _, i, x in due:
            if x:
                actual = nonnegative(x["actual_minutes"], "actual_minutes", nullable=True)
                if (actual is not None and i["planned_minutes"] > 0 and
                        self.plans[i["plan_id"]]["planning_time_mode"] != "UNSPECIFIED"):
                    minutes.append((u, actual / i["planned_minutes"] * 100))
        r.median(s, "実績/予定時間比 中央値", minutes, "%", "時間設定あり・実績分数が入力された予定行のみ。時間指定なしの内部参考分数は除外。")
        rows = [x for x in self.results.values() if self.inside(stamp(x["created_at"], "study_results.created_at"))]
        r.total(s, "期間中に新規作成された記録（全計画版）", ((x["participant_id"], 1) for x in rows), U,
                note="予定比較とは別。古い版への後日記録を含む。記録の作成回数を測る。")
        r.ratio(s, "実績時間の入力率", ((x["participant_id"], x["actual_minutes"] is not None) for x in rows),
                "分母=期間内作成記録。現在値。")
        if "time_feeling" in self.available["study_results"]:
            r.ratio(s, "時間感覚の回答あり", ((x["participant_id"], x["time_feeling"] is not None) for x in rows),
                    "分母=期間内作成記録。本人が入力した保存値。")
        known_minutes = [(x["participant_id"], nonnegative(x["actual_minutes"], "actual_minutes"))
                         for x in rows if x["actual_minutes"] is not None]
        if known_minutes:
            if len({u for u, _ in known_minutes}) < r.k:
                r.hidden(s, "期間内作成記録の実績分数（入力値のみ）", "分", "入力者が少数。")
            else:
                r.total(s, "期間内作成記録の実績分数（入力値のみ）", known_minutes, U, unit="分",
                        note="現在の記録値の合計。記録作成日に帰属し、実際の学習日・無記録分は不明。")
        else:
            r.missing(s, "期間内作成記録の実績分数（入力値のみ）", "実績時間の入力値なし。")
        if "review_minutes" in self.available["plan_items"]:
            r.ratio(s, "観測予定に復習分数がある", ((u, i["review_minutes"] > 0) for u, _, i, _ in due),
                    "分母=観測予定行。復習が効果的だったことの証明ではない。")
        else:
            r.missing(s, "復習分数", "review_minutes列なし")
        if self.optional("plan_item_reasons"):
            reason_ids = {x["plan_item_id"] for x in self.d["plan_item_reasons"]}
            r.ratio(s, "システム生成予定に理由行がある",
                    ((u, i["id"] in reason_ids) for u, _, i, _ in due if i["origin"] == "SYSTEM_GENERATED"),
                    "分母=観測予定のSYSTEM_GENERATED行。理由本文・妥当性・表示有無は未検証。")
        else:
            r.missing(s, "計画理由行", "対応テーブルなし/列不足")
        for kind in ("MATERIAL", "THEME"):
            r.ratio(s, kind + " 予定の完了割合",
                    ((u, x is not None and x["status"] == "COMPLETED") for u, _, i, x in due
                     if self.targets[i["study_target_id"]]["kind"] == kind),
                    "分母=当該種別の観測予定行。未記録込みの観測完了率で、実際の学習率ではない。")

    def continuation(self):
        r = self.r
        s = "05 継続学習（消失候補）"
        if not {"continue_after_time_goal", "study_cadence"}.intersection(self.available["study_targets"]):
            r.missing(s, "継続テーマの再計画反映", "継続フラグ列なし。計測不能。")
            return
        # Current flag only: previous settings may have changed since the replan.
        prior_completed = defaultdict(list)
        for iid, x in self.results.items():
            if x["status"] == "COMPLETED":
                prior_completed[x["study_target_id"]].append((self.items[iid]["plan_id"],
                    max(stamp(x["created_at"], "study_results.created_at"),
                        stamp(x["updated_at"], "study_results.updated_at"))))
        comparisons = []
        replan_ids = set()
        for a in self.attempts.values():
            pid = a["resulting_plan_id"]
            if a["operation_type"] not in ("REPLAN_NOW", "REPLAN_TOMORROW") or a["status"] != "SUCCEEDED":
                continue
            p = self.plans.get(pid)
            if p and p["participant_id"] == a["participant_id"] and self.inside(self.plan_times[pid][0]):
                replan_ids.add(pid)
        for pid in replan_ids:
            p = self.plans[pid]
            u = p["participant_id"]
            pc, effective, horizon, _ = self.plan_times[pid]
            covered = set()
            for i in self.items_by_plan[pid]:
                _, anchor = self.item_anchor(i)
                if effective <= anchor < horizon and not i["is_cancelled"]:
                    covered.add(i["study_target_id"])
            for tid, completions in prior_completed.items():
                t = self.targets.get(tid)
                if not t or t["participant_id"] != u:
                    continue
                cadence = self.cadence(t)
                if cadence.get("pattern") != "repeat" and not (t.get("study_cadence") is None
                        and t["kind"] == "THEME" and t.get("continue_after_time_goal") == 1):
                    continue
                archived = opt_stamp(t["archived_at"], "study_targets.archived_at")
                completed = opt_stamp(t.get("completed_at"), "study_targets.completed_at")
                if stamp(t["created_at"], "study_targets.created_at") > pc or (archived and archived <= pc) or (completed and completed <= pc):
                    continue
                if any(old != pid and dt <= pc for old, dt in completions):
                    comparisons.append((u, tid in covered))
        r.ratio(s, "以前完了した継続学習対象が再計画に残る", comparisons,
                "分母=再計画版×継続設定repeat（教材・テーマ）または旧継続フラグONのテーマ。別版の完了保存後。現在の設定・取消状態で推定し、期限・頻度等により欠落はバグと断定不可。")

    def ai_metrics(self):
        r, U = self.r, self.users
        s = "06 AI・マナ"
        attempts = {a["id"]: a for a in self.attempts.values()
                    if self.inside(stamp(a["started_at"], "attempt.started_at")) and a["status"] == "SUCCEEDED"}
        if self.optional("ai_interactions"):
            ai = [x for x in self.d["ai_interactions"] if x["participant_id"] in U]
            planning = [x for x in ai if x["operation_type"] == "PLANNING_GENERATION" and
                        self.inside(stamp(x["created_at"], "ai_interactions.created_at"))]
            r.total(s, "計画AI interaction行", ((x["participant_id"], 1) for x in planning), U,
                    note="作成日で計測。API呼び出し回数と同一ではない。")
            if "request_status" in self.available["ai_interactions"]:
                responded = {(x["participant_id"], x["attempt_id"]) for x in ai
                             if x["operation_type"] == "PLANNING_GENERATION" and
                             x["request_status"] == "RESPONDED" and x["status"] == "SUCCEEDED"}
                r.ratio(s, "成功計画試行にAI応答成功の記録あり",
                        ((a["participant_id"], (a["participant_id"], aid) in responded) for aid, a in attempts.items()),
                        "分母=期間内開始の成功試行。応答記録がない場合もAPI未呼出とは断定しない。")
            else:
                r.missing(s, "AI応答の確認", "request_status列なし")
            if {"id", "prompt_version", "error_type", "request_status"} <= set(self.available["ai_interactions"]):
                selected = {}
                for x in ai:
                    key = (x["participant_id"], x["attempt_id"])
                    if (x["operation_type"] != "PLANNING_GENERATION"
                            or not str(x["prompt_version"]).startswith("planning-days-")
                            or x["status"] not in ("SUCCEEDED", "SKIPPED")):
                        continue
                    if key not in selected or selected[key]["id"] < x["id"]:
                        selected[key] = x
                def classification(aid, a):
                    x = selected.get((a["participant_id"], aid))
                    if x is None:
                        return "UNKNOWN"
                    if x["error_type"] == "VALIDATED_REFERENCE_FALLBACK":
                        return "REFERENCE_FALLBACK"
                    if x["status"] == "SKIPPED":
                        return "SKIPPED_OTHER"
                    if x["request_status"] == "RESPONDED" and x["status"] == "SUCCEEDED":
                        return "AI_RESPONDED"
                    return "UNKNOWN"
                for label in ("AI_RESPONDED", "REFERENCE_FALLBACK", "SKIPPED_OTHER", "UNKNOWN"):
                    r.ratio(s, "成功計画の採用経路: " + label,
                            ((a["participant_id"], classification(aid, a) == label) for aid, a in attempts.items()),
                            "成功試行の最新計画生成SUCCEEDED/SKIPPED行（planning-days-*）。応答があっても参照配分に切替ならfallback。")
            else:
                r.missing(s, "成功計画の採用経路", "必要列なし")
            if "usage_json" in self.available["ai_interactions"]:
                for field in ("input_tokens", "output_tokens"):
                    values = []
                    for x in planning:
                        try:
                            obj = json.loads(x["usage_json"] or "{}")
                            value = obj.get(field) if isinstance(obj, dict) else None
                        except (TypeError, ValueError):
                            value = None
                        if type(value) is int and value >= 0:
                            values.append((x["participant_id"], value))
                    if values:
                        r.total(s, "計画AI " + field, values, U, unit="token", note="保存された数値のみ。未保存分は不明。")
                    else:
                        r.missing(s, "計画AI " + field, "数値保存なし")
        else:
            r.missing(s, "計画AI", "対応テーブルなし/列不足")
        if self.optional("chat_ai_usage"):
            rows = [x for x in self.d["chat_ai_usage"] if x["participant_id"] in U
                    and self.inside(stamp(x["reserved_at"], "chat_ai_usage.reserved_at"))]
            for x in rows:
                self.emit(x["participant_id"], stamp(x["reserved_at"], "chat_ai_usage.reserved_at"), "chat_ai_reserved")
            r.total(s, "マナAI利用予約", ((x["participant_id"], 1) for x in rows), U,
                    note="予約件数。定型応答・チャットを開いた回数・総メッセージ数ではない。")
            for status in CHAT_STATES:
                r.ratio(s, "マナAI: " + status, ((x["participant_id"], x["status"] == status) for x in rows),
                        "分母=期間内予約行。現在状態。")
            for field in ("input_tokens", "output_tokens"):
                known = [(x["participant_id"], nonnegative(x[field], field)) for x in rows if x[field] is not None]
                if not known:
                    r.missing(s, "マナAI " + field, "トークン入力値なし。")
                elif len({u for u, _ in known}) < r.k:
                    r.hidden(s, "マナAI " + field, "token", "値のある利用者が少数。")
                else:
                    r.total(s, "マナAI " + field, known, U, unit="token", note="保存済み値のみ。NULLは不明。")
                r.ratio(s, field + " 記録あり", ((x["participant_id"], x[field] is not None) for x in rows),
                        "分母=期間内予約。")
        else:
            r.missing(s, "マナAI利用量", "対応テーブルなし/列不足")

    def reflection(self):
        r, U = self.r, self.users
        s = "07 振り返り・画面導線"
        if "last_chat_reflection_offer_date" in self.available["participants"]:
            r.ratio(s, "現在の最終振り返り案内日が期間内",
                    ((u, self.start <= day(self.part[u]["last_chat_reflection_offer_date"],
                                           "last_chat_reflection_offer_date") <= self.end
                      if self.part[u]["last_chat_reflection_offer_date"] is not None else False) for u in U),
                    "最終案内日だけを保存する旧仕様の指標。案内回数・表示確認・開始・完了ではない。")
        else:
            r.missing(s, "最終振り返り案内日", "対応列なし")
        if not self.optional(EVENT_TABLE):
            r.missing(s, "画面閲覧・離脱・振り返り開始/完了・案内後の遷移",
                      "追加計測契約のテーブルなし/列不足。0回と解釈しない。")
            return
        flows = defaultdict(list)
        events = defaultdict(list)
        for x in self.d[EVENT_TABLE]:
            u, name = x["participant_id"], x["event_name"]
            if u not in U:
                continue
            if name not in EVENTS:
                self.quality["計測契約外イベント（集計外）"] += 1
                continue
            dt = stamp(x["occurred_at"], EVENT_TABLE+".occurred_at")
            # Keep flows starting inside period, only with evidence before period end.
            if self.inside(dt):
                self.emit(u, dt, name)
                events[name].append((u, 1))
                if isinstance(x["flow_id"], str) and x["flow_id"]:
                    flows[(u, x["flow_id"])].append((dt, name))
        for name in EVENTS:
            r.total(s, "計測: " + name, events[name], U,
                    note="追加イベント契約v1の期間内保存行。0件でも各イベントの実装・正常稼働は別途確認。")
        for begin, finish in (("target_form_open", "target_saved"), ("plan_requested", "plan_applied"),
                              ("record_open", "record_saved"), ("reflection_offered", "reflection_started_offer"),
                              ("reflection_started_offer", "reflection_completed"),
                              ("reflection_started_manual", "reflection_completed")):
            rows = []
            for (u, _), flow in flows.items():
                starts = [dt for dt, n in flow if n == begin]
                if starts:
                    rows.append((u, any(dt >= min(starts) and n == finish for dt, n in flow)))
            r.ratio(s, begin + " → " + finish, rows,
                    "分母=期間内開始・flow_idありのフロー。終了も期間内・開始以降のみ。期間境界で打切り。差は離脱確定ではない。")

    @staticmethod
    def cadence(target):
        try:
            value = json.loads(target.get("study_cadence") or "{}")
            return value if isinstance(value, dict) else {}
        except (ValueError, TypeError):
            return {}

    def latest_features(self):
        """Current-schema observations, no free text, identifiers or session content in output."""
        r, U = self.r, self.users
        s = "09 学習設定・継続頻度"
        active = [t for t in self.targets.values() if t["archived_at"] is None]
        for kind in ("MATERIAL", "THEME"):
            rows = [t for t in active if t["kind"] == kind]
            r.total(s, kind + " 有効な学習対象", ((t["participant_id"], 1) for t in rows), U,
                    note="取得時点の未アーカイブ行。完了済みを含む。")
            if "study_cadence" in self.available["study_targets"]:
                for pattern in ("finish", "repeat", "unconfirmed", "legacy", "other"):
                    def which(t):
                        if t.get("study_cadence") is None:
                            return "legacy"
                        p = self.cadence(t).get("pattern")
                        return p if p in ("finish", "repeat", "unconfirmed") else "other"
                    r.ratio(s, kind + " 継続設定: " + pattern,
                            ((t["participant_id"], which(t) == pattern) for t in rows),
                            "分母=現在の未アーカイブ対象。legacyは旧設定、otherは解釈不能。")
                repeated = [t for t in rows if self.cadence(t).get("pattern") == "repeat"]
                for freq in ("flexible", "daily", "weekly", "weekdays", "other"):
                    r.ratio(s, kind + " repeat頻度: " + freq,
                            ((t["participant_id"], (self.cadence(t).get("frequency") if self.cadence(t).get("frequency")
                                in ("flexible", "daily", "weekly", "weekdays") else "other") == freq) for t in repeated),
                            "分母=現在のrepeat対象。")
            if "completed_at" in self.available["study_targets"]:
                r.ratio(s, kind + " 対象全体の完了", ((t["participant_id"], t["completed_at"] is not None) for t in rows),
                        "現在の対象完了状態。個々のタスク完了とは別。")
        if "use_auto_estimate" in self.available["study_targets"]:
            r.ratio(s, "教材の自動見積もり設定", ((t["participant_id"], t["use_auto_estimate"] == 1)
                    for t in active if t["kind"] == "MATERIAL"), "分母=現在未アーカイブの教材。")
        for table, label, owner in (
                ("goals", "目標行", None), ("learning_policies", "学習方針行", None),
                ("available_times", "通常空き時間設定行", None),
                ("busy_events", "予定による除外設定行", None),
                ("extra_available_times", "追加空き時間設定行", None),
                ("study_target_ranges", "教材範囲行", self.targets),
                ("goal_ranges", "目標範囲行", {x["id"]: x for x in self.d.get("goals") or []})):
            if not self.optional(table):
                r.missing(s, label, "対応テーブルなし/列不足")
                continue
            if owner is None:
                rows = [x["participant_id"] for x in self.d[table]]
            else:
                link = LINKS[table]
                rows = [owner[x[link]]["participant_id"] for x in self.d[table] if x[link] in owner]
            r.total(s, label, ((u, 1) for u in rows), U, note="現在DBの保存行数。個人の予定内容・目的本文は取得しない。")
            owners = set(rows)
            r.ratio(s, label + "ありの利用者", ((u, u in owners) for u in U), "現在の設定痕跡。")
        if self.optional("goals"):
            goals = [x for x in self.d["goals"] if x["participant_id"] in U and x.get("archived_at") is None]
            for kind in ("TEST", "ASSIGNMENT", "CERTIFICATION", "PERSONAL", "OTHER"):
                r.ratio(s, "目標種別: " + kind, ((x["participant_id"], (x["goal_type"] if x["goal_type"]
                        in ("TEST", "ASSIGNMENT", "CERTIFICATION", "PERSONAL") else "OTHER") == kind)
                        for x in goals), "分母=現在未アーカイブ目標行。内発・外発の動機を直接表さない。")
        if self.optional("learning_policies"):
            rows = [x for x in self.d["learning_policies"] if x["participant_id"] in U]
            for priority in ("HIGH", "MEDIUM", "LOW"):
                r.ratio(s, "方針優先度: " + priority, ((x["participant_id"], x["policy_priority"] == priority) for x in rows),
                        "分母=現在の学習方針行。")
            for field in ("normal_sessions_per_week", "minimum_sessions_per_week", "normal_minutes", "minimum_minutes"):
                r.median(s, "学習方針 " + field, ((x["participant_id"], x[field]) for x in rows),
                         "分" if field.endswith("minutes") else "回/週", "現在の保存値の中央値。")
        if "continued_from_plan_item_id" in self.available["plan_items"]:
            rows = [i for i in self.items.values() if self.inside(stamp(i["created_at"], "plan_items.created_at"))]
            r.total(s, "継続元リンク付き予定", ((i["participant_id"], 1) for i in rows
                    if i["continued_from_plan_item_id"] is not None), U, note="期間内作成の継続リンク。取消済みを含む。通常の予定移動とは別。")
        if self.optional("withdrawn_study_results"):
            rows = [x for x in self.d["withdrawn_study_results"] if x["participant_id"] in U and
                    self.inside(stamp(x["withdrawn_at"], "withdrawn_study_results.withdrawn_at"))]
            r.total(s, "取り消された学習記録の退避行", ((x["participant_id"], 1) for x in rows), U,
                    note="退避日時。元の記録本文・JSONは読み取らず、完了記録に加算しない。")
            for x in rows:
                self.emit(x["participant_id"], stamp(x["withdrawn_at"], "withdrawn_study_results.withdrawn_at"), "record_withdrawn")
        if self.optional("independent_material_results"):
            rows = [self.result_ids[x["study_result_id"]] for x in self.d["independent_material_results"]
                    if x["study_result_id"] in self.result_ids]
            r.total(s, "独立教材記録", ((x["participant_id"], 1) for x in rows if
                    self.inside(stamp(x["created_at"], "study_results.created_at"))), U, note="既存の学習記録の部分集合。合計に二重計上しない。")
        s = "10 マナの達成・振り返り（保存データ）"
        if self.optional("mana_reactions"):
            rows = [x for x in self.d["mana_reactions"] if x["participant_id"] in U]
            for reaction in ("first_study", "study_days_7", "study_days_30", "study_days_90",
                             "first_material_complete", "study_return"):
                users = {x["participant_id"] for x in rows if x["reaction_id"] == reaction}
                r.ratio(s, "マナ達成記録: " + reaction, ((u, u in users) for u in U),
                        "取得時点の保存反応。達成日時、実際の表示やモチベーション変化は測れない。")
            r.total(s, "達成反応の保存行総数", ((x["participant_id"], 1) for x in rows), U, note="未知の反応IDも総数に含む。")
        if "last_mana_report_week" in self.available["participants"]:
            r.ratio(s, "週間レポートの確認週が保存済み", ((u, self.part[u]["last_mana_report_week"] is not None) for u in U),
                    "最終保存週のみ。全閲覧履歴ではない。")
        if self.optional("reflection_presentations"):
            for kind in ("milestone", "followup"):
                rows = [x for x in self.d["reflection_presentations"] if x["kind"] == kind and
                        self.start <= day(x["study_day"], "reflection_presentations.study_day") <= self.end]
                r.total(s, "振り返り提示予約: " + kind, ((x["participant_id"], 1) for x in rows), U,
                        note="study_dayで集計。提示枠の確保を示し、実表示・完了ではない。")
        if self.optional("reflection_preferences"):
            prefs = {x["participant_id"]: x["enabled"] for x in self.d["reflection_preferences"]}
            for state, label in ((1, "有効"), (0, "無効"), (None, "設定行なし")):
                r.ratio(s, "振り返り記憶設定: " + label, ((u, prefs.get(u) == state) for u in U),
                        "取得時点の状態。過去の同意履歴ではない。")
        else:
            prefs = {}
        for table, label in (("reflection_summaries", "保存振り返り要約"), ("reflection_insights", "保存学習の工夫"),
                             ("reflection_forgotten_sessions", "忘却処理の保存痕跡")):
            if self.optional(table):
                rows = [x for x in self.d[table] if x["participant_id"] in U]
                r.total(s, label, ((x["participant_id"], 1) for x in rows), U,
                        note="現存行。自由記述は取得しない。削除済み内容や全振り返り数は不明。")
                if table != "reflection_forgotten_sessions":
                    for x in rows:
                        self.emit(x["participant_id"], stamp(x["updated_at"], table + ".updated_at"), table + "_latest_update")
        if self.optional("plan_reflection_methods") and self.optional("reflection_insights"):
            insights = {x["id"]: x for x in self.d["reflection_insights"]}
            attached = []
            for x in self.d["plan_reflection_methods"]:
                i = self.items.get(x["plan_item_id"])
                a = insights.get(x["insight_id"])
                if not i or not a or i["participant_id"] != x["participant_id"] or a["participant_id"] != x["participant_id"]:
                    self.quality["振り返り計画リンクの所有不整合"] += 1
                    continue
                u = i["participant_id"]
                usable = (prefs.get(u) == 1 and a["version"] == x["insight_version"]
                          and a["target_id"] == i["study_target_id"] and not i["is_cancelled"]
                          and self.targets[i["study_target_id"]]["archived_at"] is None)
                attached.append((u, usable))
            r.total(s, "学習の工夫が紐付く予定", ((u, 1) for u, _ in attached), U, note="現在の保存リンク数。")
            if self.optional("reflection_preferences"):
                r.ratio(s, "紐付けの現時点の有効条件充足", attached,
                        "分母=所有整合のリンク。設定有効・版一致・対象一致・未取消/未アーカイブ。実際の利用を示さない。")

    def activity(self):
        r, U = self.r, self.users
        s = "08 利用行動の時系列"
        # A saved update is not proof of a user action; exclude derived/automated-only events from activity proxy.
        observed = {"target_created", "attempt_started", "record_created", "record_revised", "record_withdrawn",
                    "item_user_edit", "item_rescheduled", "chat_ai_reserved"}
        observed |= {"onboarding_open", "target_form_open", "record_open", "mana_open",
                     "mana_help_requested", "reflection_started_manual", "reflection_started_offer"}
        active = {u for (u, _), c in self.events.items() if any(c[n] for n in observed)}
        r.ratio(s, "期間内に観測活動の痕跡あり", ((u, u in active) for u in U),
                "分母=対象者。保存操作等の代理指標であり、ログイン・DAUの真値ではない。")
        for threshold in (1, 3, 5):
            days = Counter()
            for (u, d), c in self.events.items():
                if c["record_created"] > 0:
                    days[u] += 1
            r.ratio(s, f"期間内で記録作成日が{threshold}日以上", ((u, days[u] >= threshold) for u in U),
                    "分母=対象者。期間内の登録日は異なるため厳密な継続率ではない。")
        d = self.start
        while d <= self.end:
            elig = {u for u in U if self.joined[u].date() <= d}
            counters = {u: self.events.get((u, d), Counter()) for u in elig}
            sec = "日別 " + d.isoformat()
            r.total(sec, "観測活動ユーザー", ((u, int(any(c[n] for n in observed))) for u, c in counters.items()), elig,
                    unit="人", note="操作痕跡の代理指標。")
            for name, label in (("due_item", "観測対象予定項目"), ("due_recorded", "現在記録ありの予定項目"),
                                ("due_completed", "現在完了の予定項目")):
                if d >= self.now.date():
                    r.missing(sec, label, "当日は進行中のため予定評価の分母に含めない。")
                else:
                    r.total(sec, label, ((u, c[name]) for u, c in counters.items()), elig,
                            note="予定日での推定。現時点の状態・DB行単位。")
            for name, label, optional in (
                ("target_created", "学習内容登録", None), ("target_latest_update", "最新更新の該当行", None),
                ("attempt_started", "計画試行開始", None), ("attempt_replan_now", "今すぐ再計画", None),
                ("attempt_replan_tomorrow", "翌日再計画", None), ("plan_created", "計画保存版", None),
                ("plan_version_cleared", "クリアされた計画版", None),
                ("record_created", "新規学習記録", None),
                ("record_revised", "記録修正履歴", "study_result_revisions"),
                ("record_withdrawn", "記録の取り消し", "withdrawn_study_results"),
                ("reflection_summaries_latest_update", "振り返り要約の最新更新", "reflection_summaries"),
                ("reflection_insights_latest_update", "学習の工夫の最新更新", "reflection_insights"),
                ("item_user_edit", "予定のユーザー編集", "plan_item_adjustments"),
                ("item_rescheduled", "残りの予定移動", "plan_item_adjustments"),
                ("item_progress_sync", "自動進捗同期", "plan_item_adjustments"),
                ("chat_ai_reserved", "マナAI利用予約", "chat_ai_usage"),
                ("reflection_completed", "振り返り完了", EVENT_TABLE)):
                if optional and not self.optional(optional):
                    r.missing(sec, label, "対応テーブルなし/列不足")
                else:
                    r.total(sec, label, ((u, c[name]) for u, c in counters.items()), elig,
                            note="保存日時のJST日。ユーザー数ではなく行/イベント数。")
            d += timedelta(days=1)


def write_metrics(out, report, analysis, detail_key=None):
    fields = list(Metric.__dataclass_fields__)
    with (out/"metrics.csv").open("w", encoding="utf-8-sig", newline="") as f:
        wr = csv.DictWriter(f, fieldnames=fields)
        wr.writeheader()
        wr.writerows(asdict(m) for m in report.metrics)
    e = html.escape
    parts = ["""<!doctype html><html lang="ja"><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Manasuke 利用観測</title><style>
:root{font-family:system-ui,sans-serif;color:#17324a;background:#f4f7fa}body{margin:auto;max-width:1080px;padding:24px}
h1{font-size:2rem;margin:0 0 6px}h2{font-size:1.2rem;margin:0 0 12px}
.subtitle{color:#4a6073}section{background:white;border:1px solid #dce5eb;border-radius:12px;padding:18px;margin:16px 0}
table{width:100%;border-collapse:collapse;font-size:.9rem}td,th{padding:9px;text-align:left;border-bottom:1px solid #e4eaf0;vertical-align:top}
th{color:#506777}td:nth-child(2){font-size:1.1rem;font-weight:700;min-width:80px;white-space:nowrap}
small{color:#536b7b}.bar{height:5px;background:#e4edf2;border-radius:5px;margin-top:5px;overflow:hidden}
.fill{height:100%;background:#168c9c}a{color:#086f84}nav{display:flex;gap:8px;flex-wrap:wrap}nav a{padding:8px;background:white;border-radius:7px}
 .warn{border-left:5px solid #e6a34a}details{margin-top:10px}summary{cursor:pointer;color:#17324a;font-weight:650}
.tiles{display:grid;grid-template-columns:repeat(auto-fit,minmax(185px,1fr));gap:12px}
.tile{background:#fff;border:1px solid #dce5eb;border-radius:12px;padding:15px}
.tile strong{display:block;font-size:1.6rem;margin:6px 0;color:#126d80}
@media(max-width:700px){body{padding:12px}section{padding:10px}table{font-size:.8rem}td,th{padding:6px}}
</style><body><h1>Manasuke 利用観測</h1>"""]
    parts.append(f'<p class="subtitle">対象期間: {analysis.start} ～ {analysis.end} (JST、両端含む) ／ '
                 f'取得時点: {analysis.now.isoformat(timespec="seconds")}</p>')
    parts.append('<section class="warn"><b>解釈上の注意</b><p>学習記録は実際の学習の完全な測定ではありません。'
                 '未記録を未学習と判断しないでください。過去の画面状態・削除行・動機・ログインは復元できません。'
                 '計画と記録は現在のDB状態から推定し、後日の変更を含みます。取得当日の操作痕跡は集計しますが、進行中の当日の予定評価・継続率は除外します。現在状態の項目は期間フィルターとは別です。</p>'
                 f'<p>非表示: 対象者・寄与者が原則{report.k}人未満等。未計測: 必要なスキーマや分母がない。'
                 '既定値1は全数をそのまま表示します。このレポートは内部分析専用で、少数集計は外部に公開しないでください。</p>'
                 '<p><a href="metrics.csv">集計CSV</a>（同じ抑制を適用）</p></section>')
    grouped = defaultdict(list)
    for m in report.metrics:
        grouped[m.section].append(m)
    headline = (
        ("01", "期間終了までに作成された対象アカウント", "現存アカウント"),
        ("02", "計画保存成功", "新規利用者の計画保存到達"),
        ("04", "予定項目の記録入力率", "観測予定の記録入力率"),
        ("04", "予定項目: COMPLETED", "観測予定の完了割合"),
        ("06", "成功計画試行にAI応答成功の記録あり", "成功計画のAI応答証跡"),
    )
    parts.append('<div class="tiles">')
    for prefix, name, label in headline:
        m = next((x for x in report.metrics if x.section.startswith(prefix) and x.metric == name), None)
        if m is not None:
            val = m.value + (" " + m.unit if m.value not in ("非表示", "未計測") else "")
            parts.append(f'<div class="tile"><small>{e(label)}</small><strong>{e(val)}</strong>'
                         f'<small>{e(m.numerator + " / " + m.denominator) if m.numerator else ""}</small></div>')
    parts.append('</div>')
    sections = [(i, sec, rows) for i, (sec, rows) in enumerate(grouped.items())]
    parts.append("<nav>" + "".join(f'<a href="#s{i}">{e(sec)}</a>' for i, sec, _ in sections
                                   if not sec.startswith("日別")) + '<a href="#days">日別</a><a href="#schema">計測可否</a></nav>')
    daily_started = False
    for i, sec, rows in sections:
        daily = sec.startswith("日別")
        if daily and not daily_started:
            daily_started = True
            parts.append('<section id="days"><h2>日別の動き</h2><p><small>日々の保存痕跡を比較。'
                         '予定の完了は現在DBに記録された状態で、記録作成日とは異なります。</small></p>'
                         '<table><tr><th>JST日付</th><th>観測活動</th><th>計画試行</th><th>新規記録</th><th>完了予定</th></tr>')
            for _, ds, dr in sections:
                if not ds.startswith("日別"):
                    continue
                vals = {m.metric: m.value for m in dr}
                parts.append('<tr><td>' + e(ds[3:]) + '</td>' + ''.join(
                    '<td>' + e(vals.get(k, "未計測")) + '</td>' for k in
                    ("観測活動ユーザー", "計画試行開始", "新規学習記録", "現在完了の予定項目")) + '</tr>')
            parts.append('</table></section>')
        start_tag = f'<section id="s{i}"><details><summary>{e(sec)} 詳細</summary>' if daily else f'<section id="s{i}"><h2>{e(sec)}</h2>'
        parts.append(start_tag+'<table><thead><tr><th>指標</th><th>結果</th><th>分子 / 分母</th><th>定義・注意点</th></tr></thead><tbody>')
        for m in rows:
            value = m.value + (" " + m.unit if m.value not in ("非表示", "未計測") and m.unit else "")
            bar = ""
            if m.unit == "%" and m.numerator and m.denominator:
                bar = f'<div class="bar" aria-hidden="true"><div class="fill" style="width:{float(m.value):.1f}%"></div></div>'
            frac = (m.numerator + " / " + m.denominator) if m.numerator else (m.denominator or "—")
            parts.append(f'<tr><td>{e(m.metric)}</td><td>{e(value)}{bar}</td><td>{e(frac)}</td><td><small>{e(m.note)}</small></td></tr>')
        parts.append("</tbody></table>" + ("</details>" if daily else "") + "</section>")
    parts.append('<section id="schema"><h2>計測可否・データ品質</h2><table><tr><th>テーブル</th><th>状況</th></tr>')
    for table in SPECS:
        status = analysis.missing.get(table, "対応する列を確認")
        if table in analysis.available:
            absent = set(SPECS[table][1].split()) - set(analysis.available[table])
            if absent:
                status += "（任意列なし: " + ", ".join(sorted(absent)) + "）"
        parts.append(f'<tr><td>{e(table)}</td><td>{e(status)}</td></tr>')
    parts.append('</table><p>品質警告: ' + ("あり（対象行の一部を除外、または未知状態を検出。詳細はソース側を確認）"
                                         if analysis.quality else "検出なし（完全性を保証しない）") + '</p>')
    parts.append('<p>非対応の新規テーブルや列は読み取りません。追加イベント契約v1は分析側の仕様であり、'
                 '既存アプリへの導入済みを意味しません。</p></section></body></html>')
    (out/"report.html").write_text("\n".join(parts), encoding="utf-8")
    if detail_key is not None:
        # Explicitly consented individual-level internal file (pseudonymised, NOT anonymous).
        names = sorted({name for c in analysis.events.values() for name in c})
        with (out/"PRIVATE_participant_daily.csv").open("w", encoding="utf-8-sig", newline="") as f:
            wr = csv.writer(f)
            wr.writerow(["participant_pseudonym", "date_JST", *names])
            for (u, d), counts in sorted(analysis.events.items(), key=lambda pair: (str(pair[0][0]), pair[0][1])):
                pseudonym = "p_" + hmac.new(detail_key, str(u).encode(), hashlib.sha256).hexdigest()[:24]
                wr.writerow([pseudonym, d.isoformat(), *(counts[n] for n in names)])


def read_cohort(path):
    # Exact IDs one per line; do not log them. UTF-8 or UTF-8 BOM.
    rows = {s.strip() for s in path.read_text(encoding="utf-8-sig").splitlines() if s.strip()}
    if not rows:
        raise ObserverError("同意対象者リストが空です。")
    return rows


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, help="省略時はManasuke本体のDB設定を使用")
    parser.add_argument("--start", type=date.fromisoformat, help="JST YYYY-MM-DD（省略時は最古登録日）")
    parser.add_argument("--end", type=date.fromisoformat, help="JST YYYY-MM-DD（省略時は取得日）")
    parser.add_argument("--out", type=Path, help="新規出力ディレクトリ（既存不可、省略時はホーム配下）")
    parser.add_argument("--snapshot-at", help="バックアップ取得時点（省略時は現在）")
    parser.add_argument("--min-group", type=int, default=1, help="表示閾値（既定1＝全数、内部分析用）")
    parser.add_argument("--individual-consent", action="store_true",
                        help="個別日次分析にも明示的に同意済み（非公開の仮名化CSV）")
    parser.add_argument("--detail-key-file", type=Path, help="仮名化HMAC用の秘密鍵（最低32バイト、別管理）")
    args = parser.parse_args(argv)
    try:
        clock = datetime.now(JST)
        now = stamp(args.snapshot_at, "--snapshot-at") if args.snapshot_at else clock
        if now > clock + timedelta(seconds=5):
            raise ObserverError("バックアップ取得時点は未来にできません。")
        if args.min_group < 1:
            raise ObserverError("集計の表示閾値は1以上です。")
        if args.out is None:
            args.out = Path.home() / ".manasuke-observer" / clock.strftime("%Y%m%d_%H%M%S_%f")
        if args.out.exists() or args.out.is_symlink():
            raise ObserverError("出力先は存在しない新規ディレクトリを指定してください。")
        if args.individual_consent != bool(args.detail_key_file):
            raise ObserverError("個別出力には --individual-consent と --detail-key-file が必要です。")
        key = args.detail_key_file.read_bytes() if args.detail_key_file else None
        if key is not None and len(key) < 32:
            raise ObserverError("秘密鍵は最低32バイト必要です。")
        if args.db is None:
            # Same .env and path resolution as Manasuke; no writable DB connector.
            if not __package__:
                sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
            from ui.runtime import get_db_path
            args.db = Path(get_db_path())
        data, available, missing = load_data(args.db)
        end = args.end or now.date()
        start = args.start or min((stamp(x["created_at"], "participants.created_at").date()
                                   for x in data["participants"]), default=end)
        if end < start or end > now.date():
            raise ObserverError("期間の開始・終了日を確認してください。終了日は取得日以前です。")
        analysis = Analysis(data, available, missing, start, end, args.min_group, now)
        report = analysis.run()
        args.out.mkdir(mode=0o700, parents=True, exist_ok=False)
        write_metrics(args.out, report, analysis, key)
        print(f"完了: {args.out.resolve()}\nreport.html / metrics.csv（内部分析専用）")
        if key:
            print("注意: 個別日次CSVは仮名化済みですが非匿名です。非公開・アクセス制限下でのみ利用してください。")
        return 0
    except ObserverError as exc:
        print(f"分析中止: {exc}", file=sys.stderr)
        return 2
    except (sqlite3.Error, OSError, UnicodeError, ValueError, TypeError, KeyError, OverflowError, ImportError):
        # Do not print DB paths, data, SQL values, raw exception text or tracebacks.
        print("分析中止: DB読み取り・形式・ファイル出力に失敗しました。入力とスキーマを確認してください。"
              " 出力先が作成済みの場合は結果を使用せず、新規出力先で再実行してください。", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())

