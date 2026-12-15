"""Tests for the per-machine API token cache, keyed by codingamer ID.

The cache exists because a CodinGame API token can be created but never recovered or revoked
through the API: the device flow hands one over exactly once, there is no endpoint that lists or
revokes them, and the settings page can revoke but not create. So every token this client creates
and then forgets stays live in the user's account until they delete it by hand. Reusing the token
already held for an account -- across profiles, and across any number of logout/login cycles -- is
what stops dead tokens accumulating, and most of what is tested here is that reuse happens where it
should and does not happen where the token is known to be bad.

Pure/local: the cache is in-memory and nothing here touches the real cache file or the network.
"""

from __future__ import annotations

import pytest

from codingame_tools.credentials.cg_credentials import (
    API_TOKEN_BODY_LENGTH,
    API_TOKEN_PREFIX,
    CgCachedTokenUse,
    decide_cached_token_use,
)
from codingame_tools.credentials.token_cache import (
    TOKEN_DISPLAY_BODY_CHARS,
    CgApiTokenCache,
    CgApiTokenCacheData,
    CgCachedApiToken,
    CgInMemoryApiTokenCacheStorer,
    api_token_display_prefix,
)

SAM_ID = 1486857
OTHER_ID = 999001


def token(marker: str) -> str:
    """A well-formed token whose first body characters identify it in a failure message."""
    body = (marker + "0" * API_TOKEN_BODY_LENGTH)[:API_TOKEN_BODY_LENGTH]
    return API_TOKEN_PREFIX + body


@pytest.fixture
def cache() -> CgApiTokenCache:
    return CgApiTokenCache(CgInMemoryApiTokenCacheStorer())


# --- displaying a token -------------------------------------------------------------------------
#
# Every report of a token goes through `api_token_display_prefix`. A token is a long-lived bearer
# credential and CLI output gets pasted into issues, so the full value is never printed -- but the
# user has to be able to find the right row on a settings page that lists several.

def test_the_display_prefix_shows_only_a_few_body_characters() -> None:
    full = token("qSX7CMnotshown")
    shown = api_token_display_prefix(full)
    assert shown == API_TOKEN_PREFIX + "qSX7CM" + "..."
    assert len(shown) == len(API_TOKEN_PREFIX) + TOKEN_DISPLAY_BODY_CHARS + 3


def test_the_display_prefix_never_contains_the_whole_token() -> None:
    full = token("qSX7CM")
    assert full not in api_token_display_prefix(full)
    # And specifically not the secret part, which is what makes it a credential.
    secret_tail = full[len(API_TOKEN_PREFIX) + TOKEN_DISPLAY_BODY_CHARS:]
    assert secret_tail not in api_token_display_prefix(full)


def test_the_display_prefix_tolerates_a_token_without_the_expected_prefix() -> None:
    """A hand-edited cache file can hold anything; reporting it must not crash or leak more."""
    shown = api_token_display_prefix("garbage-value-with-no-prefix")
    assert shown.startswith(API_TOKEN_PREFIX)
    assert "garbage-value-with-no-prefix" not in shown


# --- round-tripping the cache file ----------------------------------------------------------------

def test_unknown_fields_survive_a_round_trip() -> None:
    """`extra_data` must bind to the CatchAll and not to the field before it -- dataclass_wizard
       1.0.0 mis-binds a defaulted field positioned immediately before a CatchAll, silently. Both
       levels of the file are checked, since the nesting is where that bug actually bites."""
    raw = {
        "tokens": [
            {
                "codingamerId": SAM_ID,
                "apiToken": token("aaa"),
                "nickname": "sammck",
                "scopes": ["challenge:read"],
                "expiresAt": "2028-12-14T19:34:10.187Z",
                "createdAt": "2026-12-15T20:00:00+00:00",
                "somethingNew": {"a": 1},
            }
        ],
        "futureThing": 7,
    }
    data = CgApiTokenCacheData.from_dict(raw)
    assert data.extra_data == {"futureThing": 7}
    entry = data.tokens[0]
    # The field immediately before `extra_data` in declaration order is the one at risk.
    assert entry.codingamer_id == SAM_ID
    assert entry.api_token == token("aaa")
    assert entry.nickname == "sammck"
    assert entry.scopes == ["challenge:read"]
    assert entry.expires_at == "2028-12-14T19:34:10.187Z"
    assert entry.created_at == "2026-12-15T20:00:00+00:00"
    assert entry.extra_data == {"somethingNew": {"a": 1}}
    assert data.to_dict()["futureThing"] == 7
    assert data.to_dict()["tokens"][0]["somethingNew"] == {"a": 1}


# --- storing and looking up ------------------------------------------------------------------------

def test_a_stored_token_is_found_by_codingamer_id(cache: CgApiTokenCache) -> None:
    _ = cache.store(SAM_ID, token("aaa"), nickname="sammck", scopes=["challenge:read"])
    found = cache.lookup(SAM_ID)
    assert found is not None
    assert found.api_token == token("aaa")
    assert found.nickname == "sammck"
    assert found.scopes == ["challenge:read"]
    assert found.created_at is not None  # recorded for display


def test_an_unknown_codingamer_has_no_cached_token(cache: CgApiTokenCache) -> None:
    _ = cache.store(SAM_ID, token("aaa"))
    assert cache.lookup(OTHER_ID) is None


def test_storing_again_replaces_rather_than_accumulates(cache: CgApiTokenCache) -> None:
    """One token per account. Keeping superseded ones would mean a later login could hand back a
       token that has already been revoked."""
    _ = cache.store(SAM_ID, token("aaa"))
    _ = cache.store(SAM_ID, token("bbb"))
    entries = cache.list_tokens()
    assert len(entries) == 1
    assert entries[0].api_token == token("bbb")


def test_separate_accounts_keep_separate_tokens(cache: CgApiTokenCache) -> None:
    _ = cache.store(SAM_ID, token("aaa"), nickname="sammck")
    _ = cache.store(OTHER_ID, token("bbb"), nickname="someone-else")
    sam = cache.lookup(SAM_ID)
    other = cache.lookup(OTHER_ID)
    assert sam is not None and other is not None
    assert sam.api_token != other.api_token


def test_entries_are_kept_sorted_by_id_for_a_stable_file(cache: CgApiTokenCache) -> None:
    _ = cache.store(OTHER_ID, token("bbb"))
    _ = cache.store(SAM_ID, token("aaa"))
    assert [e.codingamer_id for e in cache.list_tokens()] == sorted([SAM_ID, OTHER_ID])


def test_refusing_to_cache_without_a_real_identity(cache: CgApiTokenCache) -> None:
    """A zero or negative ID is not a key, it is a missing one. Accepting it would file a token
       under an ID no lookup uses and shadow the real entry."""
    with pytest.raises(ValueError, match="codingamer ID"):
        _ = cache.store(0, token("aaa"))
    with pytest.raises(ValueError, match="codingamer ID"):
        _ = cache.store(-1, token("aaa"))


def test_refusing_to_cache_an_empty_token(cache: CgApiTokenCache) -> None:
    with pytest.raises(ValueError, match="empty API token"):
        _ = cache.store(SAM_ID, "")


def test_a_malformed_entry_is_dropped_on_read_rather_than_shadowing_a_real_one() -> None:
    """The file is editable by hand and may have been written by another version of this client.
       An entry with no ID would be keyed on zero and answer lookups it has no business answering."""
    storer = CgInMemoryApiTokenCacheStorer()
    storer.write_cache(CgApiTokenCacheData(tokens=[
        CgCachedApiToken(codingamer_id=0, api_token=token("aaa")),
        CgCachedApiToken(codingamer_id=SAM_ID, api_token=""),
        CgCachedApiToken(codingamer_id=OTHER_ID, api_token=token("bbb")),
    ]))
    cache = CgApiTokenCache(storer)
    assert [e.codingamer_id for e in cache.list_tokens()] == [OTHER_ID]
    assert cache.lookup(SAM_ID) is None


# --- the nickname, which is a label and not the key --------------------------------------------------
#
# `/api/v1/` exposes no numeric ID at all -- `GET /me` reports a nickname and nothing else -- so the
# ID has to come from the cookie side. The nickname is recorded as a human-readable label and a
# fallback lookup, never as the key: `PUT /me/nickname` can change it at any time.

def test_a_nickname_can_be_refreshed_without_touching_the_token(cache: CgApiTokenCache) -> None:
    _ = cache.store(SAM_ID, token("aaa"), nickname="old-name")
    updated = cache.set_nickname(SAM_ID, "new-name")
    assert updated is not None
    assert updated.nickname == "new-name"
    assert updated.api_token == token("aaa")
    assert cache.lookup(SAM_ID) is not None
    assert cache.lookup(SAM_ID).nickname == "new-name"  # type: ignore[union-attr]


def test_refreshing_a_nickname_for_an_unknown_account_does_nothing(cache: CgApiTokenCache) -> None:
    assert cache.set_nickname(SAM_ID, "sammck") is None
    assert cache.list_tokens() == []


def test_a_renamed_account_keeps_its_token(cache: CgApiTokenCache) -> None:
    """The point of keying on the invariant ID: a rename must not orphan the entry."""
    _ = cache.store(SAM_ID, token("aaa"), nickname="old-name")
    _ = cache.set_nickname(SAM_ID, "new-name")
    found = cache.lookup(SAM_ID)
    assert found is not None
    assert found.api_token == token("aaa")


def test_lookup_by_nickname_is_a_fallback_for_a_profile_with_no_cookies(cache: CgApiTokenCache) -> None:
    _ = cache.store(SAM_ID, token("aaa"), nickname="sammck")
    found = cache.lookup_by_nickname("sammck")
    assert found is not None
    assert found.codingamer_id == SAM_ID


@pytest.mark.parametrize(
    ("cached_as", "looked_up_as"),
    [
        # Both directions, because folding only one side of the comparison passes a test that
        # checks only the other -- and is still wrong.
        ("SamMck", "sammck"),
        ("sammck", "SAMMCK"),
        ("sammck", "sammck"),
    ],
)
def test_lookup_by_nickname_ignores_case(
            cache: CgApiTokenCache, cached_as: str, looked_up_as: str
        ) -> None:
    _ = cache.store(SAM_ID, token("aaa"), nickname=cached_as)
    assert cache.lookup_by_nickname(looked_up_as) is not None


def test_lookup_by_nickname_finds_nothing_for_an_entry_with_no_nickname(cache: CgApiTokenCache) -> None:
    _ = cache.store(SAM_ID, token("aaa"), nickname=None)
    assert cache.lookup_by_nickname("sammck") is None


# --- discarding ---------------------------------------------------------------------------------

def test_discarding_returns_what_was_removed_so_it_can_be_named(cache: CgApiTokenCache) -> None:
    """The caller has to tell the user which token to revoke: this client cannot revoke anything,
       so a silently dropped token becomes one the user never learns about."""
    _ = cache.store(SAM_ID, token("aaa"), nickname="sammck")
    removed = cache.discard(SAM_ID)
    assert removed is not None
    assert removed.api_token == token("aaa")
    assert cache.lookup(SAM_ID) is None


def test_discarding_an_absent_account_reports_nothing_removed(cache: CgApiTokenCache) -> None:
    assert cache.discard(SAM_ID) is None


def test_discarding_one_account_leaves_the_others(cache: CgApiTokenCache) -> None:
    _ = cache.store(SAM_ID, token("aaa"))
    _ = cache.store(OTHER_ID, token("bbb"))
    _ = cache.discard(SAM_ID)
    assert [e.codingamer_id for e in cache.list_tokens()] == [OTHER_ID]


def test_a_rejected_token_can_be_discarded_by_value_whatever_id_it_is_under(cache: CgApiTokenCache) -> None:
    """A token the server rejected is dead for every account, and the profile that found out may
       not be the one whose ID it is filed under. Leaving it cached would hand it straight back."""
    _ = cache.store(OTHER_ID, token("dead"))
    removed = cache.discard_token_value(token("dead"))
    assert removed is not None
    assert removed.codingamer_id == OTHER_ID
    assert cache.list_tokens() == []


def test_discarding_by_value_leaves_a_different_token_alone(cache: CgApiTokenCache) -> None:
    _ = cache.store(SAM_ID, token("alive"))
    assert cache.discard_token_value(token("dead")) is None
    assert cache.lookup(SAM_ID) is not None


def test_discarding_everything_returns_every_entry(cache: CgApiTokenCache) -> None:
    _ = cache.store(SAM_ID, token("aaa"))
    _ = cache.store(OTHER_ID, token("bbb"))
    removed = cache.discard_all()
    assert {e.codingamer_id for e in removed} == {SAM_ID, OTHER_ID}
    assert cache.list_tokens() == []


def test_discarding_everything_from_an_empty_cache_is_not_an_error(cache: CgApiTokenCache) -> None:
    assert cache.discard_all() == []


# --- the reuse policy -----------------------------------------------------------------------------
#
# Stated as a table because the costs are asymmetric and pull in opposite directions. Minting when
# the cache would have done is the expensive mistake: CodinGame cannot revoke a token through the
# API, so each needless mint leaves a live credential only the user can clean up. Adopting a token
# the server has rejected is the other one, and it fails the login it was meant to fix.

@pytest.mark.parametrize(
    ("has_entry", "valid", "same_as_rejected", "expected"),
    [
        # Nothing cached: there is no choice to make.
        (False, None, False, CgCachedTokenUse.MINT),
        (False, True, False, CgCachedTokenUse.MINT),
        # Cached and confirmed working: reuse it, which is the whole point.
        (True, True, False, CgCachedTokenUse.ADOPT),
        # Cached and rejected: dead, drop it.
        (True, False, False, CgCachedTokenUse.DISCARD),
        # Cached but unverifiable. Adopted, not replaced -- a server that could not confirm this
        # token is in no state to issue a replacement either.
        (True, None, False, CgCachedTokenUse.ADOPT),
        # The cached token is the very one the server just rejected for this profile. Checked
        # ahead of validity, so it is dropped whatever an earlier probe said.
        (True, True, True, CgCachedTokenUse.DISCARD),
        (True, None, True, CgCachedTokenUse.DISCARD),
        (True, False, True, CgCachedTokenUse.DISCARD),
    ],
)
def test_the_cached_token_reuse_policy(
            has_entry: bool, valid: bool | None, same_as_rejected: bool, expected: CgCachedTokenUse
        ) -> None:
    assert decide_cached_token_use(
            has_entry=has_entry, valid=valid, same_as_rejected=same_as_rejected) is expected


def test_an_unverifiable_cached_token_is_not_treated_as_a_bad_one() -> None:
    """The asymmetry worth stating on its own: "could not tell" must not become "create another".
       Getting this wrong turns a server outage into an accumulating pile of dead tokens."""
    assert decide_cached_token_use(
            has_entry=True, valid=None, same_as_rejected=False) is CgCachedTokenUse.ADOPT
    assert decide_cached_token_use(
            has_entry=True, valid=False, same_as_rejected=False) is CgCachedTokenUse.DISCARD


# --- persistence boundaries -------------------------------------------------------------------------

def test_an_empty_storer_reads_as_an_empty_cache() -> None:
    cache = CgApiTokenCache(CgInMemoryApiTokenCacheStorer())
    assert cache.list_tokens() == []
    assert cache.lookup(SAM_ID) is None


def test_every_mutation_is_committed_immediately() -> None:
    """Not held in memory the way `CgCredentialsStore` holds credentials: a cached write that never
       lands is a token minted and then lost, which is the accumulation this cache prevents."""
    storer = CgInMemoryApiTokenCacheStorer()
    cache = CgApiTokenCache(storer)
    _ = cache.store(SAM_ID, token("aaa"))
    assert storer.cache_exists()
    assert storer.read_cache().tokens[0].api_token == token("aaa")
    _ = cache.discard(SAM_ID)
    assert storer.read_cache().tokens == []


def test_a_returned_entry_is_a_snapshot_not_a_live_handle() -> None:
    """Mutating what a lookup returned must not quietly rewrite the cache."""
    storer = CgInMemoryApiTokenCacheStorer()
    cache = CgApiTokenCache(storer)
    _ = cache.store(SAM_ID, token("aaa"), nickname="sammck")
    found = cache.lookup(SAM_ID)
    assert found is not None
    found.nickname = "tampered"
    again = cache.lookup(SAM_ID)
    assert again is not None
    assert again.nickname == "sammck"


# --- the agent name the settings page shows -----------------------------------------------------
#
# The API never reports `client_name` back--not in the token response, not from any endpoint--so
# the only moment it can be learned is when this client is the one asking for the token. Recording
# it is what lets a "revoke this" message name the row the user is actually looking at.


def test_the_agent_name_is_recorded_alongside_the_token(cache: CgApiTokenCache) -> None:
    stored = cache.store(SAM_ID, token("aaa"), client_name="codingame-tools (cg)")
    assert stored.client_name == "codingame-tools (cg)"
    found = cache.lookup(SAM_ID)
    assert found is not None
    assert found.client_name == "codingame-tools (cg)"


def test_a_token_cached_without_an_agent_name_records_none(cache: CgApiTokenCache) -> None:
    """A pasted token: this client never asked for it, so it has no name to record."""
    stored = cache.store(SAM_ID, token("aaa"))
    assert stored.client_name is None


def test_the_agent_name_survives_a_round_trip_through_the_file(cache: CgApiTokenCache) -> None:
    _ = cache.store(SAM_ID, token("aaa"), client_name="codingame-tools (cg)")
    reread = cache.list_tokens()
    assert [e.client_name for e in reread] == ["codingame-tools (cg)"]


def test_an_agent_name_can_be_added_to_an_entry_that_lacks_one(cache: CgApiTokenCache) -> None:
    """Why `set_client_name` exists rather than re-storing: re-storing would reset `created_at`
       and rewrite the token, when all that is being added is a label."""
    _ = cache.store(SAM_ID, token("aaa"), nickname="sammck")
    created = cache.lookup(SAM_ID)
    assert created is not None
    updated = cache.set_client_name(SAM_ID, "codingame-tools (cg)")
    assert updated is not None
    assert updated.client_name == "codingame-tools (cg)"
    assert updated.api_token == token("aaa")
    assert updated.nickname == "sammck"
    assert updated.created_at == created.created_at
    # Re-read: the entry handed back is the in-memory one, so only a fresh read proves it landed.
    reread = cache.lookup(SAM_ID)
    assert reread is not None
    assert reread.client_name == "codingame-tools (cg)"


def test_setting_the_agent_name_to_what_it_already_is_rewrites_nothing(cache: CgApiTokenCache) -> None:
    _ = cache.store(SAM_ID, token("aaa"), client_name="codingame-tools (cg)")
    unchanged = cache.set_client_name(SAM_ID, "codingame-tools (cg)")
    assert unchanged is not None
    assert unchanged.client_name == "codingame-tools (cg)"
    assert len(cache.list_tokens()) == 1


def test_setting_an_agent_name_for_an_unknown_account_does_nothing(cache: CgApiTokenCache) -> None:
    assert cache.set_client_name(SAM_ID, "codingame-tools (cg)") is None
    assert cache.list_tokens() == []


def test_setting_an_agent_name_never_relabels_another_account(cache: CgApiTokenCache) -> None:
    _ = cache.store(OTHER_ID, token("bbb"), nickname="someone-else")
    assert cache.set_client_name(SAM_ID, "codingame-tools (cg)") is None
    other = cache.lookup(OTHER_ID)
    assert other is not None
    assert other.client_name is None


def test_refreshing_a_nickname_never_relabels_another_account(cache: CgApiTokenCache) -> None:
    _ = cache.store(OTHER_ID, token("bbb"), nickname="someone-else")
    assert cache.set_nickname(SAM_ID, "sammck") is None
    other = cache.lookup(OTHER_ID)
    assert other is not None
    assert other.nickname == "someone-else"
