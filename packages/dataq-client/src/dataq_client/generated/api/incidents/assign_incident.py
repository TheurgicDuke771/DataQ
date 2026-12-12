from http import HTTPStatus
from typing import Any
from urllib.parse import quote
from uuid import UUID

import httpx

from ... import errors
from ...client import AuthenticatedClient, Client
from ...models.error_response import ErrorResponse
from ...models.incident_assignee_request import IncidentAssigneeRequest
from ...models.incident_detail_read import IncidentDetailRead
from ...types import Response


def _get_kwargs(
    incident_id: UUID,
    *,
    body: IncidentAssigneeRequest,
) -> dict[str, Any]:
    headers: dict[str, Any] = {}

    _kwargs: dict[str, Any] = {
        "method": "patch",
        "url": "/api/v1/incidents/{incident_id}/assignee".format(
            incident_id=quote(str(incident_id), safe=""),
        ),
    }

    _kwargs["json"] = body.to_dict()

    headers["Content-Type"] = "application/json"

    _kwargs["headers"] = headers
    return _kwargs


def _parse_response(
    *, client: AuthenticatedClient | Client, response: httpx.Response
) -> ErrorResponse | IncidentDetailRead | None:
    if response.status_code == 200:
        response_200 = IncidentDetailRead.from_dict(response.json())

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
) -> Response[ErrorResponse | IncidentDetailRead]:
    return Response(
        status_code=HTTPStatus(response.status_code),
        content=response.content,
        headers=response.headers,
        parsed=_parse_response(client=client, response=response),
    )


def sync_detailed(
    incident_id: UUID,
    *,
    client: AuthenticatedClient | Client,
    body: IncidentAssigneeRequest,
) -> Response[ErrorResponse | IncidentDetailRead]:
    """Assign or unassign an incident (requires edit on its suite)

     Sets the assignee to `user_id`, or clears it when `user_id` is null. The caller needs `edit` on the
    incident's suite, and so does the assignee (422 `incident_assignee_cannot_act` otherwise). Self-
    assignment is allowed. A resolved incident keeps who handled it: changing its assignee is a 409.

    Args:
        incident_id (UUID):
        body (IncidentAssigneeRequest): The user to assign, or null to clear the assignment.
            Required, so an empty body is a 422
            rather than a silent unassign.

    Raises:
        errors.UnexpectedStatus: If the server returns an undocumented status code and Client.raise_on_unexpected_status is True.
        httpx.TimeoutException: If the request takes longer than Client.timeout.

    Returns:
        Response[ErrorResponse | IncidentDetailRead]
    """

    kwargs = _get_kwargs(
        incident_id=incident_id,
        body=body,
    )

    response = client.get_httpx_client().request(
        **kwargs,
    )

    return _build_response(client=client, response=response)


def sync(
    incident_id: UUID,
    *,
    client: AuthenticatedClient | Client,
    body: IncidentAssigneeRequest,
) -> ErrorResponse | IncidentDetailRead | None:
    """Assign or unassign an incident (requires edit on its suite)

     Sets the assignee to `user_id`, or clears it when `user_id` is null. The caller needs `edit` on the
    incident's suite, and so does the assignee (422 `incident_assignee_cannot_act` otherwise). Self-
    assignment is allowed. A resolved incident keeps who handled it: changing its assignee is a 409.

    Args:
        incident_id (UUID):
        body (IncidentAssigneeRequest): The user to assign, or null to clear the assignment.
            Required, so an empty body is a 422
            rather than a silent unassign.

    Raises:
        errors.UnexpectedStatus: If the server returns an undocumented status code and Client.raise_on_unexpected_status is True.
        httpx.TimeoutException: If the request takes longer than Client.timeout.

    Returns:
        ErrorResponse | IncidentDetailRead
    """

    return sync_detailed(
        incident_id=incident_id,
        client=client,
        body=body,
    ).parsed


async def asyncio_detailed(
    incident_id: UUID,
    *,
    client: AuthenticatedClient | Client,
    body: IncidentAssigneeRequest,
) -> Response[ErrorResponse | IncidentDetailRead]:
    """Assign or unassign an incident (requires edit on its suite)

     Sets the assignee to `user_id`, or clears it when `user_id` is null. The caller needs `edit` on the
    incident's suite, and so does the assignee (422 `incident_assignee_cannot_act` otherwise). Self-
    assignment is allowed. A resolved incident keeps who handled it: changing its assignee is a 409.

    Args:
        incident_id (UUID):
        body (IncidentAssigneeRequest): The user to assign, or null to clear the assignment.
            Required, so an empty body is a 422
            rather than a silent unassign.

    Raises:
        errors.UnexpectedStatus: If the server returns an undocumented status code and Client.raise_on_unexpected_status is True.
        httpx.TimeoutException: If the request takes longer than Client.timeout.

    Returns:
        Response[ErrorResponse | IncidentDetailRead]
    """

    kwargs = _get_kwargs(
        incident_id=incident_id,
        body=body,
    )

    response = await client.get_async_httpx_client().request(**kwargs)

    return _build_response(client=client, response=response)


async def asyncio(
    incident_id: UUID,
    *,
    client: AuthenticatedClient | Client,
    body: IncidentAssigneeRequest,
) -> ErrorResponse | IncidentDetailRead | None:
    """Assign or unassign an incident (requires edit on its suite)

     Sets the assignee to `user_id`, or clears it when `user_id` is null. The caller needs `edit` on the
    incident's suite, and so does the assignee (422 `incident_assignee_cannot_act` otherwise). Self-
    assignment is allowed. A resolved incident keeps who handled it: changing its assignee is a 409.

    Args:
        incident_id (UUID):
        body (IncidentAssigneeRequest): The user to assign, or null to clear the assignment.
            Required, so an empty body is a 422
            rather than a silent unassign.

    Raises:
        errors.UnexpectedStatus: If the server returns an undocumented status code and Client.raise_on_unexpected_status is True.
        httpx.TimeoutException: If the request takes longer than Client.timeout.

    Returns:
        ErrorResponse | IncidentDetailRead
    """

    return (
        await asyncio_detailed(
            incident_id=incident_id,
            client=client,
            body=body,
        )
    ).parsed
