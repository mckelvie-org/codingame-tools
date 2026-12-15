"""Tests for the API-token (`/api/v1/`) side of CgRawClient.

Pure/local: no network. Only credential application, header construction and the authentication
gating are exercised--the client is never asked to make a request.
"""

from __future__ import annotations

import pytest

from codingame_tools.client.common.raw_client import (
    CgAuthenticationError,
    CgClientHttpError,
    CgCredentials,
    CgRawClient,
)


def cookie_jar_names(client: CgRawClient) -> set[str]:
    """The cookie names currently attached to the client's session."""
    return {cookie.key for cookie in client.session.cookie_jar}


async def test_token_only_credentials_are_applied() -> None:
    """A profile with a token but no cookies is a usable session for `/api/v1/`."""
    async with CgRawClient() as client:
        client.set_credentials(CgCredentials(api_token="cgp_token"))
        assert client.has_api_token()
        assert not client.has_cookie_session()
        assert client.is_logged_in()
        assert client.api_token == "cgp_token"
        assert cookie_jar_names(client) == set()
        # No rememberMe cookie to derive it from.
        assert client.codingamer_id is None


async def test_cookie_only_credentials_leave_no_token() -> None:
    async with CgRawClient() as client:
        client.set_credentials(CgCredentials(remember_me_cookie="1486857abc", cg_session_cookie="cs"))
        assert client.has_cookie_session()
        assert not client.has_api_token()
        assert client.api_auth_headers() == {}
        assert client.codingamer_id == 1486857


async def test_both_credentials_coexist() -> None:
    """Getting a token must not disturb the cookie session, and vice versa."""
    async with CgRawClient() as client:
        client.set_credentials(CgCredentials(
            remember_me_cookie="1486857abc", cg_session_cookie="cs", api_token="cgp_token"))
        assert client.has_cookie_session()
        assert client.has_api_token()
        assert cookie_jar_names(client) == {"rememberMe", "cgSession"}
        assert client.codingamer_id == 1486857


async def test_half_a_cookie_pair_is_not_a_session() -> None:
    async with CgRawClient() as client:
        client.set_credentials(CgCredentials(remember_me_cookie="1486857abc"))
        assert not client.has_cookie_session()
        assert not client.is_logged_in()
        assert cookie_jar_names(client) == set()


async def test_half_a_cookie_pair_still_applies_the_token() -> None:
    """The axes are independent: a broken cookie pair must not cost the token."""
    async with CgRawClient() as client:
        client.set_credentials(CgCredentials(remember_me_cookie="1486857abc", api_token="cgp_token"))
        assert not client.has_cookie_session()
        assert client.has_api_token()
        assert client.is_logged_in()


async def test_clearing_credentials_removes_both() -> None:
    async with CgRawClient() as client:
        client.set_credentials(CgCredentials(
            remember_me_cookie="1486857abc", cg_session_cookie="cs", api_token="cgp_token"))
        client.clear_credentials()
        assert not client.is_logged_in()
        assert not client.has_api_token()
        assert not client.has_cookie_session()
        assert client.api_token is None
        assert cookie_jar_names(client) == set()
        assert client.codingamer_id is None


async def test_replacing_credentials_clears_the_previous_token() -> None:
    """Switching to a cookie-only set must not leave the old bearer token attached."""
    async with CgRawClient() as client:
        client.set_credentials(CgCredentials(api_token="cgp_old"))
        client.set_credentials(CgCredentials(remember_me_cookie="1486857abc", cg_session_cookie="cs"))
        assert client.api_token is None
        assert client.api_auth_headers() == {}


async def test_auth_header_shape() -> None:
    async with CgRawClient() as client:
        client.set_credentials(CgCredentials(api_token="cgp_token"))
        assert client.api_auth_headers() == {"Authorization": "Bearer cgp_token"}


async def test_api_url_building() -> None:
    async with CgRawClient() as client:
        assert client.api_url("puzzles") == "https://www.codingame.com/api/v1/puzzles"
        # A leading slash in the path must not produce a double slash.
        assert client.api_url("/me") == "https://www.codingame.com/api/v1/me"


# --- authentication gating ----------------------------------------------------------------------


async def test_require_authenticate_rejects_a_token_only_session() -> None:
    """`/services/` requests need cookies; a bearer token does not authenticate them."""
    async with CgRawClient() as client:
        client.set_credentials(CgCredentials(api_token="cgp_token"))
        # login_attempted is set by set_credentials, so this must not try to log in again.
        with pytest.raises(CgAuthenticationError):
            await client.require_authenticate()


async def test_require_api_token_rejects_a_cookie_only_session() -> None:
    async with CgRawClient() as client:
        client.set_credentials(CgCredentials(remember_me_cookie="1486857abc", cg_session_cookie="cs"))
        with pytest.raises(CgAuthenticationError):
            await client.require_api_token()


async def test_require_api_token_accepts_a_token() -> None:
    async with CgRawClient() as client:
        client.set_credentials(CgCredentials(api_token="cgp_token"))
        await client.require_api_token()  # must not raise


async def test_require_authenticate_accepts_a_cookie_session() -> None:
    async with CgRawClient() as client:
        client.set_credentials(CgCredentials(remember_me_cookie="1486857abc", cg_session_cookie="cs"))
        await client.require_authenticate()  # must not raise


async def test_authenticate_requirements_apply_to_a_cached_session() -> None:
    """The early-return path for an already-authenticated client must still check requirements."""
    async with CgRawClient() as client:
        client.set_credentials(CgCredentials(api_token="cgp_token"))
        with pytest.raises(CgAuthenticationError):
            await client.authenticate(require_credentials=True)


async def test_validate_credentials_needs_a_cookie_session() -> None:
    """Validation probes a `/services/` endpoint, so a token-only session has nothing to validate.

       It must say so rather than making a request that is bound to fail."""
    async with CgRawClient() as client:
        client.set_credentials(CgCredentials(api_token="cgp_token"))
        with pytest.raises(CgAuthenticationError, match="no cookie session"):
            await client.validate_credentials()


# --- RFC 9457 problems ----------------------------------------------------------------------------


def test_api_problem_error_surfaces_the_hint() -> None:
    """`hint` is the member the API documents as saying what to do next."""
    error = CgClientHttpError.from_status(409, content={
        "type": "https://www.codingame.com/api/v1/problems/not-registered",
        "title": "Not registered",
        "status": 409,
        "detail": "You are not registered to the contest spring-challenge-2026.",
        "hint": "Register with POST /api/v1/challenges/spring-challenge-2026/register, then retry.",
    })
    message = str(error)
    assert "Not registered" in message
    assert "You are not registered" in message
    assert "Register with POST" in message
    assert error.status_code == 409
    assert error.problem is not None
    assert error.problem.type == "https://www.codingame.com/api/v1/problems/not-registered"
    assert error.problem_slug == "not-registered"
    assert error.hint is not None and error.hint.startswith("Register with POST")


def test_api_problem_error_includes_rule_code() -> None:
    error = CgClientHttpError.from_status(
        400, content={"title": "Request rejected", "code": "INVALID_LANGUAGE", "detail": "Nope."})
    assert error.error_code == "INVALID_LANGUAGE"
    assert "INVALID_LANGUAGE" in str(error)


def test_api_problem_error_keeps_unmodelled_members() -> None:
    """`arcade-game` carries a `url` for the user, which isn't a modelled member."""
    error = CgClientHttpError.from_status(403, content={
        "title": "Arcade game", "status": 403,
        "url": "https://www.codingame.com/training/easy/temperatures",
    })
    assert error.problem is not None
    assert error.problem.extra_data["url"] == "https://www.codingame.com/training/easy/temperatures"


def test_api_problem_error_tolerates_a_bare_document() -> None:
    """An empty body carries none of RFC 9457's members, so it is not a problem document at all --
       and the error still has to render sensibly."""
    error = CgClientHttpError.from_status(500, content={})
    assert error.problem is None
    assert error.hint is None
    assert "500" in str(error)
