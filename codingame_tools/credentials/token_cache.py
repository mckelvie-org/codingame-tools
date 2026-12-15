"""A per-machine cache of CodinGame API tokens, keyed by codingamer ID.

   CodinGame tokens can only be created, never recovered: the device flow hands a token over
   exactly once, there is no endpoint that lists or revokes them, and the settings page can revoke
   but not create. So a token discarded locally is not gone--it stays live in the user's account
   until they revoke it by hand, and minting a replacement leaves the old one behind. Doing that on
   every logout accumulates dead tokens that only the user can clean up.

   This cache breaks that cycle. `cg logout` removes the token from the *profile*, so it is no
   longer used and the profile can be pointed at a different account, while the token itself stays
   here. The next `cg login` for the same account finds it and reuses it instead of creating
   another. Several profiles signed in as the same codingamer share one token, for the same reason.

   Keyed by codingamer ID rather than nickname. The ID is invariant; the nickname is not
   (`PUT /api/v1/me/nickname` changes it), and keying on a mutable label would orphan an entry on
   every rename. Since `/api/v1/` exposes no numeric ID at all--`GET /me` reports a nickname and
   nothing else--the ID has to come from the cookie side, where the `rememberMe` cookie carries it
   (see `codingamer_id_from_remember_me`). The nickname is still recorded, as a human-readable
   label and a secondary lookup for a profile whose cookies have been cleared.

   That key is also what makes ownership safe without a server-side check. An entry is only ever
   written for the codingamer whose browser session approved the authorization, and only ever read
   back for a profile holding that same ID's cookies--so the cache cannot hand a profile a token
   belonging to another account. A nickname that no longer matches therefore means a rename, not a
   mismatch, and the right response is to refresh the label.

   Stored in the app's private directory, alongside but separate from the per-profile credentials:
   one account's token is not the property of any one profile.

   Sharing one is harmless because the token carries no session state. `/api/v1/` is pure bearer
   auth--no session cookie, no session identifier anywhere in the API--and everything it exposes is
   scoped to the account, so two clients holding the same token are not sharing a session, only an
   authorization. Two things *are* shared: the rate budget (120 requests/minute with a token,
   against 60/minute per IP without, as the `ratelimit` response header reports), and revocation,
   which kills the token for every profile using it at once.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import datetime, timezone
from functools import cache
from pathlib import Path
from typing import Final

from private_files import PrivateDirManager, PrivateFilesManager, get_private_files
from typing_extensions import override

from ..common.dataclass_wizard_x import CatchAll, JSONWizardX
from ..common.typedefs import CLIENT_APP_NAME
from .api_token import CODINGAME_TOKENS_URL
from .cg_credentials import API_TOKEN_PREFIX

__all__ = [
    "API_TOKEN_CACHE_FILENAME",
    "TOKEN_DISPLAY_BODY_CHARS",
    "CODINGAME_TOKENS_URL",
    "api_token_display_prefix",
    "CgCachedApiToken",
    "CgApiTokenCacheData",
    "CgApiTokenCacheStorer",
    "CgInMemoryApiTokenCacheStorer",
    "CgPrivateFileApiTokenCacheStorer",
    "CgApiTokenCache",
    "get_api_token_cache",
    "get_in_memory_api_token_cache",
]

API_TOKEN_CACHE_FILENAME: Final[str] = "api-tokens.json"
"""Name of the JSON file, in the app's private directory, holding the API token cache."""

TOKEN_DISPLAY_BODY_CHARS: Final[int] = 6
"""Characters of a token's body shown when naming it to the user.

   Enough to match the row CodinGame's own settings page shows (`cgp_qSX7CM...`), so a user told to
   revoke a specific token can find it--and far too few to be used as a credential."""

def api_token_display_prefix(token: str) -> str:
    """Render a token as an identifiable but unusable prefix, e.g. `cgp_qSX7CM...`.

       Anything that reports a token to the user goes through this. A token is a long-lived bearer
       credential and CLI output gets pasted into issues and transcripts, so the full value is
       never printed--but the user still has to be able to tell *which* token to revoke on a
       settings page that lists several."""
    body = token[len(API_TOKEN_PREFIX):] if token.startswith(API_TOKEN_PREFIX) else token
    return f"{API_TOKEN_PREFIX}{body[:TOKEN_DISPLAY_BODY_CHARS]}..."


@dataclass
class CgCachedApiToken(JSONWizardX):
    """One cached API token, belonging to one codingamer."""

    # `extra_data` is deliberately the first field with a default: dataclass_wizard 1.0.0 mis-binds
    # any defaulted field positioned immediately before it (silently, no error) to the CatchAll's
    # own value. Keeping it first among the defaulted fields makes that impossible.
    extra_data: CatchAll = field(default_factory=dict)
    """Unrecognized fields encountered when loading the cache, preserved so that a round-trip
       through an older or newer version of this client doesn't silently drop them."""

    codingamer_id: int = 0
    """The codingamer this token authenticates as. The cache key.

       Zero means "unknown", which a well-formed entry never is; `CgApiTokenCache` drops such
       entries on load rather than letting them shadow a real one."""

    api_token: str = ""
    """The bearer token. Sensitive: treat it as a password, and never print it--see
       `api_token_display_prefix`."""

    nickname: str | None = None
    """The codingamer's nickname when the token was cached. A label, and a secondary lookup for a
       profile with no cookies; not the key, since it can be changed at any time."""

    client_name: str | None = None
    """The agent name this token was created under--what the approval page showed, and what the
       token's row is labelled with at `https://www.codingame.com/settings/tokens`. Recorded so
       that a message telling the user to revoke a token can name the row they are looking for.

       None means the name isn't known here: the token was pasted in rather than created by this
       client, or it was cached by a version that didn't record this. The API never reports it--
       neither the token response nor any endpoint echoes `client_name`--so it can only be known
       when this client is the one that asked for the token."""

    scopes: list[str] | None = None
    """Scopes the token was granted, as the token endpoint reported them."""

    expires_at: str | None = None
    """ISO-8601 instant at which the token expires, as the server reported it. For display only:
       the server is the authority, and a revoked token expires early regardless."""

    created_at: str | None = None
    """ISO-8601 instant at which this entry was cached, for display. Not the token's own creation
       time as the server records it, though in practice they are seconds apart."""

    @property
    def display_prefix(self) -> str:
        """The token rendered as an identifiable but unusable prefix."""
        return api_token_display_prefix(self.api_token)

    @property
    def is_well_formed(self) -> bool:
        """True if this entry carries both halves of what makes it usable.

           An entry missing either is not merely useless--keyed on a zero ID it would shadow
           lookups for a real account--so the cache discards rather than keeps it."""
        return self.codingamer_id > 0 and self.api_token != ""


@dataclass
class CgApiTokenCacheData(JSONWizardX):
    """The whole cache file: one entry per codingamer.

       A list rather than a map keyed by ID, because JSON object keys are strings and a numeric key
       would have to be stringified and parsed back on every read. The list is kept sorted by ID so
       the file has a stable diff."""

    extra_data: CatchAll = field(default_factory=dict)
    """Unrecognized top-level fields, preserved across a round-trip."""

    tokens: list[CgCachedApiToken] = field(default_factory=list)
    """The cached tokens, sorted by codingamer ID."""


class CgApiTokenCacheStorer(ABC):
    """Abstract base class for persistence of the API token cache."""

    @abstractmethod
    def read_cache(self) -> CgApiTokenCacheData:
        """Read the cache, returning an empty one if nothing is stored."""
        raise NotImplementedError()

    @abstractmethod
    def write_cache(self, data: CgApiTokenCacheData) -> None:
        """Write the cache."""
        raise NotImplementedError()

    @abstractmethod
    def cache_exists(self) -> bool:
        """Return True if a cache is stored."""
        raise NotImplementedError()

    @abstractmethod
    def delete_cache(self) -> None:
        """Delete the stored cache entirely."""
        raise NotImplementedError()


class CgInMemoryApiTokenCacheStorer(CgApiTokenCacheStorer):
    """A CgApiTokenCacheStorer that keeps the cache in memory only. For tests, and for callers that
       want token reuse within one run without writing a credential to disk."""

    _data: CgApiTokenCacheData | None

    def __init__(self) -> None:
        super().__init__()
        self._data = None

    @override
    def read_cache(self) -> CgApiTokenCacheData:
        return deepcopy(self._data) if self._data is not None else CgApiTokenCacheData()

    @override
    def write_cache(self, data: CgApiTokenCacheData) -> None:
        self._data = deepcopy(data)

    @override
    def cache_exists(self) -> bool:
        return self._data is not None

    @override
    def delete_cache(self) -> None:
        self._data = None


class CgPrivateFileApiTokenCacheStorer(CgApiTokenCacheStorer):
    """A CgApiTokenCacheStorer that keeps the cache in a protected private file."""

    _private_dir_manager: PrivateDirManager
    _file_path: Path

    def __init__(
                self,
                private_dir_manager: PrivateDirManager,
                file_path: Path | str = API_TOKEN_CACHE_FILENAME,
            ) -> None:
        super().__init__()
        self._private_dir_manager = private_dir_manager
        self._file_path = self._private_dir_manager.get_private_file(file_path, create_parent=True)

    @property
    def file_path(self) -> Path:
        """Where the cache is stored. Reported by the CLI so the user can find (or delete) it."""
        return self._file_path

    @override
    def read_cache(self) -> CgApiTokenCacheData:
        if not self.cache_exists():
            return CgApiTokenCacheData()
        with self._private_dir_manager.open(self._file_path, "r") as f:
            data: CgApiTokenCacheData = CgApiTokenCacheData.loads(f.read())
            return data

    @override
    def write_cache(self, data: CgApiTokenCacheData) -> None:
        with self._private_dir_manager.open(
                    self._file_path, "w", atomic_update=True, create_parent=True
                ) as f:
            f.write(data.saves())

    @override
    def cache_exists(self) -> bool:
        return self._file_path.exists()

    @override
    def delete_cache(self) -> None:
        if self._file_path.exists():
            self._file_path.unlink()


class CgApiTokenCache:
    """The API token cache: lookup, upsert and discard, keyed by codingamer ID.

       Every mutation is read-modify-write against the storer and committed immediately, rather
       than held in memory the way `CgCredentialsStore` does. A token is written at most a few
       times per login, and a cached write that never lands is a token minted and then lost--the
       exact accumulation this cache exists to prevent."""

    _storer: CgApiTokenCacheStorer

    def __init__(self, storer: CgApiTokenCacheStorer) -> None:
        self._storer = storer

    def _read(self) -> CgApiTokenCacheData:
        """Read the cache, dropping any entry that isn't usable.

           Malformed entries are discarded on read rather than on write, because the file is
           editable by hand and may have been written by another version of this client. An entry
           with no ID would otherwise be keyed on zero and shadow lookups for a real account."""
        data = self._storer.read_cache()
        data.tokens = [t for t in data.tokens if t.is_well_formed]
        return data

    def _write(self, data: CgApiTokenCacheData) -> None:
        data.tokens.sort(key=lambda t: t.codingamer_id)
        self._storer.write_cache(data)

    def list_tokens(self) -> list[CgCachedApiToken]:
        """Every cached token, sorted by codingamer ID."""
        return self._read().tokens

    def lookup(self, codingamer_id: int) -> CgCachedApiToken | None:
        """The cached token for a codingamer, or None."""
        for entry in self._read().tokens:
            if entry.codingamer_id == codingamer_id:
                return entry
        return None

    def lookup_by_nickname(self, nickname: str) -> CgCachedApiToken | None:
        """The cached token for a nickname, or None.

           A fallback for a profile with no cookies, where the ID is unavailable. Weaker than
           `lookup`: the nickname recorded here is the one that was current when the token was
           cached, so a since-renamed account will not be found. Comparison is case-insensitive,
           since CodinGame nicknames are displayed as typed but not distinguished by case."""
        folded = nickname.casefold()
        for entry in self._read().tokens:
            if entry.nickname is not None and entry.nickname.casefold() == folded:
                return entry
        return None

    def store(
                self,
                codingamer_id: int,
                token: str,
                *,
                nickname: str | None = None,
                client_name: str | None = None,
                scopes: list[str] | None = None,
                expires_at: str | None = None,
            ) -> CgCachedApiToken:
        """Cache a token for a codingamer, replacing any entry already held for that ID.

           Replacing rather than accumulating is deliberate: a codingamer has at most one token
           *this client* knows how to reuse, and keeping superseded ones would mean handing out a
           token that may already have been revoked."""
        if codingamer_id <= 0:
            raise ValueError(f"Invalid codingamer ID for an API token cache entry: {codingamer_id!r}")
        if token == "":
            raise ValueError("Refusing to cache an empty API token.")
        data = self._read()
        entry = CgCachedApiToken(
                codingamer_id=codingamer_id,
                api_token=token,
                nickname=nickname,
                client_name=client_name,
                scopes=list(scopes) if scopes else None,
                expires_at=expires_at,
                created_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
            )
        data.tokens = [t for t in data.tokens if t.codingamer_id != codingamer_id]
        data.tokens.append(entry)
        self._write(data)
        return entry

    def set_nickname(self, codingamer_id: int, nickname: str) -> CgCachedApiToken | None:
        """Refresh the nickname recorded for a codingamer, if an entry exists.

           What a nickname mismatch means, given that the key is the invariant ID: the user renamed
           themselves. The label is stale, the token is not."""
        data = self._read()
        for entry in data.tokens:
            if entry.codingamer_id == codingamer_id:
                if entry.nickname == nickname:
                    return entry
                entry.nickname = nickname
                self._write(data)
                return entry
        return None

    def set_client_name(self, codingamer_id: int, client_name: str) -> CgCachedApiToken | None:
        """Record the agent name a cached token was created under, if an entry exists.

           Separate from `store` so that an entry cached before the name was known--by an older
           version, or by a login that learned it late--can be labelled without rewriting the
           token or resetting `created_at`."""
        data = self._read()
        for entry in data.tokens:
            if entry.codingamer_id == codingamer_id:
                if entry.client_name == client_name:
                    return entry
                entry.client_name = client_name
                self._write(data)
                return entry
        return None

    def discard(self, codingamer_id: int) -> CgCachedApiToken | None:
        """Remove and return a codingamer's cached token, or None if there was none.

           The caller is expected to tell the user what was removed, by prefix, and that revoking
           it is a separate manual step--this client cannot revoke anything."""
        data = self._read()
        removed: CgCachedApiToken | None = None
        kept: list[CgCachedApiToken] = []
        for entry in data.tokens:
            if entry.codingamer_id == codingamer_id:
                removed = entry
            else:
                kept.append(entry)
        if removed is not None:
            data.tokens = kept
            self._write(data)
        return removed

    def discard_token_value(self, token: str) -> CgCachedApiToken | None:
        """Remove and return the entry holding exactly this token, whatever ID it is under.

           For a token the server has rejected: it is dead for every profile and every account, so
           leaving it cached would hand it straight back on the next login."""
        data = self._read()
        removed: CgCachedApiToken | None = None
        kept: list[CgCachedApiToken] = []
        for entry in data.tokens:
            if entry.api_token == token:
                removed = entry
            else:
                kept.append(entry)
        if removed is not None:
            data.tokens = kept
            self._write(data)
        return removed

    def discard_all(self) -> list[CgCachedApiToken]:
        """Remove and return every cached token."""
        data = self._read()
        removed = data.tokens
        if removed:
            data.tokens = []
            self._write(data)
        return removed


@cache
def _get_api_token_cache(private_files_manager: PrivateFilesManager) -> CgApiTokenCache:
    return CgApiTokenCache(CgPrivateFileApiTokenCacheStorer(private_files_manager))


def get_api_token_cache(app_name: str | None = None) -> CgApiTokenCache:
    """The persistent, private API token cache singleton for an app namespace."""
    return _get_api_token_cache(
            get_private_files(app_name=CLIENT_APP_NAME if app_name is None else app_name)
        )


@cache
def _get_in_memory_api_token_cache() -> CgApiTokenCache:
    return CgApiTokenCache(CgInMemoryApiTokenCacheStorer())


def get_in_memory_api_token_cache() -> CgApiTokenCache:
    """A non-persistent API token cache singleton."""
    return _get_in_memory_api_token_cache()
