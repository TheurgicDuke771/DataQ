"""Check CRUD endpoints — GX expectations nested under a suite."""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Query, status
from pydantic import ConfigDict, Field, model_validator
from sqlalchemy.orm import Session

from backend.app.api.v1._base import (
    TAGS_WRITE_DESCRIPTION,
    ApiModel,
    ApiRequestModel,
    TagNames,
    TagNamesIn,
)
from backend.app.core.auth import get_current_user
from backend.app.core.logging import get_logger
from backend.app.core.secrets import SecretStore, get_secret_store
from backend.app.datasources.monitors import STATEFUL_MONITOR_KINDS
from backend.app.db.models import Check, Connection, User
from backend.app.db.session import get_db
from backend.app.services import (
    audit_service,
    coverage_settings_service,
    import_guard,
    live_probe,
    monitor_baseline,
    run_service,
    seasonal_detection_service,
    tag_service,
)
from backend.app.services import check_service as svc
from backend.app.services import dryrun_service as dryrun
from backend.app.services.check_service import CheckConfigInvalidError
from backend.app.services.run_service import RedactionReason
from backend.app.services.suite_authz import require_permission
from backend.app.services.value_set_redaction import ValueSetMasker

log = get_logger(__name__)

router = APIRouter(tags=["checks"])


class CheckCreate(ApiRequestModel):
    name: str = Field(min_length=1, max_length=256)
    # Authorable kinds: expectation, freshness/volume, comparison (service
    # enforces; remaining reserved kinds 422).
    kind: str = "expectation"
    expectation_type: str = Field(min_length=1, max_length=128)
    # DQ dimension (ADR 0038).
    dimension: str | None = None
    # Evaluating engine (ADR 0036). Default 'gx'; a native engine must be offered
    # by the suite's connection or the save 422s naming the missing capability.
    engine: str = Field(default="gx", min_length=1, max_length=32)
    config: dict[str, Any] = Field(default_factory=dict)
    # Comparison source ref (ADR 0015) — required for kind='comparison',
    # rejected on any other kind (service enforces).
    source_connection_id: uuid.UUID | None = None
    warn_threshold: Decimal | None = None
    fail_threshold: Decimal | None = None
    critical_threshold: Decimal | None = None
    # False creates the check switched off: saved, but left out of every run.
    enabled: bool = True
    tags: TagNamesIn | None = Field(
        default=None,
        max_length=tag_service.MAX_TAGS_PER_ENTITY,
        description=TAGS_WRITE_DESCRIPTION,
    )


class CheckUpdate(ApiRequestModel):
    name: str | None = Field(default=None, min_length=1, max_length=256)
    expectation_type: str | None = Field(default=None, min_length=1, max_length=128)
    # Re-classifiable at any time (ADR 0038 §2) — derivation is a guess about
    # intent, not a fact. Follows the PATCH convention: None = not provided.
    dimension: str | None = None
    # Re-pointable to another engine the connection offers (ADR 0036); PATCH
    # convention: None = not provided.
    engine: str | None = Field(default=None, min_length=1, max_length=32)
    config: dict[str, Any] | None = None
    # Repoint a comparison check's source (never clearable — the kind requires
    # it); 422 on any other kind.
    source_connection_id: uuid.UUID | None = None
    # Unlike the fields above, an explicit `null` here CLEARS the threshold; leaving the
    # key out keeps it. "No threshold at this tier" is a state a check can go back to.
    warn_threshold: Decimal | None = None
    fail_threshold: Decimal | None = None
    critical_threshold: Decimal | None = None
    # False leaves the check, its history and its baseline in place but out of every
    # run; true puts it back. PATCH convention: None = not provided.
    enabled: bool | None = None
    tags: TagNamesIn | None = Field(
        default=None,
        max_length=tag_service.MAX_TAGS_PER_ENTITY,
        description=TAGS_WRITE_DESCRIPTION,
    )

    def threshold(self, name: str) -> Decimal | svc._Keep | None:
        """What to hand the service: the value the client sent, or KEEP when it sent none."""
        if name not in self.model_fields_set:
            return svc.KEEP
        value: Decimal | None = getattr(self, name)
        return value


class InheritedFrom(ApiModel):
    """The level each inherited group came from: this table's override (`asset`), the
    workspace setting, or the built-in default."""

    sensitivity: coverage_settings_service.Level
    baseline: coverage_settings_service.Level


class CheckRead(ApiModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    suite_id: uuid.UUID
    name: str
    kind: str
    # Who evaluates this check (ADR 0036); 'gx' unless a native engine was chosen.
    engine: str
    expectation_type: str
    #: 'auto' = added by automatic coverage; 'suggestion' = an accepted suggestion (ADR 0047).
    origin: str = "user"
    #: The contract clause this check enforces when `origin` is `contract` (ADR 0052):
    #: `{object, property, rule_id, field, fingerprint}`; null otherwise.
    contract_ref: dict[str, Any] | None = None
    # NULL = unclassified (ADR 0038): an underivable type nobody has classified.
    # Consumers must render it as a coverage gap, never bucket it silently.
    dimension: str | None = None
    source_connection_id: uuid.UUID | None = None
    config: dict[str, Any]
    warn_threshold: float | None
    fail_threshold: float | None
    critical_threshold: float | None
    # Alert snooze (suppression): when in the future, the check's alerts are muted
    # until then; NULL / past = active. Set via the snooze endpoints, not PATCH.
    alert_snoozed_until: datetime | None = None
    # False = switched off: runs skip it entirely, so it produces no result, no alert and
    # no incident, and it does not count toward dimension coverage. Not the same as a
    # snooze, which still runs the check and only mutes its alerts.
    enabled: bool = True
    # Non-null on an automatic baseline that takes its thresholds and baseline shape from the
    # coverage settings (ADR 0047). The three thresholds and the `window` / `min_points` /
    # `seasonality` in `config` above are then the values in effect now, not the check's own:
    # they change when an Admin changes the workspace setting or this table's override.
    # Editing any of them gives the check its own values and makes this null.
    inherited: InheritedFrom | None = None
    #: Workspace labels (#888), sorted by name; not part of the check's versioned definition.
    tags: TagNames = Field(default_factory=list)
    redacted_columns: list[str] = Field(
        default_factory=list,
        description="Columns whose `config.value_set` is withheld: the column is classified as "
        "sensitive now, so each value reads as `<redacted>`. Saving a config that still holds "
        "`<redacted>` is refused (422 `value_set_redacted`): send the full real list, or leave "
        "`config` out to keep the stored values.",
    )
    redaction_reasons: dict[str, RedactionReason] = Field(
        default_factory=dict, description="Per withheld column, the rule that classified it."
    )


def _read_all(db: Session, checks: Sequence[Check]) -> list[CheckRead]:
    """Checks as the API returns them: an inheriting automatic baseline shows the thresholds
    and shape it runs on, never the stored snapshot."""
    inherited = coverage_settings_service.inherited_settings(db, checks)
    masker = ValueSetMasker(db)
    out: list[CheckRead] = []
    for check in checks:
        read = CheckRead.model_validate(check)
        settings = inherited.get(check.id)
        # The flag is server-owned and never shown: `inherited` says it instead.
        update: dict[str, Any] = {"config": coverage_settings_service.strip_flag(read.config)}
        if settings is not None:
            update = {
                "config": settings.shown(dict(check.config)),
                "warn_threshold": settings.sensitivity.warn,
                "fail_threshold": settings.sensitivity.fail,
                "critical_threshold": settings.sensitivity.critical,
                "inherited": InheritedFrom(**settings.levels()),
            }
        masked = masker.mask(
            check.suite_id, update["config"], expectation_type=check.expectation_type
        )
        update |= {
            "config": masked.config,
            "redacted_columns": masked.redacted_columns,
            "redaction_reasons": masked.redaction_reasons,
        }
        out.append(read.model_copy(update=update))
    return out


def _read(db: Session, check: Check) -> CheckRead:
    return _read_all(db, [check])[0]


@router.post(
    "/suites/{suite_id}/checks",
    response_model=CheckRead,
    status_code=status.HTTP_201_CREATED,
    summary="Create a check in a suite",
)
def create_check(
    suite_id: uuid.UUID,
    payload: CheckCreate,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[Session, Depends(get_db)],
) -> CheckRead:
    require_permission(db, suite_id, current_user.id, minimum="edit")
    check = svc.create_check(
        db,
        suite_id=suite_id,
        name=payload.name,
        kind=payload.kind,
        expectation_type=payload.expectation_type,
        config=payload.config,
        warn_threshold=payload.warn_threshold,
        fail_threshold=payload.fail_threshold,
        critical_threshold=payload.critical_threshold,
        source_connection_id=payload.source_connection_id,
        dimension=payload.dimension,
        engine=payload.engine,
        enabled=payload.enabled,
        tags=payload.tags,
        actor_id=current_user.id,
    )
    return _read(db, check)


@router.get(
    "/suites/{suite_id}/checks",
    response_model=list[CheckRead],
    summary="List a suite's checks",
)
def list_checks(
    suite_id: uuid.UUID,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[Session, Depends(get_db)],
) -> list[CheckRead]:
    require_permission(db, suite_id, current_user.id, minimum="view")
    return _read_all(db, svc.list_checks(db, suite_id))


@router.get(
    "/suites/{suite_id}/checks/{check_id}",
    response_model=CheckRead,
    summary="Get a check",
)
def get_check(
    suite_id: uuid.UUID,
    check_id: uuid.UUID,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[Session, Depends(get_db)],
) -> CheckRead:
    require_permission(db, suite_id, current_user.id, minimum="view")
    return _read(db, svc.get_check(db, suite_id, check_id))


@router.patch(
    "/suites/{suite_id}/checks/{check_id}",
    response_model=CheckRead,
    summary="Update a check",
)
def update_check(
    suite_id: uuid.UUID,
    check_id: uuid.UUID,
    payload: CheckUpdate,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[Session, Depends(get_db)],
) -> CheckRead:
    require_permission(db, suite_id, current_user.id, minimum="edit")
    check = svc.update_check(
        db,
        suite_id,
        check_id,
        name=payload.name,
        expectation_type=payload.expectation_type,
        config=payload.config,
        warn_threshold=payload.threshold("warn_threshold"),
        fail_threshold=payload.threshold("fail_threshold"),
        critical_threshold=payload.threshold("critical_threshold"),
        source_connection_id=payload.source_connection_id,
        dimension=payload.dimension,
        engine=payload.engine,
        enabled=payload.enabled,
        tags=payload.tags,
        actor_id=current_user.id,
    )
    return _read(db, check)


@router.delete(
    "/suites/{suite_id}/checks/{check_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Delete a check",
)
def delete_check(
    suite_id: uuid.UUID,
    check_id: uuid.UUID,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[Session, Depends(get_db)],
) -> None:
    require_permission(db, suite_id, current_user.id, minimum="edit")
    svc.delete_check(db, suite_id, check_id, actor_id=current_user.id)


# ───────────────────────── schema-drift re-baseline (#592) ─────────


@router.post(
    "/suites/{suite_id}/checks/{check_id}/rebaseline",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Drop a stateful monitor check's baseline (recaptured on the next run)",
)
def rebaseline_check(
    suite_id: uuid.UUID,
    check_id: uuid.UUID,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[Session, Depends(get_db)],
) -> None:
    """Deliberately a delete-then-recapture-next-run, not an immediate recapture:
    recapturing here would run datasource introspection (schema_drift) or a target
    query (anomaly) on the API request thread. 204 whether or not a baseline
    existed (idempotent); 422 for a non-stateful kind (nothing to re-baseline).
    """
    require_permission(db, suite_id, current_user.id, minimum="edit")
    check = svc.get_check(db, suite_id, check_id)
    if check.kind not in STATEFUL_MONITOR_KINDS:
        raise CheckConfigInvalidError(
            f"only stateful monitor checks hold a baseline; {check.kind!r} does not",
            detail={"kind": check.kind},
        )
    dropped = monitor_baseline.rebaseline(db, check)
    # A deliberate act by a principal that discards the learned baseline a `schema_drift`/`anomaly`
    # monitor decides against.
    if dropped:
        audit_service.record_entity_change(
            db,
            action="check.rebaseline",
            entity_type="check",
            entity=check,
            actor=current_user.id,
        )
    db.commit()
    log.info("check_rebaselined", check_id=str(check_id), suite_id=str(suite_id))


# ───────────────────────── alert snooze (suppression) ──────────────


class CheckSnoozeRequest(ApiRequestModel):
    # Cap at 30 days so a typo can't mute a check effectively forever.
    hours: float = Field(gt=0, le=720, description="Mute the check's alerts for this many hours")


@router.post(
    "/suites/{suite_id}/checks/{check_id}/snooze",
    response_model=CheckRead,
    summary="Snooze a check's alerts for N hours",
)
def snooze_check(
    suite_id: uuid.UUID,
    check_id: uuid.UUID,
    payload: CheckSnoozeRequest,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[Session, Depends(get_db)],
) -> CheckRead:
    require_permission(db, suite_id, current_user.id, minimum="edit")
    check = svc.snooze_check(db, suite_id, check_id, hours=payload.hours, actor_id=current_user.id)
    return _read(db, check)


@router.delete(
    "/suites/{suite_id}/checks/{check_id}/snooze",
    response_model=CheckRead,
    summary="Clear a check's alert snooze",
)
def clear_check_snooze(
    suite_id: uuid.UUID,
    check_id: uuid.UUID,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[Session, Depends(get_db)],
) -> CheckRead:
    require_permission(db, suite_id, current_user.id, minimum="edit")
    check = svc.clear_check_snooze(db, suite_id, check_id, actor_id=current_user.id)
    return _read(db, check)


# ───────────────────────── bulk operations (#1669) ─────────────────


_THRESHOLD_FIELDS = ("warn_threshold", "fail_threshold", "critical_threshold")


class BulkChecksRequest(ApiRequestModel):
    check_ids: list[uuid.UUID] = Field(min_length=1, max_length=svc.BULK_CHECKS_MAX)


class BulkSnoozeRequest(BulkChecksRequest):
    # Same 30-day cap as the single-check snooze.
    hours: float = Field(gt=0, le=720, description="Mute each check's alerts for this many hours")


class BulkChecksResult(ApiModel):
    """`affected` is how many checks were changed. It is every check named in the
    request (a bulk call changes all of them or, on any refusal, none), except for
    `checks-bulk/enabled`, which leaves out a check already in the requested state.
    """

    affected: int
    checks: list[CheckRead] = Field(default_factory=list)


# Under `checks-bulk/`, not `checks/bulk/`: the latter would be matched first by
# `checks/{check_id}/snooze` with "bulk" as the check id.
_BULK_ALL_OR_NOTHING = (
    "All-or-nothing: if any id is not a check of this suite the request is refused with "
    "404 and nothing is changed. Duplicate ids count once."
)


@router.post(
    "/suites/{suite_id}/checks-bulk/snooze",
    response_model=BulkChecksResult,
    summary="Snooze the alerts of many checks",
    description=_BULK_ALL_OR_NOTHING,
)
def bulk_snooze_checks(
    suite_id: uuid.UUID,
    payload: BulkSnoozeRequest,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[Session, Depends(get_db)],
) -> BulkChecksResult:
    require_permission(db, suite_id, current_user.id, minimum="edit")
    checks = svc.bulk_snooze_checks(
        db, suite_id, payload.check_ids, hours=payload.hours, actor_id=current_user.id
    )
    return BulkChecksResult(affected=len(checks), checks=_read_all(db, checks))


class BulkEnabledRequest(BulkChecksRequest):
    enabled: bool = Field(description="false switches the checks off; true switches them on")


@router.post(
    "/suites/{suite_id}/checks-bulk/enabled",
    response_model=BulkChecksResult,
    summary="Enable or disable many checks",
    description=(
        "A disabled check keeps its results, versions and baseline and is left out of "
        "every run. `affected` counts the checks whose state changed; one already in the "
        "requested state is returned unchanged. " + _BULK_ALL_OR_NOTHING
    ),
)
def bulk_set_checks_enabled(
    suite_id: uuid.UUID,
    payload: BulkEnabledRequest,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[Session, Depends(get_db)],
) -> BulkChecksResult:
    require_permission(db, suite_id, current_user.id, minimum="edit")
    checks, changed = svc.bulk_set_enabled(
        db, suite_id, payload.check_ids, enabled=payload.enabled, actor_id=current_user.id
    )
    return BulkChecksResult(affected=changed, checks=_read_all(db, checks))


@router.post(
    "/suites/{suite_id}/checks-bulk/unsnooze",
    response_model=BulkChecksResult,
    summary="Clear the alert snooze of many checks",
    description=_BULK_ALL_OR_NOTHING,
)
def bulk_unsnooze_checks(
    suite_id: uuid.UUID,
    payload: BulkChecksRequest,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[Session, Depends(get_db)],
) -> BulkChecksResult:
    require_permission(db, suite_id, current_user.id, minimum="edit")
    checks = svc.bulk_snooze_checks(
        db, suite_id, payload.check_ids, hours=None, actor_id=current_user.id
    )
    return BulkChecksResult(affected=len(checks), checks=_read_all(db, checks))


@router.post(
    "/suites/{suite_id}/checks-bulk/delete",
    response_model=BulkChecksResult,
    summary="Delete many checks",
    description=_BULK_ALL_OR_NOTHING
    + " Deleting a check also deletes its results, version history and baseline.",
)
def bulk_delete_checks(
    suite_id: uuid.UUID,
    payload: BulkChecksRequest,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[Session, Depends(get_db)],
) -> BulkChecksResult:
    require_permission(db, suite_id, current_user.id, minimum="edit")
    affected = svc.bulk_delete_checks(db, suite_id, payload.check_ids, actor_id=current_user.id)
    return BulkChecksResult(affected=affected)


class BulkThresholdsRequest(BulkChecksRequest):
    """Like `CheckUpdate`: an explicit `null` clears that threshold on every check, and
    leaving the key out keeps each check's own value.
    """

    warn_threshold: Decimal | None = None
    fail_threshold: Decimal | None = None
    critical_threshold: Decimal | None = None

    @model_validator(mode="after")
    def _names_at_least_one_threshold(self) -> BulkThresholdsRequest:
        if not self.model_fields_set & set(_THRESHOLD_FIELDS):
            raise ValueError(
                "name at least one of warn_threshold, fail_threshold, critical_threshold"
            )
        return self

    def threshold(self, name: str) -> Decimal | svc._Keep | None:
        if name not in self.model_fields_set:
            return svc.KEEP
        value: Decimal | None = getattr(self, name)
        return value


@router.post(
    "/suites/{suite_id}/checks-bulk/thresholds",
    response_model=BulkChecksResult,
    summary="Set the same severity thresholds on many checks",
    description=_BULK_ALL_OR_NOTHING
    + " Also refused whole, with 422 and the offending checks named, if the selection mixes "
    "check kinds or any check cannot take the resulting thresholds. A check already at "
    "these values gets no new version.",
)
def bulk_set_thresholds(
    suite_id: uuid.UUID,
    payload: BulkThresholdsRequest,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[Session, Depends(get_db)],
) -> BulkChecksResult:
    require_permission(db, suite_id, current_user.id, minimum="edit")
    checks = svc.bulk_set_thresholds(
        db,
        suite_id,
        payload.check_ids,
        warn_threshold=payload.threshold("warn_threshold"),
        fail_threshold=payload.threshold("fail_threshold"),
        critical_threshold=payload.threshold("critical_threshold"),
        actor_id=current_user.id,
    )
    return BulkChecksResult(affected=len(checks), checks=_read_all(db, checks))


# ───────────────────────── version history (#280) ──────────────────


class CheckVersionRead(ApiModel):
    """One snapshot in a check's history. Like `CheckRead`, thresholds are coerced
    Decimal→float by Pydantic; `changed_by_name` (the author's display name or
    email, NULL for a system actor / removed user) comes from the model property,
    resolved server-side so the drawer needn't join users.
    """

    model_config = ConfigDict(from_attributes=True)

    version_no: int
    name: str
    kind: str
    # Snapshotted (ADR 0036): restore applies `version.engine` unconditionally,
    # so history must show which evaluator a restore would reinstate.
    engine: str
    expectation_type: str
    # Snapshotted (ADR 0038): showing the CURRENT dimension against an OLD config
    # would misreport what the check was at that version.
    dimension: str | None = None
    source_connection_id: uuid.UUID | None = None
    config: dict[str, Any]
    warn_threshold: float | None
    fail_threshold: float | None
    critical_threshold: float | None
    # Recorded, never restored: restoring a version brings back its definition and leaves
    # the check switched on or off as it is now.
    enabled: bool = True
    changed_by: uuid.UUID | None
    changed_by_name: str | None
    created_at: datetime
    redacted: bool = Field(
        default=False,
        description="True when this snapshot was redacted: `config` then keeps only the tested "
        "`column` (the result's identity), every other value it held is gone from the version "
        "history and the version cannot be restored. The audit events that carried the same "
        "config are scrubbed to the same `column` in the same request; one that no longer "
        "matches its hash is left as it is and logged, never scrubbed.",
    )
    redacted_at: datetime | None = None
    redacted_by_name: str | None = None
    redacted_columns: list[str] = Field(
        default_factory=list,
        description="As on a check: a `config.value_set` withheld because its column is "
        "sensitive now. Restoring the version still restores the real values.",
    )
    redaction_reasons: dict[str, RedactionReason] = Field(default_factory=dict)


def _version_reads(
    db: Session, suite_id: uuid.UUID, versions: Sequence[Any]
) -> list[CheckVersionRead]:
    masker = ValueSetMasker(db)
    out = []
    for version in versions:
        read = CheckVersionRead.model_validate(version)
        masked = masker.mask(suite_id, read.config, expectation_type=read.expectation_type)
        out.append(
            read.model_copy(
                update={
                    "config": masked.config,
                    "redacted_columns": masked.redacted_columns,
                    "redaction_reasons": masked.redaction_reasons,
                }
            )
        )
    return out


@router.delete(
    "/suites/{suite_id}/checks/{check_id}/versions/{version_no}",
    response_model=CheckVersionRead,
    summary="Redact one version's config (empty it, keep the row)",
)
def redact_check_version(
    suite_id: uuid.UUID,
    check_id: uuid.UUID,
    version_no: int,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[Session, Depends(get_db)],
) -> CheckVersionRead:
    """For a literal pasted into custom SQL or a config field by mistake and since edited out:
    the snapshot's `config` is emptied except its tested `column`, and the row stamped with who
    redacted it and when; the row and the rest of the history stay, and the version can no longer
    be restored. The newest version is refused (409) — it is the check's current state.
    Redacting an already-redacted version returns it unchanged (200). Destroying history is gated
    above editing it: the suite's owner or admin (a workspace admin qualifies). Audited with the
    version number only.
    """
    require_permission(db, suite_id, current_user.id, minimum="admin")
    version = svc.redact_check_version(db, suite_id, check_id, version_no, actor_id=current_user.id)
    return _version_reads(db, suite_id, [version])[0]


@router.get(
    "/suites/{suite_id}/checks/{check_id}/versions",
    response_model=list[CheckVersionRead],
    summary="List a check's version history (newest first)",
)
def list_check_versions(
    suite_id: uuid.UUID,
    check_id: uuid.UUID,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[Session, Depends(get_db)],
) -> list[CheckVersionRead]:
    require_permission(db, suite_id, current_user.id, minimum="view")
    return _version_reads(db, suite_id, svc.list_check_versions(db, suite_id, check_id))


@router.post(
    "/suites/{suite_id}/checks/{check_id}/versions/{version_no}/restore",
    response_model=CheckRead,
    summary="Restore a check to a previous version (#283)",
)
def restore_check_version(
    suite_id: uuid.UUID,
    check_id: uuid.UUID,
    version_no: int,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[Session, Depends(get_db)],
) -> CheckRead:
    """Edit-gated exactly like `update_check`, because that's what this does under the hood — re-
    applies the chosen version's snapshot through the same validated PATCH path and records the
    result as a new version.
    """
    require_permission(db, suite_id, current_user.id, minimum="edit")
    check = svc.restore_check_version(db, suite_id, check_id, version_no, actor_id=current_user.id)
    return _read(db, check)


# ───────────────────────── result history (trend, ADR 0022) ─────────


class SeasonalPointRead(ApiModel):
    """An anomaly result scored with a seasonal comparison (ADR 0048): a per-period result
    (`period_start` set) or a whole-table `row_count` / `freshness_age_hours` result with
    `yearly` on (`day` set). `mean` and `stddev` are the centre and spread the run was scored
    against; `expected` is the level times the seasonal index where the yearly comparison
    applied (otherwise `yearly_reason` says why not). With yearly the centre is the expected
    value shifted by how far earlier periods ran from what was expected of them, so the two
    can differ; on a whole-table result the level is the mean of its recent runs, each
    divided by its own day's index, so `mean` is `expected`."""

    period_start: date | None
    #: The calendar day, in the check's `timezone`, a whole-table yearly result was judged on;
    #: null on a per-period result. Many runs share one day.
    day: date | None = None
    #: The value the run measured (the period's value on a per-period check).
    value: float | None = None
    mean: float | None
    stddev: float | None
    yearly_applied: bool | None
    yearly_reason: str | None
    expected: float | None
    #: The declared calendar entry the period fell inside.
    declared_name: str | None
    #: False when a first-year declared period withheld the band.
    banded: bool
    #: Whether the attached calendar changed the verdict; null with no calendar attached.
    verdict_changed: bool | None


class CheckResultPointRead(ApiModel):
    """One past result for a check — the per-check trend datum (metric over time)."""

    model_config = ConfigDict(from_attributes=True)

    run_id: uuid.UUID
    status: str
    metric_value: float | None
    metric_value_redaction: run_service.RedactionReason | None = Field(
        default=None,
        description=(
            "Non-null when `metric_value` was withheld (sent as null): an `aggregate` min/max "
            "measures one literal cell of a sensitive column. Names the rung that masked it, in "
            "the `redaction_reasons` vocabulary of `GET /runs/{id}`."
        ),
    )
    created_at: datetime
    seasonal: SeasonalPointRead | None = None


@router.get(
    "/suites/{suite_id}/checks/{check_id}/history",
    response_model=list[CheckResultPointRead],
    summary="A check's recent result history (chronological) for the trend chart",
)
def list_check_result_history(
    suite_id: uuid.UUID,
    check_id: uuid.UUID,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[Session, Depends(get_db)],
    limit: Annotated[int, Query(ge=1, le=180)] = 30,
) -> list[CheckResultPointRead]:
    require_permission(db, suite_id, current_user.id, minimum="view")
    return [
        CheckResultPointRead.model_validate(p)
        for p in svc.list_check_result_history(db, suite_id, check_id, limit=limit)
    ]


# ───────────────────── baseline read (metric trend overlay, #594) ───


class CheckBaselineRead(ApiModel):
    """A stateful monitor's stored baseline — `schema_drift`'s column snapshot or `anomaly`'s
    observation window (`monitor_baselines.baseline`, kind-shaped JSONB; see
    `backend/app/services/anomaly.py` for the payload's documented shape). Returned generically:
    this endpoint doesn't interpret `baseline`, the frontend trend chart does, keyed on `kind`.
    """

    model_config = ConfigDict(from_attributes=True)

    kind: str
    baseline: dict[str, Any]
    captured_at: datetime


@router.get(
    "/suites/{suite_id}/checks/{check_id}/baseline",
    response_model=CheckBaselineRead | None,
    summary="A stateful monitor check's current stored baseline, or null if absent",
)
def get_check_baseline(
    suite_id: uuid.UUID,
    check_id: uuid.UUID,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[Session, Depends(get_db)],
) -> CheckBaselineRead | None:
    """Null (not 404) when the check has no baseline yet — a fresh check, a
    non-stateful kind, or one just re-baselined (#592) via delete-then-recapture
    are all "nothing to overlay" for the trend chart (#594), not an error state.
    404 still applies for a missing/cross-suite check (`svc.get_check_baseline`).
    """
    require_permission(db, suite_id, current_user.id, minimum="view")
    point = svc.get_check_baseline(db, suite_id, check_id)
    return CheckBaselineRead.model_validate(point) if point is not None else None


# ───────────── detected seasonal periods (ADR 0048 decision 5) ─────


class DetectedOccurrenceRead(ApiModel):
    year: int
    start: date
    #: Inclusive; a weekly check's occurrence ends on a Sunday.
    end: date
    #: The highest value-to-level ratio among its periods.
    peak_ratio: float
    periods: int
    #: Periods in it whose point was seeded from the table rather than seen by a run.
    backfilled_periods: int


class DetectedRangeRead(ApiModel):
    start_month: int
    start_day: int
    end_month: int
    end_day: int


class DeclaredRefRead(ApiModel):
    id: uuid.UUID
    name: str


class DetectedPeriodRead(ApiModel):
    #: `recurring` (the same time in two or more years) or `seen_once`.
    kind: Literal["recurring", "seen_once"]
    #: The most recent season (every run in it: a sale split by an ordinary day is one).
    start: date
    end: date
    peak_ratio: float
    years_seen: int
    #: The month/day span every occurrence covers, for a recurring period; what promoting
    #: it would put on the calendar.
    range: DetectedRangeRead | None
    occurrences: list[DetectedOccurrenceRead]
    #: Declared calendar entries attached to the check that overlap it.
    declared: list[DeclaredRefRead]


class DetectionThresholdsRead(ApiModel):
    ratio: float
    min_consecutive: int
    same_time_days: int
    #: How the level is taken, as scoring takes it: `median` with `yearly`, `mean` without.
    level: Literal["median", "mean"] | None


class DetectionHistoryRead(ApiModel):
    unit: str | None
    points: int
    backfilled: int
    #: Periods with enough history before them to have a level.
    evaluated: int
    first: date | None
    last: date | None
    years: float


class DetectedSeasonalPeriodsRead(ApiModel):
    """Periods the check's own history shows running at or above `thresholds.ratio` times
    the level of the periods its scoring uses (`thresholds.level`). Computed on request and
    stored nowhere: a detected period changes no verdict until an admin promotes it to the
    calendar and it is attached.
    The history is a per-period check's stored periods or, for a `row_count` /
    `freshness_age_hours` check with `yearly` on, its one-a-day series (`history.unit` `day`,
    each day the median of its runs, dated in the check's `timezone`; the day in progress is
    not read, and `backfilled` is always 0 because those days cannot be seeded).
    `reason` is set when there was nothing to look at (`not_a_per_period_metric`,
    `yearly_off` for a whole-table check without `yearly` (its daily series is not read while
    `yearly` is off, though days from an earlier spell may be stored), `invalid_config`,
    `no_history` (no stored point could be read),
    `insufficient_history`); an empty `periods` with no reason means the history was read and
    nothing qualified."""

    reason: str | None
    periods: list[DetectedPeriodRead]
    thresholds: DetectionThresholdsRead
    history: DetectionHistoryRead


@router.get(
    "/suites/{suite_id}/checks/{check_id}/seasonal-periods/detected",
    response_model=DetectedSeasonalPeriodsRead,
    summary="Seasonal periods detected in an anomaly check's per-period or daily history",
)
def get_detected_seasonal_periods(
    suite_id: uuid.UUID,
    check_id: uuid.UUID,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[Session, Depends(get_db)],
) -> DetectedSeasonalPeriodsRead:
    require_permission(db, suite_id, current_user.id, minimum="view")
    check = svc.get_check(db, suite_id, check_id)
    return DetectedSeasonalPeriodsRead.model_validate(
        seasonal_detection_service.detected_periods(db, check).as_dict()
    )


# ───────────────────────── dry-run (preview, no persistence) ────────


class CheckDryRunRequest(ApiRequestModel):
    kind: str = "expectation"
    expectation_type: str = Field(min_length=1, max_length=128)
    config: dict[str, Any] = Field(default_factory=dict)
    warn_threshold: Decimal | None = None
    fail_threshold: Decimal | None = None
    critical_threshold: Decimal | None = None
    # Evaluating engine (ADR 0036); default 'gx'. #1530: a dmf preview must route through the
    # connection's native runner, not the GX one.
    engine: str = Field(default="gx", min_length=1, max_length=32)
    # The target comes from the suite's own run target (#215/#532) — resolved server-side exactly
    # like a persisted run.


class CheckDryRunResult(ApiModel):
    # pass | warn | fail | critical (ADR 0005), plus the two OPERATIONAL statuses: `error` (the
    # check could not be evaluated, #122) and `skip` (its precondition was not met, #593).
    status: str
    metric_value: float | None
    #: Non-null when `metric_value` was withheld with `observed_value` (as on `GET /runs/{id}`).
    metric_value_redaction: run_service.RedactionReason | None = None
    observed_value: dict[str, Any] | None
    expected_value: dict[str, Any] | None


@router.post(
    "/suites/{suite_id}/checks/dryrun",
    response_model=CheckDryRunResult,
    summary="Dry-run a check against live data (no persistence)",
)
def dry_run_check(
    suite_id: uuid.UUID,
    payload: CheckDryRunRequest,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[Session, Depends(get_db)],
    secret_store: Annotated[SecretStore, Depends(get_secret_store)],
) -> CheckDryRunResult:
    # sync def → threadpool; the datasource connect + GX run are blocking.
    suite = require_permission(db, suite_id, current_user.id, minimum="edit")
    import_guard.refuse_imported_suite(suite, action="dry-run a check")
    connection = db.get(Connection, suite.connection_id)
    assert connection is not None
    outcome = dryrun.dry_run_check(
        connection,
        session=db,
        kind=payload.kind,
        expectation_type=payload.expectation_type,
        config=payload.config,
        warn_threshold=payload.warn_threshold,
        fail_threshold=payload.fail_threshold,
        critical_threshold=payload.critical_threshold,
        target=suite.target,
        secret_store=secret_store,
        engine=payload.engine,
    )
    # Live probe: real values, nothing persisted — so both the redaction ladder and the G1 access
    # audit, which hang off a Result row, missed this route entirely (#1419 / #1479).
    policy = suite.column_policy
    masked = live_probe.values_are_masked(policy, destination=live_probe.Destination.INTERACTIVE)
    tested_column = (payload.config or {}).get("column")
    observed = outcome.observed_value
    metric_redaction: run_service.RedactionReason | None = None
    if masked:
        tags = run_service.asset_column_tags(db, suite)
        observed = live_probe.redact_probe_observed_value(
            observed,
            tested_column=tested_column,
            expectation_type=payload.expectation_type,
            policy=policy,
            tags=tags,
        )
        metric_redaction = run_service.metric_value_redaction(
            outcome.metric_value,
            tested_column=tested_column,
            expectation_type=payload.expectation_type,
            observed=outcome.observed_value,
            expected=outcome.expected_value,
            policy=policy,
            tags=tags,
        )
    live_probe.record_probe_access(
        db,
        action="check.dryrun",
        suite_id=suite.id,
        actor=current_user,
        destination=live_probe.Destination.INTERACTIVE,
        masked=masked,
        columns=[tested_column] if tested_column else None,
        detail={"expectation_type": payload.expectation_type, "kind": payload.kind},
    )
    return CheckDryRunResult(
        status=outcome.status,
        # Explicit Decimal→float: the response model wants clean JSON numbers
        # (pydantic coerced this implicitly; typed now so checkers see it too).
        metric_value=(
            float(outcome.metric_value)
            if outcome.metric_value is not None and metric_redaction is None
            else None
        ),
        metric_value_redaction=metric_redaction,
        observed_value=observed,
        expected_value=outcome.expected_value,
    )
