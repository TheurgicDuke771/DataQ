"""Redaction-safe classification of a run/dry-run failure into a user reason (#605)."""

from __future__ import annotations

from enum import StrEnum

from backend.app.core.errors import SafeMonitorError
from backend.app.core.secrets import (
    ExtraCredentialNotFoundError,
    SecretNotFoundError,
    SecretStoreUnavailableError,
)
from backend.app.datasources.query_timeout import is_query_timeout, query_timeout_message


class FailureCategory(StrEnum):
    CONFIG = "config"
    CONNECTIVITY = "connectivity"
    PERMISSION = "permission"
    UNKNOWN = "unknown"


# Fixed, secret-free messages — the ONLY text that leaves DataQ for a failed run.
_MESSAGES: dict[FailureCategory, str] = {
    FailureCategory.CONFIG: (
        "The connection or run target looks misconfigured — e.g. a missing warehouse "
        "or role, or a table/path that does not exist. Check the connection and the "
        "suite's run target."
    ),
    FailureCategory.CONNECTIVITY: (
        "The datasource could not be reached (network, DNS, TLS, or a timeout). "
        "Check that the datasource is reachable from DataQ."
    ),
    FailureCategory.PERMISSION: (
        "The datasource rejected the credentials, or a required grant/permission is "
        "missing. Re-check the connection's credentials and grants."
    ),
    FailureCategory.UNKNOWN: "The run failed to execute. See the server logs for details.",
}

# Substring markers matched against a lowercased "<ExcType>: <str(exc)>".
_MARKERS: tuple[tuple[FailureCategory, tuple[str, ...]], ...] = (
    (
        FailureCategory.PERMISSION,
        (
            "permission denied",
            "access denied",
            "unauthorized",
            "not authorized",
            "forbidden",
            "authenticat",  # authentication / authenticate / failed to authenticate
            "invalid credential",
            "incorrect username or password",
            # Snowflake programmatic access tokens (394401 and siblings, #2314).
            "programmatic access token",
            "insufficient privile",
            "insufficient permission",
            "grant",
            "login failed",
            # PostgreSQL: the server's host-based auth refused this client/user/database (#1678).
            "pg_hba.conf",
            "http 401",
            "http 403",
            # Trino's client wording for a 401 (#1685).
            "error 401:",
            # AWS SigV4 service APIs (Athena, Glue): a wrong secret access key (#2131).
            "invalidsignatureexception",
        ),
    ),
    (
        FailureCategory.CONNECTIVITY,
        (
            "timed out",
            "timeout",
            "could not connect",
            "connection refused",
            "connection reset",
            "connection aborted",
            "network is unreachable",
            "unreachable",
            "temporary failure in name resolution",
            "name or service not known",
            # libpq's DNS failure, on Linux and macOS respectively (#1678).
            "could not translate host name",
            "nodename nor servname",
            "getaddrinfo",
            "max retries exceeded",
            "failed to establish a new connection",
            "ssl",
            # python-tds's hostname check (ADR 0044) — a TLS refusal, reported without "ssl".
            "certificate does not match host name",
            # Upstream-down HTTP statuses (#1285).
            "bad gateway",
            "service unavailable",
            "gateway timeout",
            "no healthy upstream",
        ),
    ),
    (
        FailureCategory.CONFIG,
        (
            "does not exist",
            "doesn't exist",
            "no such",
            "not found",
            "cannot be found",
            "no active warehouse",
            "unknown database",
            "unknown schema",
            "unknown table",
            "invalid identifier",
            # SQL Server's Msg 208 — a table, view or schema that does not exist.
            "invalid object name",
            "missing",
            "keyerror",
        ),
    ),
)


def _caused_by(exc: BaseException, kind: type[BaseException]) -> bool:
    link: BaseException | None = exc
    visited: set[int] = set()
    while link is not None and id(link) not in visited:
        if isinstance(link, kind):
            return True
        visited.add(id(link))
        link = link.__cause__ or link.__context__
    return False


def is_missing_credential(exc: BaseException) -> bool:
    """Whether a `SecretNotFoundError` is the exception or what caused it (#3098). By TYPE: its
    message names the secret path and matches no marker."""
    return _caused_by(exc, SecretNotFoundError)


def missing_credential_message(exc: BaseException, *, whose: str = "This connection") -> str:
    """The fixed reason for a credential the store no longer holds, and how to re-enter it."""
    gone = (
        "is missing from the secret store: it was deleted or renamed there, or the store was "
        "restored from an older backup."
    )
    if _caused_by(exc, ExtraCredentialNotFoundError):
        return (
            f"{whose}'s second credential (an Iceberg catalog password, for example) {gone} An "
            "admin can re-enter it by editing the connection."
        )
    return f"{whose}'s credential {gone} An admin can re-enter it with Re-authenticate."


#: The reason for the connection's own, main credential.
MISSING_CREDENTIAL_MESSAGE = missing_credential_message(SecretNotFoundError())


def classify_failure_category(exc: BaseException) -> FailureCategory:
    """Best-effort category for a run/dry-run failure. Never raises."""
    haystack = f"{type(exc).__name__}: {exc}".lower()
    for category, markers in _MARKERS:
        if any(marker in haystack for marker in markers):
            return category
    return FailureCategory.UNKNOWN


def classify_failure_reason(exc: BaseException, *, unknown: str | None = None) -> str:
    """The fixed, secret-free user-facing reason for a failed run/dry-run (#605). ``unknown``
    replaces the run-worded fallback for a caller that is not a run (a catalog browse)."""
    if is_query_timeout(exc):  # before the markers, whose "timeout" would call it connectivity
        return query_timeout_message()
    if is_missing_credential(exc):
        return missing_credential_message(exc)
    category = classify_failure_category(exc)
    if category is FailureCategory.UNKNOWN and unknown is not None:
        return unknown
    return _MESSAGES[category]


def safe_failure_reason(exc: BaseException) -> str:
    """The user-facing reason: verbatim when SAFE-marked, classified otherwise."""
    if is_query_timeout(exc):
        return query_timeout_message()
    if isinstance(exc, SafeMonitorError) and str(exc):
        return str(exc)
    return classify_failure_reason(exc)


# ── Orchestration-poll classification (#1285) ──────────────────────────────── Same shape as the
# inventory-sync case below.
_ORCHESTRATION_MESSAGES: dict[FailureCategory, str] = {
    FailureCategory.CONFIG: (
        "DataQ could not get what it asked for from this orchestration provider — the "
        "pipeline/DAG, or the artifact it publishes, may no longer exist, or the "
        "connection may point somewhere that no longer holds it. Check the connection's "
        "settings and the pipeline/DAG id on its trigger bindings."
    ),
    FailureCategory.CONNECTIVITY: (
        "The orchestration provider could not be reached (network, DNS, TLS, a timeout, "
        "or the host or storage it lives on is down). Check that it is running and "
        "reachable from DataQ."
    ),
    FailureCategory.PERMISSION: (
        "The orchestration provider rejected the credentials, or the identity is missing a "
        "permission it needs to read runs. Re-check the connection's credentials and its "
        "access to the pipelines/DAGs."
    ),
    FailureCategory.UNKNOWN: (
        "Polling this orchestration connection failed for a reason DataQ could not "
        "classify. Re-test the connection, and check the worker logs for the underlying "
        "error."
    ),
}


def classify_orchestration_poll_reason(exc: BaseException) -> str:
    """The fixed, secret-free reason an orchestration poll failed (#1285)."""
    if is_missing_credential(exc):
        return missing_credential_message(exc)
    return _ORCHESTRATION_MESSAGES[classify_failure_category(exc)]


# ── Inventory-sync grant classification (#1104) ──────────────────────────────
# `sync_connection_inventory` always reads one FIXED.
_INVENTORY_SCHEMA_BY_TYPE: dict[str, str] = {
    "unity_catalog": "`system.information_schema`",
    "snowflake": "INFORMATION_SCHEMA in the connection's database",
}

# The generic messages are written for a RUN, and an inventory sync has neither a run nor a run
# target.
_INVENTORY_MESSAGES: dict[FailureCategory, str] = {
    FailureCategory.CONFIG: (
        "The inventory-sync query could not resolve what it was asked to read — e.g. a "
        "missing warehouse or role, or a database/catalog that no longer exists. Check "
        "the connection's settings."
    ),
    FailureCategory.UNKNOWN: (
        "The inventory sync failed for a reason DataQ could not classify. The rest of the "
        "connection may still be healthy — re-test it, and check the worker logs for the "
        "underlying error."
    ),
}


def classify_inventory_sync_error(
    exc: BaseException, connection_type: str, *, during_enumeration: bool
) -> str:
    """The fixed, secret-free reason an inventory-sync attempt failed (#1104)."""
    if is_missing_credential(exc):
        return missing_credential_message(exc)
    category = classify_failure_category(exc)
    if during_enumeration and category is FailureCategory.PERMISSION:
        schema = _INVENTORY_SCHEMA_BY_TYPE.get(connection_type)
        if schema:
            # Phase narrows this to "the warehouse rejected OUR query", which is as far as the
            # evidence goes: a Snowflake role that lost USAGE on its warehouse is rejected here too.
            return (
                f"The inventory-sync query against {schema} was rejected — most likely a "
                "missing SELECT grant there, or a role/warehouse privilege the query "
                "needs. Grant SELECT (or ask your workspace admin to) and it will resolve "
                "automatically on the next sync; if the grants are already in place, "
                "re-check the connection's role and credentials."
            )
    return _INVENTORY_MESSAGES.get(category) or classify_failure_reason(exc)


# ── Broker (Redis) classification (#1885) ──────────────────────────────────── The admin health
# API's queue-depth read: never a fake `0` on a broker it could not reach.
_BROKER_MESSAGES: dict[FailureCategory, str] = {
    FailureCategory.CONNECTIVITY: (
        "The message broker (Redis) could not be reached (network, DNS, TLS, or a "
        "timeout). Check that it is running and reachable from the API."
    ),
    FailureCategory.PERMISSION: "The message broker (Redis) rejected the credentials.",
    FailureCategory.CONFIG: "The message broker (Redis) looks misconfigured.",
    FailureCategory.UNKNOWN: (
        "Queue depth could not be read for a reason DataQ could not classify. Check the "
        "server logs for the underlying error."
    ),
}


def classify_broker_reason(exc: BaseException) -> str:
    """The fixed, secret-free reason the broker (Redis) could not be reached (#1885)."""
    return _BROKER_MESSAGES[classify_failure_category(exc)]


# ── Secret-store classification (#1886) ─────────────────────────────────────── The orphan-secret
# sweep report: an outage must never read as "0 orphans found" (ADR 0039 rule).
_SECRET_STORE_MESSAGES: dict[FailureCategory, str] = {
    FailureCategory.CONNECTIVITY: (
        "The secret store could not be reached, or is sealed / in standby (network, "
        "DNS, TLS, a timeout — or, for OpenBao/Vault, the vault is sealed or the "
        "configured address points at a standby node). Unseal it or point the "
        "configured address at the active node, then re-run the sweep."
    ),
    FailureCategory.PERMISSION: (
        "The secret store rejected the credentials, or the identity is missing a "
        "permission it needs to list secrets."
    ),
    FailureCategory.CONFIG: "The secret store looks misconfigured.",
    FailureCategory.UNKNOWN: (
        "The orphan-secret sweep failed for a reason DataQ could not classify. Check "
        "the worker logs for the underlying error."
    ),
}


def classify_secret_store_reason(exc: BaseException) -> str:
    """Secret-free reason the sweep could not reach the store; the exception TYPE is the
    classification (a sealed OpenBao 503 matches no marker)."""
    if isinstance(exc, SecretStoreUnavailableError):
        return _SECRET_STORE_MESSAGES[FailureCategory.CONNECTIVITY]
    return _SECRET_STORE_MESSAGES[classify_failure_category(exc)]


# ── Datasource credential-health classification (#1697) ──────────────────────
#
# Deliberately NARROWER than `FailureCategory.PERMISSION`, which also covers a missing
# SELECT grant. A missing grant is a fact about an authorization policy; only a rejected
# CREDENTIAL is a fact about the credential's health, and #1697's signal is the latter.
# Markers are the driver-emitted vocabulary for "who you are was rejected".
_AUTH_MARKERS: tuple[str, ...] = (
    # Snowflake 390100-family: bad password / expired token. Not the bare 250001 prefix,
    # which also covers a wrong account locator.
    "390100",
    "390114",
    "390195",
    "incorrect username or password",
    "authentication token has expired",
    # Snowflake programmatic access tokens: 394401 "…is expired" and its "…is invalid" sibling.
    # The whole phrase, not the code alone, so another 394xxx cannot read as a dead credential.
    "programmatic access token is expired",
    "programmatic access token is invalid",
    "jwt token is invalid",
    "invalid oauth access token",
    # Databricks / Unity Catalog: an invalid or revoked PAT.
    "invalid access token",
    "pat is invalid",
    # PostgreSQL SQLSTATE 28P01 — a wrong or changed password (#1678). Not 28000 (a pg_hba
    # refusal), which is a server policy about this client, not the credential's health.
    "password authentication failed",
    # MySQL / MariaDB error 1045 — the login itself was refused. Keyed on the "(using password:"
    # tail that only 1045 carries: 1044 ("… to database 'x'") is a missing grant, not a dead
    # credential.
    "(using password:",
    # SQL Server error 18456 — the login itself was refused (#1679). The server sends 18456
    # after a 4060 too, and the drivers join the two messages, so `_AUTH_VETOES` keeps a
    # missing database grant from reading as a dead credential.
    "login failed for user",
    # Azure ADLS Gen2 / Blob.
    "authenticationfailed",
    "server failed to authenticate the request",
    "signature did not match",
    "invalid_client",
    # Entra ID service principal (ADLS, SQL Server): wrong / expired client secret.
    "aadsts7000215",
    "aadsts7000222",
    # AWS S3 (and S3-compatible stores, which reuse the same error codes).
    "invalidaccesskeyid",
    "signaturedoesnotmatch",
    "expiredtoken",
    "tokenrefreshrequired",
    "unrecognizedclientexception",
    # Google Cloud Storage: a revoked / malformed service-account key fails the token exchange
    # (`RefreshError: invalid_grant`), a bad bearer the request itself (#1683).
    "invalid_grant",
    "invalid jwt signature",
    "invalid credentials",
    # AWS SigV4 service APIs (Athena, Glue) — S3 says "SignatureDoesNotMatch" instead (#2131).
    "invalidsignatureexception",
    # Trino: the client raises `HttpError("error 401: …")` for any rejected credential —
    # a wrong password, an expired or badly-signed JWT (#1685).
    "error 401:",
    # Generic HTTP shape — Iceberg REST catalogs, Databricks SQL, any HTTP driver.
    "http 401",
    "401 unauthorized",
    "invalid credential",
    "credentials could not be resolved",
)

# Text that says the credential WORKED even though an auth marker is also present: SQL Server
# error 4060 ("Cannot open database … requested by the login") — the login is valid, the
# database is missing or not granted — arrives joined with an 18456 "Login failed for user".
_AUTH_VETOES: tuple[str, ...] = ("requested by the login",)

#: The one fixed, secret-free reason a credential-health failure is recorded with.
AUTH_FAILURE_REASON = (
    "The datasource rejected this connection's credential. It has most likely expired "
    "or been revoked — rotate it via the connection's Re-authenticate action."
)


#: How far to walk `__cause__`/`__context__`. Bounded so a self-referential chain cannot spin.
_CAUSE_CHAIN_DEPTH = 5


def is_auth_failure(exc: BaseException) -> bool:
    """Whether ``exc`` is the datasource rejecting the CREDENTIAL itself (#1697).

    A missing grant, a bad table name and an unreachable host are all excluded: none of
    them says anything about whether the stored credential still works.

    Walks the cause chain, because the driver's own message is routinely the *cause* of
    what reaches us — `InventorySyncEnumerationError` and GX/SQLAlchemy wrappers all
    re-raise `from` the original, and matching only the outermost type would see none
    of the vocabulary the datasource actually emitted.
    """
    seen: set[int] = set()
    current: BaseException | None = exc
    for _ in range(_CAUSE_CHAIN_DEPTH):
        if current is None or id(current) in seen:
            break
        seen.add(id(current))
        haystack = f"{type(current).__name__}: {current}".lower()
        if any(veto in haystack for veto in _AUTH_VETOES):
            return False
        if any(marker in haystack for marker in _AUTH_MARKERS):
            return True
        current = current.__cause__ or current.__context__
    return False
