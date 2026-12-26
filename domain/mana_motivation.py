from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from datetime import date, timedelta
from itertools import pairwise
from typing import Literal

from domain.enums import StudyResultStatus


@dataclass(frozen=True)
class StudySummary:
    days: tuple[date, ...]
    completions: Counter[date]
    first_material_completion: date | None

    @property
    def return_day(self) -> date | None:
        return next((day for earlier, day in pairwise(self.days)
                     if (day - earlier).days >= 8), None)


@dataclass(frozen=True)
class Reaction:
    id: str
    name: str
    message: str
    image: str
    condition: int | Literal["material", "return"]
    tone: str = ""
    encouragement: str = ""

    def earned_on(self, summary: StudySummary) -> date | None:
        if isinstance(self.condition, int):
            return summary.days[self.condition - 1] if len(summary.days) >= self.condition else None
        if self.condition == "material":
            return summary.first_material_completion
        return summary.return_day


REACTIONS = (
    Reaction("first_study", "はじめの一歩", "最初の学習記録ができたね！", "マナ-4.png", 1),
    Reaction("study_days_7", "一緒に1週間分", "記録した日が、合わせて1週間分になったね。", "マナ-5.png", 7,
             "一緒に頑張る仲間として、短く親しみのある言葉を使ってください。", "一歩進んだね。"),
    Reaction("study_days_30", "積み重ねて30日", "学習を記録した日が30日になったね。ひとつずつ積み重ねてきたね。", "マナ-3.png", 30,
             "親しみのある学習パートナーとして、本人の選び方やペースを尊重してください。",
             "自分のペースで進められたね。"),
    Reaction("study_days_90", "長い付き合い", "90日分の記録が積み重なったね。ここまで続けてきた歩みを振り返ってみよう。", "マナ-6.png", 90,
             "長く学習を共にしてきたパートナーとして、落ち着いた親しみを込めてください。",
             "今回の一歩も、積み重ねの一部だね。"),
    Reaction("first_material_complete", "やり遂げたね！", "ひとつの教材の最後までたどり着いたね！", "mana-complete.png",
             "material"),
    Reaction("study_return", "おかえり！", "久しぶりに学習の記録が増えたね。ここからまた進めていこう。", "マナ-6.png",
             "return"),
)


def advice_tone(unlocked: tuple[Reaction, ...]) -> str:
    return next((reaction.tone for reaction in reversed(unlocked) if reaction.tone),
                "親しみやすい案内役として、手順が伝わる短い言葉を使ってください。")


def partial_encouragement(unlocked: tuple[Reaction, ...]) -> str:
    return next((reaction.encouragement for reaction in reversed(unlocked) if reaction.encouragement),
                "できたところまで進められたね。")


def has_study(status: StudyResultStatus, actual_minutes: int | None) -> bool:
    return status != StudyResultStatus.NOT_DONE and actual_minutes != 0


def last_finished_week(today: date) -> date:
    return today - timedelta(days=today.weekday() + 7)


@dataclass(frozen=True)
class StudyWeek:
    start: date
    study_days: int
    daily_completions: tuple[int, ...]

    @property
    def end(self) -> date:
        return self.start + timedelta(days=6)

    @property
    def completions(self) -> int:
        return sum(self.daily_completions)

    @classmethod
    def from_summary(cls, start: date, summary: StudySummary) -> StudyWeek:
        days = [start + timedelta(days=offset) for offset in range(7)]
        return cls(start, len(set(days).intersection(summary.days)),
                   tuple(summary.completions[day] for day in days))


@dataclass(frozen=True)
class WeeklyReport:
    week: StudyWeek
    previous: StudyWeek

    @property
    def comment(self) -> str:
        count = self.week.study_days
        if count == 0:
            return "この週の学習記録はなかったよ。"
        increase = count - self.previous.study_days
        if self.previous.study_days and increase > 0:
            return f"学習を記録した日が前の週より{increase}日増えたね。積み重なっているね。"
        return f"{count}日分の学習記録があるね。自分のペースで積み重ねていこう。"
