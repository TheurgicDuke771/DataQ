from __future__ import annotations

import datetime
from collections.abc import Mapping
from typing import Any, TypeVar, cast
from uuid import UUID

from attrs import define as _attrs_define
from attrs import field as _attrs_field
from typing_extensions import Self

T = TypeVar("T", bound="FailedDeliveryRead")


@_attrs_define
class FailedDeliveryRead:
    """A destination whose last alert delivery failed for at least one suite (#2639), with no
    later success. `channel_id` null groups the suites' OWN destinations of `channel_type`
    (their legacy override, or the workspace default they share), named by no channel. The
    suite and failure fields are the most recent failure's; `failed_suite_count` counts every
    suite still failing there. The next repeat of each failure retries it. `reason` is a
    fixed code (`reason_text` its sentence), never error text.

        Attributes:
            channel_id (None | UUID):
            channel_name (None | str):
            channel_type (str):
            failed_suite_count (int):
            http_status (int | None):
            last_failed_at (datetime.datetime):
            reason (None | str):
            reason_text (None | str):
            suite_id (UUID):
            suite_name (str):
    """

    channel_id: None | UUID
    channel_name: None | str
    channel_type: str
    failed_suite_count: int
    http_status: int | None
    last_failed_at: datetime.datetime
    reason: None | str
    reason_text: None | str
    suite_id: UUID
    suite_name: str
    additional_properties: dict[str, Any] = _attrs_field(init=False, factory=dict)

    def to_dict(self) -> dict[str, Any]:
        channel_id: None | str
        if isinstance(self.channel_id, UUID):
            channel_id = str(self.channel_id)
        else:
            channel_id = self.channel_id

        channel_name: None | str
        channel_name = self.channel_name

        channel_type = self.channel_type

        failed_suite_count = self.failed_suite_count

        http_status: int | None
        http_status = self.http_status

        last_failed_at = self.last_failed_at.isoformat()

        reason: None | str
        reason = self.reason

        reason_text: None | str
        reason_text = self.reason_text

        suite_id = str(self.suite_id)

        suite_name = self.suite_name

        field_dict: dict[str, Any] = {}
        field_dict.update(self.additional_properties)
        field_dict.update(
            {
                "channel_id": channel_id,
                "channel_name": channel_name,
                "channel_type": channel_type,
                "failed_suite_count": failed_suite_count,
                "http_status": http_status,
                "last_failed_at": last_failed_at,
                "reason": reason,
                "reason_text": reason_text,
                "suite_id": suite_id,
                "suite_name": suite_name,
            }
        )

        return field_dict

    @classmethod
    def from_dict(cls, src_dict: Mapping[str, Any]) -> Self:
        d = dict(src_dict)

        def _parse_channel_id(data: object) -> None | UUID:
            if data is None:
                return data
            try:
                if not isinstance(data, str):
                    raise TypeError()
                channel_id_type_0 = UUID(data)

                return channel_id_type_0
            except (TypeError, ValueError, AttributeError, KeyError):
                pass
            return cast(None | UUID, data)

        channel_id = _parse_channel_id(d.pop("channel_id"))

        def _parse_channel_name(data: object) -> None | str:
            if data is None:
                return data
            return cast(None | str, data)

        channel_name = _parse_channel_name(d.pop("channel_name"))

        channel_type = d.pop("channel_type")

        failed_suite_count = d.pop("failed_suite_count")

        def _parse_http_status(data: object) -> int | None:
            if data is None:
                return data
            return cast(int | None, data)

        http_status = _parse_http_status(d.pop("http_status"))

        last_failed_at = datetime.datetime.fromisoformat(d.pop("last_failed_at"))

        def _parse_reason(data: object) -> None | str:
            if data is None:
                return data
            return cast(None | str, data)

        reason = _parse_reason(d.pop("reason"))

        def _parse_reason_text(data: object) -> None | str:
            if data is None:
                return data
            return cast(None | str, data)

        reason_text = _parse_reason_text(d.pop("reason_text"))

        suite_id = UUID(d.pop("suite_id"))

        suite_name = d.pop("suite_name")

        failed_delivery_read = cls(
            channel_id=channel_id,
            channel_name=channel_name,
            channel_type=channel_type,
            failed_suite_count=failed_suite_count,
            http_status=http_status,
            last_failed_at=last_failed_at,
            reason=reason,
            reason_text=reason_text,
            suite_id=suite_id,
            suite_name=suite_name,
        )

        failed_delivery_read.additional_properties = d
        return failed_delivery_read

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
