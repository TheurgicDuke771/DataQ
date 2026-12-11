import datetime
from http import HTTPStatus
from typing import Any
from uuid import UUID

import httpx

from ... import errors
from ...client import AuthenticatedClient, Client
from ...models.error_response import ErrorResponse
from ...models.run_read import RunRead
from ...types import UNSET, Response, Unset


def _get_kwargs(
    *,
    suite_id: None | Unset | UUID = UNSET,
    status: None | str | Unset = UNSET,
    trigger: None | str | Unset = UNSET,
    created_from: datetime.datetime | None | Unset = UNSET,
    created_until: datetime.datetime | None | Unset = UNSET,
    exclude_run_id: None | Unset | UUID = UNSET,
    limit: int | Unset = 50,
    offset: int | Unset = 0,
    cursor: None | str | Unset = UNSET,
) -> dict[str, Any]:

    params: dict[str, Any] = {}

    json_suite_id: None | str | Unset
    if isinstance(suite_id, Unset):
        json_suite_id = UNSET
    elif isinstance(suite_id, UUID):
        json_suite_id = str(suite_id)
    else:
        json_suite_id = suite_id
    params["suite_id"] = json_suite_id

    json_status: None | str | Unset
    if isinstance(status, Unset):
        json_status = UNSET
    else:
        json_status = status
    params["status"] = json_status

    json_trigger: None | str | Unset
    if isinstance(trigger, Unset):
        json_trigger = UNSET
    else:
        json_trigger = trigger
    params["trigger"] = json_trigger

    json_created_from: None | str | Unset
    if isinstance(created_from, Unset):
        json_created_from = UNSET
    elif isinstance(created_from, datetime.datetime):
        json_created_from = created_from.isoformat()
    else:
        json_created_from = created_from
    params["created_from"] = json_created_from

    json_created_until: None | str | Unset
    if isinstance(created_until, Unset):
        json_created_until = UNSET
    elif isinstance(created_until, datetime.datetime):
        json_created_until = created_until.isoformat()
    else:
        json_created_until = created_until
    params["created_until"] = json_created_until

    json_exclude_run_id: None | str | Unset
    if isinstance(exclude_run_id, Unset):
        json_exclude_run_id = UNSET
    elif isinstance(exclude_run_id, UUID):
        json_exclude_run_id = str(exclude_run_id)
    else:
        json_exclude_run_id = exclude_run_id
    params["exclude_run_id"] = json_exclude_run_id

    params["limit"] = limit

    params["offset"] = offset

    json_cursor: None | str | Unset
    if isinstance(cursor, Unset):
        json_cursor = UNSET
    else:
        json_cursor = cursor
    params["cursor"] = json_cursor

    params = {k: v for k, v in params.items() if v is not UNSET and v is not None}

    _kwargs: dict[str, Any] = {
        "method": "get",
        "url": "/api/v1/runs",
        "params": params,
    }

    return _kwargs


def _parse_response(
    *, client: AuthenticatedClient | Client, response: httpx.Response
) -> ErrorResponse | list[RunRead] | None:
    if response.status_code == 200:
        response_200 = []
        _response_200 = response.json()
        for response_200_item_data in _response_200:
            response_200_item = RunRead.from_dict(response_200_item_data)

            response_200.append(response_200_item)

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
) -> Response[ErrorResponse | list[RunRead]]:
    return Response(
        status_code=HTTPStatus(response.status_code),
        content=response.content,
        headers=response.headers,
        parsed=_parse_response(client=client, response=response),
    )


def sync_detailed(
    *,
    client: AuthenticatedClient | Client,
    suite_id: None | Unset | UUID = UNSET,
    status: None | str | Unset = UNSET,
    trigger: None | str | Unset = UNSET,
    created_from: datetime.datetime | None | Unset = UNSET,
    created_until: datetime.datetime | None | Unset = UNSET,
    exclude_run_id: None | Unset | UUID = UNSET,
    limit: int | Unset = 50,
    offset: int | Unset = 0,
    cursor: None | str | Unset = UNSET,
) -> Response[ErrorResponse | list[RunRead]]:
    """List runs

    Args:
        suite_id (None | Unset | UUID):
        status (None | str | Unset): Filter by run execution status. Closed vocabulary — a value
            outside ['queued', 'running', 'succeeded', 'failed', 'cancelled'] is a 422, never a silent
            empty page.
        trigger (None | str | Unset): Filter by what started the run: the kind prefix of
            `triggered_by` (`manual`, `schedule`, `mcp`, `probe`, `suite`, or a provider such as
            `adf`).
        created_from (datetime.datetime | None | Unset): Runs created at or after this instant
            (inclusive).
        created_until (datetime.datetime | None | Unset): Runs created before this instant
            (exclusive).
        exclude_run_id (None | Unset | UUID): Leave this run out of the page and of the total.
        limit (int | Unset):  Default: 50.
        offset (int | Unset):  Default: 0.
        cursor (None | str | Unset): Start the page after the row this cursor names (the `X-Next-
            Cursor` header of the previous page of the same list). Costs the same at any depth, where
            a large `offset` costs in proportion to it. Opaque; send it instead of `offset`, never
            with it (422). Take `X-Total-Count` from the first page: a cursor page does not carry it.
            A row that commits after the cursor has passed its timestamp can be missed.

    Raises:
        errors.UnexpectedStatus: If the server returns an undocumented status code and Client.raise_on_unexpected_status is True.
        httpx.TimeoutException: If the request takes longer than Client.timeout.

    Returns:
        Response[ErrorResponse | list[RunRead]]
    """

    kwargs = _get_kwargs(
        suite_id=suite_id,
        status=status,
        trigger=trigger,
        created_from=created_from,
        created_until=created_until,
        exclude_run_id=exclude_run_id,
        limit=limit,
        offset=offset,
        cursor=cursor,
    )

    response = client.get_httpx_client().request(
        **kwargs,
    )

    return _build_response(client=client, response=response)


def sync(
    *,
    client: AuthenticatedClient | Client,
    suite_id: None | Unset | UUID = UNSET,
    status: None | str | Unset = UNSET,
    trigger: None | str | Unset = UNSET,
    created_from: datetime.datetime | None | Unset = UNSET,
    created_until: datetime.datetime | None | Unset = UNSET,
    exclude_run_id: None | Unset | UUID = UNSET,
    limit: int | Unset = 50,
    offset: int | Unset = 0,
    cursor: None | str | Unset = UNSET,
) -> ErrorResponse | list[RunRead] | None:
    """List runs

    Args:
        suite_id (None | Unset | UUID):
        status (None | str | Unset): Filter by run execution status. Closed vocabulary — a value
            outside ['queued', 'running', 'succeeded', 'failed', 'cancelled'] is a 422, never a silent
            empty page.
        trigger (None | str | Unset): Filter by what started the run: the kind prefix of
            `triggered_by` (`manual`, `schedule`, `mcp`, `probe`, `suite`, or a provider such as
            `adf`).
        created_from (datetime.datetime | None | Unset): Runs created at or after this instant
            (inclusive).
        created_until (datetime.datetime | None | Unset): Runs created before this instant
            (exclusive).
        exclude_run_id (None | Unset | UUID): Leave this run out of the page and of the total.
        limit (int | Unset):  Default: 50.
        offset (int | Unset):  Default: 0.
        cursor (None | str | Unset): Start the page after the row this cursor names (the `X-Next-
            Cursor` header of the previous page of the same list). Costs the same at any depth, where
            a large `offset` costs in proportion to it. Opaque; send it instead of `offset`, never
            with it (422). Take `X-Total-Count` from the first page: a cursor page does not carry it.
            A row that commits after the cursor has passed its timestamp can be missed.

    Raises:
        errors.UnexpectedStatus: If the server returns an undocumented status code and Client.raise_on_unexpected_status is True.
        httpx.TimeoutException: If the request takes longer than Client.timeout.

    Returns:
        ErrorResponse | list[RunRead]
    """

    return sync_detailed(
        client=client,
        suite_id=suite_id,
        status=status,
        trigger=trigger,
        created_from=created_from,
        created_until=created_until,
        exclude_run_id=exclude_run_id,
        limit=limit,
        offset=offset,
        cursor=cursor,
    ).parsed


async def asyncio_detailed(
    *,
    client: AuthenticatedClient | Client,
    suite_id: None | Unset | UUID = UNSET,
    status: None | str | Unset = UNSET,
    trigger: None | str | Unset = UNSET,
    created_from: datetime.datetime | None | Unset = UNSET,
    created_until: datetime.datetime | None | Unset = UNSET,
    exclude_run_id: None | Unset | UUID = UNSET,
    limit: int | Unset = 50,
    offset: int | Unset = 0,
    cursor: None | str | Unset = UNSET,
) -> Response[ErrorResponse | list[RunRead]]:
    """List runs

    Args:
        suite_id (None | Unset | UUID):
        status (None | str | Unset): Filter by run execution status. Closed vocabulary — a value
            outside ['queued', 'running', 'succeeded', 'failed', 'cancelled'] is a 422, never a silent
            empty page.
        trigger (None | str | Unset): Filter by what started the run: the kind prefix of
            `triggered_by` (`manual`, `schedule`, `mcp`, `probe`, `suite`, or a provider such as
            `adf`).
        created_from (datetime.datetime | None | Unset): Runs created at or after this instant
            (inclusive).
        created_until (datetime.datetime | None | Unset): Runs created before this instant
            (exclusive).
        exclude_run_id (None | Unset | UUID): Leave this run out of the page and of the total.
        limit (int | Unset):  Default: 50.
        offset (int | Unset):  Default: 0.
        cursor (None | str | Unset): Start the page after the row this cursor names (the `X-Next-
            Cursor` header of the previous page of the same list). Costs the same at any depth, where
            a large `offset` costs in proportion to it. Opaque; send it instead of `offset`, never
            with it (422). Take `X-Total-Count` from the first page: a cursor page does not carry it.
            A row that commits after the cursor has passed its timestamp can be missed.

    Raises:
        errors.UnexpectedStatus: If the server returns an undocumented status code and Client.raise_on_unexpected_status is True.
        httpx.TimeoutException: If the request takes longer than Client.timeout.

    Returns:
        Response[ErrorResponse | list[RunRead]]
    """

    kwargs = _get_kwargs(
        suite_id=suite_id,
        status=status,
        trigger=trigger,
        created_from=created_from,
        created_until=created_until,
        exclude_run_id=exclude_run_id,
        limit=limit,
        offset=offset,
        cursor=cursor,
    )

    response = await client.get_async_httpx_client().request(**kwargs)

    return _build_response(client=client, response=response)


async def asyncio(
    *,
    client: AuthenticatedClient | Client,
    suite_id: None | Unset | UUID = UNSET,
    status: None | str | Unset = UNSET,
    trigger: None | str | Unset = UNSET,
    created_from: datetime.datetime | None | Unset = UNSET,
    created_until: datetime.datetime | None | Unset = UNSET,
    exclude_run_id: None | Unset | UUID = UNSET,
    limit: int | Unset = 50,
    offset: int | Unset = 0,
    cursor: None | str | Unset = UNSET,
) -> ErrorResponse | list[RunRead] | None:
    """List runs

    Args:
        suite_id (None | Unset | UUID):
        status (None | str | Unset): Filter by run execution status. Closed vocabulary — a value
            outside ['queued', 'running', 'succeeded', 'failed', 'cancelled'] is a 422, never a silent
            empty page.
        trigger (None | str | Unset): Filter by what started the run: the kind prefix of
            `triggered_by` (`manual`, `schedule`, `mcp`, `probe`, `suite`, or a provider such as
            `adf`).
        created_from (datetime.datetime | None | Unset): Runs created at or after this instant
            (inclusive).
        created_until (datetime.datetime | None | Unset): Runs created before this instant
            (exclusive).
        exclude_run_id (None | Unset | UUID): Leave this run out of the page and of the total.
        limit (int | Unset):  Default: 50.
        offset (int | Unset):  Default: 0.
        cursor (None | str | Unset): Start the page after the row this cursor names (the `X-Next-
            Cursor` header of the previous page of the same list). Costs the same at any depth, where
            a large `offset` costs in proportion to it. Opaque; send it instead of `offset`, never
            with it (422). Take `X-Total-Count` from the first page: a cursor page does not carry it.
            A row that commits after the cursor has passed its timestamp can be missed.

    Raises:
        errors.UnexpectedStatus: If the server returns an undocumented status code and Client.raise_on_unexpected_status is True.
        httpx.TimeoutException: If the request takes longer than Client.timeout.

    Returns:
        ErrorResponse | list[RunRead]
    """

    return (
        await asyncio_detailed(
            client=client,
            suite_id=suite_id,
            status=status,
            trigger=trigger,
            created_from=created_from,
            created_until=created_until,
            exclude_run_id=exclude_run_id,
            limit=limit,
            offset=offset,
            cursor=cursor,
        )
    ).parsed
