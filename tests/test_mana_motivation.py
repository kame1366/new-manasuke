from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import date, datetime, time, timedelta
from pathlib import Path
from sqlite3 import IntegrityError
from threading import Barrier

import pytest

from db.connection import connect, transaction
from domain.enums import StudyResultStatus
from domain.mana_motivation import REACTIONS, advice_tone, last_finished_week
from domain.time_rules import JST, UTC, to_db_utc, to_jst
from planning.study_result_errors import StudyResultAlreadyExistsError
from repositories import mana_motivation_repository as mana
from repositories.study_result_repository import StudyResultRepository
from scripts.migrate import DEFAULT_MIGRATIONS_DIR, run_migrations
from services.study_result_service import StudyResultService

_DAY = date(2026, 12, 1)
_NOW = datetime.combine(_DAY, time(14), JST)
_STAMP = to_db_utc(_NOW)


class History:
    def __init__(self, db: Path, participant: str = "student") -> None:
        self.db = db
        self.participant = participant
        self.service = StudyResultService(db_path=db)
        self.mana = mana.ManaMotivationRepository(db)
        with transaction(db) as conn:
            conn.execute("INSERT INTO participants (id, created_at) VALUES (?, ?)", (participant, _STAMP))
            self.plan = conn.execute(
                """INSERT INTO plans (participant_id, version_no, created_at, effective_from,
                                      horizon_end, source_planning_data_version)
                   VALUES (?, 1, ?, '2026-01-01T00:00:00Z', '2027-12-31T00:00:00Z', 0) RETURNING id""",
                (participant, _STAMP),
            ).fetchone()[0]
            self.theme = conn.execute(
                """INSERT INTO study_targets (participant_id, kind, title, created_at, updated_at)
                   VALUES (?, 'THEME', '英語の復習', ?, ?) RETURNING id""",
                (participant, _STAMP, _STAMP),
            ).fetchone()[0]

    def material(self) -> int:
        with transaction(self.db) as conn:
            target = conn.execute(
                """INSERT INTO study_targets (participant_id, kind, title, unit_type, next_position,
                                              estimated_minutes_per_unit, created_at, updated_at)
                   VALUES (?, 'MATERIAL', '問題集', 'PAGE', 10, 5, ?, ?) RETURNING id""",
                (self.participant, _STAMP, _STAMP),
            ).fetchone()[0]
            conn.executemany(
                """INSERT INTO study_target_ranges (study_target_id, sequence_no, start_position, end_position)
                   VALUES (?, ?, ?, ?)""",
                [(target, 0, 10, 11), (target, 1, 2, 3)],
            )
        return target

    def item(
        self, day: date, *, clock: datetime | None = None, bounds: tuple[int, int] | None = None,
        target: int | None = None, plan: int | None = None,
    ) -> int:
        with transaction(self.db) as conn:
            return conn.execute(
                """INSERT INTO plan_items (plan_id, study_target_id, study_date, sequence_in_day, start_at, end_at,
                                            origin, planned_minutes, range_start, range_end, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, 'SYSTEM_GENERATED', 15, ?, ?, ?) RETURNING id""",
                (plan or self.plan, target or self.theme, day.isoformat() if clock is None else None,
                 conn.execute("SELECT COUNT(*) FROM plan_items").fetchone()[0] if clock is None else None,
                 to_db_utc(clock) if clock is not None else None,
                 to_db_utc(clock + timedelta(minutes=15)) if clock is not None else None, *(bounds or (None, None)),
                 _STAMP),
            ).fetchone()[0]

    def legacy_result(self, item: int, status: str = "COMPLETED", actual_minutes: int | None = None) -> None:
        with transaction(self.db) as conn:
            conn.execute(
                """INSERT INTO study_results (participant_id, plan_item_id, study_target_id, status,
                                               actual_minutes, created_at, updated_at)
                   SELECT ?, id, study_target_id, ?, ?, ?, ? FROM plan_items WHERE id = ?""",
                (self.participant, status, actual_minutes, _STAMP, _STAMP, item),
            )

    def record(
        self, item: int, status: StudyResultStatus = StudyResultStatus.COMPLETED, *,
        now: datetime = _NOW, actual_minutes: int | None = None,
    ) -> None:
        self.service.record(participant_id=self.participant, plan_item_id=item,
                            status=status, actual_minutes=actual_minutes, now=now)

    def correct(self, item: int, status: StudyResultStatus, now: datetime = _NOW) -> None:
        self.service.correct(participant_id=self.participant, plan_item_id=item, status=status, now=now)

    def ids(self, today: date = _DAY) -> list[str]:
        return [reaction.id for reaction in self.mana.reactions(self.participant, today)]

    def claims(self, today: date = _DAY) -> list[str]:
        return [reaction.id for reaction in self.mana.claim_reactions(self.participant, today)]


@pytest.fixture
def history(tmp_path):
    db = tmp_path / "mana.db"
    run_migrations(db)
    return History(db)


def test_learning_days_use_saved_progress_and_ignore_zero_or_untouched(history):
    history.record(history.item(_DAY), StudyResultStatus.NOT_DONE)
    history.record(history.item(_DAY), StudyResultStatus.PARTIAL, actual_minutes=0)
    history.item(_DAY)
    assert history.mana.study_days(history.participant, _DAY) == 0
    assert history.ids() == []
    partial, completed = history.item(_DAY), history.item(_DAY)
    history.record(partial, StudyResultStatus.PARTIAL)
    assert history.claims() == ["first_study"]
    history.record(completed)
    assert history.claims() == []
    assert history.mana.study_days(history.participant, _DAY) == 1
    history.correct(completed, StudyResultStatus.NOT_DONE)
    assert history.mana.study_days(history.participant, _DAY) == 1
    next_day = _DAY + timedelta(days=1)
    next_clock = _NOW + timedelta(days=1)
    next_item = history.item(next_day)
    history.record(next_item, now=next_clock)
    assert history.mana.study_days(history.participant, next_day) == 2
    history.correct(next_item, StudyResultStatus.NOT_DONE, next_clock)
    assert history.mana.study_days(history.participant, next_day) == 1
    assert history.ids() == ["first_study"]


@pytest.mark.parametrize(("count", "milestones"), [
    (0, []), (1, ["first_study"]), (6, ["first_study"]),
    (7, ["first_study", "study_days_7"]), (29, ["first_study", "study_days_7"]),
    (30, ["first_study", "study_days_7", "study_days_30"]),
    (89, ["first_study", "study_days_7", "study_days_30"]),
    (90, ["first_study", "study_days_7", "study_days_30", "study_days_90"]),
])
def test_milestones_and_tone_follow_nonconsecutive_days(history, count, milestones):
    for offset in range(count):
        history.legacy_result(history.item(_DAY - timedelta(days=offset * 2)))
    assert history.ids() == milestones
    assert history.claims() == []
    unlocked = history.mana.reactions(history.participant, _DAY)
    expected = next((reaction.tone for reaction in reversed(unlocked) if reaction.tone), None)
    if expected is None:
        assert "案内役" in advice_tone(unlocked)
    else:
        assert advice_tone(unlocked) == expected


@pytest.mark.parametrize(("elapsed", "returns"), [(7, False), (8, True)])
def test_return_requires_seven_whole_days(history, elapsed, returns):
    history.legacy_result(history.item(_DAY - timedelta(days=elapsed)))
    history.record(history.item(_DAY))
    assert ("study_return" in history.claims()) == returns
    assert ("study_return" in history.ids()) == returns


def test_whole_material_uses_last_registered_range_not_individual_tasks(history):
    target = history.material()
    for day in (_DAY - timedelta(days=1), _DAY):
        history.legacy_result(history.item(day), "COMPLETED")
    earlier = history.item(_DAY - timedelta(days=1), target=target, bounds=(10, 11))
    later = history.item(_DAY, target=target, bounds=(2, 3))
    history.record(earlier)
    assert history.ids() == ["first_study"]
    history.record(later)
    assert history.claims() == ["first_material_complete"]
    history.correct(later, StudyResultStatus.NOT_DONE)
    assert "first_material_complete" in history.ids()


def test_first_study_and_whole_material_can_unlock_together(history):
    target = history.material()
    item = history.item(_DAY, target=target, bounds=(10, 11))
    history.service.record(participant_id=history.participant, plan_item_id=item,
                           status=StudyResultStatus.COMPLETED, actual_end_position=3, now=_NOW)
    assert history.claims() == ["first_study", "first_material_complete"]
    assert history.claims() == []


def test_existing_database_backfills_silently_and_keeps_today_event(tmp_path):
    previous = tmp_path / "migrations"
    previous.mkdir()
    for migration in DEFAULT_MIGRATIONS_DIR.glob("*.sql"):
        if not migration.name.startswith(("017_", "018_", "019_", "020_")):
            (previous / migration.name).write_bytes(migration.read_bytes())
    db = tmp_path / "before.db"
    assert run_migrations(db, previous)[-1] == 16
    history = History(db)
    for days_ago in range(1, 30):
        history.legacy_result(history.item(_DAY - timedelta(days=days_ago)))
    assert run_migrations(db) == [17, 18, 19, 20]
    assert run_migrations(db) == []

    item = history.item(_DAY)
    barrier = Barrier(2)

    def record():
        barrier.wait()
        history.record(item)

    def initialize():
        barrier.wait()
        history.ids()

    with ThreadPoolExecutor(2) as executor:
        save = executor.submit(record)
        load = executor.submit(initialize)
        save.result()
        load.result()
    assert history.ids() == ["first_study", "study_days_7", "study_days_30"]
    assert history.claims() == ["study_days_30"]
    assert history.claims() == []
    assert history.mana.study_days(history.participant, _DAY) == 30


def test_past_addition_and_correction_are_silent_and_keep_unlocked_tone(history):
    today = history.item(_DAY)
    history.record(today)
    assert history.claims() == ["first_study"]
    for days_ago in range(1, 7):
        past = history.item(_DAY - timedelta(days=days_ago))
        history.record(past)
    assert history.claims() == []
    assert "study_days_7" in history.ids()
    history.correct(today, StudyResultStatus.NOT_DONE)
    assert history.mana.study_days(history.participant, _DAY) == 6
    assert advice_tone(history.mana.reactions(history.participant, _DAY)) == REACTIONS[1].tone


def test_concurrent_duplicate_save_and_claim_commits_once(history):
    item = history.item(_DAY)
    with ThreadPoolExecutor(2) as executor:
        barrier = Barrier(2)

        def write():
            barrier.wait()
            try:
                history.record(item)
            except StudyResultAlreadyExistsError:
                return False
            return True

        assert sorted(executor.map(lambda _: write(), range(2))) == [False, True]
        assert sorted(executor.map(lambda _: history.claims(), range(2))) == [[], ["first_study"]]
    assert history.mana.study_days(history.participant, _DAY) == 1


def test_growth_write_failure_can_recover_and_failed_result_does_not_unlock(history):
    item = history.item(_DAY)
    with transaction(history.db) as conn:
        conn.execute("""CREATE TRIGGER fail_result BEFORE INSERT ON study_results
                       BEGIN SELECT RAISE(ABORT, 'test result failure'); END""")
    with pytest.raises(IntegrityError, match="test result failure"):
        history.record(item)
    assert history.ids() == []
    assert history.claims() == []
    with transaction(history.db) as conn:
        conn.execute("DROP TRIGGER fail_result")
        conn.execute("""CREATE TRIGGER fail_reaction BEFORE INSERT ON mana_reactions
                       BEGIN SELECT RAISE(ABORT, 'test growth failure'); END""")
    history.record(item)
    assert StudyResultRepository(history.db).get_by_plan_item(participant_id=history.participant, plan_item_id=item)
    with transaction(history.db) as conn:
        conn.execute("DROP TRIGGER fail_reaction")
    assert history.ids() == ["first_study"]
    assert history.claims() == []


def test_report_uses_jst_and_current_results_even_when_plan_replaced_or_target_archived(history):
    before_new_year = datetime(2027, 1, 3, 14, 59, tzinfo=UTC)
    after_new_year = datetime(2027, 1, 3, 15, tzinfo=UTC)
    sunday = history.item(to_jst(before_new_year).date(), clock=before_new_year)
    monday = history.item(to_jst(after_new_year).date(), clock=after_new_year)
    history.legacy_result(sunday)
    history.legacy_result(monday, "PARTIAL")
    history.legacy_result(history.item(date(2027, 1, 4)))
    tuesday = history.item(date(2027, 1, 5))
    history.legacy_result(tuesday, "PARTIAL")
    today = date(2027, 1, 11)
    week = last_finished_week(today)
    with transaction(history.db) as conn:
        conn.execute("UPDATE plans SET cleared_at = ? WHERE id = ?", (_STAMP, history.plan))
        conn.execute("UPDATE study_targets SET archived_at = ? WHERE id = ?", (_STAMP, history.theme))
        conn.execute("""INSERT INTO plans (participant_id, version_no, created_at, effective_from,
                                           horizon_end, source_planning_data_version)
                        VALUES (?, 2, ?, '2027-01-06T00:00:00Z', '2027-01-13T00:00:00Z', 0)""",
                     (history.participant, _STAMP))
    report = history.mana.report(history.participant, week)
    assert (report.week.start, report.week.end) == (date(2027, 1, 4), date(2027, 1, 10))
    assert report.week.study_days == 2
    assert report.week.daily_completions == (1, 0, 0, 0, 0, 0, 0)
    assert report.previous.daily_completions == (0, 0, 0, 0, 0, 0, 1)
    assert "1日増えた" in report.comment
    assert history.mana.offered_week(history.participant, today) == week
    history.correct(tuesday, StudyResultStatus.NOT_DONE, datetime.combine(today, time(12), JST))
    corrected = history.mana.report(history.participant, week)
    assert corrected.week.study_days == 1
    assert corrected.week.daily_completions == report.week.daily_completions
    assert "1日分" in corrected.comment
    assert history.mana.report(history.participant, date(2027, 1, 11)).comment == "この週の学習記録はなかったよ。"
    assert last_finished_week(to_jst(after_new_year).date()) == date(2026, 12, 28)


def test_report_dismissal_and_account_isolation(history):
    week = last_finished_week(_DAY)
    history.legacy_result(history.item(week))
    other = History(history.db, "other")
    assert history.mana.offered_week(history.participant, _DAY) == week
    assert other.mana.offered_week(other.participant, _DAY) is None
    assert history.mana.acknowledge_week(history.participant, week)
    assert not history.mana.acknowledge_week(history.participant, week)
    assert not history.mana.acknowledge_week(history.participant, week - timedelta(days=7))
    assert history.mana.offered_week(history.participant, _DAY) is None
    assert history.mana.report(history.participant, week).week.completions == 1
    assert other.mana.report(other.participant, week).week.completions == 0
    assert other.ids() == []
    assert history.ids() == ["first_study"]
    with transaction(history.db) as conn:
        conn.execute("DELETE FROM participants WHERE id = ?", (history.participant,))
    with closing(connect(history.db)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM mana_reactions").fetchone()[0] == 0
