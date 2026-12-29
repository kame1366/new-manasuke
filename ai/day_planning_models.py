from datetime import date
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class DayAllocation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    day: date
    candidate_id: int = Field(gt=0)
    study_target_id: int = Field(gt=0)
    amount: int = Field(gt=0)
    reason: Literal["deadline", "early", "balance", "policy"]
    review_minutes: int = Field(ge=0, le=15, multiple_of=5)
    review_from: int | None
    reflection_method_id: int | None = Field(default=None, gt=0)
    # Recovery time before this allocation. It is not part of study minutes.
    break_before_minutes: int = Field(ge=0, le=1440, multiple_of=5)


class DayPlanningOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # The array order is the order of work, within chronological dates.
    allocations: list[DayAllocation]
