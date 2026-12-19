"""Study-volume guidance for the weekly planner."""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date

from ai.errors import AIStudyWorkloadError

# Flexible planning references for secondary-school independent study.
# Observational studies do not establish a universal optimal study duration.
WEEKDAY_STUDY_MINUTES = 120
WEEKEND_STUDY_MINUTES = 240


def default_study_minutes(day: date) -> int:
    return WEEKEND_STUDY_MINUTES if day.weekday() >= 5 else WEEKDAY_STUDY_MINUTES


@dataclass(frozen=True)
class WorkloadRequirement:
    targets: Mapping[date, int]
    minimum_by_day: Mapping[date, int]
    minimum_total: int

    @classmethod
    def from_witness(
        cls, targets: Mapping[date, int], loads: Mapping[date, int], *, recurring: bool,
        recovery_slack: Mapping[date, int] | None = None,
    ) -> "WorkloadRequirement":
        # Finite work can be distributed in many equally good ways. Require
        # each attainable day only when there is enough work across the week,
        # or when flexible recurring study was explicitly registered.
        complete = all(loads.get(day, 0) >= target for day, target in targets.items())
        slack = recovery_slack or {}
        minimums = {
            day: max(0, min(goal, loads.get(day, 0)) - slack.get(day, 0))
            for day, goal in targets.items()
        } if complete or recurring else {}
        return cls(
            targets=targets,
            minimum_by_day=minimums,
            minimum_total=sum(
                max(0, minutes - slack.get(day, 0)) for day, minutes in loads.items()
            ),
        )

    def validate(self, loads: Mapping[date, int]) -> None:
        missing = [
            f"{day.isoformat()}: {loads.get(day, 0)}/{minimum} minutes"
            for day, minimum in self.minimum_by_day.items()
            if loads.get(day, 0) < minimum
        ]
        if sum(loads.values()) < self.minimum_total or missing:
            raise AIStudyWorkloadError(
                f"Study volume is too low: {sum(loads.values())} minutes planned; "
                f"at least {self.minimum_total} minutes fit the registered workloads and recovery needs. "
                f"Underfilled days: {', '.join(missing) or 'weekly total'}. "
                "Allocate enough registered study work, retaining breaks and deadlines."
            )
