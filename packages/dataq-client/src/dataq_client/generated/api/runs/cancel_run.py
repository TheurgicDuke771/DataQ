from http import HTTPStatus
from typing import Any
from urllib.parse import quote
from uuid import UUID

import httpx

from ... import errors
from ...client import AuthenticatedClient, Client
from ...models.error_response import ErrorResponse
from ...models.run_read import RunRead
from ...types import Response


def _get_kwargs(
    run_id: UUID,
) -> dict[str, Any]:

    _kwargs: dict[str, Any] = {
        "method": "post",
        "url": "/api/v1/runs/{run_id}/cancel".format(
            run_id=quote(str(run_id), safe=""),
        ),
    }

    return _kwargs


def _parse_response(
    *, client: AuthenticatedClient | Client, response: httpx.Response
) -> ErrorResponse | RunRead | None:
    if response.status_code == 200:
        response_200 = RunRead.from_dict(response.json())

        return response_200

    if response.status_code == 401:
        response_401 = ErrorResponse.from_dict(response.json())

        return response_401

    if response.status_code == 403:
        response_403 = ErrorResponse.from_dict(response.json())

        return response_403

    if response.status_code == 404:
        response_404 = ErrorResponse.from_dict(response.json())

        return response_404

    if response.status_code == 409:
        response_409 = ErrorResponse.from_dict(response.json())

        return response_409

    if response.status_code == 422:
        response_422 = ErrorResponse.from_dict(response.json())

        return response_422

    if response.status_code == 429:
        response_429 = ErrorResponse.from_dict(response.json())

        return response_429

    if client.raise_on_unexpected_status:
        raise errors.UnexpectedStatus(response.status_code, response.content)
    else:
        return None


def _build_response(
    *, client: AuthenticatedClient | Client, response: httpx.Response
) -> Response[ErrorResponse | RunRead]:
    return Response(
        status_code=HTTPStatus(response.status_code),
        content=response.content,
        headers=response.headers,
        parsed=_parse_response(client=client, response=response),
    )


def sync_detailed(
    run_id: UUID,
    *,
    client: AuthenticatedClient | Client,
) -> Response[ErrorResponse | RunRead]:
    """Cancel a queued or running run

     Cancel a non-terminal run. `edit`-gated (same capability as triggering).

    Marks the run `cancelled` at once and revokes its Celery task, which stops a queued run.
    A run already executing is told to stop within about two seconds (the worker polls its
    status). The datasource statement in flight is then cancelled through its driver on
    PostgreSQL, Redshift, MySQL/MariaDB, Trino, Athena and Databricks; on SQL Server the
    driver sends the cancel signal (an engine that ignores it, such as Babelfish, runs the
    statement on). No later statement starts. On Snowflake and BigQuery the statement in
    flight runs to its end or the query limit. A Databricks DQX job is cancelled at its next
    status check (about ten seconds). A file or Iceberg run finishes its batch of expectation
    checks, which are validated together, before it stops. The database may still be working
    for a few seconds after the run reads `cancelled`. An already-finished
    run (succeeded/failed/cancelled) -> 409. Cancel may race a fast run to completion: a 200
    does not mean the run stopped before it finished.

    Args:
        run_id (UUID):

    Raises:
        errors.UnexpectedStatus: If the server returns an undocumented status code and Client.raise_on_unexpected_status is True.
        httpx.TimeoutException: If the request takes longer than Client.timeout.

    Returns:
        Response[ErrorResponse | RunRead]
    """

    kwargs = _get_kwargs(
        run_id=run_id,
    )

    response = client.get_httpx_client().request(
        **kwargs,
    )

    return _build_response(client=client, response=response)


def sync(
    run_id: UUID,
    *,
    client: AuthenticatedClient | Client,
) -> ErrorResponse | RunRead | None:
    """Cancel a queued or running run

     Cancel a non-terminal run. `edit`-gated (same capability as triggering).

    Marks the run `cancelled` at once and revokes its Celery task, which stops a queued run.
    A run already executing is told to stop within about two seconds (the worker polls its
    status). The datasource statement in flight is then cancelled through its driver on
    PostgreSQL, Redshift, MySQL/MariaDB, Trino, Athena and Databricks; on SQL Server the
    driver sends the cancel signal (an engine that ignores it, such as Babelfish, runs the
    statement on). No later statement starts. On Snowflake and BigQuery the statement in
    flight runs to its end or the query limit. A Databricks DQX job is cancelled at its next
    status check (about ten seconds). A file or Iceberg run finishes its batch of expectation
    checks, which are validated together, before it stops. The database may still be working
    for a few seconds after the run reads `cancelled`. An already-finished
    run (succeeded/failed/cancelled) -> 409. Cancel may race a fast run to completion: a 200
    does not mean the run stopped before it finished.

    Args:
        run_id (UUID):

    Raises:
        errors.UnexpectedStatus: If the server returns an undocumented status code and Client.raise_on_unexpected_status is True.
        httpx.TimeoutException: If the request takes longer than Client.timeout.

    Returns:
        ErrorResponse | RunRead
    """

    return sync_detailed(
        run_id=run_id,
        client=client,
    ).parsed


async def asyncio_detailed(
    run_id: UUID,
    *,
    client: AuthenticatedClient | Client,
) -> Response[ErrorResponse | RunRead]:
    """Cancel a queued or running run

     Cancel a non-terminal run. `edit`-gated (same capability as triggering).

    Marks the run `cancelled` at once and revokes its Celery task, which stops a queued run.
    A run already executing is told to stop within about two seconds (the worker polls its
    status). The datasource statement in flight is then cancelled through its driver on
    PostgreSQL, Redshift, MySQL/MariaDB, Trino, Athena and Databricks; on SQL Server the
    driver sends the cancel signal (an engine that ignores it, such as Babelfish, runs the
    statement on). No later statement starts. On Snowflake and BigQuery the statement in
    flight runs to its end or the query limit. A Databricks DQX job is cancelled at its next
    status check (about ten seconds). A file or Iceberg run finishes its batch of expectation
    checks, which are validated together, before it stops. The database may still be working
    for a few seconds after the run reads `cancelled`. An already-finished
    run (succeeded/failed/cancelled) -> 409. Cancel may race a fast run to completion: a 200
    does not mean the run stopped before it finished.

    Args:
        run_id (UUID):

    Raises:
        errors.UnexpectedStatus: If the server returns an undocumented status code and Client.raise_on_unexpected_status is True.
        httpx.TimeoutException: If the request takes longer than Client.timeout.

    Returns:
        Response[ErrorResponse | RunRead]
    """

    kwargs = _get_kwargs(
        run_id=run_id,
    )

    response = await client.get_async_httpx_client().request(**kwargs)

    return _build_response(client=client, response=response)


async def asyncio(
    run_id: UUID,
    *,
    client: AuthenticatedClient | Client,
) -> ErrorResponse | RunRead | None:
    """Cancel a queued or running run

     Cancel a non-terminal run. `edit`-gated (same capability as triggering).

    Marks the run `cancelled` at once and revokes its Celery task, which stops a queued run.
    A run already executing is told to stop within about two seconds (the worker polls its
    status). The datasource statement in flight is then cancelled through its driver on
    PostgreSQL, Redshift, MySQL/MariaDB, Trino, Athena and Databricks; on SQL Server the
    driver sends the cancel signal (an engine that ignores it, such as Babelfish, runs the
    statement on). No later statement starts. On Snowflake and BigQuery the statement in
    flight runs to its end or the query limit. A Databricks DQX job is cancelled at its next
    status check (about ten seconds). A file or Iceberg run finishes its batch of expectation
    checks, which are validated together, before it stops. The database may still be working
    for a few seconds after the run reads `cancelled`. An already-finished
    run (succeeded/failed/cancelled) -> 409. Cancel may race a fast run to completion: a 200
    does not mean the run stopped before it finished.

    Args:
        run_id (UUID):

    Raises:
        errors.UnexpectedStatus: If the server returns an undocumented status code and Client.raise_on_unexpected_status is True.
        httpx.TimeoutException: If the request takes longer than Client.timeout.

    Returns:
        ErrorResponse | RunRead
    """

    return (
        await asyncio_detailed(
            run_id=run_id,
            client=client,
        )
    ).parsed
