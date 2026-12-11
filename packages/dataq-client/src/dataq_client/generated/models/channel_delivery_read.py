from __future__ import annotations

import datetime
from collections.abc import Mapping
from typing import Any, TypeVar, cast

from attrs import define as _attrs_define
from attrs import field as _attrs_field
from typing_extensions import Self

from ..models.channel_delivery_read_scope import ChannelDeliveryReadScope
from ..models.channel_delivery_read_state import ChannelDeliveryReadState

T = TypeVar("T", bound="ChannelDeliveryRead")


@_attrs_define
class ChannelDeliveryRead:
    """The channel's alert delivery standing (#2639), from the last attempt recorded per
    suite. `scope` says what it covers: `workspace` = every suite the channel is linked to
    (`failed_suite_count` counts them, no suite is named), `suite` = only the suite in the
    path. `state`: `never_attempted` = no alert has been due at this channel in scope, which
    is not the same as working; `failed` = its last delivery for at least one suite failed
    and no later one succeeded, and the next repeat of that failure will retry it;
    `delivered` = its last real attempt went through; `skipped` = recorded but never
    delivered (a failed alert closed because the destination was removed first). A reason
    is a fixed code with its sentence, never error text.

        Attributes:
            failed_suite_count (int):
            last_attempted_at (datetime.datetime | None):
            last_delivered_at (datetime.datetime | None):
            last_failed_at (datetime.datetime | None):
            last_failure_http_status (int | None):
            last_failure_reason (None | str):
            last_failure_reason_text (None | str):
            scope (ChannelDeliveryReadScope):
            state (ChannelDeliveryReadState):
    """

    failed_suite_count: int
    last_attempted_at: datetime.datetime | None
    last_delivered_at: datetime.datetime | None
    last_failed_at: datetime.datetime | None
    last_failure_http_status: int | None
    last_failure_reason: None | str
    last_failure_reason_text: None | str
    scope: ChannelDeliveryReadScope
    state: ChannelDeliveryReadState
    additional_properties: dict[str, Any] = _attrs_field(init=False, factory=dict)

    def to_dict(self) -> dict[str, Any]:
        failed_suite_count = self.failed_suite_count

        last_attempted_at: None | str
        if isinstance(self.last_attempted_at, datetime.datetime):
            last_attempted_at = self.last_attempted_at.isoformat()
        else:
            last_attempted_at = self.last_attempted_at

        last_delivered_at: None | str
        if isinstance(self.last_delivered_at, datetime.datetime):
            last_delivered_at = self.last_delivered_at.isoformat()
        else:
            last_delivered_at = self.last_delivered_at

        last_failed_at: None | str
        if isinstance(self.last_failed_at, datetime.datetime):
            last_failed_at = self.last_failed_at.isoformat()
        else:
            last_failed_at = self.last_failed_at

        last_failure_http_status: int | None
        last_failure_http_status = self.last_failure_http_status

        last_failure_reason: None | str
        last_failure_reason = self.last_failure_reason

        last_failure_reason_text: None | str
        last_failure_reason_text = self.last_failure_reason_text

        scope = self.scope.value

        state = self.state.value

        field_dict: dict[str, Any] = {}
        field_dict.update(self.additional_properties)
        field_dict.update(
            {
                "failed_suite_count": failed_suite_count,
                "last_attempted_at": last_attempted_at,
                "last_delivered_at": last_delivered_at,
                "last_failed_at": last_failed_at,
                "last_failure_http_status": last_failure_http_status,
                "last_failure_reason": last_failure_reason,
                "last_failure_reason_text": last_failure_reason_text,
                "scope": scope,
                "state": state,
            }
        )

        return field_dict

    @classmethod
    def from_dict(cls, src_dict: Mapping[str, Any]) -> Self:
        d = dict(src_dict)
        failed_suite_count = d.pop("failed_suite_count")

        def _parse_last_attempted_at(data: object) -> datetime.datetime | None:
            if data is None:
                return data
            try:
                if not isinstance(data, str):
                    raise TypeError()
                last_attempted_at_type_0 = datetime.datetime.fromisoformat(data)

                return last_attempted_at_type_0
            except (TypeError, ValueError, AttributeError, KeyError):
                pass
            return cast(datetime.datetime | None, data)

        last_attempted_at = _parse_last_attempted_at(d.pop("last_attempted_at"))

        def _parse_last_delivered_at(data: object) -> datetime.datetime | None:
            if data is None:
                return data
            try:
                if not isinstance(data, str):
                    raise TypeError()
                last_delivered_at_type_0 = datetime.datetime.fromisoformat(data)

                return last_delivered_at_type_0
            except (TypeError, ValueError, AttributeError, KeyError):
                pass
            return cast(datetime.datetime | None, data)

        last_delivered_at = _parse_last_delivered_at(d.pop("last_delivered_at"))

        def _parse_last_failed_at(data: object) -> datetime.datetime | None:
            if data is None:
                return data
            try:
                if not isinstance(data, str):
                    raise TypeError()
                last_failed_at_type_0 = datetime.datetime.fromisoformat(data)

                return last_failed_at_type_0
            except (TypeError, ValueError, AttributeError, KeyError):
                pass
            return cast(datetime.datetime | None, data)

        last_failed_at = _parse_last_failed_at(d.pop("last_failed_at"))

        def _parse_last_failure_http_status(data: object) -> int | None:
            if data is None:
                return data
            return cast(int | None, data)

        last_failure_http_status = _parse_last_failure_http_status(
            d.pop("last_failure_http_status")
        )

        def _parse_last_failure_reason(data: object) -> None | str:
            if data is None:
                return data
            return cast(None | str, data)

        last_failure_reason = _parse_last_failure_reason(d.pop("last_failure_reason"))

        def _parse_last_failure_reason_text(data: object) -> None | str:
            if data is None:
                return data
            return cast(None | str, data)

        last_failure_reason_text = _parse_last_failure_reason_text(
            d.pop("last_failure_reason_text")
        )

        scope = ChannelDeliveryReadScope(d.pop("scope"))

        state = ChannelDeliveryReadState(d.pop("state"))

        channel_delivery_read = cls(
            failed_suite_count=failed_suite_count,
            last_attempted_at=last_attempted_at,
            last_delivered_at=last_delivered_at,
            last_failed_at=last_failed_at,
            last_failure_http_status=last_failure_http_status,
            last_failure_reason=last_failure_reason,
            last_failure_reason_text=last_failure_reason_text,
            scope=scope,
            state=state,
        )

        channel_delivery_read.additional_properties = d
        return channel_delivery_read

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
