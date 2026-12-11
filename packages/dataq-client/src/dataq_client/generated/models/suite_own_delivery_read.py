from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, TypeVar

from attrs import define as _attrs_define
from attrs import field as _attrs_field
from typing_extensions import Self

from ..models.suite_own_delivery_read_channel_type import SuiteOwnDeliveryReadChannelType
from ..models.suite_own_delivery_read_source import SuiteOwnDeliveryReadSource

if TYPE_CHECKING:
    from ..models.channel_delivery_read import ChannelDeliveryRead


T = TypeVar("T", bound="SuiteOwnDeliveryRead")


@_attrs_define
class SuiteOwnDeliveryRead:
    """The last alert delivery to one of the suite's own destinations: its Teams, Slack or
    email destination outside any linked channel. `source`: `suite` = the suite's own legacy
    value, `workspace` = the workspace default it falls back to. Linked channels carry their
    own state on the suite's channel list.

        Attributes:
            channel_type (SuiteOwnDeliveryReadChannelType):
            delivery (ChannelDeliveryRead): The channel's alert delivery standing (#2639), from the last attempt recorded
                per
                suite. `scope` says what it covers: `workspace` = every suite the channel is linked to
                (`failed_suite_count` counts them, no suite is named), `suite` = only the suite in the
                path. `state`: `never_attempted` = no alert has been due at this channel in scope, which
                is not the same as working; `failed` = its last delivery for at least one suite failed
                and no later one succeeded, and the next repeat of that failure will retry it;
                `delivered` = its last real attempt went through; `skipped` = recorded but never
                delivered (a failed alert closed because the destination was removed first). A reason
                is a fixed code with its sentence, never error text.
            source (SuiteOwnDeliveryReadSource):
    """

    channel_type: SuiteOwnDeliveryReadChannelType
    delivery: ChannelDeliveryRead
    source: SuiteOwnDeliveryReadSource
    additional_properties: dict[str, Any] = _attrs_field(init=False, factory=dict)

    def to_dict(self) -> dict[str, Any]:
        channel_type = self.channel_type.value

        delivery = self.delivery.to_dict()

        source = self.source.value

        field_dict: dict[str, Any] = {}
        field_dict.update(self.additional_properties)
        field_dict.update(
            {
                "channel_type": channel_type,
                "delivery": delivery,
                "source": source,
            }
        )

        return field_dict

    @classmethod
    def from_dict(cls, src_dict: Mapping[str, Any]) -> Self:
        from ..models.channel_delivery_read import ChannelDeliveryRead

        d = dict(src_dict)
        channel_type = SuiteOwnDeliveryReadChannelType(d.pop("channel_type"))

        delivery = ChannelDeliveryRead.from_dict(d.pop("delivery"))

        source = SuiteOwnDeliveryReadSource(d.pop("source"))

        suite_own_delivery_read = cls(
            channel_type=channel_type,
            delivery=delivery,
            source=source,
        )

        suite_own_delivery_read.additional_properties = d
        return suite_own_delivery_read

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
