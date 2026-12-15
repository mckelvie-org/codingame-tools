"""OAuth 2.0 Device Authorization Grant (RFC 8628) against the official CodinGame API.

   This module speaks the wire protocol only: it starts a device authorization, polls for the
   resulting token, and reports the documented OAuth errors as exceptions. It does not open a
   browser, and it does not persist anything--see `browser_login.device` for the interactive flow
   and `cg_credentials` for storage.

   The resulting token authenticates `https://www.codingame.com/api/v1/*` as
   `Authorization: Bearer <token>`. It is *not* interchangeable with the `rememberMe`/`cgSession`
   cookies, which authenticate the `/services/` endpoints that most of this client uses.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass, field
from typing import Final

import aiohttp
from json_data_types import JsonDict

from ..common.dataclass_wizard_x import Alias, CatchAll, JSONWizardX
from ..common.logging import logger

__all__ = [
    "API_V1_BASE_URL",
    "DEVICE_AUTHORIZATION_URL",
    "DEVICE_CODE_GRANT_TYPE",
    "TOKEN_URL",
    "DEFAULT_CLIENT_NAME",
    "ALL_SCOPES",
    "CgDeviceAuthorization",
    "CgDeviceToken",
    "CgDeviceFlowError",
    "CgDeviceAuthorizationPending",
    "CgDeviceSlowDown",
    "CgDeviceAccessDenied",
    "CgDeviceCodeExpired",
    "start_device_authorization",
    "request_device_token",
    "poll_for_device_token",
    "describe_scopes",
]

API_V1_BASE_URL: Final[str] = "https://www.codingame.com/api/v1"
"""Base URL of the official CodinGame REST API that device-flow tokens authenticate."""

DEVICE_AUTHORIZATION_URL: Final[str] = f"{API_V1_BASE_URL}/auth/device"
"""Endpoint that issues a device code and the user-facing approval URL."""

TOKEN_URL: Final[str] = f"{API_V1_BASE_URL}/auth/token"
"""Endpoint that exchanges an approved device code for an access token."""

DEVICE_CODE_GRANT_TYPE: Final[str] = "urn:ietf:params:oauth:grant-type:device_code"
"""The RFC 8628 grant type, sent as `grant_type` when polling `TOKEN_URL`."""

DEFAULT_CLIENT_NAME: Final[str] = "codingame-tools (cg)"
"""Name shown to the user on the approval page, identifying who is asking for the token."""

ALL_SCOPES: Final[tuple[str, ...]] = (
    "challenge:read",
    "challenge:play",
    "challenge:submit",
    "contribution:read",
    "contribution:write",
)
"""Every scope the API defines. Requested by default, matching the server's own default."""

DEFAULT_POLL_INTERVAL_SECS: Final[float] = 5.0
"""Fallback poll interval, used only if the server omits `interval` from its response."""


class CgDeviceFlowError(Exception):
    """Raised when the device authorization flow fails."""

    error: str | None
    """The OAuth `error` member, when the failure came from the server as an OAuth error."""

    hint: str | None
    """The API's `hint` member, which says what to do next. Worth showing to the user."""

    def __init__(self, message: str, *, error: str | None = None, hint: str | None = None) -> None:
        super().__init__(message if not hint else f"{message} {hint}")
        self.error = error
        self.hint = hint


class CgDeviceAuthorizationPending(CgDeviceFlowError):
    """The user has not approved (or refused) the request yet. Keep polling."""

    def __init__(self, message: str = "Authorization pending.", *, hint: str | None = None) -> None:
        super().__init__(message, error="authorization_pending", hint=hint)


class CgDeviceSlowDown(CgDeviceFlowError):
    """Polling too fast. `interval` carries the new interval to use from now on."""

    interval: float | None
    """The server's new required poll interval in seconds, if it supplied one."""

    def __init__(self, message: str = "Polling too fast.", *, interval: float | None = None,
                 hint: str | None = None) -> None:
        super().__init__(message, error="slow_down", hint=hint)
        self.interval = interval


class CgDeviceAccessDenied(CgDeviceFlowError):
    """The user refused the request on the approval page. Do not retry."""

    def __init__(self, message: str = "The user refused the authorization request.",
                 *, hint: str | None = None) -> None:
        super().__init__(message, error="access_denied", hint=hint)


class CgDeviceCodeExpired(CgDeviceFlowError):
    """The device code expired, or was already used. A fresh authorization is required."""

    def __init__(self, message: str = "The device code has expired or was already used.",
                 *, error: str | None = None, hint: str | None = None) -> None:
        super().__init__(message, error=error, hint=hint)


@dataclass
class CgDeviceAuthorization(JSONWizardX):
    """The response to `POST /auth/device`: a device code to poll with, and the URL and code to
       show the user.

       Unlike the rest of this client's wire schemas, the OAuth endpoints use snake_case keys
       rather than camelCase, so the multi-word fields need explicit aliases."""

    device_code: str = Alias("device_code")
    """Secret code identifying this authorization request when polling for the token. Never show
       this to the user, and never log it--approval is all that stands between it and a token."""

    user_code: str = Alias("user_code")
    """Short code (e.g. `BCDF-GHJK`) the user checks against what the approval page displays."""

    verification_uri: str = Alias("verification_uri")
    """The approval page, without the code pre-filled."""

    # `extra_data` is deliberately the first field with a default: dataclass_wizard 1.0.0 mis-binds
    # any defaulted field positioned immediately before it to the CatchAll's own value.
    extra_data: CatchAll = field(default_factory=dict)
    """Unrecognized fields, preserved so a server-side addition isn't silently dropped."""

    verification_uri_complete: str | None = Alias("verification_uri_complete", default=None)
    """The approval page with the code pre-filled. This is what to open in a browser."""

    expires_in: float | None = Alias("expires_in", default=None)
    """Seconds until the device code expires (900 at the time of writing)."""

    interval: float | None = None
    """Seconds the client must wait between polls of the token endpoint."""

    @property
    def approval_url(self) -> str:
        """The URL to send the user to: the pre-filled page when the server supplied one, else the
           bare approval page (where the user types `user_code` themselves)."""
        return self.verification_uri_complete or self.verification_uri

    @property
    def poll_interval(self) -> float:
        """The poll interval to start with, falling back to the documented default."""
        return self.interval if self.interval is not None else DEFAULT_POLL_INTERVAL_SECS


@dataclass
class CgDeviceToken(JSONWizardX):
    """A successful response from `POST /auth/token`.

       Like `CgDeviceAuthorization`, this uses the OAuth endpoints' snake_case keys."""

    access_token: str = Alias("access_token")
    """The bearer token (`cgp_` followed by 42 letters and digits). Sensitive: treat it as a
       password. Never print it, never log it, never put it in a URL."""

    # See `CgDeviceAuthorization.extra_data` for why this is the first defaulted field.
    extra_data: CatchAll = field(default_factory=dict)
    """Unrecognized fields, preserved so a server-side addition isn't silently dropped."""

    token_type: str | None = Alias("token_type", default=None)
    """The token type, always `Bearer` at the time of writing."""

    scope: str | None = None
    """Space-separated scopes actually granted, which may be narrower than those requested."""

    expires_in: float | None = Alias("expires_in", default=None)
    """Seconds until the token expires (about 2 years by default)."""

    expires_at: str | None = Alias("expires_at", default=None)
    """ISO-8601 instant at which the token expires."""

    @property
    def scopes(self) -> tuple[str, ...]:
        """The granted scopes, split out of `scope`."""
        return tuple(self.scope.split()) if self.scope else ()


def _normalize_scopes(scopes: str | Iterable[str] | None) -> str | None:
    """Render requested scopes as the space-separated string the API expects, or None to accept
       the server's default (every scope)."""
    if scopes is None:
        return None
    if isinstance(scopes, str):
        scopes = scopes.split()
    joined = " ".join(s.strip() for s in scopes if s.strip())
    return joined or None


async def _read_json(response: aiohttp.ClientResponse) -> JsonDict:
    """Decode a response body as a JSON object, whatever Content-Type it claims.

       The auth endpoints answer `application/json` for OAuth errors and
       `application/problem+json` for API problems, so the type can't be trusted to pick a parser."""
    body = await response.read()
    if not body:
        return {}
    try:
        decoded = json.loads(body)
    except ValueError:
        return {}
    return decoded if isinstance(decoded, dict) else {}


def _oauth_error(response_status: int, payload: JsonDict) -> CgDeviceFlowError:
    """Map an error response from the token endpoint onto the matching exception."""
    error = payload.get("error")
    error = error if isinstance(error, str) else None
    description = payload.get("error_description")
    description = description if isinstance(description, str) else None
    hint = payload.get("hint")
    hint = hint if isinstance(hint, str) else None
    detail = payload.get("detail")
    detail = detail if isinstance(detail, str) else None
    message = description or detail or f"Device token request failed with status {response_status}."

    if error == "authorization_pending":
        return CgDeviceAuthorizationPending(message, hint=hint)
    if error == "slow_down":
        interval = payload.get("interval")
        interval = float(interval) if isinstance(interval, (int, float)) else None
        return CgDeviceSlowDown(message, interval=interval, hint=hint)
    if error == "access_denied":
        return CgDeviceAccessDenied(message, hint=hint)
    if error in ("expired_token", "invalid_grant"):
        return CgDeviceCodeExpired(message, error=error, hint=hint)
    return CgDeviceFlowError(message, error=error, hint=hint)


@contextlib.asynccontextmanager
async def _ensure_session(session: aiohttp.ClientSession | None):  # type: ignore[no-untyped-def]
    """Yield `session`, or a short-lived one owned by this call.

       The auth endpoints need no credentials, so a bare session is fine--and deliberately carries
       no cookies, keeping the device flow independent of any logged-in browser session."""
    if session is not None:
        yield session
        return
    async with aiohttp.ClientSession() as owned:
        yield owned


async def start_device_authorization(
            *,
            client_name: str = DEFAULT_CLIENT_NAME,
            scopes: str | Iterable[str] | None = None,
            session: aiohttp.ClientSession | None = None,
        ) -> CgDeviceAuthorization:
    """Start a device authorization: ask the API for a device code and the URL to send the user to.

    Args:
        client_name: Name shown to the user on the approval page, so they can see who is asking.
        scopes:      Scopes to request, as a string or an iterable. If None, the server's default
                     (every scope) applies. A narrower set yields a less powerful token.
        session:     Optional aiohttp session to use. If None, one is created for this call.

    Returns:
        The `CgDeviceAuthorization` to show the user (`approval_url`, `user_code`) and poll with.

    Raises:
        CgDeviceFlowError: If the request fails or the response is unusable.
    """
    data: dict[str, str] = {"client_name": client_name}
    scope = _normalize_scopes(scopes)
    if scope is not None:
        data["scope"] = scope
    logger.debug(f"Starting CodinGame device authorization as {client_name!r} (scope: {scope or '<server default>'})")
    async with _ensure_session(session) as http:
        try:
            async with http.post(DEVICE_AUTHORIZATION_URL, data=data) as response:
                payload = await _read_json(response)
                if response.status != 200:
                    raise _oauth_error(response.status, payload)
        except CgDeviceFlowError:
            raise
        except aiohttp.ClientError as e:
            raise CgDeviceFlowError(f"Could not reach the CodinGame device authorization endpoint: {e}") from e
    try:
        authorization = CgDeviceAuthorization.from_dict(payload)
    except Exception as e:
        raise CgDeviceFlowError("The device authorization response could not be parsed.") from e
    # The user code is safe to log; the device code is not.
    logger.debug(f"Device authorization started; user code {authorization.user_code}")
    return authorization


async def request_device_token(
            device_code: str,
            *,
            session: aiohttp.ClientSession | None = None,
        ) -> CgDeviceToken:
    """Make a single attempt to exchange an approved device code for an access token.

       This is one poll, not the whole loop--see `poll_for_device_token`.

    Args:
        device_code: The `device_code` from `start_device_authorization`.
        session:     Optional aiohttp session to use. If None, one is created for this call.

    Returns:
        The `CgDeviceToken`, once the user has approved.

    Raises:
        CgDeviceAuthorizationPending: The user has not acted yet. Poll again.
        CgDeviceSlowDown:             Polling too fast; use the exception's `interval`.
        CgDeviceAccessDenied:         The user refused. Stop.
        CgDeviceCodeExpired:          The code expired or was already used. Start over.
        CgDeviceFlowError:            Any other failure.
    """
    data = {"grant_type": DEVICE_CODE_GRANT_TYPE, "device_code": device_code}
    async with _ensure_session(session) as http:
        try:
            async with http.post(TOKEN_URL, data=data) as response:
                payload = await _read_json(response)
                if response.status != 200:
                    raise _oauth_error(response.status, payload)
        except CgDeviceFlowError:
            raise
        except aiohttp.ClientError as e:
            raise CgDeviceFlowError(f"Could not reach the CodinGame token endpoint: {e}") from e
    try:
        token = CgDeviceToken.from_dict(payload)
    except Exception as e:
        raise CgDeviceFlowError("The device token response could not be parsed.") from e
    return token


async def poll_for_device_token(
            authorization: CgDeviceAuthorization,
            *,
            session: aiohttp.ClientSession | None = None,
            timeout: float | None = None,
            should_continue: Callable[[], bool | Awaitable[bool]] | None = None,
        ) -> CgDeviceToken:
    """Poll the token endpoint until the user approves, refuses, or time runs out.

       Honours the server's `interval` and any `slow_down` response, so this never polls faster
       than the API allows.

    Args:
        authorization:   The result of `start_device_authorization`.
        session:         Optional aiohttp session to use. If None, one is created for this call.
        timeout:         Maximum seconds to wait. If None, the authorization's own `expires_in` is
                         used; failing that, the wait is unbounded until the code expires
                         server-side.
        should_continue: Optional predicate consulted before each poll. Returning False aborts with
                         `CgDeviceFlowError`--used to give up when the browser window is closed.

    Returns:
        The `CgDeviceToken` the user approved.

    Raises:
        CgDeviceAccessDenied: The user refused.
        CgDeviceCodeExpired:  The device code expired before approval.
        CgDeviceFlowError:    Timed out, aborted, or any other failure.
    """
    interval = authorization.poll_interval
    if timeout is None:
        timeout = authorization.expires_in
    deadline = None if timeout is None else time.monotonic() + timeout

    async with _ensure_session(session) as http:
        while True:
            if should_continue is not None:
                verdict = should_continue()
                if isinstance(verdict, Awaitable):
                    verdict = await verdict
                if not verdict:
                    raise CgDeviceFlowError("Stopped waiting for approval before the user acted.")
            if deadline is not None and time.monotonic() >= deadline:
                raise CgDeviceFlowError(
                        "Timed out waiting for the user to approve the authorization request."
                    )
            # Wait first: the user cannot possibly have approved in the moment since the
            # authorization was created, and an immediate poll only risks `slow_down`.
            sleep_for = interval
            if deadline is not None:
                sleep_for = min(sleep_for, max(0.0, deadline - time.monotonic()))
            await asyncio.sleep(sleep_for)
            try:
                return await request_device_token(authorization.device_code, session=http)
            except CgDeviceAuthorizationPending:
                continue
            except CgDeviceSlowDown as e:
                if e.interval is not None:
                    interval = e.interval
                else:
                    interval += 5.0
                logger.debug(f"Device token polling slowed to {interval}s at the server's request")
                continue


def describe_scopes(scopes: Sequence[str] | None) -> str:
    """Render a scope list for display, e.g. in `cg whoami`."""
    return " ".join(scopes) if scopes else "<none>"
