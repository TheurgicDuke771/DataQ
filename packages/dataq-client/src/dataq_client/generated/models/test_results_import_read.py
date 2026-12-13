from __future__ import annotations

import datetime
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, TypeVar, cast

from attrs import define as _attrs_define
from attrs import field as _attrs_field
from typing_extensions import Self

from ..types import UNSET, Unset

if TYPE_CHECKING:
    from ..models.test_results_import_read_unmapped import TestResultsImportReadUnmapped


T = TypeVar("T", bound="TestResultsImportRead")


@_attrs_define
class TestResultsImportRead:
    """What importing the run's own test results did (ADR 0057).

    ``status`` is ``queued``, ``pending`` (retried for up to 24 hours after the first attempt),
    or a final ``imported``, ``partial``, ``unavailable`` or ``failed``. ``reason`` says why it is
    pending or gave up: ``missing``, ``stale``, ``malformed``, ``config_invalid``,
    ``import_error``, ``partial``, ``superseded``, ``timed_out``, ``turned_off`` or
    ``retry_error``.
    ``last_reason`` is the reason a run that gave up was last pending, and ``detail`` says more
    (``read_failed`` when the artefacts could not be read). The counts are the last attempt's;
    ``unmapped`` counts, by reason, the tests that could not be placed on an asset.

        Attributes:
            status (str):
            already_imported (int | None | Unset):
            at (datetime.datetime | None | Unset):
            detail (None | str | Unset):
            duplicates (int | None | Unset):
            failed (int | None | Unset):
            imported (int | None | Unset):
            last_reason (None | str | Unset):
            not_recorded_disabled (int | None | Unset):
            over_cap (int | None | Unset):
            reason (None | str | Unset):
            unmapped (TestResultsImportReadUnmapped | Unset):
    """

    status: str
    already_imported: int | None | Unset = UNSET
    at: datetime.datetime | None | Unset = UNSET
    detail: None | str | Unset = UNSET
    duplicates: int | None | Unset = UNSET
    failed: int | None | Unset = UNSET
    imported: int | None | Unset = UNSET
    last_reason: None | str | Unset = UNSET
    not_recorded_disabled: int | None | Unset = UNSET
    over_cap: int | None | Unset = UNSET
    reason: None | str | Unset = UNSET
    unmapped: TestResultsImportReadUnmapped | Unset = UNSET
    additional_properties: dict[str, Any] = _attrs_field(init=False, factory=dict)

    def to_dict(self) -> dict[str, Any]:
        status = self.status

        already_imported: int | None | Unset
        if isinstance(self.already_imported, Unset):
            already_imported = UNSET
        else:
            already_imported = self.already_imported

        at: None | str | Unset
        if isinstance(self.at, Unset):
            at = UNSET
        elif isinstance(self.at, datetime.datetime):
            at = self.at.isoformat()
        else:
            at = self.at

        detail: None | str | Unset
        if isinstance(self.detail, Unset):
            detail = UNSET
        else:
            detail = self.detail

        duplicates: int | None | Unset
        if isinstance(self.duplicates, Unset):
            duplicates = UNSET
        else:
            duplicates = self.duplicates

        failed: int | None | Unset
        if isinstance(self.failed, Unset):
            failed = UNSET
        else:
            failed = self.failed

        imported: int | None | Unset
        if isinstance(self.imported, Unset):
            imported = UNSET
        else:
            imported = self.imported

        last_reason: None | str | Unset
        if isinstance(self.last_reason, Unset):
            last_reason = UNSET
        else:
            last_reason = self.last_reason

        not_recorded_disabled: int | None | Unset
        if isinstance(self.not_recorded_disabled, Unset):
            not_recorded_disabled = UNSET
        else:
            not_recorded_disabled = self.not_recorded_disabled

        over_cap: int | None | Unset
        if isinstance(self.over_cap, Unset):
            over_cap = UNSET
        else:
            over_cap = self.over_cap

        reason: None | str | Unset
        if isinstance(self.reason, Unset):
            reason = UNSET
        else:
            reason = self.reason

        unmapped: dict[str, Any] | Unset = UNSET
        if not isinstance(self.unmapped, Unset):
            unmapped = self.unmapped.to_dict()

        field_dict: dict[str, Any] = {}
        field_dict.update(self.additional_properties)
        field_dict.update(
            {
                "status": status,
            }
        )
        if already_imported is not UNSET:
            field_dict["already_imported"] = already_imported
        if at is not UNSET:
            field_dict["at"] = at
        if detail is not UNSET:
            field_dict["detail"] = detail
        if duplicates is not UNSET:
            field_dict["duplicates"] = duplicates
        if failed is not UNSET:
            field_dict["failed"] = failed
        if imported is not UNSET:
            field_dict["imported"] = imported
        if last_reason is not UNSET:
            field_dict["last_reason"] = last_reason
        if not_recorded_disabled is not UNSET:
            field_dict["not_recorded_disabled"] = not_recorded_disabled
        if over_cap is not UNSET:
            field_dict["over_cap"] = over_cap
        if reason is not UNSET:
            field_dict["reason"] = reason
        if unmapped is not UNSET:
            field_dict["unmapped"] = unmapped

        return field_dict

    @classmethod
    def from_dict(cls, src_dict: Mapping[str, Any]) -> Self:
        from ..models.test_results_import_read_unmapped import TestResultsImportReadUnmapped

        d = dict(src_dict)
        status = d.pop("status")

        def _parse_already_imported(data: object) -> int | None | Unset:
            if data is None:
                return data
            if isinstance(data, Unset):
                return data
            return cast(int | None | Unset, data)

        already_imported = _parse_already_imported(d.pop("already_imported", UNSET))

        def _parse_at(data: object) -> datetime.datetime | None | Unset:
            if data is None:
                return data
            if isinstance(data, Unset):
                return data
            try:
                if not isinstance(data, str):
                    raise TypeError()
                at_type_0 = datetime.datetime.fromisoformat(data)

                return at_type_0
            except (TypeError, ValueError, AttributeError, KeyError):
                pass
            return cast(datetime.datetime | None | Unset, data)

        at = _parse_at(d.pop("at", UNSET))

        def _parse_detail(data: object) -> None | str | Unset:
            if data is None:
                return data
            if isinstance(data, Unset):
                return data
            return cast(None | str | Unset, data)

        detail = _parse_detail(d.pop("detail", UNSET))

        def _parse_duplicates(data: object) -> int | None | Unset:
            if data is None:
                return data
            if isinstance(data, Unset):
                return data
            return cast(int | None | Unset, data)

        duplicates = _parse_duplicates(d.pop("duplicates", UNSET))

        def _parse_failed(data: object) -> int | None | Unset:
            if data is None:
                return data
            if isinstance(data, Unset):
                return data
            return cast(int | None | Unset, data)

        failed = _parse_failed(d.pop("failed", UNSET))

        def _parse_imported(data: object) -> int | None | Unset:
            if data is None:
                return data
            if isinstance(data, Unset):
                return data
            return cast(int | None | Unset, data)

        imported = _parse_imported(d.pop("imported", UNSET))

        def _parse_last_reason(data: object) -> None | str | Unset:
            if data is None:
                return data
            if isinstance(data, Unset):
                return data
            return cast(None | str | Unset, data)

        last_reason = _parse_last_reason(d.pop("last_reason", UNSET))

        def _parse_not_recorded_disabled(data: object) -> int | None | Unset:
            if data is None:
                return data
            if isinstance(data, Unset):
                return data
            return cast(int | None | Unset, data)

        not_recorded_disabled = _parse_not_recorded_disabled(d.pop("not_recorded_disabled", UNSET))

        def _parse_over_cap(data: object) -> int | None | Unset:
            if data is None:
                return data
            if isinstance(data, Unset):
                return data
            return cast(int | None | Unset, data)

        over_cap = _parse_over_cap(d.pop("over_cap", UNSET))

        def _parse_reason(data: object) -> None | str | Unset:
            if data is None:
                return data
            if isinstance(data, Unset):
                return data
            return cast(None | str | Unset, data)

        reason = _parse_reason(d.pop("reason", UNSET))

        _unmapped = d.pop("unmapped", UNSET)
        unmapped: TestResultsImportReadUnmapped | Unset
        if isinstance(_unmapped, Unset):
            unmapped = UNSET
        else:
            unmapped = TestResultsImportReadUnmapped.from_dict(_unmapped)

        test_results_import_read = cls(
            status=status,
            already_imported=already_imported,
            at=at,
            detail=detail,
            duplicates=duplicates,
            failed=failed,
            imported=imported,
            last_reason=last_reason,
            not_recorded_disabled=not_recorded_disabled,
            over_cap=over_cap,
            reason=reason,
            unmapped=unmapped,
        )

        test_results_import_read.additional_properties = d
        return test_results_import_read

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
