"""Tests for the API token credential: its format, its storage, and how it is obtained.

The token and the session cookies are two independent credentials. They authenticate different
CodinGame API surfaces, are obtained by different flows, and fail on unrelated schedules -- a token
stays good until it is revoked, while a cookie session goes stale on its own. So acquiring,
verifying or discarding either must never disturb the other, which is most of what is tested here.

Pure/local: the credentials store is in-memory and the HTTP client is stubbed, so nothing here
touches the real profile or the network.
"""

from __future__ import annotations

from typing import Any

import pytest

from codingame_tools.client.common.raw_client import (
    CgAuthenticationError,
    CgClientHttpError,
    CgRateLimitedError,
    CgRawClient,
    CgUnauthenticatedError,
)
from codingame_tools.credentials.api_token import CgApiTokenError, async_cg_accept_api_token
from codingame_tools.credentials.cg_credentials import (
    API_TOKEN_BODY_LENGTH,
    API_TOKEN_PREFIX,
    CgCredentials,
    CgTokenDisposition,
    clear_api_token,
    clear_cookie_session,
    decide_token_disposition,
    get_in_memory_credentials_store,
    looks_like_api_token,
    normalize_api_token,
    store_api_token,
    store_cookie_session,
)

GOOD_TOKEN = API_TOKEN_PREFIX + "a1" * (API_TOKEN_BODY_LENGTH // 2)
OTHER_TOKEN = API_TOKEN_PREFIX + "b2" * (API_TOKEN_BODY_LENGTH // 2)
REMEMBER_ME = "1486857" + "x" * 32
CG_SESSION = "s" * 36


def fresh_store(credentials: CgCredentials | None = None) -> Any:
    """An isolated in-memory store, optionally pre-seeded for the `sammck` profile."""
    store = get_in_memory_credentials_store()
    store.set_credentials("p", credentials)
    store.commit()
    return store


# --- token format ----------------------------------------------------------------------------


@pytest.mark.parametrize("raw,expected", [
    (f"{GOOD_TOKEN}\n", GOOD_TOKEN),
    (f"  {GOOD_TOKEN}  ", GOOD_TOKEN),
    # A token copied out of a wrapped terminal can arrive split across lines.
    (GOOD_TOKEN[:20] + "\n" + GOOD_TOKEN[20:], GOOD_TOKEN),
    ("", ""),
])
def test_a_pasted_token_is_cleaned_up(raw: str, expected: str) -> None:
    assert normalize_api_token(raw) == expected


@pytest.mark.parametrize("token,ok", [
    (GOOD_TOKEN, True),
    (GOOD_TOKEN.upper(), False),                              # prefix is lowercase
    ("cgx_" + "a" * API_TOKEN_BODY_LENGTH, False),            # wrong prefix
    (API_TOKEN_PREFIX + "a" * (API_TOKEN_BODY_LENGTH - 1), False),  # truncated paste
    (API_TOKEN_PREFIX + "a" * (API_TOKEN_BODY_LENGTH + 1), False),
    (API_TOKEN_PREFIX + "a" * (API_TOKEN_BODY_LENGTH - 1) + "-", False),  # not alphanumeric
    (API_TOKEN_PREFIX + "a" * (API_TOKEN_BODY_LENGTH - 1) + "é", False),  # not ASCII
    ("", False),
])
def test_token_shape_is_recognized(token: str, ok: bool) -> None:
    """A local sanity check on a paste, not an authorization decision -- only the server can say
       whether a token is real, which is why a bad shape warns rather than refuses."""
    assert looks_like_api_token(token) is ok


# --- the two credentials are stored and discarded independently --------------------------------


def test_storing_a_token_leaves_the_cookies_alone() -> None:
    store = fresh_store(CgCredentials(remember_me_cookie=REMEMBER_ME, cg_session_cookie=CG_SESSION))

    result = store_api_token(GOOD_TOKEN, profile_name="p", store=store)

    assert result.api_token == GOOD_TOKEN
    assert result.remember_me_cookie == REMEMBER_ME
    assert result.cg_session_cookie == CG_SESSION
    assert result.has_cookie_session and result.has_api_token


def test_storing_a_token_into_an_empty_profile_works() -> None:
    result = store_api_token(GOOD_TOKEN, profile_name="p", store=fresh_store())
    assert result.api_token == GOOD_TOKEN
    assert result.has_cookie_session is False


def test_replacing_a_token_clears_its_stale_scopes_and_expiry() -> None:
    """A token pasted from the website comes with neither, and carrying the previous token's over
       would describe the new one wrongly."""
    store = fresh_store(CgCredentials(
        api_token=OTHER_TOKEN, api_token_scopes=["challenge:read"],
        api_token_expires_at="2028-01-01T00:00:00Z"))

    result = store_api_token(GOOD_TOKEN, profile_name="p", store=store)

    assert result.api_token == GOOD_TOKEN
    assert result.api_token_scopes is None
    assert result.api_token_expires_at is None


def test_clearing_the_token_keeps_the_cookies() -> None:
    """What to do on a 401 from `/api/v1/`: the token is revoked, the cookies are unaffected."""
    store = fresh_store(CgCredentials(
        remember_me_cookie=REMEMBER_ME, cg_session_cookie=CG_SESSION,
        api_token=GOOD_TOKEN, api_token_scopes=["challenge:read"],
        api_token_expires_at="2028-01-01T00:00:00Z"))

    result = clear_api_token(profile_name="p", store=store)

    assert result.has_api_token is False
    assert result.api_token_scopes is None
    assert result.api_token_expires_at is None
    assert result.has_cookie_session is True


def test_clearing_the_cookies_keeps_the_token() -> None:
    """The mirror: a cookie session going stale is no reason to throw away a token that does not
       expire and would have to be created by hand again."""
    store = fresh_store(CgCredentials(
        remember_me_cookie=REMEMBER_ME, cg_session_cookie=CG_SESSION, api_token=GOOD_TOKEN))

    result = clear_cookie_session(profile_name="p", store=store)

    assert result.has_cookie_session is False
    assert result.api_token == GOOD_TOKEN


def test_the_store_really_persists_what_was_set() -> None:
    """Guards against the helpers mutating a copy: they read-modify-write through the store."""
    store = fresh_store(CgCredentials(remember_me_cookie=REMEMBER_ME, cg_session_cookie=CG_SESSION))
    _ = store_api_token(GOOD_TOKEN, profile_name="p", store=store)

    reloaded = store.get_credentials("p")

    assert reloaded is not None
    assert reloaded.api_token == GOOD_TOKEN
    assert reloaded.remember_me_cookie == REMEMBER_ME


# --- verifying a token, three ways -------------------------------------------------------------


class StubClient(CgRawClient):
    """A client whose `/api/v1/` call answers however the test wants."""

    def __init__(self, answer: Any) -> None:
        super().__init__(profile_name=None)
        self._answer = answer

    async def api_request(self, method: str, path: str, **kwargs: Any) -> Any:
        if isinstance(self._answer, Exception):
            raise self._answer
        return self._answer


async def test_a_working_token_validates() -> None:
    async with StubClient({"nickname": "sammck"}) as client:
        client.set_api_token(GOOD_TOKEN)
        assert await client.validate_api_token() == {"nickname": "sammck"}
        assert await client.api_token_is_valid() is True


async def test_a_rejected_token_is_invalid() -> None:
    async with StubClient(CgUnauthenticatedError.from_status(401)) as client:
        client.set_api_token(GOOD_TOKEN)
        with pytest.raises(CgAuthenticationError, match="Invalid CodinGame API token"):
            await client.validate_api_token()
        assert await client.api_token_is_valid() is False


async def test_a_throttled_check_is_inconclusive_rather_than_invalid() -> None:
    """The distinction the whole three-way answer exists for: discarding a good token because the
       server had a bad minute would make the user create another one for nothing."""
    async with StubClient(CgRateLimitedError.from_status(429)) as client:
        client.set_api_token(GOOD_TOKEN)
        with pytest.raises(CgClientHttpError):
            await client.validate_api_token()
        assert await client.api_token_is_valid() is None


async def test_a_failing_server_is_inconclusive_too() -> None:
    async with StubClient(CgClientHttpError.from_status(503)) as client:
        client.set_api_token(GOOD_TOKEN)
        assert await client.api_token_is_valid() is None


async def test_a_token_refused_on_scope_is_still_a_valid_token() -> None:
    """403 means the token authenticated and was then refused on scope grounds, which answers the
       question asked: it is real. Treating it as invalid would discard a working token."""
    async with StubClient(CgClientHttpError.from_status(403)) as client:
        client.set_api_token(GOOD_TOKEN)
        assert await client.validate_api_token() == {}
        assert await client.api_token_is_valid() is True


async def test_no_token_is_not_a_valid_token() -> None:
    async with StubClient({"nickname": "sammck"}) as client:
        with pytest.raises(CgAuthenticationError, match="no API token to validate"):
            await client.validate_api_token()
        assert await client.api_token_is_valid() is False


# --- the paste flow -----------------------------------------------------------------------------


async def paste(
            token: str,
            *,
            verify: Any = None,
            store: Any = None,
        ) -> CgCredentials:
    """Run the accept flow with the paste scripted.

       No browser is involved: CodinGame's token settings page cannot create a token, so this path
       only ever accepts one the user already has. Creating one is the device flow."""
    return await async_cg_accept_api_token(
            profile_name="p",
            prompt=lambda: None,
            reader=lambda: token,
            verify=verify,
            store=store if store is not None else fresh_store(),
        )


async def test_a_verified_paste_is_stored() -> None:
    async def verify(token: str) -> bool:
        assert token == GOOD_TOKEN
        return True

    assert (await paste(GOOD_TOKEN, verify=verify)).api_token == GOOD_TOKEN


async def test_a_pasted_token_keeps_the_profile_cookies() -> None:
    store = fresh_store(CgCredentials(remember_me_cookie=REMEMBER_ME, cg_session_cookie=CG_SESSION))
    result = await paste(GOOD_TOKEN, store=store)
    assert result.api_token == GOOD_TOKEN
    assert result.remember_me_cookie == REMEMBER_ME


async def test_a_rejected_paste_is_not_stored() -> None:
    async def verify(token: str) -> bool:
        return False

    store = fresh_store()
    with pytest.raises(CgApiTokenError, match="rejected that API token"):
        await paste(GOOD_TOKEN, verify=verify, store=store)
    stored = store.get_credentials("p")
    assert stored is None or not stored.has_api_token


async def test_an_unverifiable_paste_is_stored_anyway() -> None:
    """A server that could not answer is not a server that said no. Refusing here would turn an
       outage into "your token is bad", and send the user to create another that also fails."""
    async def verify(token: str) -> None:
        return None

    assert (await paste(GOOD_TOKEN, verify=verify)).api_token == GOOD_TOKEN


async def test_an_empty_paste_is_refused() -> None:
    with pytest.raises(CgApiTokenError, match="No API token was entered"):
        await paste("")


async def test_whitespace_around_a_paste_is_tolerated() -> None:
    """A trailing newline from a browser copy must not become part of the token."""
    assert (await paste(f"  {GOOD_TOKEN}\n")).api_token == GOOD_TOKEN


async def test_a_misshapen_paste_is_still_offered_to_the_server() -> None:
    """Only the server can say whether a token is real, and the format could change. A bad shape
       warns; it does not refuse."""
    seen: list[str] = []

    async def verify(token: str) -> bool:
        seen.append(token)
        return True

    result = await paste("cgx_nonsense", verify=verify)
    assert seen == ["cgx_nonsense"]
    assert result.api_token == "cgx_nonsense"


# --- what to do with a token that is already there ----------------------------------------------


@pytest.mark.parametrize("has_token,valid,force,expected", [
    # Nothing stored: get one.
    (False, None,  False, CgTokenDisposition.ACQUIRE),
    (False, None,  True,  CgTokenDisposition.ACQUIRE),
    # Stored and working: leave it alone. The user is not asked for anything.
    (True,  True,  False, CgTokenDisposition.KEEP),
    # Stored and rejected: replace it. "Has a token" must not mean "has a working token".
    (True,  False, False, CgTokenDisposition.REPLACE),
    # Stored but unverifiable: keep it. An outage is not evidence the token is bad, and replacing
    # it would send the user to create another that fails the same way.
    (True,  None,  False, CgTokenDisposition.KEEP),
    # --force replaces regardless of what the check said.
    (True,  True,  True,  CgTokenDisposition.REPLACE),
    (True,  None,  True,  CgTokenDisposition.REPLACE),
])
def test_token_disposition_policy(
            has_token: bool, valid: bool | None, force: bool, expected: CgTokenDisposition) -> None:
    assert decide_token_disposition(has_token=has_token, valid=valid, force=force) is expected


def test_an_unverifiable_token_is_kept_but_a_rejected_one_is_not() -> None:
    """Stated as its own test because these two are the ones that are easy to get wrong in
       opposite directions, and they differ only in `valid`."""
    assert decide_token_disposition(has_token=True, valid=None) is CgTokenDisposition.KEEP
    assert decide_token_disposition(has_token=True, valid=False) is CgTokenDisposition.REPLACE


async def test_a_token_already_in_hand_skips_the_prompt() -> None:
    """The `--api-token TOKEN` path: same checks, nothing read from the terminal."""
    asked = False

    def reader() -> str:
        nonlocal asked
        asked = True
        return "cgp_should_not_be_read"

    async def verify(token: str) -> bool:
        return True

    result = await async_cg_accept_api_token(
            profile_name="p", token=f"  {GOOD_TOKEN}\n", reader=reader,
            prompt=lambda: None, verify=verify, store=fresh_store())

    assert result.api_token == GOOD_TOKEN
    assert asked is False


# --- a cookie login must not discard the API token ----------------------------------------------
#
# This is the symmetric half of `store_api_token`, and it was missing: the browser and manual login
# paths each built a fresh `CgCredentials` from the two cookies and wrote it over the profile, so
# every `cg login` silently discarded the profile's API token -- including, on the same run, the
# token that login had just finished obtaining. Nothing failed visibly; the next `/api/v1/` command
# simply had no credential.

def test_storing_a_cookie_session_keeps_the_api_token() -> None:
    store = get_in_memory_credentials_store()
    _ = store_api_token(GOOD_TOKEN, scopes=["challenge:read"], expires_at="2028-01-01T00:00:00Z",
                        profile_name="cookie_rmw", store=store)
    credentials = store_cookie_session(
            "0000001secret", "session", profile_name="cookie_rmw", store=store)
    assert credentials.remember_me_cookie == "0000001secret"
    assert credentials.cg_session_cookie == "session"
    # The whole point:
    assert credentials.api_token == GOOD_TOKEN
    assert credentials.api_token_scopes == ["challenge:read"]
    assert credentials.api_token_expires_at == "2028-01-01T00:00:00Z"


def test_storing_a_cookie_session_replaces_an_older_one() -> None:
    store = get_in_memory_credentials_store()
    _ = store_cookie_session("0000001old", "old", profile_name="cookie_replace", store=store)
    credentials = store_cookie_session("0000001new", "new", profile_name="cookie_replace", store=store)
    assert credentials.remember_me_cookie == "0000001new"
    assert credentials.cg_session_cookie == "new"


def test_storing_a_cookie_session_on_a_fresh_profile_works() -> None:
    store = get_in_memory_credentials_store()
    credentials = store_cookie_session("0000001secret", "s", profile_name="cookie_fresh", store=store)
    assert credentials.has_cookie_session
    assert not credentials.has_api_token


def test_the_two_writers_are_symmetric() -> None:
    """Either order of the two logins must end with both credentials present. Asserted as a pair
       because the asymmetry is exactly what was wrong: the token side read-modify-wrote and the
       cookie side overwrote."""
    for name, first_token in (("token_then_cookies", True), ("cookies_then_token", False)):
        store = get_in_memory_credentials_store()
        if first_token:
            _ = store_api_token(GOOD_TOKEN, profile_name=name, store=store)
            credentials = store_cookie_session("0000001secret", "s", profile_name=name, store=store)
        else:
            _ = store_cookie_session("0000001secret", "s", profile_name=name, store=store)
            credentials = store_api_token(GOOD_TOKEN, profile_name=name, store=store)
        assert credentials.has_cookie_session, name
        assert credentials.has_api_token, name
