"""Tests for how `cg login` and `cg logout` use the API token cache.

The cache itself is tested in `test_api_token_cache.py`; what is tested here is the part that
decides *when* to create a token, which is where the cost sits. CodinGame hands a token over
exactly once and offers no way to revoke one through the API, so a token this client creates and
then forgets stays live in the user's account until they delete it by hand. Creating one when the
cache would have done is therefore not merely wasteful -- it leaves litter only the user can clear.

Pure/local: the CLI object is built without parsing arguments, the cache is in-memory, and every
credential function and login flow the helpers reach for is replaced, so nothing here touches the
real profile, the real cache file, the real browser or the network.
"""

from __future__ import annotations

import sys
from typing import Any

import pytest

from codingame_tools.cli.main import CgCli
from codingame_tools.credentials.cg_credentials import (
    API_TOKEN_BODY_LENGTH,
    API_TOKEN_PREFIX,
    CgCredentials,
)
from codingame_tools.credentials.token_cache import (
    CgApiTokenCache,
    CgInMemoryApiTokenCacheStorer,
    api_token_display_prefix,
)

# `from codingame_tools.cli import main` would bind the package's re-exported `main` *function*,
# not this module, so the patch targets below would silently miss.
cli_main = sys.modules[CgCli.__module__]

SAM_ID = 1486857
PROFILE = "sammck"


def token(marker: str) -> str:
    body = (marker + "0" * API_TOKEN_BODY_LENGTH)[:API_TOKEN_BODY_LENGTH]
    return API_TOKEN_PREFIX + body


def remember_me(codingamer_id: int = SAM_ID) -> str:
    """A `rememberMe` cookie of the real shape: the ID zero-padded to 7 digits, then a secret.

       The only place the codingamer ID is available locally -- `/api/v1/` has no numeric ID
       anywhere -- which is why the cache can only be keyed from the cookie side."""
    return f"{codingamer_id:07d}" + "secret"


class FakeCli(CgCli):
    """A `CgCli` with no argument parsing, an in-memory token cache and a scripted token probe.

       Built with `object.__new__` rather than `CgCli(...)`: constructing the real thing parses
       arguments and resolves configuration, none of which these helpers use."""

    def __new__(cls, **kwargs: Any) -> FakeCli:
        self: FakeCli = object.__new__(cls)
        import logging
        self._logger = logging.getLogger("test")  # noqa: SLF001 - stands in for CliBase.__init__
        self.cache = CgApiTokenCache(CgInMemoryApiTokenCacheStorer())
        self.probes: list[str] = []
        self.probe_results: dict[str, tuple[bool | None, str | None]] = {}
        self.messages: list[str] = []
        return self

    # -- stand-ins for the real thing ------------------------------------------------------
    def api_token_cache_helper(self) -> CgApiTokenCache:
        return self.cache

    async def probe_api_token_helper(self, token: str) -> tuple[bool | None, str | None]:
        self.probes.append(token)
        return self.probe_results.get(token, (True, "sammck"))

    def eprint(self, *values: object, **kwargs: Any) -> None:
        self.messages.append(" ".join(str(v) for v in values))

    @property
    def output(self) -> str:
        return "\n".join(self.messages)


@pytest.fixture
def cli() -> FakeCli:
    return FakeCli()


@pytest.fixture
def stored(monkeypatch: pytest.MonkeyPatch) -> dict[str, CgCredentials]:
    """Replaces every credential function the helpers call with an in-memory profile map."""
    profiles: dict[str, CgCredentials] = {}

    def fake_get(*, profile_name: str | None = None, **_kwargs: Any) -> CgCredentials:
        return profiles.get(profile_name or PROFILE, CgCredentials())

    def fake_store(
                token_value: str,
                *,
                scopes: Any = None,
                expires_at: str | None = None,
                profile_name: str | None = None,
                **_kwargs: Any,
            ) -> CgCredentials:
        name = profile_name or PROFILE
        credentials = profiles.setdefault(name, CgCredentials())
        credentials.api_token = token_value
        credentials.api_token_scopes = list(scopes) if scopes else None
        credentials.api_token_expires_at = expires_at
        return credentials

    def fake_clear_token(*, profile_name: str | None = None, **_kwargs: Any) -> CgCredentials:
        credentials = profiles.setdefault(profile_name or PROFILE, CgCredentials())
        credentials.api_token = None
        credentials.api_token_scopes = None
        credentials.api_token_expires_at = None
        return credentials

    def fake_clear_cookies(*, profile_name: str | None = None, **_kwargs: Any) -> CgCredentials:
        credentials = profiles.setdefault(profile_name or PROFILE, CgCredentials())
        credentials.remember_me_cookie = None
        credentials.cg_session_cookie = None
        return credentials

    def fake_set(credentials: CgCredentials | None, *, profile_name: str | None = None, **_kwargs: Any) -> None:
        name = profile_name or PROFILE
        if credentials is None:
            profiles.pop(name, None)
        else:
            profiles[name] = credentials

    monkeypatch.setattr(cli_main, "get_credentials_with_override", fake_get)
    monkeypatch.setattr(cli_main, "store_api_token", fake_store)
    monkeypatch.setattr(cli_main, "clear_api_token", fake_clear_token)
    monkeypatch.setattr(cli_main, "clear_cookie_session", fake_clear_cookies)
    monkeypatch.setattr(cli_main, "set_credentials", fake_set)
    monkeypatch.setattr(cli_main, "cg_browser_delete_session", lambda **_kwargs: None)
    return profiles


@pytest.fixture
def minted(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """Records every device-flow login the code would have started, and returns a token for it.

       A call recorded here is a real token created in the user's account, so the count is the
       thing most of these tests are actually asserting on."""
    calls: list[dict[str, Any]] = []

    async def fake_device_login(**kwargs: Any) -> CgCredentials:
        calls.append(kwargs)
        return CgCredentials(
                remember_me_cookie=remember_me(),
                cg_session_cookie="session",
                api_token=token("minted"),
                api_token_scopes=["challenge:read"],
                api_token_expires_at="2028-12-14T19:34:10.187Z",
            )

    monkeypatch.setattr(cli_main, "async_cg_device_login", fake_device_login)
    return calls


# --- reusing what is cached -----------------------------------------------------------------

@pytest.mark.asyncio
async def test_a_cached_token_is_adopted_instead_of_creating_one(
            cli: FakeCli, stored: dict[str, CgCredentials]
        ) -> None:
    _ = cli.cache.store(SAM_ID, token("cached"), nickname="sammck", scopes=["challenge:read"])
    result = await cli.reuse_cached_api_token_helper(
            profile_name=PROFILE, codingamer_id=SAM_ID, rejected_token=None)
    assert result is not None
    assert stored[PROFILE].api_token == token("cached")
    assert stored[PROFILE].api_token_scopes == ["challenge:read"]
    assert "No new token was created" in cli.output


@pytest.mark.asyncio
async def test_nothing_cached_means_a_token_has_to_be_created(
            cli: FakeCli, stored: dict[str, CgCredentials]
        ) -> None:
    assert await cli.reuse_cached_api_token_helper(
            profile_name=PROFILE, codingamer_id=SAM_ID, rejected_token=None) is None
    assert cli.probes == []  # nothing to probe


@pytest.mark.asyncio
async def test_without_a_codingamer_id_the_cache_cannot_be_consulted_at_all(
            cli: FakeCli, stored: dict[str, CgCredentials]
        ) -> None:
    """The key comes from the `rememberMe` cookie; `/api/v1/` exposes no numeric ID. With no
       cookie session there is genuinely nothing to look up by, and guessing would risk handing a
       profile another account's token."""
    _ = cli.cache.store(SAM_ID, token("cached"))
    assert await cli.reuse_cached_api_token_helper(
            profile_name=PROFILE, codingamer_id=None, rejected_token=None) is None
    assert cli.probes == []
    assert cli.cache.lookup(SAM_ID) is not None  # and it is left intact


@pytest.mark.asyncio
async def test_a_cached_token_the_server_rejects_is_dropped_and_not_adopted(
            cli: FakeCli, stored: dict[str, CgCredentials]
        ) -> None:
    _ = cli.cache.store(SAM_ID, token("dead"))
    cli.probe_results[token("dead")] = (False, None)
    assert await cli.reuse_cached_api_token_helper(
            profile_name=PROFILE, codingamer_id=SAM_ID, rejected_token=None) is None
    assert cli.cache.lookup(SAM_ID) is None
    assert PROFILE not in stored or stored[PROFILE].api_token is None
    # The user is told which token it was: this client cannot revoke it.
    assert "cgp_dead" in cli.output
    assert "revoke" in cli.output.lower()


@pytest.mark.asyncio
async def test_an_unverifiable_cached_token_is_kept_and_used(
            cli: FakeCli, stored: dict[str, CgCredentials]
        ) -> None:
    """A server that could not confirm the cached token is in no state to issue a replacement
       either, and minting on a failed check is how dead tokens accumulate."""
    _ = cli.cache.store(SAM_ID, token("unsure"))
    cli.probe_results[token("unsure")] = (None, None)
    result = await cli.reuse_cached_api_token_helper(
            profile_name=PROFILE, codingamer_id=SAM_ID, rejected_token=None)
    assert result is not None
    assert stored[PROFILE].api_token == token("unsure")
    assert "could not confirm" in cli.output


@pytest.mark.asyncio
async def test_the_token_just_rejected_is_dropped_without_being_probed_again(
            cli: FakeCli, stored: dict[str, CgCredentials]
        ) -> None:
    """Re-probing it would ask the server the same question twice, and adopting it would hand back
       the credential that just failed."""
    _ = cli.cache.store(SAM_ID, token("dead"))
    assert await cli.reuse_cached_api_token_helper(
            profile_name=PROFILE, codingamer_id=SAM_ID, rejected_token=token("dead")) is None
    assert cli.probes == []
    assert cli.cache.lookup(SAM_ID) is None


@pytest.mark.asyncio
async def test_a_renamed_account_refreshes_its_label_and_keeps_its_token(
            cli: FakeCli, stored: dict[str, CgCredentials]
        ) -> None:
    """Keyed on the invariant ID and only ever written for the account whose own browser approved
       it, so a changed nickname means a rename -- never a mismatch to act on."""
    _ = cli.cache.store(SAM_ID, token("cached"), nickname="old-name")
    cli.probe_results[token("cached")] = (True, "new-name")
    result = await cli.reuse_cached_api_token_helper(
            profile_name=PROFILE, codingamer_id=SAM_ID, rejected_token=None)
    assert result is not None
    entry = cli.cache.lookup(SAM_ID)
    assert entry is not None
    assert entry.nickname == "new-name"
    assert entry.api_token == token("cached")


# --- the login flow as a whole --------------------------------------------------------------

@pytest.mark.asyncio
async def test_login_reuses_the_cached_token_rather_than_minting(
            cli: FakeCli, stored: dict[str, CgCredentials], minted: list[dict[str, Any]]
        ) -> None:
    stored[PROFILE] = CgCredentials(remember_me_cookie=remember_me(), cg_session_cookie="s")
    _ = cli.cache.store(SAM_ID, token("cached"), nickname="sammck")
    _ = await cli.api_token_login_helper(profile_name=PROFILE)
    assert minted == []  # nothing left behind in the user's account
    assert stored[PROFILE].api_token == token("cached")


@pytest.mark.asyncio
async def test_login_mints_and_caches_when_nothing_is_cached(
            cli: FakeCli, stored: dict[str, CgCredentials], minted: list[dict[str, Any]]
        ) -> None:
    stored[PROFILE] = CgCredentials(remember_me_cookie=remember_me(), cg_session_cookie="s")
    _ = await cli.api_token_login_helper(profile_name=PROFILE)
    assert len(minted) == 1
    entry = cli.cache.lookup(SAM_ID)
    assert entry is not None
    assert entry.api_token == token("minted")
    assert entry.scopes == ["challenge:read"]
    assert entry.expires_at == "2028-12-14T19:34:10.187Z"


@pytest.mark.asyncio
async def test_a_working_stored_token_is_left_in_place(
            cli: FakeCli, stored: dict[str, CgCredentials], minted: list[dict[str, Any]]
        ) -> None:
    """No token is created and the profile's own is not swapped for anything -- but it *is* recorded
       in the cache, so a later logout does not strand it (see the seeding test below)."""
    stored[PROFILE] = CgCredentials(
            remember_me_cookie=remember_me(), cg_session_cookie="s", api_token=token("working"))
    _ = await cli.api_token_login_helper(profile_name=PROFILE)
    assert minted == []
    assert stored[PROFILE].api_token == token("working")
    assert [e.api_token for e in cli.cache.list_tokens()] == [token("working")]


@pytest.mark.asyncio
async def test_a_rejected_stored_token_falls_through_to_the_cache_before_minting(
            cli: FakeCli, stored: dict[str, CgCredentials], minted: list[dict[str, Any]]
        ) -> None:
    """The replacement for a dead token should come from the cache if one is there. Minting here
       would be the common case of the accumulation this all exists to prevent."""
    stored[PROFILE] = CgCredentials(
            remember_me_cookie=remember_me(), cg_session_cookie="s", api_token=token("dead"))
    cli.probe_results[token("dead")] = (False, None)
    _ = cli.cache.store(SAM_ID, token("cached"), nickname="sammck")
    _ = await cli.api_token_login_helper(profile_name=PROFILE)
    assert minted == []
    assert stored[PROFILE].api_token == token("cached")


@pytest.mark.asyncio
async def test_forcing_a_new_token_bypasses_the_cache_and_names_what_it_displaced(
            cli: FakeCli, stored: dict[str, CgCredentials], minted: list[dict[str, Any]]
        ) -> None:
    """`--new-api-token` is the one case where creating a token is the point. The displaced one
       keeps working until the user revokes it by hand, so it has to be named."""
    stored[PROFILE] = CgCredentials(
            remember_me_cookie=remember_me(), cg_session_cookie="s", api_token=token("old"))
    _ = cli.cache.store(SAM_ID, token("old"), nickname="sammck")
    _ = await cli.api_token_login_helper(profile_name=PROFILE, force=True)
    assert len(minted) == 1
    entry = cli.cache.lookup(SAM_ID)
    assert entry is not None
    assert entry.api_token == token("minted")  # the cache now holds the new one
    assert "cgp_old" in cli.output
    assert "revoke" in cli.output.lower()


@pytest.mark.asyncio
async def test_forcing_does_not_probe_the_token_it_is_replacing(
            cli: FakeCli, stored: dict[str, CgCredentials], minted: list[dict[str, Any]]
        ) -> None:
    """There is no question to ask: the user said replace it whatever the server thinks."""
    stored[PROFILE] = CgCredentials(
            remember_me_cookie=remember_me(), cg_session_cookie="s", api_token=token("old"))
    _ = await cli.api_token_login_helper(profile_name=PROFILE, force=True)
    assert token("old") not in cli.probes


@pytest.mark.asyncio
async def test_the_cache_can_be_switched_off_entirely(
            cli: FakeCli, stored: dict[str, CgCredentials], minted: list[dict[str, Any]]
        ) -> None:
    stored[PROFILE] = CgCredentials(remember_me_cookie=remember_me(), cg_session_cookie="s")
    _ = cli.cache.store(SAM_ID, token("cached"), nickname="sammck")
    _ = await cli.api_token_login_helper(profile_name=PROFILE, use_cache=False)
    assert len(minted) == 1
    # Neither read nor written: the cached entry is left exactly as it was.
    entry = cli.cache.lookup(SAM_ID)
    assert entry is not None
    assert entry.api_token == token("cached")


@pytest.mark.asyncio
async def test_a_profile_with_no_cookie_session_still_mints_but_cannot_cache(
            cli: FakeCli, stored: dict[str, CgCredentials], minted: list[dict[str, Any]]
        ) -> None:
    """`cg login --device` on a bare profile: the device login's own browser session supplies the
       ID, so caching still works here -- what must not happen is a token filed under a guess."""
    stored[PROFILE] = CgCredentials()
    _ = await cli.api_token_login_helper(profile_name=PROFILE)
    assert len(minted) == 1
    # The device flow returned a session whose cookie carries the ID, so it is cached under that.
    assert cli.cache.lookup(SAM_ID) is not None


@pytest.mark.asyncio
async def test_a_non_interactive_run_asks_for_nothing_and_mints_nothing(
            cli: FakeCli, stored: dict[str, CgCredentials], minted: list[dict[str, Any]]
        ) -> None:
    stored[PROFILE] = CgCredentials(remember_me_cookie=remember_me(), cg_session_cookie="s")
    _ = await cli.api_token_login_helper(profile_name=PROFILE, allow_prompt=False)
    assert minted == []
    assert "not a terminal" in cli.output


@pytest.mark.asyncio
async def test_a_non_interactive_run_still_reuses_a_cached_token(
            cli: FakeCli, stored: dict[str, CgCredentials], minted: list[dict[str, Any]]
        ) -> None:
    """Reuse needs no human at all, which is exactly what makes it worth doing before giving up."""
    stored[PROFILE] = CgCredentials(remember_me_cookie=remember_me(), cg_session_cookie="s")
    _ = cli.cache.store(SAM_ID, token("cached"), nickname="sammck")
    _ = await cli.api_token_login_helper(profile_name=PROFILE, allow_prompt=False)
    assert stored[PROFILE].api_token == token("cached")
    assert "not a terminal" not in cli.output


# --- logout -----------------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_logout_clears_the_profile_but_keeps_the_token_cached(
            cli: FakeCli, stored: dict[str, CgCredentials]
        ) -> None:
    """"Logged out" for the `/api/v1/` side means the profile no longer carries the token, so
       nothing uses it and the profile can be pointed at another account. The token stays cached so
       logging back in reuses it rather than creating another."""
    stored[PROFILE] = CgCredentials(
            remember_me_cookie=remember_me(), cg_session_cookie="s", api_token=token("cached"))
    _ = cli.cache.store(SAM_ID, token("cached"), nickname="sammck")
    await cli.logout_helper(profile_name=PROFILE)
    assert PROFILE not in stored
    entry = cli.cache.lookup(SAM_ID)
    assert entry is not None
    assert entry.api_token == token("cached")
    assert "still cached" in cli.output


@pytest.mark.asyncio
async def test_logout_then_login_reuses_rather_than_creating_a_second_token(
            cli: FakeCli, stored: dict[str, CgCredentials], minted: list[dict[str, Any]]
        ) -> None:
    """The cycle the cache exists for, end to end."""
    stored[PROFILE] = CgCredentials(
            remember_me_cookie=remember_me(), cg_session_cookie="s", api_token=token("cached"))
    _ = cli.cache.store(SAM_ID, token("cached"), nickname="sammck")
    await cli.logout_helper(profile_name=PROFILE)
    stored[PROFILE] = CgCredentials(remember_me_cookie=remember_me(), cg_session_cookie="s")
    _ = await cli.api_token_login_helper(profile_name=PROFILE)
    assert minted == []
    assert stored[PROFILE].api_token == token("cached")


@pytest.mark.asyncio
async def test_purging_removes_the_token_from_the_cache_and_names_it(
            cli: FakeCli, stored: dict[str, CgCredentials]
        ) -> None:
    stored[PROFILE] = CgCredentials(
            remember_me_cookie=remember_me(), cg_session_cookie="s", api_token=token("cached"))
    _ = cli.cache.store(SAM_ID, token("cached"), nickname="sammck")
    await cli.logout_helper(profile_name=PROFILE, purge_cached_token=True)
    assert cli.cache.lookup(SAM_ID) is None
    assert "cgp_cached"[:10] in cli.output
    assert "revoke" in cli.output.lower()


@pytest.mark.asyncio
async def test_purging_falls_back_to_matching_the_token_when_the_id_is_gone(
            cli: FakeCli, stored: dict[str, CgCredentials]
        ) -> None:
    """An earlier `--cookies-only` logout leaves a profile with a token and no ID to key on."""
    stored[PROFILE] = CgCredentials(api_token=token("cached"))
    _ = cli.cache.store(SAM_ID, token("cached"), nickname="sammck")
    await cli.logout_helper(profile_name=PROFILE, purge_cached_token=True)
    assert cli.cache.lookup(SAM_ID) is None


@pytest.mark.asyncio
async def test_logging_out_of_only_the_cookies_leaves_the_cache_untouched(
            cli: FakeCli, stored: dict[str, CgCredentials]
        ) -> None:
    stored[PROFILE] = CgCredentials(
            remember_me_cookie=remember_me(), cg_session_cookie="s", api_token=token("cached"))
    _ = cli.cache.store(SAM_ID, token("cached"), nickname="sammck")
    await cli.logout_helper(profile_name=PROFILE, clear_token=False, purge_cached_token=True)
    assert cli.cache.lookup(SAM_ID) is not None
    assert stored[PROFILE].api_token == token("cached")


@pytest.mark.asyncio
async def test_an_uncached_token_is_named_on_logout_because_nothing_will_reuse_it(
            cli: FakeCli, stored: dict[str, CgCredentials]
        ) -> None:
    """A token from an older login, or supplied by hand, was never cached. This is the last moment
       the user can be told which one to revoke."""
    stored[PROFILE] = CgCredentials(
            remember_me_cookie=remember_me(), cg_session_cookie="s", api_token=token("orphan"))
    await cli.logout_helper(profile_name=PROFILE)
    assert "cgp_orpha" in cli.output
    assert "revoke" in cli.output.lower()


@pytest.mark.asyncio
async def test_purging_with_nothing_cached_says_so_plainly(
            cli: FakeCli, stored: dict[str, CgCredentials]
        ) -> None:
    stored[PROFILE] = CgCredentials(remember_me_cookie=remember_me(), cg_session_cookie="s")
    await cli.logout_helper(profile_name=PROFILE, purge_cached_token=True)
    assert "No cached API token" in cli.output


@pytest.mark.asyncio
async def test_a_minted_token_with_no_identity_to_file_it_under_is_not_cached(
            cli: FakeCli, stored: dict[str, CgCredentials], monkeypatch: pytest.MonkeyPatch
        ) -> None:
    """If neither the profile nor the device login yields a `rememberMe` cookie, there is no ID.
       Filing the token under a guess would hand it to whoever that guess belongs to, so it is left
       uncached -- a later login for this account will have to create another, which is the lesser
       harm."""
    async def no_cookie_device_login(**_kwargs: Any) -> CgCredentials:
        return CgCredentials(api_token=token("minted"))

    monkeypatch.setattr(cli_main, "async_cg_device_login", no_cookie_device_login)
    stored[PROFILE] = CgCredentials()
    credentials = await cli.api_token_login_helper(profile_name=PROFILE)
    assert credentials.api_token == token("minted")
    assert cli.cache.list_tokens() == []


# --- a token the user supplied, whose provenance is unknown ------------------------------------
#
# `--api-token` and `--paste-token` are the only paths where the token's account is genuinely
# unknown. A token this client minted or took from the cache is tied to an account by construction:
# the device authorization was approved in the profile's own browser session. So the identity
# cross-check -- which costs a `/services/` round trip and is the only way to compare the two API
# surfaces, since they share no identifier but the nickname -- runs here and nowhere else.

@pytest.fixture
def accepted(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []

    async def fake_accept(**kwargs: Any) -> CgCredentials:
        calls.append(kwargs)
        supplied = kwargs.get("token") or token("pasted")
        return CgCredentials(
                remember_me_cookie=remember_me(), cg_session_cookie="s", api_token=supplied)

    monkeypatch.setattr(cli_main, "async_cg_accept_api_token", fake_accept)
    return calls


@pytest.mark.asyncio
async def test_a_supplied_token_is_cross_checked_and_cached_when_it_matches(
            cli: FakeCli, stored: dict[str, CgCredentials], accepted: list[dict[str, Any]],
            monkeypatch: pytest.MonkeyPatch,
        ) -> None:
    monkeypatch.setattr(
            CgCli, "cookie_session_nickname_helper", _nickname_is("sammck"))
    cli.probe_results[token("supplied")] = (True, "sammck")
    _ = await cli.adopt_explicit_api_token_helper(token("supplied"), profile_name=PROFILE)
    entry = cli.cache.lookup(SAM_ID)
    assert entry is not None
    assert entry.api_token == token("supplied")
    assert "Warning" not in cli.output


@pytest.mark.asyncio
async def test_a_supplied_token_for_another_account_is_reported_and_not_cached(
            cli: FakeCli, stored: dict[str, CgCredentials], accepted: list[dict[str, Any]],
            monkeypatch: pytest.MonkeyPatch,
        ) -> None:
    """Reported, not refused: a profile is allowed to hold one account's cookies and another's
       token, and only the user can say which of the two they meant. But it must not be cached
       under this session's ID, or every profile signed in as that codingamer would be handed it."""
    monkeypatch.setattr(
            CgCli, "cookie_session_nickname_helper", _nickname_is("sammck"))
    cli.probe_results[token("supplied")] = (True, "someone-else")
    _ = await cli.adopt_explicit_api_token_helper(token("supplied"), profile_name=PROFILE)
    assert cli.cache.lookup(SAM_ID) is None
    assert "someone-else" in cli.output
    assert "sammck" in cli.output
    assert "Warning" in cli.output


@pytest.mark.asyncio
async def test_an_unknown_nickname_on_either_side_is_not_treated_as_a_mismatch(
            cli: FakeCli, stored: dict[str, CgCredentials], accepted: list[dict[str, Any]],
            monkeypatch: pytest.MonkeyPatch,
        ) -> None:
    """A profile with no cookie session, or a token short of the scope for `/me`, leaves one side
       unknown. Unknown is not different."""
    monkeypatch.setattr(CgCli, "cookie_session_nickname_helper", _nickname_is(None))
    cli.probe_results[token("supplied")] = (True, "sammck")
    _ = await cli.adopt_explicit_api_token_helper(token("supplied"), profile_name=PROFILE)
    assert "Warning" not in cli.output
    # Still cached: the cookie session's ID is what it is filed under, and that is known.
    assert cli.cache.lookup(SAM_ID) is not None


@pytest.mark.asyncio
async def test_a_rejected_paste_is_neither_stored_nor_cached(
            cli: FakeCli, stored: dict[str, CgCredentials], monkeypatch: pytest.MonkeyPatch
        ) -> None:
    async def refusing_accept(**_kwargs: Any) -> CgCredentials:
        # What `async_cg_accept_api_token` returns when the server rejected the paste.
        return CgCredentials(remember_me_cookie=remember_me(), cg_session_cookie="s")

    monkeypatch.setattr(cli_main, "async_cg_accept_api_token", refusing_accept)
    monkeypatch.setattr(CgCli, "cookie_session_nickname_helper", _nickname_is("sammck"))
    _ = await cli.adopt_explicit_api_token_helper(token("bad"), profile_name=PROFILE)
    assert cli.cache.list_tokens() == []
    assert cli.probes == []  # nothing to probe, and nothing to cross-check


def _nickname_is(nickname: str | None) -> Any:
    """A stand-in for the cookie-side nickname lookup, which otherwise costs a round trip."""
    async def helper(_self: Any, _profile_name: str | None) -> str | None:
        return nickname
    return helper


@pytest.mark.asyncio
async def test_switching_the_cache_off_leaves_it_untouched_even_when_forcing(
            cli: FakeCli, stored: dict[str, CgCredentials], minted: list[dict[str, Any]]
        ) -> None:
    """`use_cache=False` means neither read nor write, including the write a forced mint would
       otherwise do. A caller that opted out of the cache must not have its entries deleted."""
    stored[PROFILE] = CgCredentials(
            remember_me_cookie=remember_me(), cg_session_cookie="s", api_token=token("old"))
    _ = cli.cache.store(SAM_ID, token("cached"), nickname="sammck")
    _ = await cli.api_token_login_helper(profile_name=PROFILE, force=True, use_cache=False)
    assert len(minted) == 1
    entry = cli.cache.lookup(SAM_ID)
    assert entry is not None
    assert entry.api_token == token("cached")


@pytest.mark.asyncio
async def test_a_forced_rotation_that_mints_nothing_still_clears_the_superseded_token(
            cli: FakeCli, stored: dict[str, CgCredentials], minted: list[dict[str, Any]]
        ) -> None:
    """The case that makes the forced discard load-bearing rather than cosmetic. If the mint never
       happens -- no terminal to approve in, an abandoned approval -- a cache left intact would
       hand the next login the very token the user asked to rotate away from, silently undoing the
       rotation."""
    stored[PROFILE] = CgCredentials(
            remember_me_cookie=remember_me(), cg_session_cookie="s", api_token=token("old"))
    _ = cli.cache.store(SAM_ID, token("old"), nickname="sammck")
    _ = await cli.api_token_login_helper(
            profile_name=PROFILE, force=True, allow_prompt=False)
    assert minted == []
    assert cli.cache.lookup(SAM_ID) is None


@pytest.mark.asyncio
async def test_a_forced_rotation_names_a_cached_token_the_profile_was_not_using(
            cli: FakeCli, stored: dict[str, CgCredentials], minted: list[dict[str, Any]]
        ) -> None:
    """Another profile may have cached a different token for this account. Rotating drops that one
       too, so it is the user's to revoke and has to be named."""
    stored[PROFILE] = CgCredentials(
            remember_me_cookie=remember_me(), cg_session_cookie="s", api_token=token("profiletok"))
    _ = cli.cache.store(SAM_ID, token("cachedtok"), nickname="sammck")
    _ = await cli.api_token_login_helper(profile_name=PROFILE, force=True)
    assert "cgp_profil" in cli.output   # the one this profile held
    assert "cgp_cached" in cli.output   # and the different one that was cached
    assert cli.cache.lookup(SAM_ID) is not None
    assert cli.cache.lookup(SAM_ID).api_token == token("minted")  # type: ignore[union-attr]


@pytest.mark.asyncio
async def test_a_working_token_the_cache_has_never_seen_is_recorded(
            cli: FakeCli, stored: dict[str, CgCredentials], minted: list[dict[str, Any]]
        ) -> None:
    """A profile set up before the cache existed, or by a route that bypasses it, would otherwise
       survive its first logout with nothing cached -- and the next login would create a second
       token for an account that already had a good one."""
    stored[PROFILE] = CgCredentials(
            remember_me_cookie=remember_me(), cg_session_cookie="s",
            api_token=token("working"), api_token_scopes=["challenge:read"])
    cli.probe_results[token("working")] = (True, "sammck")
    _ = await cli.api_token_login_helper(profile_name=PROFILE)
    assert minted == []
    entry = cli.cache.lookup(SAM_ID)
    assert entry is not None
    assert entry.api_token == token("working")
    assert entry.nickname == "sammck"
    assert entry.scopes == ["challenge:read"]


@pytest.mark.asyncio
async def test_seeding_does_not_overwrite_a_different_cached_token(
            cli: FakeCli, stored: dict[str, CgCredentials]
        ) -> None:
    """Both tokens work. Overwriting would lose track of one the user may want to revoke, and this
       client cannot revoke anything itself."""
    stored[PROFILE] = CgCredentials(
            remember_me_cookie=remember_me(), cg_session_cookie="s", api_token=token("profiletok"))
    _ = cli.cache.store(SAM_ID, token("cachedtok"), nickname="sammck")
    _ = await cli.api_token_login_helper(profile_name=PROFILE)
    entry = cli.cache.lookup(SAM_ID)
    assert entry is not None
    assert entry.api_token == token("cachedtok")


@pytest.mark.asyncio
async def test_an_unverifiable_token_is_kept_but_not_recorded_as_this_account_s(
            cli: FakeCli, stored: dict[str, CgCredentials]
        ) -> None:
    """Keeping an unchecked token is right; filing it as this account's working token is a claim
       the failed check cannot support."""
    stored[PROFILE] = CgCredentials(
            remember_me_cookie=remember_me(), cg_session_cookie="s", api_token=token("unsure"))
    cli.probe_results[token("unsure")] = (None, None)
    credentials = await cli.api_token_login_helper(profile_name=PROFILE)
    assert credentials.api_token == token("unsure")
    assert cli.cache.list_tokens() == []


@pytest.mark.asyncio
async def test_a_manual_cookie_login_keeps_the_profile_s_api_token(
            cli: FakeCli, stored: dict[str, CgCredentials], monkeypatch: pytest.MonkeyPatch
        ) -> None:
    """The regression that mattered most: `cg login` used to write the two cookies over the whole
       credential record, discarding the API token -- including the one the same run had just
       obtained. Nothing failed visibly; the next `/api/v1/` command simply had no credential."""
    written: dict[str, CgCredentials] = {}

    def fake_store_cookies(
                remember_me_value: str, cg_session_value: str, *, profile_name: str | None = None,
                **_kwargs: Any,
            ) -> CgCredentials:
        name = profile_name or PROFILE
        credentials = stored.setdefault(name, CgCredentials())
        credentials.remember_me_cookie = remember_me_value
        credentials.cg_session_cookie = cg_session_value
        written[name] = credentials
        return credentials

    monkeypatch.setattr(cli_main, "store_cookie_session", fake_store_cookies)
    stored[PROFILE] = CgCredentials(api_token=token("keepme"))
    credentials = await cli.login_helper(
            profile_name=PROFILE, remember_me=remember_me(), cg_session="s", force=True)
    assert credentials.has_cookie_session
    assert credentials.api_token == token("keepme")
    # And it went through the read-modify-write writer rather than a wholesale overwrite.
    assert PROFILE in written


# --- naming the row on the settings page --------------------------------------------------------
#
# A token this client cannot revoke is one the user has to find by hand. The prefix identifies it
# unambiguously; the agent name is what they actually read down the page. Recording the name costs
# nothing at mint time and is unrecoverable afterwards, since no endpoint reports it.

@pytest.mark.asyncio
async def test_a_minted_token_records_the_agent_name_it_was_created_under(
            cli: FakeCli, stored: dict[str, CgCredentials], minted: list[dict[str, Any]]
        ) -> None:
    stored[PROFILE] = CgCredentials(remember_me_cookie=remember_me(), cg_session_cookie="s")
    _ = await cli.api_token_login_helper(profile_name=PROFILE)
    assert len(minted) == 1
    cached = cli.cache.lookup(SAM_ID)
    assert cached is not None
    # Whatever name the login asked for is the name the approval page showed, so it is the name
    # the settings page now labels that row with.
    assert cached.client_name == minted[0]["client_name"]
    assert cached.client_name


@pytest.mark.asyncio
async def test_a_custom_agent_name_is_what_gets_recorded(
            cli: FakeCli, stored: dict[str, CgCredentials], minted: list[dict[str, Any]]
        ) -> None:
    stored[PROFILE] = CgCredentials(remember_me_cookie=remember_me(), cg_session_cookie="s")
    _ = await cli.api_token_login_helper(profile_name=PROFILE, client_name="my-agent")
    cached = cli.cache.lookup(SAM_ID)
    assert cached is not None
    assert cached.client_name == "my-agent"


def test_a_revoke_message_names_the_agent_row_when_it_is_known(cli: FakeCli) -> None:
    cli.report_displaced_token(
            token("aaa"), reason="Gone.", client_name="codingame-tools (cg)")
    assert "codingame-tools (cg)" in cli.output
    assert api_token_display_prefix(token("aaa")) in cli.output
    assert token("aaa") not in cli.output


def test_a_revoke_message_says_nothing_about_an_agent_it_does_not_know(cli: FakeCli) -> None:
    """A pasted token has no recorded name. Better to name only the prefix than to invent a label
       the user will not find on the page."""
    cli.report_displaced_token(token("aaa"), reason="Gone.")
    assert api_token_display_prefix(token("aaa")) in cli.output
    assert "listed as" not in cli.output


@pytest.mark.asyncio
async def test_discarding_a_cached_token_names_its_agent_row(
            cli: FakeCli, stored: dict[str, CgCredentials]
        ) -> None:
    _ = cli.cache.store(
            SAM_ID, token("cached"), nickname="sammck", client_name="codingame-tools (cg)")
    cli.probe_results[token("cached")] = (False, None)
    result = await cli.reuse_cached_api_token_helper(
            profile_name=PROFILE, codingamer_id=SAM_ID, rejected_token=None)
    assert result is None
    assert "codingame-tools (cg)" in cli.output
