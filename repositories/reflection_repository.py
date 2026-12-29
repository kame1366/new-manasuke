from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from pathlib import Path

from db.connection import transaction
from domain.time_rules import JST, to_db_utc


@dataclass(frozen=True)
class ReflectionRows:
    today: list[dict]
    history: list[dict]
    planned: tuple[int, int, int | None, int] | None
    ranges: dict[int, list[tuple[int, int]]]
    planned_targets: dict[int, str]


class ReflectionRepository:
    def __init__(self, path: str | Path) -> None:
        self.path = path

    def facts(self, owner: str, day: date, now: datetime) -> ReflectionRows:
        start = datetime.combine(day, time.min, JST)
        end = start + timedelta(days=1)
        with transaction(self.path) as db:
            params = {"owner": owner, "day": day.isoformat(), "start": to_db_utc(start),
                      "end": to_db_utc(end), "now": to_db_utc(min(now, end - timedelta(microseconds=1)))}
            source = """
                SELECT sr.id AS result_id, pi.id AS item_id, p.version_no, t.id AS target_id,
                       t.title, t.unit_type, t.kind, t.archived_at, pi.study_cycle,
                       pi.study_date, pi.start_at, pi.range_start, pi.range_end,
                       sr.status, sr.actual_minutes, sr.actual_end_position,
                       EXISTS (SELECT 1 FROM study_result_revisions rev
                               WHERE rev.study_result_id = sr.id) AS corrected
                FROM study_results sr
                JOIN plan_items pi ON pi.id = sr.plan_item_id AND pi.study_target_id = sr.study_target_id
                JOIN plans p ON p.id = pi.plan_id AND p.participant_id = sr.participant_id
                JOIN study_targets t ON t.id = pi.study_target_id AND t.participant_id = sr.participant_id
                WHERE sr.participant_id = :owner AND pi.is_cancelled = 0
            """
            today = [dict(row) for row in db.execute(source + """
                AND (pi.study_date = :day OR (pi.study_date IS NULL AND pi.start_at >= :start AND pi.start_at < :end))
                ORDER BY sr.id DESC
            """, params)]
            keys = list(dict.fromkeys(row["target_id"] for row in today if row["status"] != "NOT_DONE"))[:5]
            history = []
            ranges: dict[int, list[tuple[int, int]]] = {}
            if keys:
                placeholders = ",".join(f":target{index}" for index in range(len(keys)))
                params.update({f"target{index}": target for index, target in enumerate(keys)})
                for span in db.execute(f"""SELECT r.* FROM study_target_ranges r JOIN study_targets t
                                         ON t.id = r.study_target_id AND t.participant_id = :owner
                                         WHERE t.id IN ({placeholders})""", params):
                    ranges.setdefault(span["study_target_id"], []).append((span["start_position"], span["end_position"]))
                history = [dict(row) for row in db.execute(source + f"""
                    AND t.id IN ({placeholders}) AND sr.status IN ('COMPLETED', 'PARTIAL')
                    AND (pi.study_date < :day OR (pi.study_date IS NULL AND pi.start_at < :start))
                """, params)]
            plan = db.execute("""
                SELECT id, version_no, planning_time_mode FROM plans
                WHERE participant_id = :owner AND effective_from <= :now
                  AND (cleared_at IS NULL OR cleared_at > :now) AND horizon_end > :now
                ORDER BY version_no DESC LIMIT 1
            """, params).fetchone()
            planned = None
            planned_targets = {}
            if plan:
                tasks = db.execute("""
                    SELECT pi.planned_minutes, sr.status, t.id AS target, t.title
                    FROM plan_items pi
                    JOIN study_targets t ON t.id = pi.study_target_id AND t.participant_id = :owner
                    LEFT JOIN study_results sr ON sr.plan_item_id = pi.id AND sr.participant_id = :owner
                    WHERE pi.plan_id = :plan AND pi.is_cancelled = 0
                      AND (t.archived_at IS NULL OR t.archived_at > :now)
                      AND (pi.study_date = :day OR (pi.study_date IS NULL AND pi.start_at >= :start AND pi.start_at < :end))
                      AND NOT EXISTS (SELECT 1 FROM plan_items moved
                                      WHERE moved.plan_id = pi.plan_id AND moved.is_cancelled = 0
                                        AND moved.origin = 'USER_CREATED' AND moved.carried_from_plan_item_id = pi.id)
                """, params | {"plan": plan["id"]}).fetchall()
                planned_targets = {task["target"]: task["title"] for task in tasks}
                minutes = (sum(task["planned_minutes"] for task in tasks)
                           if plan["planning_time_mode"] not in {None, "UNSPECIFIED"} else None)
                planned = (len(tasks), sum(task["status"] == "COMPLETED" for task in tasks), minutes, plan["version_no"])
            return ReflectionRows(today, history, planned, ranges, planned_targets)

    def claim_presentation(self, owner: str, kind: str, key: str, day: date) -> bool:
        with transaction(self.path) as db:
            return db.execute("""
                INSERT INTO reflection_presentations VALUES (?, ?, ?, ?)
                ON CONFLICT DO NOTHING
            """, (owner, kind, key, day.isoformat())).rowcount == 1

    def plan_methods(self, owner: str, plan_id: int) -> dict[int, str]:
        with transaction(self.path) as db:
            rows = db.execute("""
                SELECT pi.id, i.content FROM plan_reflection_methods method
                JOIN plan_items pi ON pi.id = method.plan_item_id AND pi.is_cancelled = 0
                JOIN plans p ON p.id = pi.plan_id AND p.participant_id = method.participant_id
                JOIN reflection_insights i ON i.id = method.insight_id AND i.version = method.insight_version
                  AND i.participant_id = method.participant_id AND i.target_id = pi.study_target_id
                JOIN reflection_preferences rp ON rp.participant_id = i.participant_id AND rp.enabled = 1
                JOIN study_targets t ON t.id = i.target_id AND t.participant_id = p.participant_id AND t.archived_at IS NULL
                WHERE pi.plan_id = ? AND method.participant_id = ?
            """, (plan_id, owner)).fetchall()
            return {row["id"]: row["content"] for row in rows}
