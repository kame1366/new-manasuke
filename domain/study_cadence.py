"""How a learner wants to schedule a study target, independently of its range."""

from dataclasses import asdict, dataclass
from enum import StrEnum
import json


class StudyPattern(StrEnum):
    UNCONFIRMED = "unconfirmed"
    FINISH = "finish"
    REPEAT = "repeat"


class StudyFrequency(StrEnum):
    FLEXIBLE = "flexible"
    DAILY = "daily"
    WEEKLY = "weekly"
    WEEKDAYS = "weekdays"


@dataclass(frozen=True)
class StudyCadence:
    pattern: StudyPattern
    frequency: StudyFrequency | None = None
    count: int | None = None
    weekdays: tuple[int, ...] = ()

    def __post_init__(self):
        if self.pattern == StudyPattern.REPEAT:
            if self.frequency is None:
                raise ValueError("頻度を選んでください。")
            if self.frequency == StudyFrequency.WEEKLY:
                if self.count is None or not 1 <= self.count <= 7:
                    raise ValueError("週の回数は1〜7回で指定してください。")
            elif self.count is not None:
                raise ValueError("週の回数は「週に何回か」で指定してください。")
            if self.frequency == StudyFrequency.WEEKDAYS:
                if not self.weekdays or tuple(sorted(set(self.weekdays))) != self.weekdays or any(
                    not 0 <= day <= 6 for day in self.weekdays
                ):
                    raise ValueError("曜日を選んでください。")
            elif self.weekdays:
                raise ValueError("曜日は「曜日を指定する」で選んでください。")
        elif self.frequency is not None or self.weekdays or (
            self.count is not None and (self.pattern != StudyPattern.FINISH or not 2 <= self.count <= 99)
        ):
            raise ValueError("取り組む回数は2〜99回で指定してください。")

    def to_storage(self) -> str:
        return json.dumps(asdict(self), separators=(",", ":"))

    @classmethod
    def from_storage(cls, value: str | None) -> "StudyCadence | None":
        if value is None:
            return None
        data = json.loads(value)
        return cls(
            StudyPattern(data["pattern"]),
            StudyFrequency(data["frequency"]) if data.get("frequency") else None,
            data.get("count"),
            tuple(data.get("weekdays", ())),
        )
