from __future__ import annotations

import datetime
from collections.abc import Mapping
from typing import Any, TypeVar, cast
from uuid import UUID

from attrs import define as _attrs_define
from attrs import field as _attrs_field
from typing_extensions import Self

from ..models.schedule_read_last_skip_reason_type_0 import ScheduleReadLastSkipReasonType0
from ..types import UNSET, Unset

T = TypeVar("T", bound="ScheduleRead")


@_attrs_define
class ScheduleRead:
    """
    Attributes:
        cron (str):
        enabled (bool):
        id (UUID):
        last_run_at (datetime.datetime | None): When the schedule last started a run. A skipped tick does not change it.
        next_run_at (datetime.datetime):
        suite_id (UUID):
        timezone (str):
        last_skip_reason (None | ScheduleReadLastSkipReasonType0 | Unset): Why that tick was skipped: the suite already
            had a run queued or running (`run_in_flight`), its run target does not resolve (`invalid_target`), or it holds
            imported results, which DataQ never runs (`imported_suite`).
        last_skipped_at (datetime.datetime | None | Unset): When a due tick last started nothing. Only the latest skip
            is kept, and a later run does not clear it: compare it with `last_run_at`.
    """

    cron: str
    enabled: bool
    id: UUID
    last_run_at: datetime.datetime | None
    next_run_at: datetime.datetime
    suite_id: UUID
    timezone: str
    last_skip_reason: None | ScheduleReadLastSkipReasonType0 | Unset = UNSET
    last_skipped_at: datetime.datetime | None | Unset = UNSET
    additional_properties: dict[str, Any] = _attrs_field(init=False, factory=dict)

    def to_dict(self) -> dict[str, Any]:
        cron = self.cron

        enabled = self.enabled

        id = str(self.id)

        last_run_at: None | str
        if isinstance(self.last_run_at, datetime.datetime):
            last_run_at = self.last_run_at.isoformat()
        else:
            last_run_at = self.last_run_at

        next_run_at = self.next_run_at.isoformat()

        suite_id = str(self.suite_id)

        timezone = self.timezone

        last_skip_reason: None | str | Unset
        if isinstance(self.last_skip_reason, Unset):
            last_skip_reason = UNSET
        elif isinstance(self.last_skip_reason, ScheduleReadLastSkipReasonType0):
            last_skip_reason = self.last_skip_reason.value
        else:
            last_skip_reason = self.last_skip_reason

        last_skipped_at: None | str | Unset
        if isinstance(self.last_skipped_at, Unset):
            last_skipped_at = UNSET
        elif isinstance(self.last_skipped_at, datetime.datetime):
            last_skipped_at = self.last_skipped_at.isoformat()
        else:
            last_skipped_at = self.last_skipped_at

        field_dict: dict[str, Any] = {}
        field_dict.update(self.additional_properties)
        field_dict.update(
            {
                "cron": cron,
                "enabled": enabled,
                "id": id,
                "last_run_at": last_run_at,
                "next_run_at": next_run_at,
                "suite_id": suite_id,
                "timezone": timezone,
            }
        )
        if last_skip_reason is not UNSET:
            field_dict["last_skip_reason"] = last_skip_reason
        if last_skipped_at is not UNSET:
            field_dict["last_skipped_at"] = last_skipped_at

        return field_dict

    @classmethod
    def from_dict(cls, src_dict: Mapping[str, Any]) -> Self:
        d = dict(src_dict)
        cron = d.pop("cron")

        enabled = d.pop("enabled")

        id = UUID(d.pop("id"))

        def _parse_last_run_at(data: object) -> datetime.datetime | None:
            if data is None:
                return data
            try:
                if not isinstance(data, str):
                    raise TypeError()
                last_run_at_type_0 = datetime.datetime.fromisoformat(data)

                return last_run_at_type_0
            except (TypeError, ValueError, AttributeError, KeyError):
                pass
            return cast(datetime.datetime | None, data)

        last_run_at = _parse_last_run_at(d.pop("last_run_at"))

        next_run_at = datetime.datetime.fromisoformat(d.pop("next_run_at"))

        suite_id = UUID(d.pop("suite_id"))

        timezone = d.pop("timezone")

        def _parse_last_skip_reason(data: object) -> None | ScheduleReadLastSkipReasonType0 | Unset:
            if data is None:
                return data
            if isinstance(data, Unset):
                return data
            try:
                if not isinstance(data, str):
                    raise TypeError()
                last_skip_reason_type_0 = ScheduleReadLastSkipReasonType0(data)

                return last_skip_reason_type_0
            except (TypeError, ValueError, AttributeError, KeyError):
                pass
            return cast(None | ScheduleReadLastSkipReasonType0 | Unset, data)

        last_skip_reason = _parse_last_skip_reason(d.pop("last_skip_reason", UNSET))

        def _parse_last_skipped_at(data: object) -> datetime.datetime | None | Unset:
            if data is None:
                return data
            if isinstance(data, Unset):
                return data
            try:
                if not isinstance(data, str):
                    raise TypeError()
                last_skipped_at_type_0 = datetime.datetime.fromisoformat(data)

                return last_skipped_at_type_0
            except (TypeError, ValueError, AttributeError, KeyError):
                pass
            return cast(datetime.datetime | None | Unset, data)

        last_skipped_at = _parse_last_skipped_at(d.pop("last_skipped_at", UNSET))

        schedule_read = cls(
            cron=cron,
            enabled=enabled,
            id=id,
            last_run_at=last_run_at,
            next_run_at=next_run_at,
            suite_id=suite_id,
            timezone=timezone,
            last_skip_reason=last_skip_reason,
            last_skipped_at=last_skipped_at,
        )

        schedule_read.additional_properties = d
        return schedule_read

    @property
    def additional_keys(self) -> list[str]:
        return list(self.additional_properties.keys())

    def __getitem__(self, key: str) -> Any:
        return self.additional_properties[key]

    def __setitem__(self, key: str, value: Any) -> None:
        self.additional_properties[key] = value

    def __delitem__(self, key: str) -> None:
        del self.additional_properties[key]

    def __contains__(self, key: str) -> bool:
        return key in self.additional_properties
