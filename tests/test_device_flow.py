"""Unit tests for the OAuth device-flow client and the API-token credential axis.

These are pure/local tests--the HTTP layer is stubbed, so no network and no live CodinGame API.
"""

from __future__ import annotations

import sys
from typing import Any

import pytest

from codingame_tools.credentials.browser_login.device import (
    default_device_prompt,
    default_device_ready_prompt,
)
from codingame_tools.credentials.cg_credentials import (
    API_TOKEN_ENV_VAR,
    CG_SESSION_TOKEN_ENV_VAR,
    REMEMBER_ME_TOKEN_ENV_VAR,
    CgCredentials,
    CgCredentialsProfileStore,
    CgInMemoryCredentialsProfileStorer,
    get_credentials_with_override,
    usable_credentials,
)
from codingame_tools.credentials.device_flow import (
    ALL_SCOPES,
    CgDeviceAccessDenied,
    CgDeviceAuthorization,
    CgDeviceAuthorizationPending,
    CgDeviceCodeExpired,
    CgDeviceFlowError,
    CgDeviceSlowDown,
    CgDeviceToken,
    _normalize_scopes,
    _oauth_error,
)


@pytest.fixture
def fresh_store() -> CgCredentialsProfileStore:
    return CgCredentialsProfileStore(CgInMemoryCredentialsProfileStorer())


# --- wire schemas -------------------------------------------------------------------------------

def test_device_authorization_parses_snake_case_keys() -> None:
    """The OAuth endpoints use snake_case, unlike the camelCase `/services/` API."""
    auth = CgDeviceAuthorization.from_dict({
        "device_code": "secret-device-code",
        "user_code": "BCDF-GHJK",
        "verification_uri": "https://www.codingame.com/authorize",
        "verification_uri_complete": "https://www.codingame.com/authorize?code=BCDF-GHJK",
        "expires_in": 900,
        "interval": 5,
    })
    assert auth.device_code == "secret-device-code"
    assert auth.user_code == "BCDF-GHJK"
    assert auth.approval_url == "https://www.codingame.com/authorize?code=BCDF-GHJK"
    assert auth.poll_interval == 5.0


def test_device_authorization_preserves_unknown_fields() -> None:
    auth = CgDeviceAuthorization.from_dict({
        "device_code": "d", "user_code": "u",
        "verification_uri": "https://www.codingame.com/authorize",
        "something_new": {"nested": 1},
    })
    assert auth.extra_data == {"something_new": {"nested": 1}}


def test_device_authorization_falls_back_without_optional_members() -> None:
    """Only device_code/user_code/verification_uri are documented as always present."""
    auth = CgDeviceAuthorization.from_dict({
        "device_code": "d", "user_code": "u",
        "verification_uri": "https://www.codingame.com/authorize",
    })
    # No pre-filled URL: send the user to the bare page, where they type the code themselves.
    assert auth.approval_url == "https://www.codingame.com/authorize"
    assert auth.poll_interval == 5.0


def test_device_token_splits_scopes() -> None:
    token = CgDeviceToken.from_dict({
        "access_token": "cgp_" + "a" * 42,
        "token_type": "Bearer",
        "scope": "challenge:read contribution:read",
        "expires_in": 63072000,
        "expires_at": "2028-10-04T12:00:00Z",
    })
    assert token.scopes == ("challenge:read", "contribution:read")
    assert token.expires_at == "2028-10-04T12:00:00Z"


def test_device_token_without_scope_member() -> None:
    token = CgDeviceToken.from_dict({"access_token": "cgp_x"})
    assert token.scopes == ()


# --- scope normalization ------------------------------------------------------------------------

@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (None, None),
        ("", None),
        ("   ", None),
        ([], None),
        (["challenge:read"], "challenge:read"),
        ("challenge:read challenge:play", "challenge:read challenge:play"),
        (["challenge:read", "  challenge:play  "], "challenge:read challenge:play"),
        (["", "challenge:read", ""], "challenge:read"),
    ],
)
def test_normalize_scopes(value: Any, expected: str | None) -> None:
    assert _normalize_scopes(value) == expected


def test_all_scopes_matches_the_server_registry() -> None:
    """The server validates requested scopes and rejects unknown ones, naming the valid set in the
       error: `invalid_scope: Unknown scope: <x>. Valid scopes: challenge:read ...` (observed live,
       2026-12-15). So a typo here is a 400 at login, not a silently broader or narrower token."""
    assert set(ALL_SCOPES) == {
        "challenge:read", "challenge:play", "challenge:submit",
        "contribution:read", "contribution:write",
    }


# --- OAuth error mapping ------------------------------------------------------------------------

def test_oauth_error_authorization_pending() -> None:
    e = _oauth_error(400, {"error": "authorization_pending"})
    assert isinstance(e, CgDeviceAuthorizationPending)


def test_oauth_error_slow_down_carries_new_interval() -> None:
    e = _oauth_error(400, {"error": "slow_down", "interval": 10})
    assert isinstance(e, CgDeviceSlowDown)
    assert e.interval == 10.0


def test_oauth_error_slow_down_without_interval() -> None:
    e = _oauth_error(400, {"error": "slow_down"})
    assert isinstance(e, CgDeviceSlowDown)
    assert e.interval is None


def test_oauth_error_access_denied() -> None:
    e = _oauth_error(400, {"error": "access_denied", "error_description": "User refused."})
    assert isinstance(e, CgDeviceAccessDenied)
    assert "User refused." in str(e)


@pytest.mark.parametrize("error", ["expired_token", "invalid_grant"])
def test_oauth_error_expired_or_used(error: str) -> None:
    e = _oauth_error(400, {"error": error})
    assert isinstance(e, CgDeviceCodeExpired)
    assert e.error == error


def test_oauth_error_unknown_falls_back_to_base() -> None:
    e = _oauth_error(400, {"error": "invalid_scope", "error_description": "Bad scope."})
    assert type(e) is CgDeviceFlowError
    assert e.error == "invalid_scope"


def test_oauth_error_includes_hint_in_message() -> None:
    """The API documents `hint` as the member saying what to do next, so it belongs in the message."""
    e = _oauth_error(400, {"error": "expired_token", "hint": "Start again with POST /auth/device."})
    assert "Start again with POST /auth/device." in str(e)


def test_oauth_error_without_oauth_members() -> None:
    """A problem document with no `error` member still has to produce a usable error."""
    e = _oauth_error(503, {"title": "Service unavailable", "detail": "Try later."})
    assert type(e) is CgDeviceFlowError
    assert e.error is None
    assert "Try later." in str(e)


# --- the token as a credential axis ---------------------------------------------------------------

def test_credentials_surface_properties() -> None:
    both = CgCredentials(remember_me_cookie="1234567x", cg_session_cookie="cs", api_token="cgp_x")
    assert both.has_cookie_session and both.has_api_token and not both.is_empty

    cookies_only = CgCredentials(remember_me_cookie="1234567x", cg_session_cookie="cs")
    assert cookies_only.has_cookie_session and not cookies_only.has_api_token

    token_only = CgCredentials(api_token="cgp_x")
    assert token_only.has_api_token and not token_only.has_cookie_session
    assert not token_only.is_empty

    assert CgCredentials().is_empty


def test_usable_credentials_drops_half_a_cookie_pair_but_keeps_the_token() -> None:
    """A half-captured cookie pair is not a session; the token is independent of it."""
    result = usable_credentials(CgCredentials(remember_me_cookie="1234567x", api_token="cgp_x"))
    assert result.remember_me_cookie is None
    assert result.cg_session_cookie is None
    assert result.api_token == "cgp_x"
    assert not result.is_empty


def test_usable_credentials_of_none_is_empty() -> None:
    assert usable_credentials(None).is_empty


def test_usable_credentials_preserves_unknown_fields() -> None:
    creds = CgCredentials(api_token="cgp_x")
    creds.extra_data = {"futureField": 1}
    assert usable_credentials(creds).extra_data == {"futureField": 1}


def test_credentials_round_trip_includes_token_fields() -> None:
    creds = CgCredentials(
        remember_me_cookie="1234567x", cg_session_cookie="cs",
        api_token="cgp_x", api_token_scopes=["challenge:read"],
        api_token_expires_at="2028-10-04T12:00:00Z",
    )
    assert CgCredentials.loads(creds.saves()) == creds


def test_token_resolves_independently_of_cookies(
            fresh_store: CgCredentialsProfileStore,
            monkeypatch: pytest.MonkeyPatch,
        ) -> None:
    """Cookies from the store and a token from the environment must both survive resolution."""
    monkeypatch.delenv(REMEMBER_ME_TOKEN_ENV_VAR, raising=False)
    monkeypatch.delenv(CG_SESSION_TOKEN_ENV_VAR, raising=False)
    monkeypatch.setenv(API_TOKEN_ENV_VAR, "cgp_from_env")
    fresh_store.set_credentials(
        "default", CgCredentials(remember_me_cookie="1234567x", cg_session_cookie="cs"))
    fresh_store.commit()

    resolved = get_credentials_with_override(store=fresh_store)
    assert resolved.remember_me_cookie == "1234567x"
    assert resolved.api_token == "cgp_from_env"


def test_explicit_token_beats_environment(monkeypatch: pytest.MonkeyPatch,
                                          fresh_store: CgCredentialsProfileStore) -> None:
    monkeypatch.setenv(API_TOKEN_ENV_VAR, "cgp_from_env")
    resolved = get_credentials_with_override(store=fresh_store, api_token="cgp_explicit")
    assert resolved.api_token == "cgp_explicit"


def test_empty_token_environment_variable_is_ignored(
            monkeypatch: pytest.MonkeyPatch, fresh_store: CgCredentialsProfileStore) -> None:
    monkeypatch.setenv(API_TOKEN_ENV_VAR, "   ")
    assert get_credentials_with_override(store=fresh_store).api_token is None


def test_stored_token_scopes_are_copied_not_aliased(
            monkeypatch: pytest.MonkeyPatch, fresh_store: CgCredentialsProfileStore) -> None:
    """Mutating a resolved result must not reach back into the store's cached credentials."""
    monkeypatch.delenv(API_TOKEN_ENV_VAR, raising=False)
    fresh_store.set_credentials(
        "default", CgCredentials(api_token="cgp_x", api_token_scopes=["challenge:read"]))
    fresh_store.commit()

    resolved = get_credentials_with_override(store=fresh_store)
    assert resolved.api_token_scopes is not None
    resolved.api_token_scopes.append("challenge:submit")

    again = get_credentials_with_override(store=fresh_store)
    assert again.api_token_scopes == ["challenge:read"]


def test_token_only_profile_resolves_without_cookies(
            monkeypatch: pytest.MonkeyPatch, fresh_store: CgCredentialsProfileStore) -> None:
    """The old resolver discarded anything lacking both cookies; a token must survive alone."""
    monkeypatch.delenv(REMEMBER_ME_TOKEN_ENV_VAR, raising=False)
    monkeypatch.delenv(CG_SESSION_TOKEN_ENV_VAR, raising=False)
    monkeypatch.delenv(API_TOKEN_ENV_VAR, raising=False)
    fresh_store.set_credentials("default", CgCredentials(api_token="cgp_x"))
    fresh_store.commit()

    resolved = get_credentials_with_override(store=fresh_store)
    assert resolved.api_token == "cgp_x"
    assert not resolved.has_cookie_session


# --- what the user is told, and when ------------------------------------------------------------
#
# The approval code is the whole security story of the device flow: comparing it against the page is
# what stops an attacker's pending request being approved instead of this one. So it has to be
# shown, shown legibly, and still be on screen at the moment it has to be compared.


AUTHORIZATION = CgDeviceAuthorization.from_dict({
    "device_code": "d" * 40,
    "user_code": "KZBV-CKGM",
    "verification_uri": "https://www.codingame.com/authorize",
    "verification_uri_complete": "https://www.codingame.com/authorize?code=KZBV-CKGM",
})


def test_the_prompt_shows_the_code_and_the_url(capsys: pytest.CaptureFixture[str]) -> None:
    default_device_prompt(AUTHORIZATION)
    err = capsys.readouterr().err
    assert "KZBV-CKGM" in err
    assert "https://www.codingame.com/authorize?code=KZBV-CKGM" in err


def test_the_prompt_never_shows_the_device_code(capsys: pytest.CaptureFixture[str]) -> None:
    """The user code is for the user to compare; the device code is the secret that redeems the
       token, and printing it would put a credential on screen and in scrollback."""
    default_device_prompt(AUTHORIZATION)
    default_device_ready_prompt(AUTHORIZATION)
    err = capsys.readouterr().err
    assert AUTHORIZATION.device_code not in err


def test_the_code_gets_a_line_of_its_own(capsys: pytest.CaptureFixture[str]) -> None:
    """It can only be compared if it is legible. Buried mid-sentence next to a URL that also ends
       in the same string, it is not."""
    default_device_prompt(AUTHORIZATION)
    lines = [line.strip() for line in capsys.readouterr().err.splitlines()]
    assert any(line.startswith("Approval code:") and "KZBV-CKGM" in line for line in lines)


def test_the_code_is_repeated_once_the_page_is_open(capsys: pytest.CaptureFixture[str]) -> None:
    """The first prompt necessarily precedes the browser, and Chromium takes seconds to start and
       then covers the terminal. Without this the code is scrolled off behind the dialog that needs
       it."""
    default_device_ready_prompt(AUTHORIZATION)
    err = capsys.readouterr().err
    assert "KZBV-CKGM" in err
    assert "Accept" in err


@pytest.mark.parametrize("prompt", [default_device_prompt, default_device_ready_prompt])
def test_the_prompts_go_to_stderr_not_stdout(
            prompt: Any, capsys: pytest.CaptureFixture[str]) -> None:
    """`cg` output gets piped; instructions must not contaminate a command's real output."""
    prompt(AUTHORIZATION)
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "KZBV-CKGM" in captured.err


@pytest.mark.parametrize("prompt", [default_device_prompt, default_device_ready_prompt])
def test_the_prompts_flush(prompt: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """Python block-buffers stderr whenever it is not a terminal, so an unflushed prompt arrives
       after the approval it was meant to guide -- including into any log the user is teeing to."""
    flushed: list[bool] = []

    class RecordingStream:
        def write(self, text: str) -> int:
            return len(text)

        def flush(self) -> None:
            flushed.append(True)

    monkeypatch.setattr(sys, "stderr", RecordingStream())
    prompt(AUTHORIZATION)
    assert flushed, "the prompt must flush stderr, which is block-buffered when piped"
