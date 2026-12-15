"""What a CodinGame failure *means*, independently of which surface reported it.

CodinGame answers errors in three different shapes across two API surfaces:

| Surface      | Body                                  | Example                                          |
|--------------|---------------------------------------|--------------------------------------------------|
| `/api/v1/`   | RFC 9457 `application/problem+json`    | `{"type": ".../arcade-game", "title": ..., "hint": ...}` |
| `/services/` | `{"code": ..., "message": ...}`        | `{"code": "BODY_MUST_BE_JSON_ARRAY", ...}`       |
| `/services/` | `{"id": ..., "message": ...}`          | `{"id": 511, "message": "Only the owner can ..."}` |

...and in all three the HTTP status carries real information too: the official API documents 401
for a missing or invalid token, 403 for insufficient scope, and 429 for rate limiting.

Callers almost never want to switch on a status code or guess at a body shape. What they want is
the *kind* of failure: are my credentials the problem, is this worth retrying, how long should I
wait. This module answers that question once, so the HTTP client and the browser-login probe --
which cannot share an exception, because the probe runs inside the browser and sees only a status
and a body -- nonetheless share the interpretation.
"""

from __future__ import annotations

import contextlib
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from enum import Enum
from http import HTTPStatus
from typing import Final

from json_data_types import JsonData

from ...common.dataclass_wizard_x import CatchAll, JSONWizardX

__all__ = [
    "CgErrorKind",
    "CgApiProblem",
    "classify_status",
    "looks_like_problem",
    "parse_retry_after",
    "status_phrase",
    "PROBLEM_MEMBERS",
    "PROBLEM_CONTENT_TYPE",
    "CgClientErrorResponse",
    "SERVICE_ERROR_MEMBERS",
    "looks_like_service_error",
]


class CgErrorKind(str, Enum):
    """What a failed CodinGame request means, reduced to the distinction callers act on."""

    AUTHENTICATION = "authentication"
    """The credentials are missing, expired or revoked. Re-authenticating is the fix."""

    PERMISSION = "permission"
    """Authenticated, but not allowed to do this. Sometimes fixable by obtaining a credential with
       more scope (`insufficient-scope`), sometimes not fixable at all (`arcade-game`); the
       problem's `code` or type slug is what distinguishes them."""

    NOT_FOUND = "not_found"
    """The thing addressed does not exist. Says nothing about the credentials -- which matters:
       treating it as an authentication failure is how a moved endpoint turns into a confident
       false report about the user's login."""

    RATE_LIMITED = "rate_limited"
    """Too many requests. Retryable, but only after waiting -- see `retry_after`."""

    REJECTED = "rejected"
    """The request itself was understood and refused: malformed, invalid, or disallowed by a rule.
       Retrying it unchanged cannot help."""

    SERVER = "server"
    """The server failed to answer properly. Retryable; nothing is known about the request."""

    TRANSPORT = "transport"
    """No usable answer arrived at all -- connection failure, timeout, unparseable body."""

    @property
    def is_transient(self) -> bool:
        """True if asking the identical question again could give a different answer.

           This is the property a retry loop should consult. Note that `AUTHENTICATION` is
           deliberately *not* transient: repeating a rejected credential neither helps nor is
           distinguishable, from the far side, from an attack on the account."""
        return self in _TRANSIENT_KINDS

    @property
    def is_credential_problem(self) -> bool:
        """True if the credentials are what needs to change. `PERMISSION` is excluded: it means the
           credentials were accepted, even when a differently-scoped one would have been allowed."""
        return self is CgErrorKind.AUTHENTICATION


_TRANSIENT_KINDS: Final[frozenset[CgErrorKind]] = frozenset({
        CgErrorKind.RATE_LIMITED,
        CgErrorKind.SERVER,
        CgErrorKind.TRANSPORT,
    })


def classify_status(status: int) -> CgErrorKind | None:
    """Map an HTTP status to what it means, or None if it is not an error at all.

       Statuses at or above 500 include Cloudflare's own 52x range, which CodinGame sits behind and
       which it really does emit: `updateContribution` answers 524 (origin timeout) while having
       applied the update, and the contribution service has to poll to find out. Those are server
       failures, not request failures, which is exactly the distinction `SERVER` draws.

    Args:
        status: The HTTP status code of the response.

    Returns:
        The kind of failure, or None for a non-error status.
    """
    if status < 400:
        return None
    if status == 401:
        return CgErrorKind.AUTHENTICATION
    if status == 403:
        return CgErrorKind.PERMISSION
    if status in (404, 410):
        return CgErrorKind.NOT_FOUND
    if status == 429:
        return CgErrorKind.RATE_LIMITED
    if status == 408:
        # The server gave up waiting for the request. Nothing is wrong with the request itself.
        return CgErrorKind.SERVER
    if status >= 500:
        return CgErrorKind.SERVER
    return CgErrorKind.REJECTED


def status_phrase(status: int) -> str:
    """The standard reason phrase for `status`, or a generic one if it has none.

       `HTTPStatus` raises on any status it does not know, which includes Cloudflare's 52x range --
       so asking it directly turns a 524 from CodinGame's origin into a `ValueError` from inside
       the error path, replacing the real failure with a confusing one."""
    try:
        return HTTPStatus(status).phrase
    except ValueError:
        return "Unknown Status"


PROBLEM_CONTENT_TYPE: Final[str] = "application/problem+json"
"""Media type RFC 9457 defines for a problem document."""

PROBLEM_MEMBERS: Final[frozenset[str]] = frozenset({
        "type", "title", "status", "detail", "instance", "hint",
    })
"""Members that identify a body as an RFC 9457 problem document.

   Deliberately excludes `code`, which CodinGame uses in *both* a problem document and the
   `/services/` error shape, and `message`, which RFC 9457 never defines and only the `/services/`
   shape uses. So the two are told apart by what is present, not by which endpoint was called --
   and a body carrying neither set is simply not recognized, rather than mis-parsed as one."""


def looks_like_problem(body: JsonData | bytes | None) -> bool:
    """True if `body` is an RFC 9457 problem document.

       RFC 9457 makes every member optional, so there is no required field to key on; the test is
       whether any of the members it *defines* is present."""
    return isinstance(body, dict) and bool(PROBLEM_MEMBERS & body.keys())


def parse_retry_after(value: str | None) -> float | None:
    """Parse an HTTP `Retry-After` header into seconds from now, or None if absent/unparseable.

       Both forms RFC 9110 allows are accepted: a delta in seconds, and an HTTP-date. A date in the
       past yields 0.0 rather than a negative wait."""
    if value is None:
        return None
    text = value.strip()
    if not text:
        return None
    with contextlib.suppress(ValueError):
        return max(0.0, float(int(text)))
    with contextlib.suppress(Exception):
        when = parsedate_to_datetime(text)
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        return max(0.0, (when - datetime.now(timezone.utc)).total_seconds())
    return None


@dataclass
class CgApiProblem(JSONWizardX):
    """An RFC 9457 problem document, as returned by the official REST API at `/api/v1/`.

       Every member is optional, per the RFC: a consumer must not depend on any of them being
       present, and unrecognized members are preserved in `extra_data` rather than dropped --
       CodinGame already sends undocumented ones (`/auth/device` returns a `limits` object)."""

    # `extra_data` is deliberately the first field with a default: dataclass_wizard 1.0.0 mis-binds
    # any defaulted field positioned immediately before it (silently, no error) to the CatchAll's
    # own value. Keeping it first among the defaulted fields makes that impossible.
    extra_data: CatchAll = field(default_factory=dict)
    """Extension members not modelled here, preserved. RFC 9457 explicitly allows these."""

    type: str | None = None
    """URI identifying the problem type, e.g. `https://www.codingame.com/problems/arcade-game`.
       RFC 9457 defines `about:blank` as the absent-type default."""

    title: str | None = None
    """Short, human-readable summary of the problem type."""

    status: int | None = None
    """HTTP status code, duplicated into the body by the RFC's convention."""

    detail: str | None = None
    """Explanation specific to this occurrence."""

    instance: str | None = None
    """URI identifying this specific occurrence."""

    hint: str | None = None
    """CodinGame extension: what to do next. The API's docs point at this as the member to follow,
       and it is the most useful thing in the document -- so it is surfaced in exception messages."""

    code: str | None = None
    """CodinGame extension: the pre-existing rule that rejected the request, e.g.
       `INVALID_LANGUAGE`."""

    @property
    def slug(self) -> str | None:
        """The last path segment of `type`, e.g. `arcade-game` or `insufficient-scope`.

           What callers actually branch on, without pinning the full URL -- which is documentation
           and may be reorganized."""
        if self.type is None or self.type == "about:blank":
            return None
        return self.type.rstrip("/").rsplit("/", 1)[-1] or None


SERVICE_ERROR_MEMBERS: Final[frozenset[str]] = frozenset({"code", "id"})
"""Members that identify a body as a `/services/` error.

   `message` is excluded on purpose: it is the part that varies, and alone it does not distinguish
   an error from an ordinary payload that happens to carry a message. One of `code` or `id` is what
   makes a body an error report."""


def looks_like_service_error(body: JsonData | bytes | None) -> bool:
    """True if `body` is one of the `/services/` endpoints' error shapes."""
    return isinstance(body, dict) and bool(SERVICE_ERROR_MEMBERS & body.keys())


@dataclass
class CgClientErrorResponse(JSONWizardX):
    """An error body from the `/services/` endpoints, in either shape they use.

       Those endpoints report failure two ways, and which one appears depends on the endpoint
       rather than on anything the caller controls:

       - `{"code": "BODY_MUST_BE_JSON_ARRAY", "message": ...}` -- a symbolic code.
       - `{"id": 511, "message": "Only the owner can access puzzles progress"}` -- a numeric id.

       Both are modelled here so neither is left as an unparsed blob. Every field is optional,
       because none of them is reliably present; `looks_like_service_error` is the test for whether
       a body is one of these at all."""

    # `extra_data` is deliberately the first field with a default: dataclass_wizard 1.0.0 mis-binds
    # any defaulted field positioned immediately before it (silently, no error) to the CatchAll's
    # own value. Keeping it first among the defaulted fields makes that impossible.
    extra_data: CatchAll = field(default_factory=dict)
    """Unrecognized fields encountered when loading the error response, preserved."""

    code: str | None = None
    """The symbolic error code, e.g. `BODY_MUST_BE_JSON_ARRAY`. Absent in the numeric-id shape."""

    id: int | None = None
    """The numeric error id, e.g. 511. Absent in the symbolic-code shape."""

    message: str | None = None
    """The server's human-readable explanation."""

    @property
    def identifier(self) -> str | None:
        """Whichever of `code`/`id` this response carries, as a string, for rendering and for
           callers that only need to name the error rather than know which shape named it."""
        if self.code is not None:
            return self.code
        if self.id is not None:
            return str(self.id)
        return None
