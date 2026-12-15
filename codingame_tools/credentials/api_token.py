"""Accept a CodinGame API token the user already has, and store it for a profile.

   This does *not* create a token. CodinGame's token settings page lists and revokes tokens but
   has no "create" action -- a token is minted by approving an OAuth device authorization, which
   is `device_flow.py` and `browser_login/device.py`. Use this when the token already exists:
   created on another machine, or carried in from somewhere else.

   It exists alongside `cg login --api-token TOKEN` because a token on the command line is visible
   to other processes and lands in shell history. Reading it from a hidden prompt avoids both.

   The resulting token authenticates `/api/v1/` only and is stored alongside, not instead of, the
   `rememberMe`/`cgSession` cookies that authenticate `/services/`.
"""

from __future__ import annotations

import asyncio
import getpass
import sys
from collections.abc import Awaitable, Callable

from ..client.common import CLIENT_APP_NAME, DEFAULT_PROFILE_NAME, logger
from .cg_credentials import (
    CgCredentials,
    CgCredentialsProfileStore,
    looks_like_api_token,
    normalize_api_token,
    store_api_token,
    validate_profile_name,
)

__all__ = [
    "CODINGAME_TOKENS_URL",
    "CgApiTokenError",
    "async_cg_accept_api_token",
    "default_token_prompt",
    "read_api_token",
]

CODINGAME_TOKENS_URL: str = "https://www.codingame.com/settings/tokens"
"""Where a user lists and revokes their own API tokens. Not where one is created--see the module
   docstring."""


class CgApiTokenError(Exception):
    """Raised when a supplied API token is missing or rejected."""


def default_token_prompt() -> None:
    """Tell the user what is wanted, on stderr so it cannot contaminate piped stdout."""
    print(
        f"\nPaste an existing CodinGame API token for this profile.\n"
        f"  - To create a new one, run `cg login --device` instead: that opens CodinGame's\n"
        f"    approval page, where you choose the token's lifetime and scopes.\n"
        f"  - Existing tokens can be listed and revoked at {CODINGAME_TOKENS_URL}.\n"
        f"The token is not echoed, and is never printed or logged.\n",
        file=sys.stderr,
    )


def read_api_token(prompt: str = "Paste your CodinGame API token (input hidden): ") -> str:
    """Read a token from the terminal without echoing it.

       `getpass` reads from the controlling terminal rather than stdin where it can, so a token
       pasted here stays out of shell history and terminal scrollback. Blocking: call it off the
       event loop.

       Normalizes what it reads so the helper is safe used directly; `async_cg_accept_api_token`
       normalizes again regardless, since the reader is overridable."""
    try:
        return normalize_api_token(getpass.getpass(prompt))
    except EOFError:
        # No terminal and nothing on stdin. The caller reports "nothing was entered", which is
        # what happened, rather than surfacing an EOFError traceback from inside getpass.
        return ""


async def async_cg_accept_api_token(
            *,
            profile_name: str = DEFAULT_PROFILE_NAME,
            app_name: str = CLIENT_APP_NAME,
            token: str | None = None,
            prompt: Callable[[], None] | None = None,
            reader: Callable[[], str] | None = None,
            verify: Callable[[str], Awaitable[bool | None]] | None = None,
            save: bool = True,
            store: CgCredentialsProfileStore | None = None,
        ) -> CgCredentials:
    """Store an API token the user already has, after checking it with the server.

    Args:
        profile_name: Profile to store the token under.
        app_name:     App namespace that isolates private storage.
        token:        The token, if it is already in hand. If None, the user is prompted for it.
        prompt:       Override for the instructions printed before reading.
        reader:       Override for reading the token. Blocking; run off the event loop.
        verify:       Optional check of the token against the server, returning True (good), False
                      (rejected) or None (could not tell). A rejected token is not stored; an
                      unverifiable one is stored with a warning, since refusing it would make a
                      server outage look like a bad token.
        save:         If False, keep the token in the store without writing it to disk.
        store:        Credentials store to write to. If None, the persistent singleton for
                      `app_name`.

    Returns:
        The profile's credentials, with the token merged in and any cookies left untouched.

    Raises:
        CgApiTokenError: If no token was supplied, or the server rejected it.
    """
    validate_profile_name(profile_name)

    if token is None:
        (prompt if prompt is not None else default_token_prompt)()
        read = reader if reader is not None else read_api_token
        # Off the event loop: the read blocks until the user pastes.
        token = await asyncio.to_thread(read)

    # Normalized here rather than only in the default reader: an override reader (or a caller
    # supplying a token from elsewhere) must not be able to smuggle a stray newline into a stored
    # credential, where it becomes a 401 with no visible cause. `normalize_api_token` is idempotent.
    token = normalize_api_token(token)
    if not token:
        raise CgApiTokenError("No API token was entered.")
    if not looks_like_api_token(token):
        # Not fatal: only the server can say whether a token is real, and the format could change.
        # But a paste that lost characters is far likelier than a format change, and saying so
        # beats a bare 401 later.
        logger.warning(
                "The supplied value does not look like a CodinGame API token (expected 'cgp_' "
                "followed by 42 letters and digits). Checking it with the server anyway."
            )
    if verify is not None:
        verified = await verify(token)
        if verified is False:
            raise CgApiTokenError(
                    "CodinGame rejected that API token. It may have been copied incompletely, or "
                    "already revoked. Nothing was saved."
                )
        if verified is None:
            logger.warning(
                    "Could not confirm the API token with CodinGame (the server did not answer "
                    "usefully). Saving it anyway; `cg whoami` will re-check it."
                )

    credentials = store_api_token(
            token, profile_name=profile_name, app_name=app_name, save=save, store=store)
    logger.info(f"CodinGame API token stored for profile {profile_name!r}")
    return credentials
