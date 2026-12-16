"""
Low-level (JsonData) client for the CodinGame API, plus shared HTTP/servlet primitives
(exceptions, file-transfer result types, default headers).
"""

from __future__ import annotations

import contextlib
import hashlib
import http.cookies
import json
import logging
from copy import deepcopy
from enum import Enum
from pathlib import Path
from types import TracebackType
from typing import Final, NamedTuple, cast
from urllib.parse import urlencode

import aiohttp
from json_data_types import JsonData, JsonDict, JsonList

from ...common.typedefs import Never, Self
from ...config import resolve_config
from ...credentials.cg_credentials import (
    CgCredentials,
    codingamer_id_from_remember_me,
    get_credentials_with_override,
    usable_credentials,
)
from ...settings import CgSettings, resolve_settings
from ...version import __version__
from .api_error import (
    CgApiProblem,
    CgClientErrorResponse,
    CgErrorKind,
    classify_status,
    looks_like_problem,
    looks_like_service_error,
    parse_retry_after,
    status_phrase,
)

__all__ = [
    "compute_content_hash",
    "CgDownloadFileResult",
    "CgUploadFileResult",
    "CgServletError",
    "CgFileUploadError",
    "DEFAULT_HEADERS",
    "MISSING",
    "API_TOKEN_PROBE_PATH",
    "CgApiProblem",
    "CgErrorKind",
    "CgUnauthenticatedError",
    "CgPermissionDeniedError",
    "CgNotFoundError",
    "CgRateLimitedError",
    "CgRequestRejectedError",
    "CgServerError",
    "CgTransportError",
    "CgAuthenticationError",
    "CgClientErrorResponse",
    "CgClientHttpError",
    "CgServletGetBytesResult",
    "CgRawClient",
]

logger = logging.getLogger(__name__)

def compute_content_hash(content: bytes) -> str:
    """Compute the SHA256 hash of the given content and return it as a hex string."""
    sha256 = hashlib.sha256()
    sha256.update(content)
    return sha256.hexdigest()


class CgDownloadFileResult(NamedTuple):
    """The result of a successful file download"""

    id: int
    """The globally unique ID of the file, as provided by the server at upload time."""

    content: bytes
    """The content of the downloaded file."""

    content_type: str
    """The content type of the downloaded file, as provided by the server. Normalized to lowercase."""

    hash: str
    """The SHA256 hash of the downloaded file content, as a hex string.
       This can be used to verify the integrity of the downloaded file or to detect changes in local copies.
    """

    filename: str | None = None
    """The filename of the downloaded file, if provided by the server in the
       Content-Disposition header. Does not include a path. This is typically the
       original filename of the uploaded file."""

    @classmethod
    def create(
                cls,
                id: int,
                content: bytes,
                content_type: str,
                filename: str | Path | None = None,
                hash: str | None = None
            ) -> Self:
        """Create a CgDownloadFileResult instance with the given content, content type, and optional filename."""
        file_tail_name = Path(filename).name if filename is not None else None
        if hash is None:
            hash = compute_content_hash(content)
        return cls(
            id=id,
            content=content,
            content_type=content_type,
            hash=hash,
            filename=file_tail_name,
        )


class CgUploadFileResult(NamedTuple):
    """The well-typed result of a successful file upload--parsed from the raw `fileupload`
       servlet response, e.g. `{"result": [{"fieldName": "file", "name": "cover.png",
       "size": 250401, "id": 163935944975958}]}`."""

    id: int
    """The globally unique ID assigned to the uploaded file. Used to download the file later
       (see `CgDownloadFileResult.id`) or to reference it from other APIs that accept file IDs."""

    name: str
    """The filename as echoed back by the server; normally matches the `filename` provided at
       upload time."""

    size: int
    """The size of the uploaded file content, in bytes."""

    field_name: str
    """The multipart form field name the file was uploaded under. Always "file" in current usage."""

    @classmethod
    def from_dict(cls, d: JsonDict) -> Self:
        """Parse a `CgUploadFileResult` from a successful entry of a raw `fileupload` servlet
           response's `"result"` list. Assumes `d` is already known to be a successful entry
           (not an embedded per-file error--see `CgFileUploadError`); callers must check for that
           themselves before calling this."""
        return cls(
            id=cast(int, d["id"]),
            name=cast(str, d["name"]),
            size=cast(int, d["size"]),
            field_name=cast(str, d["fieldName"]),
        )


class CgServletError(Exception):
    """Base class for an embedded per-entry error returned by a servlet in an otherwise-successful
       (200 OK) response--i.e. an application-level error signaled inside the JSON body rather
       than via HTTP status, so it can't be caught as a `CgClientHttpError`.

       This is *not* a claim that all servlets share one common error response shape--currently
       only `fileupload` is known to work this way (see `CgFileUploadError`)--just the common
       subset of fields (`error_type`, `error_message`, `field_name`) that make sense to factor
       out if/when a second servlet turns out to follow the same pattern.
    """

    error_type: str
    """The server's error type code, e.g. "UNSUPPORT_FILE_ERROR"."""

    error_message: str
    """The server's human-readable error message, e.g. "Unsupported file: Format not supported"."""

    field_name: str
    """The form field name the error applies to, if applicable. Defaults to "" when not
       applicable or not provided by the server."""

    def __init__(self, error_type: str, error_message: str, *, field_name: str = "") -> None:
        self.error_type = error_type
        self.error_message = error_message
        self.field_name = field_name
        super().__init__(self._format_message())

    def _format_message(self) -> str:
        """Build the exception's string message. Subclasses adding fields relevant to the error
           should override this to include them, rather than overriding `__init__` message
           construction directly."""
        return f"{self.error_type}: {self.error_message}"


class CgFileUploadError(CgServletError):
    """Raised when the `fileupload` servlet accepts the HTTP request itself (a 200 OK) but
       rejects the uploaded file's content--e.g. an unsupported format--returning an embedded
       error object in its response instead of a successful upload entry. Confirmed live (2026-07-27):
       uploading a plain-text file returns
       `{"result": [{"error": {"type": "UNSUPPORT_FILE_ERROR", "message": "Unsupported file: "
       "Format not supported"}, "fieldName": "file", "name": "...", "size": ...}]}`."""

    name: str
    """The filename that was rejected, as echoed back by the server."""

    size: int
    """The size of the rejected file content, in bytes."""

    def __init__(
                self,
                error_type: str,
                error_message: str,
                *,
                field_name: str = "",
                name: str,
                size: int,
            ) -> None:
        self.name = name
        self.size = size
        super().__init__(error_type, error_message, field_name=field_name)

    def _format_message(self) -> str:
        return f"{super()._format_message()} (file={self.name!r}, size={self.size})"


DEFAULT_HEADERS: dict[str, str] = {
        "User-Agent": (
            f"codingame-tools/{__version__} (+https://github.com/mckelvie-org/codingame-tools)"
        ),
        "Accept": "application/json, text/plain, */*",
    }

API_TOKEN_PROBE_PATH: Final[str] = "me"
"""Endpoint used to verify a bearer token. Side-effect-free, needs no scope, and identifies the
   token's owner--so it answers for the token itself rather than for what it is allowed to do."""


class _Missing(Enum):
    """Sentinel value for missing parameters."""
    TOKEN = object()

MISSING = _Missing.TOKEN
"""Sentinel value for missing parameters."""

class CgAuthenticationError(Exception):
    """Raised when the client is not authenticated and an operation requires authentication."""

    def __init__(self, message: str | None = None):
        super().__init__(message or "Codingame client is not authenticated. Please login first.")

_MAX_ERROR_DETAIL_CHARS = 600
"""How much of an unrecognized error body to put in the exception message. Enough for CodinGame's
   validation errors, which name the offending field, without pasting a whole HTML error page into a
   traceback."""


def _describe_error_content(content: JsonData | bytes | None) -> str:
    """A one-line rendering of a response body for an error message, or "" if there is nothing
       useful to say.

       Exists because the body is the only thing that distinguishes one 422 from another. CodinGame
       returns a structured `{"code": ...}` object for many failures, and `CgClientErrorResponse`
       handles those--but not all of them, and a bare "422 Unprocessable Entity" with the
       explanation sitting unused in `content` is close to useless to whoever has to act on it."""
    if content is None:
        return ""
    if isinstance(content, (bytes, bytearray, memoryview)):
        text = bytes(content).decode("utf-8", errors="replace")
    elif isinstance(content, str):
        text = content
    else:
        with contextlib.suppress(Exception):
            text = json.dumps(content, separators=(",", ":"))
        if not isinstance(text, str):  # pragma: no cover--json.dumps only fails on exotic input
            text = repr(content)
    text = " ".join(text.split())
    if not text:
        return ""
    if len(text) > _MAX_ERROR_DETAIL_CHARS:
        text = text[:_MAX_ERROR_DETAIL_CHARS] + f"... ({len(text)} chars total)"
    return text


class CgClientHttpError(Exception):
    """Raised for HTTP-level failures making a request to the CodinGame API. Contains the status
       code and content of the response, if available, and--since the client is built on
       aiohttp--the underlying `aiohttp.ClientResponse` too, for debugging purposes.

       This is the base of the whole error taxonomy, and catching it still catches everything.
       What has been added underneath it is *meaning*: `kind` says what sort of failure this is,
       and `CgClientHttpError.from_status` raises the matching subclass, so a caller that cares
       about one kind can name it (`except CgRateLimitedError`) instead of comparing status codes.
       The classification is shared with the browser-login probe, which cannot catch an exception
       at all -- see `codingame_tools.client.common.api_error`.

       Both API surfaces land here. Whichever error body the server used is parsed into whichever
       of `problem` (RFC 9457, from `/api/v1/`) or `api_error_response` (the `/services/` shapes)
       fits, and `hint` and `error_code` read across both so callers need not know which arrived.
    """
    status_code: int
    """The HTTP status code of the response; e.g., 400."""

    kind: CgErrorKind
    """What this failure means. Derived from the status, and `TRANSPORT` when the failure happened
       without a usable response at all (a decode failure, or a body of the wrong shape)."""

    problem: CgApiProblem | None = None
    """The RFC 9457 problem document, when the response body was one. The official REST API at
       `/api/v1/` answers with these; the `/services/` endpoints never do."""

    retry_after: float | None = None
    """Seconds to wait before retrying, from the response's `Retry-After` header. Present in
       practice on 429s; `None` means the server did not say."""

    raw_message: str
    """The unadorned error message provided at construction time. If none was
       provided, this will be the default phrase for the HTTP status code; e.g., "Bad Request".
    """

    content: JsonData | bytes | None
    """The decoded content of the response, if available. If the response was valid JSON, this will be the
       decoded JsonData value (which may be a dict, list, str, int, float, bool, or None). If the response
       could not be decoded as JSON or text, this may be raw bytes. If None, the content was not available.
    """

    api_error_response: CgClientErrorResponse | None = None
    """If the response content was a well-formed JSON error response, this will be a CgClientErrorResponse instance."""

    response: aiohttp.ClientResponse | None
    """The underlying aiohttp response, if one was involved (some errors are raised before any
       response exists)."""

    def __init__(
                self,
                message: str | None = None,
                *,
                response: aiohttp.ClientResponse | None = None,
                content: JsonData | bytes | None | _Missing = MISSING,
                status_code: int | None = None,
            ):
        """Create a CgClientHttpError, providing available context.

        Args:
            message:      Optional error message. If not provided, will use the status code's default phrase
            response:     Optional aiohttp.ClientResponse object. If provided, will be used to determine the status
                          code and content if not provided.
            content:      Optional decoded content of the response. If not provided, will attempt to use already
                          cached content bytes read from the response, if provided. If not provided and no cached content is
                          available, will be None.
            status_code:  Optional status code. If not provided, will attempt to read from the response if provided, or 200 otherwise.
        """
        if status_code is None:
            status_code = response.status if response is not None else 200
        if content is MISSING:
            content = None
            if response is not None:
                with contextlib.suppress(Exception):
                    # This is invasive, but we can't await in a constructor, so we try to read the cached content if available.
                    # it's only used for debugging/descriptive purposes anyway.
                    content = response._body
        if looks_like_problem(content):
            with contextlib.suppress(Exception):
                self.problem = CgApiProblem.from_dict(cast(JsonDict, content))
        elif looks_like_service_error(content):
            with contextlib.suppress(Exception):
                self.api_error_response = CgClientErrorResponse.from_dict(cast(JsonDict, content))
        if response is not None:
            self.retry_after = parse_retry_after(response.headers.get("Retry-After"))
        # A failure with a non-error status reached this constructor some other way--an undecodable
        # body, or a payload of the wrong shape--which is precisely what TRANSPORT describes.
        self.kind = classify_status(status_code) or CgErrorKind.TRANSPORT
        self.status_code = status_code
        self.raw_message = message or status_phrase(status_code)
        self.content = content
        self.response = response
        super().__init__(self._format_message(message, content))

    def _format_message(self, message: str | None, content: JsonData | bytes | None) -> str:
        """Render the exception message from whichever error shape the server used.

           A recognized shape reads better than the raw body, so it replaces it; an unrecognized
           one is still rendered, because the body is the only thing that tells one 422 from
           another and leaving it in `content` for someone to find with a debugger is close to
           useless to whoever has to act on it."""
        if self.problem is not None:
            parts = [f"CodinGame API problem: {self.status_code}"]
            if self.problem.title:
                parts.append(self.problem.title)
            if self.problem.code:
                parts.append(f"({self.problem.code})")
            rendered = " ".join(parts)
            if self.problem.detail:
                rendered = f"{rendered}: {self.problem.detail}"
            if self.problem.hint:
                # The API documents `hint` as the member to follow, so it is the point of the
                # message rather than a footnote.
                rendered = f"{rendered} Hint: {self.problem.hint}"
            return rendered
        if self.api_error_response is not None and self.api_error_response.identifier is not None:
            rendered = (
                    f"CodinGame API Error: {self.status_code} {self.raw_message}: "
                    f"{self.api_error_response.identifier}"
                )
            if self.api_error_response.message is not None:
                rendered = f"{rendered}: {self.api_error_response.message}"
            return rendered
        rendered = f"CodinGame HTTP Error: {self.status_code} {self.raw_message}"
        detail = _describe_error_content(content)
        if detail:
            rendered = f"{rendered}: {detail}"
        return rendered

    @property
    def hint(self) -> str | None:
        """What to do next, when the server said. Only the `/api/v1/` surface provides this, and it
           documents it as the member to follow--so it is worth asking for by name."""
        return None if self.problem is None else self.problem.hint

    @property
    def problem_slug(self) -> str | None:
        """The problem type's last path segment, e.g. `arcade-game` or `insufficient-scope`. None
           unless an RFC 9457 problem document arrived."""
        return None if self.problem is None else self.problem.slug

    @property
    def error_code(self) -> str | None:
        """Whatever the server called this error, across all three body shapes: the problem
           document's `code`, or the `/services/` shapes' `code`/`id`."""
        if self.problem is not None and self.problem.code is not None:
            return self.problem.code
        if self.api_error_response is not None:
            return self.api_error_response.identifier
        return None

    @property
    def is_transient(self) -> bool:
        """True if repeating the identical request could give a different answer. See
           `CgErrorKind.is_transient` for why an authentication failure is excluded."""
        return self.kind.is_transient

    @property
    def is_credential_problem(self) -> bool:
        """True if the credentials are what needs to change before retrying."""
        return self.kind.is_credential_problem

    def __repr__(self) -> str:
        return f"{self.__class__.__name__}({self.status_code}, {self.raw_message!r})"

    @classmethod
    def from_status(
                cls,
                status_code: int,
                *,
                message: str | None = None,
                content: JsonData | bytes | None | _Missing = MISSING,
                response: aiohttp.ClientResponse | None = None,
            ) -> CgClientHttpError:
        """Build the most specific `CgClientHttpError` subclass for `status_code`.

           This is how the client raises: constructing `CgClientHttpError` directly still works and
           still carries `kind`, but only this picks the subclass, so only this lets callers write
           `except CgRateLimitedError`. The mapping is from `CgErrorKind`, not from the status, so
           both API surfaces classify identically and a newly-encountered status is placed by what
           it means rather than needing its own case.

        Args:
            status_code: HTTP status of the response.
            message:     Optional override message; the status phrase is used otherwise.
            content:     Optional decoded response body.
            response:    Optional originating aiohttp response.

        Returns:
            An instance of the subclass matching the status's kind, or of `CgClientHttpError`
            itself if the kind has no dedicated subclass.
        """
        kind = classify_status(status_code) or CgErrorKind.TRANSPORT
        error_class = _ERROR_CLASS_BY_KIND.get(kind, CgClientHttpError)
        return error_class(message, response=response, content=content, status_code=status_code)

    @classmethod
    def normalize(
                cls,
                e: aiohttp.ClientResponseError,
                *,
                content: JsonData | bytes | None | _Missing = MISSING,
                response: aiohttp.ClientResponse | None=None,
            ) -> CgClientHttpError:
        """Normalize an exception raised by aiohttp into a CgClientHttpError, preserving the status code and message.
        Args:
            e:            The original aiohttp.ClientResponseError exception.
            content:      Optional decoded content of the response. If not provided, will attempt to use already
                          cached content bytes read from the response, if provided. If not provided and no cached content is
                          available, will be None.
            response:     Optional aiohttp.ClientResponse object. If provided, will be used to determine the status code
                          and content if not provided.
        """
        return cls.from_status(e.status, message=e.message, content=content, response=response)


# --- the kind-specific subclasses --------------------------------------------------------------
#
# One subclass per `CgErrorKind` that callers have a reason to single out. They add no state: their
# whole purpose is to be nameable in an `except` clause, so that handling "the token expired" or
# "we are being throttled" does not require every caller to re-derive the meaning of a status code.
# Catching `CgClientHttpError` still catches all of them.


class CgUnauthenticatedError(CgClientHttpError):
    """401: the credentials are missing, expired or revoked.

       On `/api/v1/` this is `missing-token` or `invalid-token`, and the token should be discarded
       rather than retried--the problem's `hint` says as much."""


class CgPermissionDeniedError(CgClientHttpError):
    """403: authenticated, but not allowed to do this.

       Worth distinguishing from `CgUnauthenticatedError` because the remedy differs: an
       `insufficient-scope` problem is fixed by obtaining a token with the scope named in its
       `hint`, while `arcade-game` cannot be fixed at all--the official API will not play classic
       puzzles, Clash of Code or Coding Escape, by design. `problem_slug` tells them apart."""


class CgNotFoundError(CgClientHttpError):
    """404 or 410: the thing addressed does not exist.

       Deliberately not an authentication failure. An endpoint that has moved would otherwise look
       exactly like a rejected credential, which is how a probe ends up reporting with confidence
       that the user is not logged in."""


class CgRateLimitedError(CgClientHttpError):
    """429: too many requests. Retryable, but only after waiting--see `retry_after`.

       The official API publishes its limits (120 requests/minute with a token, 60/minute per IP
       without) and returns them in `RateLimit` headers, so this is reachable in normal use rather
       than only under abuse."""


class CgRequestRejectedError(CgClientHttpError):
    """A 4xx that is none of the above: the request was understood and refused. Retrying it
       unchanged cannot help; something about the request has to change."""


class CgServerError(CgClientHttpError):
    """5xx, or 408: the server failed to answer properly, and nothing is known about whether the
       request took effect.

       CodinGame sits behind Cloudflare, so this includes the 52x range: `updateContribution`
       answers 524 (origin timeout) *having applied the update*, which is why the contribution
       service polls rather than assuming failure."""


class CgTransportError(CgClientHttpError):
    """No usable answer arrived: the body could not be decoded, or was not the shape the endpoint
       is defined to return. Raised with whatever status the response carried, which may be 2xx."""


_ERROR_CLASS_BY_KIND: Final[dict[CgErrorKind, type[CgClientHttpError]]] = {
        CgErrorKind.AUTHENTICATION: CgUnauthenticatedError,
        CgErrorKind.PERMISSION: CgPermissionDeniedError,
        CgErrorKind.NOT_FOUND: CgNotFoundError,
        CgErrorKind.RATE_LIMITED: CgRateLimitedError,
        CgErrorKind.REJECTED: CgRequestRejectedError,
        CgErrorKind.SERVER: CgServerError,
        CgErrorKind.TRANSPORT: CgTransportError,
    }
"""Which exception class `CgClientHttpError.from_status` raises for each kind.

   Keyed by kind rather than by status so that the HTTP-status table lives in exactly one place
   (`classify_status`), and adding a status never means touching this."""


class CgServletGetBytesResult(NamedTuple):
    """The result of `CgRawClient.servlet_get_bytes`: a servlet GET response's raw content
       bytes, paired with the `aiohttp.ClientResponse` (for its headers, e.g. Content-Type/
       Content-Disposition). Only `content` and `response.headers`/`.status` remain usable--
       aiohttp releases the underlying connection once the request's `async with` block exits, so
       `response.read()`/`.text()` must not be called again."""

    content: bytes
    response: aiohttp.ClientResponse


class CgRawClient:
    """Low-level (JsonData) client for the CodinGame API, built on aiohttp."""

    CODINGAME_BASE_URL: Final[str] = "https://www.codingame.com"
    """Base URL for the CodinGame website. Used for most API requests, except the "static" endpoint."""

    CODINGAME_SERVLET_URL: Final[str]  = CODINGAME_BASE_URL + "/servlet"
    """Base URL for the CodinGame servlet endpoint. Used for file uploads and downloads."""

    CODINGAME_SERVICES_URL: Final[str] = CODINGAME_BASE_URL + "/services/"
    """Base URL for the CodinGame "services" requests. Used for most API requests."""

    CODINGAME_STATIC_BASE_URL: Final[str] = "https://static.codingame.com"
    """Base URL for the CodinGame static content endpoint. Used for file downloads."""

    CODINGAME_STATIC_SERVLET_URL: Final[str] = CODINGAME_STATIC_BASE_URL + "/servlet"
    """Base URL for the CodinGame static servlet endpoint. Used for file downloads."""

    CODINGAME_API_V1_URL: Final[str] = CODINGAME_BASE_URL + "/api/v1"
    """Base URL for the official CodinGame REST API. Authenticated with a device-flow bearer token
       rather than session cookies, and covering a different set of games than the `/services/`
       endpoints: bot programming, optimization and code golf, plus contributions. It refuses
       arcade games (classic puzzles, Clash of Code, Coding Escape) with 403 `arcade-game`."""

    profile_name: str | None = None
    """The name of the profile to use for persistent credentials. Allows for multiple independent session profiles;
       e.g., if multiple CodinGame accounts are used. If None, defaults to the default profile. May
       be provided at construction or at authenticate() time."""

    credentials: CgCredentials | None = None
    """If the client is logged in, this will hold the credentials used for authentication."""

    saved_credentials: CgCredentials | None = None
    """Known contents of the saved credentials, if any. This is used to determine whether
       the credentials have changed and need to be saved."""

    login_attempted: bool = False
    """Whether a login attempt has been made. If True, further implicit login attempts will not be made."""

    app_name: str | None = None
    """The name of the application using the client. Used to allow different applications to have different
       cached credentials in the same environment. If None, a default application name is used."""

    default_http_headers: dict[str, str]
    """The HTTP headers used for requests."""

    api_token: str | None = None
    """Bearer token for `/api/v1/` requests, if the client has one. Sensitive: never log it."""

    codingamer_id: int | None = None
    """The codingamer ID of the currently logged-in user, if available. This is derived from the first part of the rememberMe cookie."""

    session: aiohttp.ClientSession
    """The aiohttp session used for requests."""

    _trace_configs: list[aiohttp.TraceConfig]

    def __init__(
                self,
                *,
                profile_name: str | None = None,
                default_http_headers: dict[str, str] | None = None,
                trace_configs: list[aiohttp.TraceConfig] | None = None,
                app_name: str | None = None,
                settings: CgSettings | None = None,
            ):
        """Create a CgRawClient.

        Args:
            profile_name: Optional name of the profile to use for persistent credentials. Allows
                          for multiple independent session profiles; e.g., if multiple CodinGame accounts are used.
                          If None, the default profile name is resolved from `settings` (see below).
                          This parameter may be overridden at authenticate() time.
            default_http_headers:
                          Optional default HTTP headers for requests. If None, default headers are used.
            trace_configs: Optional list of aiohttp.TraceConfig for the session. If None, an empty list is used.
            app_name: Optional name of the application using the client. Used to allow different applications to have different
                      cached credentials in the same environment. If None, a default application name is used.
            settings: Optional CgSettings to resolve the default profile name from, used only when
                      `profile_name` is None. If not given (and `profile_name` is also not given),
                      the normal config/settings discovery path is used, best-effort--matching how
                      credential resolution elsewhere in this class never requires setup to exist
                      first: if no config.yaml can be found, a synthetic all-defaults CgConfig is
                      used instead of raising (see `resolve_config(allow_default=True)`), so this
                      never requires `cg config init` to have been run. The `CgConfig` is not a
                      separate parameter since it's already reachable as `settings.config`.
        """
        if profile_name is None:
            if settings is None:
                settings = resolve_settings(resolve_config(allow_default=True))
            profile_name = settings.default_profile
        self.profile_name = profile_name
        self.app_name = app_name
        self.default_http_headers = default_http_headers or DEFAULT_HEADERS
        if trace_configs is None:
            trace_configs = []
        self._trace_configs = list(trace_configs)
        self.session = aiohttp.ClientSession(
            headers=self.default_http_headers,
            trace_configs=self._trace_configs,
        )

    def __enter__(self) -> Never:
        raise NotImplementedError("__enter__ not supported for CgRawClient--use __aenter__ instead.")

    def __exit__(
                self,
                exc_type: type[BaseException] | None,
                exc_val: BaseException | None,
                exc_tb: TracebackType | None
            ) -> Never:
        raise NotImplementedError("__exit__ not supported for CgRawClient--use __aexit__ instead.")

    async def __aenter__(self) -> CgRawClient:
        await self.session.__aenter__()
        return self

    async def __aexit__(
                self,
                exc_type: type[BaseException] | None,
                exc_val: BaseException | None,
                exc_tb: TracebackType | None
            ) -> bool | None:
        # aiohttp.ClientSession.__aexit__ always returns None (never suppresses the exception).
        await self.session.__aexit__(exc_type, exc_val, exc_tb)
        return None

    async def close(self) -> None:
        """Close the client session."""
        await self.session.close()

    def set_cookie(
                self,
                name: str,
                value: str | None = None,
                *,
                domain: str = "www.codingame.com",
            ) -> None:
        """Set a cookie for the client session.

           The cookie will be sent with all requests to the specified domain for the remainder
           of the client session.

           If value is None, the cookie will be deleted.
        """
        if value is None:
            self.session.cookie_jar.clear(predicate=lambda morsel: morsel.key == name and morsel["domain"] == domain)
        else:
            cookie = http.cookies.SimpleCookie()
            cookie[name] = value
            morsel: http.cookies.Morsel[str] = cookie[name]
            morsel["domain"] = domain
            morsel["path"] = "/"
            self.session.cookie_jar.update_cookies(cookie)

    def set_credentials(
                self,
                credentials: CgCredentials | None,
            ) -> CgCredentials:
        """Set the credentials for the client session.

           If credentials are provided, they will be used to authenticate/reauthenticate the client session.
           If not provided, empty credentials are used, effectively logging out the client session.

           Two independent credentials are applied, for the two API surfaces this client talks to:

             - the rememberMe/cgSession cookie pair, applied to the session's cookie jar, which
               authenticates the `/services/` and `/servlet` endpoints. Both cookies are required;
               credentials with only one are treated as having no cookie session at all, because
               enough endpoints require cgSession specifically that a partial session isn't useful.
             - `api_token`, applied as an `Authorization: Bearer` header, which authenticates the
               official REST API at `/api/v1/`.

           Either may be present without the other, and whichever is absent is cleared.

           Persistent credentials are not affected.

           Returns:
                The (deep-copied) credentials that are now cached. If there are no credentials, returns an empty CgCredentials() object.
        """
        credentials = usable_credentials(credentials)

        if credentials.has_cookie_session:
            # The codingamer ID is derived from the first 7 characters of the rememberMe cookie
            remember_me_cookie = credentials.remember_me_cookie
            cg_session_cookie = credentials.cg_session_cookie
            assert remember_me_cookie is not None and cg_session_cookie is not None
            codingamer_id = codingamer_id_from_remember_me(remember_me_cookie)
            if codingamer_id is None:
                raise ValueError("Invalid rememberMe cookie format; cannot derive codingamer ID.")
            self.codingamer_id = codingamer_id
            self.set_cookie("rememberMe", remember_me_cookie)
            self.set_cookie("cgSession", cg_session_cookie)
        else:
            # The codingamer ID can only be derived from the rememberMe cookie: `GET /api/v1/me`
            # reports a nickname and no numeric id, so a token-only session has no id to report.
            self.codingamer_id = None
            self.set_cookie("rememberMe", None)
            self.set_cookie("cgSession", None)

        self.set_api_token(credentials.api_token)

        if credentials.is_empty:
            self.credentials = None
            self.login_attempted = False
        else:
            self.credentials = credentials
            self.login_attempted = True

        return credentials

    def set_api_token(self, api_token: str | None) -> None:
        """Set or clear the bearer token sent to `/api/v1/` endpoints.

           The token is held on the client rather than in the session's default headers, so that it
           is attached only to `/api/v1/` requests--the `/services/` endpoints have no use for it,
           and sending a credential to an endpoint that didn't ask for it is a habit worth avoiding.
        """
        self.api_token = api_token

    def clear_credentials(self) -> None:
        """Clear the credentials for the client session, effectively logging out the client session.

           Persistent credentials are not affected.
        """
        self.set_credentials(None)

    def resolve_credentials(
                self,
                *,
                profile_name: str | _Missing | None = MISSING,
                remember_me_token: str | None = None,
                cg_session_token: str | None = None,
                api_token: str | None = None,
                credentials: CgCredentials | None = None,
                force: bool = False,
            ) -> CgCredentials:
        """Resolve the current credentials for the client, with parameter and environment variable overrides.

        Resolution order:
            1. If force is False and credentials are already cached in the client, use those values.
            2. If non-null `remember_me_token` / `cg_session_token` are provided, use those values.
            3. If `credentials` is provided, use non-null token values from that object.
            4. check the `REMEMBER_ME_TOKEN_ENV_VAR` / `CG_SESSION_TOKEN_ENV_VAR` environment variables for overrides.
            5. If neither is provided and force is False, check the in-process cache for the app's credentials.
            6. If not in the cache, check the per-app private credentials file (which populates the cache on success).
            7. If none of the above are available, return an empty `CgCredentials()`

        The result of this function is not cached in the client; it is up to the caller to call `set_credentials()`
        if they want to cache the result.

        Args:
            profile_name: Optional name of the profile to use for persistent credentials. Allows
                          for multiple independent session profiles; e.g., if multiple CodinGame accounts are used.
                          If not provided or MISSING, defaults to the profile_name provided at client construction time.
                          If None, defaults to the default profile.
            remember_me_token: Optional override for the `rememberMe` cookie value.
            cg_session_token: Optional override for the `cgSession` cookie value.
            api_token: Optional override for the `/api/v1/` bearer token. Resolved on its own axis,
                          independently of the cookies--see `get_credentials_with_override`.
            credentials: Optional `CgCredentials` object to use as the base for resolution.
            force: If True, ignore the in-process cache and reload from the credentials file.

        Returns:
            Resolved `CgCredentials` object, with parameter and environment variable overrides applied.
            If there are no valid credentials, returns an empty `CgCredentials()` object.
        """
        if not force and self.credentials is not None:
            credentials = deepcopy(self.credentials)
        else:
            if profile_name is MISSING:
                profile_name = self.profile_name
            credentials = get_credentials_with_override(
                profile_name=profile_name,
                credentials=credentials,
                remember_me_token=remember_me_token,
                cg_session_token=cg_session_token,
                api_token=api_token,
            )
        return credentials

    def is_logged_in(self) -> bool:
        """Return True if the client holds any usable credentials, False otherwise.

           True for a cookie session, an `/api/v1/` token, or both--see `has_cookie_session` and
           `has_api_token` to ask about one surface specifically."""
        return self.credentials is not None

    def has_cookie_session(self) -> bool:
        """Return True if the client can call the `/services/` and `/servlet` endpoints."""
        return self.credentials is not None and self.credentials.has_cookie_session

    def has_api_token(self) -> bool:
        """Return True if the client can call the `/api/v1/` endpoints."""
        return self.api_token is not None

    async def validate_credentials(self) -> None:
        """Verifies that current client credentials are valid by making a test request to the CodinGame API.
           Raises CgAuthenticationError if the credentials are invalid or if the request fails for any reason.

           The client session must be logged in (i.e., have valid credentials) before calling this method.

           This method can be overridden in subclasses to perform a more specific test request, if desired.

           Uses Notification/findUnreadNotifications as the test request rather than
           CodinGamer/findCodinGamerPublicInformations, since the latter is public and succeeds even
           when unauthenticated--it would not actually detect invalid/expired credentials. findUnreadNotifications
           requires authentication (it returns 422 when called without a valid session), and empirically appears
           to be side-effect-free (repeated calls return identical results, including `seenDate`).
        """
        if not self.has_cookie_session():
            # This probes a `/services/` endpoint, so it validates the cookie session specifically.
            # An API token authenticates a different surface and is not checked here.
            raise CgAuthenticationError("Client session has no cookie session to validate.")
        # Perform a test request to verify credentials
        try:
            codingamer_id = self.codingamer_id
            if codingamer_id is None:
                raise CgAuthenticationError("Client session is not logged in.")
            await self.service_request_to_list("Notification", "findUnreadNotifications", [ codingamer_id ])
        except CgClientHttpError as e:
            raise CgAuthenticationError("Invalid client credentials.") from e

    async def validate_api_token(self) -> JsonDict:
        """Verify the profile's `/api/v1/` bearer token against the server, and return what it says.

           Entirely independent of `validate_credentials`, which probes a `/services/` endpoint and
           so only speaks for the cookie session. The two credentials authenticate different
           surfaces and fail on unrelated schedules -- a token lasts for the lifetime chosen on the
           approval page, up to two years, while a cookie session goes stale on its own -- so neither validates the other, and a
           profile holding one of them must not be reported as having bad credentials of the other
           kind.

           `GET /api/v1/me` is the probe: it identifies the token's owner, is side-effect-free, and
           needs no scope, so it answers for the token itself rather than for what it may do.

        Returns:
            The decoded `/me` document, e.g. `{"nickname": ...}`; `{}` if the server authenticated
            the token but answered with something other than an object.

        Raises:
            CgAuthenticationError: If there is no token, or the server rejected it.
            CgClientHttpError:     If it could not be established either way--the server was
                                   throttling or failing. Deliberately not turned into "invalid":
                                   discarding a good token because the server had a bad minute is
                                   worse than reporting that the check did not complete.
        """
        if not self.has_api_token():
            raise CgAuthenticationError("Client session has no API token to validate.")
        try:
            result = await self.api_request("GET", API_TOKEN_PROBE_PATH)
        except CgUnauthenticatedError as e:
            raise CgAuthenticationError("Invalid CodinGame API token.") from e
        except CgPermissionDeniedError:
            # The token authenticated and was then refused on scope grounds, which still answers
            # the question asked: it is a real token.
            return {}
        return result if isinstance(result, dict) else {}

    async def api_token_is_valid(self) -> bool | None:
        """Whether the profile's API token works: True, False, or None for "could not tell".

           The three-way answer is the point. A caller deciding whether to ask the user for a new
           token must not treat a rate-limited or failing server as proof the token is bad."""
        if not self.has_api_token():
            return False
        try:
            await self.validate_api_token()
        except CgAuthenticationError:
            return False
        except CgClientHttpError as e:
            logger.debug(f"API token validation was inconclusive: {e}")
            return None
        return True

    async def authenticate(
                self,
                *,
                profile_name: str | _Missing | None = MISSING,
                remember_me_token: str | None = None,
                cg_session_token: str | None = None,
                api_token: str | None = None,
                credentials: CgCredentials | None = None,
                force: bool = False,
                require_credentials: bool = False,
                require_api_token: bool = False,
                validate: bool = False
            ) -> None:
        """Authenticate the client session, at one of three independent strictness levels
           (`require_credentials` x `validate`; a fourth level, no authentication at all, is
           available by simply not calling this method--see `service_request`'s `require_login`):

               require_credentials=False, validate=False (the default): best-effort. Resolves
                   credentials and applies them to the session if available, but does not raise
                   if none are available--the session is simply left unauthenticated.
               require_credentials=True,  validate=False: login required. Raises
                   CgAuthenticationError if no credentials are available. Does not check that
                   they are still valid/unexpired.
               require_credentials=True,  validate=True:  validated login required. Raises if no
                   credentials are available, and separately raises if they fail a live
                   validation check against the server (e.g. expired/revoked).

           (`require_credentials=False, validate=True` is also accepted: best-effort resolution,
           and if that happens to find credentials, they are validated too; if it doesn't, this
           is still not an error.)

        Resolution order:
            1. If force is False and credentials are already cached in the client, do nothing.
            2. If non-null `remember_me_token` / `cg_session_token` are provided, use those values.
            3. If `credentials` is provided, use non-null token values from that object.
            4. check the `REMEMBER_ME_TOKEN_ENV_VAR` / `CG_SESSION_TOKEN_ENV_VAR` environment variables for overrides.
            5. If neither is provided and force is False, check the in-process cache for the app's credentials.
            6. If not in the cache, check the per-app private credentials file (which populates the cache on success).
            7. If none of the above are available, return an empty `CgCredentials()`

        Args:
            profile_name: Optional name of the profile to use for persistent credentials. Allows
                          for multiple independent session profiles; e.g., if multiple CodinGame accounts are used.
                          If not provided or MISSING, the profile provided at client construction time is used.
                          If None, defaults to the default profile.
            remember_me_token: Optional override for the `rememberMe` cookie value.
            cg_session_token: Optional override for the `cgSession` cookie value.
            api_token: Optional override for the `/api/v1/` bearer token.
            credentials: Optional `CgCredentials` object to use as the base for resolution.
            force: If True, ignore the client session and in-process cache and reload from the credentials file.
            require_credentials: If True, raise CgAuthenticationError unless a cookie session was
                          resolved, i.e. unless the `/services/` endpoints can be called. If False
                          (the default), silently leave the session unauthenticated.
            require_api_token: If True, raise CgAuthenticationError unless an `/api/v1/` bearer
                          token was resolved. Independent of `require_credentials`: the two name
                          different API surfaces, and a profile may hold either alone.
            validate: If True, verify that the resolved credentials are valid by making a test request.
                          Has no effect if no credentials were resolved and `require_credentials` is False.
        """
        try:
            self.login_attempted = True
            if not force and self.credentials is not None:
                # Already authenticated, but the caller's requirements still have to hold: a
                # cached token-only session does not satisfy `require_credentials`.
                self._require_surfaces(
                        self.credentials,
                        require_credentials=require_credentials,
                        require_api_token=require_api_token,
                    )
                return
            resolved_credentials = self.resolve_credentials(
                profile_name=profile_name,
                remember_me_token=remember_me_token,
                cg_session_token=cg_session_token,
                api_token=api_token,
                credentials=credentials,
                force=force
            )
            if resolved_credentials.is_empty:
                if require_credentials or require_api_token:
                    raise CgAuthenticationError(
                            "No CodinGame credentials are available for this profile."
                        )
                return
            # Applied before the requirement check so that whatever *was* resolved is usable: a
            # profile with only a token still gets its bearer header, even when the caller wanted
            # cookies and is about to be told it can't have them.
            self.set_credentials(resolved_credentials)
            self._require_surfaces(
                    resolved_credentials,
                    require_credentials=require_credentials,
                    require_api_token=require_api_token,
                )
            if validate:
                await self.validate_credentials()
        except Exception:
            self.clear_credentials()
            raise

    @staticmethod
    def _require_surfaces(
                credentials: CgCredentials,
                *,
                require_credentials: bool,
                require_api_token: bool,
            ) -> None:
        """Raise CgAuthenticationError if `credentials` lacks a required API surface's credential."""
        if require_credentials and not credentials.has_cookie_session:
            raise CgAuthenticationError(
                    "Both a rememberMe and a cgSession cookie are required to log in; "
                    "only one (or neither) was available."
                )
        if require_api_token and not credentials.has_api_token:
            raise CgAuthenticationError(
                    "An API bearer token is required for this operation, and none was available "
                    "for this profile."
                )

    async def require_authenticate(self) -> None:
        """Ensure that the client session can call the `/services/` endpoints (i.e., has both a
           rememberMe and a cgSession cookie--see `set_credentials` for why both are required).
           Implicitly log in if possible. If not, raise CgAuthenticationError."""
        if not self.has_cookie_session() and not self.login_attempted:
            await self.authenticate(require_credentials=True)
        if not self.has_cookie_session():
            raise CgAuthenticationError()

    async def require_api_token(self) -> None:
        """Ensure that the client session can call the `/api/v1/` endpoints (i.e., has a bearer
           token). Implicitly log in if possible. If not, raise CgAuthenticationError."""
        if not self.has_api_token() and not self.login_attempted:
            await self.authenticate(require_api_token=True)
        if not self.has_api_token():
            raise CgAuthenticationError(
                    "No CodinGame API token for this profile. Run `cg login --device` to get one."
                )

    async def get_json_data_response(self, response: aiohttp.ClientResponse) -> JsonData:
        """Get a JSON-decoded response from an aiohttp response, raising CgClientHttpError if the
           response could not be decoded at all or if the status code is not 2xx.

           Unlike a strict JSON-RPC-style API, CodinGame's services may return any JSON-serializable
           value at the top level, not just an object--e.g., a bare array, or a bare `null` (some
           endpoints return `null` when unauthenticated; others return it as a legitimate "no result"
           value even when authenticated, e.g. ClashOfCode/getClashRankByCodinGamerId for a codingamer
           who has never played). A successfully-decoded JSON `null` is returned as Python `None`--a
           valid `JsonData` value. Every code path that fails to obtain/decode any content at all
           raises before returning, so a returned `None` unambiguously means "the body was the JSON
           literal `null`", never "nothing could be read". This method does not attempt to
           distinguish a JSON string value from equivalent raw (non-JSON) text content, though.

           Returns:
               The JSON-decoded data: a dict, list, str, int, float, bool, or None.

           Raises:
               CgClientHttpError:
                   If a transport error occurs, if the response content could not be decoded at all,
                   or if the status code is not 2xx.
        """

        # Note here that we attempt to decode the response as JSON even if the status code is not 2xx,
        # because some endpoints return JSON error messages with non-2xx status codes. The content will be included in the
        # raised CgClientHttpError for debugging purposes, and so that the caller can translate the error into a
        # more specific exception if desired.
        content: JsonData | bytes | None = None

        try:
            try:
                # First, we try to decode the response as JSON. If it fails, we try to read it as text or bytes.
                content = cast(JsonData, await response.json())
            except aiohttp.ContentTypeError as not_json_error:
                # Content-Type was not application/json, so we try to read the response as text or bytes.
                try:
                    content = await response.text()
                    # In some contexts, codingame does not properly supply a content-type header,
                    # so we try to parse the response as json anyway.
                    if response.content_type == "application/octet-stream":
                        with contextlib.suppress(json.JSONDecodeError):
                            content = cast(JsonData, json.loads(content))
                except Exception:
                    # content is neither JSON nor text, so we try to read it as bytes.
                    try:
                        content = await response.read()
                    except Exception:
                        # Could not fetch content at all. Before raising our own error, we try to
                        # raise the original error to get the correct status code and message.
                        response.raise_for_status()
                        ctype = response.headers.get(aiohttp.hdrs.CONTENT_TYPE, "<unspecified>").lower()
                        raise CgClientHttpError(
                                f"Unable to read response content in response (Content-Type: {ctype!r})",
                                response=response,
                            ) from not_json_error
            # at this point, content has been assigned a real decoded value--JSON data (possibly the
            # JSON `null` literal, decoded as Python None), a string, or bytes. Every path that failed
            # to assign one has already raised above.
            response.raise_for_status()
        except aiohttp.ClientResponseError as e:
            raise CgClientHttpError.normalize(e, content=content, response=response) from e
        if isinstance(content, (bytes, bytearray, memoryview)):
            # Raw bytes are not valid JsonData; this means we couldn't decode the content as JSON or text.
            raise CgClientHttpError(
                    f"Unable to decode response content as JSON or text (Content-Type: {response.content_type!r})",
                    response=response,
                    content=content
                )
        return content

    async def get_json_dict_response(self, response: aiohttp.ClientResponse) -> JsonDict:
        """Like `get_json_data_response`, but additionally requires the decoded content to be a JSON dict.

           Convenience wrapper for the common case where an endpoint is known to always return a
           JSON object on success.

           Returns:
               The JSON-decoded dictionary.

           Raises:
               CgClientHttpError:
                   If a transport error occurs, if the response content could not be decoded at all,
                   if the status code is not 2xx, or if the decoded content is not a dict.
        """
        content = await self.get_json_data_response(response)
        if not isinstance(content, dict):
            raise CgClientHttpError(
                    f"Invalid response type: expected a JSON dictionary, got {type(content).__name__}",
                    response=response,
                    content=content
                )
        return content

    async def get_json_list_response(self, response: aiohttp.ClientResponse) -> JsonList:
        """Like `get_json_data_response`, but additionally requires the decoded content to be a JSON list.

           Convenience wrapper for the common case where an endpoint is known to always return a
           JSON array on success.

           Returns:
               The JSON-decoded list.

           Raises:
               CgClientHttpError:
                   If a transport error occurs, if the response content could not be decoded at all,
                   if the status code is not 2xx, or if the decoded content is not a list.
        """
        content = await self.get_json_data_response(response)
        if not isinstance(content, list):
            raise CgClientHttpError(
                    f"Invalid response type: expected a JSON list, got {type(content).__name__}",
                    response=response,
                    content=content
                )
        return content

    async def _prepare_service_request(
                self,
                service_name: str,
                func_name: str,
                args: list[JsonData] | None,
                require_login: bool,
            ) -> tuple[str, list[JsonData]]:
        """Shared setup for `service_request`/`service_request_to_dict`/`service_request_to_list`:
           normalizes `args`, builds the endpoint URL, and ensures authentication if required."""
        if args is None:
            args = []
        endpoint_url = f"{self.CODINGAME_SERVICES_URL}{service_name}/{func_name}"
        if require_login:
            await self.require_authenticate()
        return endpoint_url, args

    async def service_request(
                self,
                service_name: str,
                func_name: str,
                args: list[JsonData] | None = None,
                *,
                require_login: bool = True
            ) -> JsonData:
        """Make an API request to a CodinGame service endpoint, returning its JSON-decoded response.

           This is the most common type of request made to the CodinGame API. It is used for most endpoints,
           except for file uploads and downloads.

           Generates a POST request to the URL https://www.codingame.com/services/{service_name}/{func_name}
           with a JSON body of `args`.

           In general, the session must be authenticated.

           This is a low-level method that does not distinguish between normal responses and error responses,
           and does not assume the response is a JSON object--some endpoints return a bare array, or a bare
           `null`, depending on the service and function called.

            Args:
                service_name: The name of the CodinGame service; e.g., "Vote", or "Contribution".
                func_name:    The name of the function to call within the service; e.g., "findContribution".
                args:         A list of JsonData positional arguments to pass to the function.
                require_login:
                              If True (the default), the session must be logged in (i.e., have both a
                              rememberMe and a cgSession cookie). If False, the request will be made
                              without requiring authentication, for endpoints that are genuinely public.

            Returns:
                The JSON-decoded response data. May be a successful response or an error response,
                depending on the service and function called.

            Raises:
                CgAuthenticationError:
                    If the session is not authenticated and cannot implicitly login.
                CgClientHttpError:
                    If a transport error occurs, if the response content could not be decoded at all,
                    or if the status code is not 2xx.
        """
        endpoint_url, args = await self._prepare_service_request(service_name, func_name, args, require_login)
        async with self.session.post(endpoint_url, json=args) as response:
            result = await self.get_json_data_response(response)
        return result

    async def service_request_to_dict(
                self,
                service_name: str,
                func_name: str,
                args: list[JsonData] | None = None,
                *,
                require_login: bool = True
            ) -> JsonDict:
        """Like `service_request`, but additionally requires (and type-checks) that the response is a JSON dict.

           See `service_request` for details on the request; see `get_json_dict_response` for details on
           the additional error condition.

            Raises:
                CgAuthenticationError:
                    If the session is not authenticated and cannot implicitly login.
                CgClientHttpError:
                    If a transport error occurs, if the response content could not be decoded at all,
                    if the status code is not 2xx, or if the decoded content is not a dict.
        """
        endpoint_url, args = await self._prepare_service_request(service_name, func_name, args, require_login)
        async with self.session.post(endpoint_url, json=args) as response:
            result = await self.get_json_dict_response(response)
        return result

    async def service_request_to_list(
                self,
                service_name: str,
                func_name: str,
                args: list[JsonData] | None = None,
                *,
                require_login: bool = True
            ) -> JsonList:
        """Like `service_request`, but additionally requires (and type-checks) that the response is a JSON list.

           See `service_request` for details on the request; see `get_json_list_response` for details on
           the additional error condition.

            Raises:
                CgAuthenticationError:
                    If the session is not authenticated and cannot implicitly login.
                CgClientHttpError:
                    If a transport error occurs, if the response content could not be decoded at all,
                    if the status code is not 2xx, or if the decoded content is not a list.
        """
        endpoint_url, args = await self._prepare_service_request(service_name, func_name, args, require_login)
        async with self.session.post(endpoint_url, json=args) as response:
            result = await self.get_json_list_response(response)
        return result

    @staticmethod
    def _build_servlet_url(base_url: str, servlet_name: str, params: dict[str, str] | None = None) -> str:
        """Build a servlet URL from a base URL (e.g. `CODINGAME_SERVLET_URL`), a servlet name
           (e.g. "fileupload"), and optional query string parameters."""
        url = f"{base_url}/{servlet_name}"
        if params:
            url += "?" + urlencode(params)
        return url

    async def servlet_get_bytes(
                self,
                base_url: str,
                servlet_name: str,
                params: dict[str, str] | None = None,
                *,
                require_login: bool = True,
            ) -> CgServletGetBytesResult:
        """Make a GET request to a CodinGame servlet endpoint, returning its raw content bytes
           along with the response (for its headers).

           Generates a GET request to `{base_url}/{servlet_name}`, with `params` (if any)
           URL-encoded as a query string.

           This is a low-level, content-shape-agnostic method--unlike `service_request*`, it does
           not assume a JSON response, since servlets like `fileservlet` return arbitrary binary
           content. Named `*_bytes` (rather than a general-purpose `servlet_get`) because the body
           is read and returned directly as `bytes`: aiohttp releases the underlying connection
           once the request's `async with` block exits, after which the response object's own
           `.read()`/`.text()` can no longer be called (though its `.headers`/`.status` remain
           readable)--a hypothetical future `servlet_get_json` (or similar) for a JSON-returning
           GET servlet would need its own decode-before-return method, not a shared one returning
           the raw response.

        Args:
            base_url:     The servlet's base URL, e.g. `CODINGAME_STATIC_SERVLET_URL`.
            servlet_name: The servlet's name, e.g. "fileservlet".
            params:       Optional query string parameters.
            require_login:
                          If True (the default), the session must be logged in. If False, the
                          request is made with whatever credentials (if any) are already attached
                          to the session--some servlets are genuinely public.

        Returns:
            A CgServletGetBytesResult(content, response)--the response body as bytes, and the
            aiohttp.ClientResponse (for reading headers such as Content-Type/Content-Disposition).

        Raises:
            CgAuthenticationError:
                If require_login is True and the session is not authenticated and cannot
                implicitly login.
            CgClientHttpError:
                If a transport error occurs, or if the status code is not 2xx.
        """
        url = self._build_servlet_url(base_url, servlet_name, params)
        if require_login:
            await self.require_authenticate()
        async with self.session.get(url) as response:
            try:
                response.raise_for_status()
                content = await response.read()
            except aiohttp.ClientResponseError as e:
                raise CgClientHttpError.normalize(e, content=None, response=response) from e
        return CgServletGetBytesResult(content, response)

    async def servlet_post(
                self,
                base_url: str,
                servlet_name: str,
                *,
                data: aiohttp.FormData | bytes | str | None = None,
                params: dict[str, str] | None = None,
                require_login: bool = True,
            ) -> JsonDict:
        """Make a POST request to a CodinGame servlet endpoint, returning its JSON-decoded dict response.

           Generates a POST request to `{base_url}/{servlet_name}` (with `params`, if any,
           URL-encoded as a query string) with the given request body.

           This is a low-level method that does not distinguish between normal responses and
           error responses, provided they are a valid JsonDict.

        Args:
            base_url:     The servlet's base URL, e.g. `CODINGAME_SERVLET_URL`.
            servlet_name: The servlet's name, e.g. "fileupload".
            data:         The request body, e.g. an `aiohttp.FormData` for a multipart request.
            params:       Optional query string parameters.
            require_login:
                          If True (the default), the session must be logged in.

        Returns:
            The JSON-decoded response as a dict. May be a successful response or an error
            response, depending on the servlet.

        Raises:
            CgAuthenticationError:
                If require_login is True and the session is not authenticated and cannot
                implicitly login.
            CgClientHttpError:
                If a transport error occurs, if the response content could not be decoded at all,
                if the status code is not 2xx, or if the decoded content is not a dict.
        """
        url = self._build_servlet_url(base_url, servlet_name, params)
        if require_login:
            await self.require_authenticate()
        async with self.session.post(url, data=data) as response:
            result = await self.get_json_dict_response(response)
        return result

    # ---- Official REST API (`/api/v1/`) ---------------------------------------------------------
    #
    # A separate API surface from the `/services/` endpoints above, authenticated by a device-flow
    # bearer token rather than session cookies, and with its own error format (RFC 9457 problems).
    # It plays bot programming, optimization and code golf games, and writes contributions; it
    # refuses arcade games (classic puzzles, Clash of Code, Coding Escape).

    def api_url(self, path: str) -> str:
        """Build an absolute `/api/v1/` URL from a path like `puzzles/coders-strike-back`."""
        return f"{self.CODINGAME_API_V1_URL}/{path.lstrip('/')}"

    def api_auth_headers(self) -> dict[str, str]:
        """Return the `Authorization` header for `/api/v1/` requests, or an empty dict if there is
           no token. Kept separate from the session's default headers so the token is attached only
           to the API surface that issued it."""
        return {} if self.api_token is None else {"Authorization": f"Bearer {self.api_token}"}

    async def api_request(
                self,
                method: str,
                path: str,
                *,
                params: dict[str, str] | None = None,
                json_body: JsonData | None = None,
                require_token: bool = True,
            ) -> JsonData:
        """Make a request to the official REST API at `/api/v1/` and return its decoded JSON body.

        Args:
            method:        HTTP method, e.g. "GET" or "POST".
            path:          Path below `/api/v1/`, e.g. `puzzles/coders-strike-back/test-games`.
            params:        Optional query string parameters.
            json_body:     Optional JSON request body.
            require_token: If True (the default), a bearer token must be available, and the client
                           implicitly logs in to get one. A few endpoints are genuinely public
                           (`GET /puzzles`, the docs and problem types) and accept False.

        Returns:
            The JSON-decoded response body.

        Raises:
            CgAuthenticationError: If `require_token` is True and no token is available.
            CgClientHttpError:     If the response is a non-2xx, or if the body could not be
                                   decoded. The subclass reflects what went wrong
                                   (`CgUnauthenticatedError`, `CgRateLimitedError`, ...), and an
                                   RFC 9457 problem document is parsed into `problem`, whose
                                   `hint` says what to do next and is included in the message.
        """
        if require_token:
            await self.require_api_token()
        url = self.api_url(path)
        headers = self.api_auth_headers()
        if json_body is not None:
            headers["Content-Type"] = "application/json"
        async with self.session.request(
                    method, url, params=params, json=json_body, headers=headers,
                ) as response:
            content = await response.read()
            decoded: JsonData | None = None
            with contextlib.suppress(ValueError):
                decoded = json.loads(content) if content else None
            if response.status >= 400:
                # One raise for every failure shape: `from_status` picks the subclass from the
                # status and the constructor parses whichever error body arrived, so an RFC 9457
                # problem needs no special case here.
                raise CgClientHttpError.from_status(
                        response.status, response=response,
                        content=decoded if decoded is not None else content,
                    )
            if decoded is None and content:
                raise CgClientHttpError.from_status(
                        response.status, message="The API response could not be decoded as JSON.",
                        response=response, content=content,
                    )
            return decoded
