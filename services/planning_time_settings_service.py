from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from db.connection import transaction
from domain.enums import PlanningTimeMode
from repositories.availability_repository import DatedAvailabilityRecord, EventKind
from repositories.participant_repository import (
    ParticipantRepository,
    TimeSettingsConflictError,
)
from services.dated_availability_service import DatedAvailabilityService
from services.weekly_availability_service import WeeklyAvailabilityService


@dataclass(frozen=True)
class DatedAvailabilityChange:
    kind: EventKind
    record: DatedAvailabilityRecord
    delete: bool = False


class PlanningTimeSettingsService:
    def __init__(self, db_path: str | Path) -> None:
        self._db_path = db_path
        self._participants = ParticipantRepository(db_path)
        self._weekly = WeeklyAvailabilityService(db_path)
        self._dated = DatedAvailabilityService(db_path)

    def save(
        self,
        *,
        participant_id: str,
        expected_version: int,
        mode: PlanningTimeMode,
        weekday_minutes: int | None,
        weekend_minutes: int | None,
        weekly_slots: Mapping[int, Sequence[tuple[str, str]]] | None = None,
        dated_changes: Sequence[DatedAvailabilityChange] = (),
    ) -> None:
        with transaction(self._db_path, immediate=True) as conn:
            version = self._participants.get_planning_data_version_in_transaction(
                conn, participant_id
            )
            if version != expected_version:
                raise TimeSettingsConflictError(
                    "他の操作で変更されました。最新の時間設定を開き直してください。"
                )
            self._participants.save_time_settings(
                participant_id=participant_id,
                mode=mode,
                daily_target_minutes=weekday_minutes,
                weekend_target_minutes=weekend_minutes,
                expected_version=version,
                connection=conn,
            )
            version += 1
            if weekly_slots is not None:
                self._weekly.save(
                    participant_id=participant_id,
                    weekly_slots=weekly_slots,
                    expected_version=version,
                    connection=conn,
                )
                version += 1
            for change in dated_changes:
                record = change.record
                if change.delete:
                    self._dated.delete(
                        participant_id=participant_id,
                        kind=change.kind,
                        event_id=record.id,
                        expected_version=version,
                        connection=conn,
                    )
                else:
                    self._dated.save(
                        participant_id=participant_id,
                        kind=change.kind,
                        event_id=record.id or None,
                        start_at=record.start_at,
                        end_at=record.end_at,
                        note=record.note or "",
                        expected_version=version,
                        connection=conn,
                    )
                version += 1
