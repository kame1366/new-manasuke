from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta

from domain.enums import (
    AttemptStage,
    AttemptStatus,
    GoalType,
    Importance,
    PlanItemOrigin,
    PlanningTimeMode,
    PlanOperationType,
    StudyResultStatus,
    StudyTargetKind,
    UnitType,
)
from domain.errors import (
    DomainValidationError,
    InvalidMaterialRangeError,
    InvalidTimeRangeError,
)
from domain.study_cadence import StudyCadence
from domain.time_rules import daily_target_for_date, ensure_aware, to_jst

DEFAULT_ESTIMATED_MINUTES_PER_UNIT = 3.0


@dataclass(frozen=True)
class StudyTargetRange:
    sequence_no: int
    start_position: int
    end_position: int

    def __post_init__(self):
        if self.sequence_no < 0:
            raise ValueError("sequence_no must be non-negative")

        if self.start_position > self.end_position:
            raise ValueError(
                "start_position must be <= end_position"
            )


@dataclass
class StudyTarget:
    id: int
    participant_id: str
    kind: StudyTargetKind
    title: str

    unit_type: UnitType | None = None
    next_position: int | None = None
    estimated_minutes_per_unit: float | None = None
    note: str | None = None

    ranges: list[StudyTargetRange] = field(default_factory=list)

    archived_at: datetime | None = None
    deadline_date: date | None = None
    continue_after_time_goal: bool = False
    use_auto_estimate: bool = False
    cadence: StudyCadence | None = None
    completed_at: datetime | None = None
    independently_completed: tuple[tuple[int, int], ...] = ()

    def has_confirmed_position(self, position: int) -> bool:
        return any(start <= position <= end for start, end in self.independently_completed)

    def next_unfinished_position(self) -> int | None:
        if self.next_position is None:
            return None
        started = False
        for registered in sorted(self.ranges, key=lambda span: span.sequence_no):
            first = registered.start_position
            if not started:
                if not registered.start_position <= self.next_position <= registered.end_position:
                    continue
                first = self.next_position
                started = True
            for position in range(first, registered.end_position + 1):
                if not self.has_confirmed_position(position):
                    return position
        return None

    def __post_init__(self):
        if not self.title.strip():
            raise ValueError("title must not be empty")

        if self.use_auto_estimate and self.kind != StudyTargetKind.MATERIAL:
            raise ValueError("Only range-based study can estimate time per unit")

        if self.kind == StudyTargetKind.MATERIAL:
            if self.continue_after_time_goal:
                raise ValueError("Only themes can continue after a time goal")
            if self.unit_type is None:
                raise ValueError(
                    "MATERIAL requires unit_type"
                )

            if self.next_position is None:
                raise ValueError(
                    "MATERIAL requires next_position"
                )

            if self.estimated_minutes_per_unit is None:
                raise ValueError(
                    "MATERIAL requires estimated_minutes_per_unit"
                )


@dataclass(frozen=True)
class GoalRange:
    start_position: int
    end_position: int

    def __post_init__(self):
        if self.start_position > self.end_position:
            raise ValueError(
                "start_position must be <= end_position"
            )


@dataclass
class Goal:
    id: int
    participant_id: str
    study_target_id: int
    goal_type: GoalType
    title: str
    deadline_at: datetime
    importance: Importance

    target_minutes: int | None = None
    note: str | None = None
    ranges: list[GoalRange] = field(default_factory=list)

    archived_at: datetime | None = None
    deadline_is_date_only: bool = False


@dataclass
class LearningPolicy:
    study_target_id: int
    purpose: str
    policy_priority: Importance
    normal_sessions_per_week: int = 0
    normal_minutes: int = 0
    minimum_sessions_per_week: int = 0
    minimum_minutes: int = 0

    @classmethod
    def default_for_target(
        cls,
        target: StudyTarget,
    ) -> "LearningPolicy":
        return cls(
            study_target_id=target.id,
            purpose="",
            policy_priority=Importance.MEDIUM,
        )

    def __post_init__(self) -> None:
        if not 0 <= self.normal_sessions_per_week <= 7:
            raise DomainValidationError(
                "normal_sessions_per_week must be between 0 and 7"
            )

        if not 0 <= self.minimum_sessions_per_week <= 7:
            raise DomainValidationError(
                "minimum_sessions_per_week must be between 0 and 7"
            )

        if self.normal_minutes < 0:
            raise DomainValidationError(
                "normal_minutes must be non-negative"
            )

        if self.minimum_minutes < 0:
            raise DomainValidationError(
                "minimum_minutes must be non-negative"
            )

        if self.normal_minutes % 5 != 0:
            raise DomainValidationError(
                "normal_minutes must be a multiple of 5"
            )

        if self.minimum_minutes % 5 != 0:
            raise DomainValidationError(
                "minimum_minutes must be a multiple of 5"
            )


@dataclass(frozen=True)
class ParticipantTimeSettings:
    mode: PlanningTimeMode | None
    # The original daily target column now stores the weekday target.
    daily_target_minutes: int | None = None
    weekend_target_minutes: int | None = None

    def target_minutes_for_date(self, day: date) -> int | None:
        return daily_target_for_date(day, self.daily_target_minutes, self.weekend_target_minutes)


@dataclass(frozen=True)
class AvailableTime:
    weekday: int
    start_minute_of_day: int
    end_minute_of_day: int

    def __post_init__(self):
        if not 0 <= self.weekday <= 6:
            raise ValueError("weekday must be 0..6")

        if not (
            0 <= self.start_minute_of_day
            < self.end_minute_of_day
            <= 1440
        ):
            raise ValueError("invalid time range")


@dataclass(frozen=True)
class BusyEvent:
    start_at: datetime
    end_at: datetime
    note: str | None = None

    def __post_init__(self) -> None:
        ensure_aware(self.start_at)
        ensure_aware(self.end_at)

        if self.start_at >= self.end_at:
            raise InvalidTimeRangeError(
                "BusyEvent start_at must be earlier than end_at"
            )


@dataclass(frozen=True)
class ExtraAvailableTime:
    start_at: datetime
    end_at: datetime
    note: str | None = None

    def __post_init__(self) -> None:
        ensure_aware(self.start_at)
        ensure_aware(self.end_at)

        if self.start_at >= self.end_at:
            raise InvalidTimeRangeError(
                "ExtraAvailableTime start_at must be earlier than end_at"
            )


@dataclass
class Plan:
    id: int
    participant_id: str
    version_no: int
    created_at: datetime
    effective_from: datetime
    horizon_end: datetime
    source_planning_data_version: int
    time_mode: PlanningTimeMode = PlanningTimeMode.DETAILED
    daily_target_minutes: int | None = None
    weekend_target_minutes: int | None = None

    def target_minutes_for_date(self, day: date) -> int | None:
        return daily_target_for_date(day, self.daily_target_minutes, self.weekend_target_minutes)

    def __post_init__(self) -> None:
        ensure_aware(self.created_at)
        ensure_aware(self.effective_from)
        ensure_aware(self.horizon_end)

        if not self.participant_id.strip():
            raise DomainValidationError(
                "participant_id must not be empty"
            )

        if self.version_no < 1:
            raise DomainValidationError(
                "version_no must be at least 1"
            )

        if self.source_planning_data_version < 0:
            raise DomainValidationError(
                "source_planning_data_version must be non-negative"
            )

        if self.effective_from >= self.horizon_end:
            raise InvalidTimeRangeError(
                "effective_from must be earlier than horizon_end"
            )


@dataclass
class PlanItem:
    id: int
    plan_id: int
    study_target_id: int
    start_at: datetime | None
    end_at: datetime | None
    origin: PlanItemOrigin
    planned_minutes: int

    range_start: int | None = None
    range_end: int | None = None
    study_date: date | None = None
    sequence_in_day: int | None = None
    work_description: str | None = None

    is_cancelled: bool = False
    cancelled_at: datetime | None = None
    carried_from_plan_item_id: int | None = None
    review_minutes: int = 0
    study_cycle: int | None = None

    def work_description_for(self, target: StudyTarget) -> str | None:
        """Resolve the legacy generated theme description against the registered task."""
        if target.kind == StudyTargetKind.THEME:
            legacy_description = "目的に沿った演習に取り組み、要点を3つ記録する"
            if self.work_description == legacy_description:
                return None
            if self.work_description == f"{legacy_description}の続き":
                return f"{target.title}の続き"
        return self.work_description

    def __post_init__(self) -> None:
        if (self.start_at is None) != (self.end_at is None):
            raise DomainValidationError(
                "PlanItem clock times must be provided together"
            )
        if (self.study_date is None) != (self.sequence_in_day is None):
            raise DomainValidationError(
                "PlanItem daily date and sequence must be provided together"
            )

        has_clock_times = (
            self.start_at is not None
            and self.end_at is not None
        )
        has_daily_position = (
            self.study_date is not None
            and self.sequence_in_day is not None
        )

        if has_clock_times == has_daily_position:
            raise DomainValidationError(
                "PlanItem requires either clock times or a daily position"
            )

        if has_clock_times:
            assert self.start_at is not None
            assert self.end_at is not None
            ensure_aware(self.start_at)
            ensure_aware(self.end_at)
        elif self.sequence_in_day is not None and self.sequence_in_day < 0:
            raise DomainValidationError(
                "sequence_in_day must be non-negative"
            )

        if self.cancelled_at is not None:
            ensure_aware(self.cancelled_at)

        if has_clock_times:
            assert self.start_at is not None
            assert self.end_at is not None
            if self.start_at >= self.end_at:
                raise InvalidTimeRangeError(
                    "PlanItem start_at must be earlier than end_at"
                )

            start_jst = to_jst(self.start_at)
            end_jst = to_jst(self.end_at)

            same_calendar_day = start_jst.date() == end_jst.date()
            ends_exactly_at_next_midnight = (
                end_jst.date() == start_jst.date() + timedelta(days=1)
                and end_jst.time() == time(0, 0)
            )

            if not (same_calendar_day or ends_exactly_at_next_midnight):
                raise InvalidTimeRangeError(
                    "PlanItem must fit within one JST calendar day"
                )

        if self.planned_minutes <= 0:
            raise DomainValidationError(
                "planned_minutes must be positive"
            )

        if not 0 <= self.review_minutes < self.planned_minutes:
            raise DomainValidationError("review minutes must leave time for new work")

        if (
            self.range_start is not None
            and self.range_end is not None
            and self.range_start > self.range_end
        ):
            raise InvalidMaterialRangeError(
                "range_start must be <= range_end"
            )


@dataclass
class StudyResult:
    id: int
    participant_id: str
    plan_item_id: int
    study_target_id: int
    status: StudyResultStatus

    actual_end_position: int | None = None
    actual_minutes: int | None = None

    time_feeling: str | None = None
    memo: str | None = None


@dataclass
class PlanGenerationAttempt:
    id: int
    participant_id: str
    operation_type: PlanOperationType
    source_planning_data_version: int

    status: AttemptStatus
    stage: AttemptStage

    started_at: datetime
    updated_at: datetime

    completed_at: datetime | None = None
    error_type: str | None = None
    resulting_plan_id: int | None = None


@dataclass(frozen=True)
class ReflectionSession:
    id: str
    day: date
    owner: str
    entry: str
    started_at: datetime
    phase: str = "active_initial"
    version: int = 0
    depth: int = 0
    topic: str = ""
    retry: tuple[str, str] | None = None
    topic_revision: int | None = None
