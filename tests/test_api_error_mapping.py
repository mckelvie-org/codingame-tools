"""Tests for how a CodinGame failure becomes a Python exception, and what it means.

Two API surfaces, three error body shapes, one set of semantics. The point of the mapping is that a
caller -- and the browser-login probe, which cannot catch an exception at all -- never has to
compare status codes or guess at body shapes to answer the questions that actually come up: are my
credentials the problem, is this worth retrying, how long should I wait.

Pure/local: nothing here makes a request.
"""

from __future__ import annotations

from typing import Any

import pytest

from codingame_tools.client.common.api_error import (
    CgApiProblem,
    CgClientErrorResponse,
    CgErrorKind,
    classify_status,
    looks_like_problem,
    looks_like_service_error,
    parse_retry_after,
)
from codingame_tools.client.common.raw_client import (
    CgClientHttpError,
    CgNotFoundError,
    CgPermissionDeniedError,
    CgRateLimitedError,
    CgRequestRejectedError,
    CgServerError,
    CgTransportError,
    CgUnauthenticatedError,
)
from codingame_tools.credentials.browser_login.common import (
    PUZZLE_PROGRESS_NOT_OWNER_ERROR_ID,
    CgLoginProbeResult,
    classify_login_probe,
)

NOT_OWNER_BODY = {"id": PUZZLE_PROGRESS_NOT_OWNER_ERROR_ID,
                  "message": "Only the owner can access puzzles progress"}


# --- what a status means -------------------------------------------------------------------


@pytest.mark.parametrize("status,kind", [
    (200, None), (204, None), (301, None), (399, None),
    (400, CgErrorKind.REJECTED),
    (401, CgErrorKind.AUTHENTICATION),
    (403, CgErrorKind.PERMISSION),
    (404, CgErrorKind.NOT_FOUND),
    (408, CgErrorKind.SERVER),
    (410, CgErrorKind.NOT_FOUND),
    (422, CgErrorKind.REJECTED),
    (429, CgErrorKind.RATE_LIMITED),
    (500, CgErrorKind.SERVER),
    (503, CgErrorKind.SERVER),
    (524, CgErrorKind.SERVER),  # Cloudflare origin timeout; CodinGame really sends this
])
def test_statuses_classify_as_documented(status: int, kind: CgErrorKind | None) -> None:
    assert classify_status(status) is kind


def test_only_an_unanswered_question_is_transient() -> None:
    """What a retry loop consults. A rejected credential is excluded on purpose: repeating it
       neither helps nor is distinguishable, from the far side, from an attack on the account."""
    assert {k for k in CgErrorKind if k.is_transient} == {
        CgErrorKind.RATE_LIMITED, CgErrorKind.SERVER, CgErrorKind.TRANSPORT}


def test_only_authentication_is_a_credential_problem() -> None:
    """403 is excluded: the credentials were accepted, even when a differently-scoped one would
       have been allowed."""
    assert {k for k in CgErrorKind if k.is_credential_problem} == {CgErrorKind.AUTHENTICATION}


# --- the status -> exception class mapping ---------------------------------------------------


@pytest.mark.parametrize("status,expected", [
    (401, CgUnauthenticatedError),
    (403, CgPermissionDeniedError),
    (404, CgNotFoundError),
    (429, CgRateLimitedError),
    (400, CgRequestRejectedError),
    (422, CgRequestRejectedError),
    (500, CgServerError),
    (524, CgServerError),
    (200, CgTransportError),  # a failure raised despite a success status: no usable answer
])
def test_from_status_picks_the_matching_subclass(status: int, expected: type[Exception]) -> None:
    assert type(CgClientHttpError.from_status(status)) is expected


@pytest.mark.parametrize("status", [400, 401, 403, 404, 422, 429, 500, 524, 200])
def test_every_subclass_is_still_caught_as_the_base(status: int) -> None:
    """The taxonomy adds precision without taking any away: existing `except CgClientHttpError`
       handlers, of which there are over a hundred, must keep working."""
    with pytest.raises(CgClientHttpError):
        raise CgClientHttpError.from_status(status)


def test_the_kind_is_recorded_even_on_a_directly_constructed_error() -> None:
    """Constructing the base class directly is still supported; it just doesn't pick a subclass."""
    error = CgClientHttpError(response=None, status_code=429)
    assert type(error) is CgClientHttpError
    assert error.kind is CgErrorKind.RATE_LIMITED
    assert error.is_transient is True


def test_an_authentication_failure_is_not_transient() -> None:
    error = CgClientHttpError.from_status(401)
    assert error.is_credential_problem is True
    assert error.is_transient is False


def test_a_moved_endpoint_is_not_an_authentication_failure() -> None:
    """A 404 says nothing about the credentials. Conflating them is how a probe ends up reporting
       with confidence that the user is not logged in."""
    error = CgClientHttpError.from_status(404)
    assert error.is_credential_problem is False


# --- which body shape arrived ----------------------------------------------------------------


def test_a_problem_document_is_parsed_and_its_hint_surfaced() -> None:
    error = CgClientHttpError.from_status(403, content={
        "type": "https://www.codingame.com/problems/insufficient-scope",
        "title": "Insufficient scope",
        "detail": "This token cannot submit.",
        "hint": "Get a new token with scope \"challenge:submit\".",
        "requests_1m": 120,
    })
    assert isinstance(error, CgPermissionDeniedError)
    assert error.problem_slug == "insufficient-scope"
    assert error.hint == 'Get a new token with scope "challenge:submit".'
    assert error.problem is not None
    assert error.problem.extra_data == {"requests_1m": 120}
    assert "Hint:" in str(error)


def test_the_two_service_shapes_both_parse_and_read_across() -> None:
    """`error_code` answers "what did the server call this" for all three shapes, so a caller need
       not know which one arrived."""
    by_code = CgClientHttpError.from_status(400, content={"code": "BODY_MUST_BE_JSON_ARRAY"})
    by_id = CgClientHttpError.from_status(422, content=NOT_OWNER_BODY)
    by_problem = CgClientHttpError.from_status(400, content={"title": "x", "code": "INVALID_LANGUAGE"})

    assert by_code.error_code == "BODY_MUST_BE_JSON_ARRAY"
    assert by_id.error_code == str(PUZZLE_PROGRESS_NOT_OWNER_ERROR_ID)
    assert by_problem.error_code == "INVALID_LANGUAGE"


def test_a_service_error_is_not_mistaken_for_a_problem_document() -> None:
    """CodinGame uses `code` in both shapes, so the two are told apart by which of RFC 9457's own
       members are present -- not by which endpoint was called."""
    service = CgClientHttpError.from_status(400, content={"code": "X", "message": "y"})
    assert service.problem is None
    assert service.api_error_response is not None

    problem = CgClientHttpError.from_status(400, content={"code": "X", "title": "y"})
    assert problem.problem is not None
    assert problem.api_error_response is None


@pytest.mark.parametrize("body,is_problem,is_service", [
    ({"type": "x"}, True, False),
    ({"hint": "x"}, True, False),
    ({"status": 403}, True, False),
    ({"code": "X"}, False, True),
    ({"id": 511}, False, True),
    ({"message": "just a message"}, False, False),  # too weak to call an error report
    ({"anything": "else"}, False, False),
    ("plain text", False, False),
    (None, False, False),
    (b"bytes", False, False),
])
def test_body_shapes_are_recognized_independently(body: Any, is_problem: bool, is_service: bool) -> None:
    assert looks_like_problem(body) is is_problem
    assert looks_like_service_error(body) is is_service


def test_an_absent_problem_type_has_no_slug() -> None:
    """RFC 9457 defines `about:blank` as the absent-type default, so it names nothing."""
    assert CgApiProblem.from_dict({"title": "x"}).slug is None
    assert CgApiProblem.from_dict({"type": "about:blank"}).slug is None
    assert CgApiProblem.from_dict({"type": "https://x.test/problems/arcade-game/"}).slug == "arcade-game"


def test_a_service_error_with_neither_identifier_names_nothing() -> None:
    assert CgClientErrorResponse.from_dict({"message": "m"}).identifier is None


# --- Retry-After ------------------------------------------------------------------------------


class StubResponse:
    """Just enough aiohttp response for the constructor: headers and a status."""

    def __init__(self, headers: dict[str, str], status: int = 429) -> None:
        self.headers = headers
        self.status = status


@pytest.mark.parametrize("value,expected", [
    ("30", 30.0),
    ("0", 0.0),
    ("  45  ", 45.0),
    ("Thu, 01 Jan 1970 00:00:00 GMT", 0.0),  # in the past: wait zero, never a negative
    ("garbage", None),
    ("", None),
    (None, None),
])
def test_retry_after_parses_both_rfc_9110_forms(value: str | None, expected: float | None) -> None:
    assert parse_retry_after(value) == expected


def test_retry_after_is_read_off_a_rate_limited_response() -> None:
    error = CgClientHttpError.from_status(
        429, response=StubResponse({"Retry-After": "60"})) # type: ignore[arg-type]
    assert isinstance(error, CgRateLimitedError)
    assert error.retry_after == 60.0


def test_a_rate_limit_without_retry_after_says_so_rather_than_guessing() -> None:
    error = CgClientHttpError.from_status(429, response=StubResponse({}))  # type: ignore[arg-type]
    assert error.retry_after is None
    assert error.is_transient is True


# --- the login probe shares the same interpretation ---------------------------------------------


@pytest.mark.parametrize("raw,expected", [
    ({"status": 200, "body": []}, CgLoginProbeResult.AUTHENTICATED),
    ({"status": 401, "body": None}, CgLoginProbeResult.UNAUTHENTICATED),
    ({"status": 403, "body": None}, CgLoginProbeResult.UNAUTHENTICATED),
    ({"status": 422, "body": NOT_OWNER_BODY}, CgLoginProbeResult.UNAUTHENTICATED),
    ({"status": 429, "body": None}, CgLoginProbeResult.RATE_LIMITED),
    # A 422 for any other reason is not about the session at all.
    ({"status": 422, "body": {"id": 99, "message": "Validation failed"}}, CgLoginProbeResult.INCONCLUSIVE),
    ({"status": 422, "body": None}, CgLoginProbeResult.INCONCLUSIVE),
    # The endpoint moved, or the server broke: nothing established either way.
    ({"status": 404, "body": None}, CgLoginProbeResult.INCONCLUSIVE),
    ({"status": 500, "body": None}, CgLoginProbeResult.INCONCLUSIVE),
    ({"status": 503, "body": None}, CgLoginProbeResult.INCONCLUSIVE),
    # The request never completed, or answered something other than what was asked.
    ({"status": 0, "error": "TypeError"}, CgLoginProbeResult.INCONCLUSIVE),
    ({"status": 204, "body": None}, CgLoginProbeResult.INCONCLUSIVE),
    ({"status": 302, "body": None}, CgLoginProbeResult.INCONCLUSIVE),
    # Malformed answers from the page must not be read as anything.
    ({}, CgLoginProbeResult.INCONCLUSIVE),
    ({"status": "200"}, CgLoginProbeResult.INCONCLUSIVE),
    ({"status": True}, CgLoginProbeResult.INCONCLUSIVE),
    (None, CgLoginProbeResult.INCONCLUSIVE),
    (200, CgLoginProbeResult.INCONCLUSIVE),
])
def test_probe_results_follow_the_shared_status_semantics(raw: Any, expected: CgLoginProbeResult) -> None:
    assert classify_login_probe(raw) is expected


def test_only_a_server_answer_about_the_session_is_definitive() -> None:
    """What the login waiter branches on: a throttled or unanswered probe must not be treated as
       settled, in either direction."""
    assert {r for r in CgLoginProbeResult if r.is_definitive} == {
        CgLoginProbeResult.AUTHENTICATED, CgLoginProbeResult.UNAUTHENTICATED}


def test_the_probe_and_the_client_agree_about_every_status() -> None:
    """The whole reason the classifier is shared: there is no status on which the login probe and
       the HTTP client disagree about whether the credentials are at fault."""
    for status in (400, 401, 403, 404, 408, 410, 422, 429, 500, 503, 524):
        kind = classify_status(status)
        assert kind is not None
        probe = classify_login_probe({"status": status, "body": None})
        if kind.is_credential_problem:
            assert probe is CgLoginProbeResult.UNAUTHENTICATED, status
        if kind is CgErrorKind.RATE_LIMITED:
            assert probe is CgLoginProbeResult.RATE_LIMITED, status
        if kind.is_transient and kind is not CgErrorKind.RATE_LIMITED:
            assert probe is CgLoginProbeResult.INCONCLUSIVE, status


def test_a_cloudflare_status_does_not_crash_the_error_path() -> None:
    """Regression: `HTTPStatus` raises on any status it does not know, so building an error for a
       524 with no explicit message replaced CodinGame's real failure with a `ValueError` thrown
       from inside the error handling. `api_request` passes no message, so this was reachable."""
    error = CgClientHttpError.from_status(524)
    assert isinstance(error, CgServerError)
    assert error.raw_message == "Unknown Status"
    assert "524" in str(error)
