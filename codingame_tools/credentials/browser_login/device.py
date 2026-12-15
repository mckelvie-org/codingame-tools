"""Interactive OAuth device-flow login for the official CodinGame REST API.

   This drives the device flow through the same sandboxed, per-profile browser session used for
   cookie login, so the user approves the token as whichever CodinGame account that profile is
   signed in to--and stays signed in for next time.

   The resulting bearer token authenticates `/api/v1/` only. It does not replace the
   `rememberMe`/`cgSession` cookies, which authenticate the `/services/` endpoints; a profile can
   hold both, and this flow leaves any stored cookies untouched.
"""

from __future__ import annotations

import contextlib
import sys
from collections.abc import Callable, Iterable

import aiohttp

from ...client.common import CLIENT_APP_NAME, DEFAULT_PROFILE_NAME, logger
from ..cg_credentials import CgCredentials, get_credentials_store, validate_profile_name
from ..device_flow import (
    DEFAULT_CLIENT_NAME,
    CgDeviceAuthorization,
    CgDeviceFlowError,
    CgDeviceToken,
    poll_for_device_token,
    start_device_authorization,
)
from .common import (
    BROWSER_USER_AGENT,
    CgBrowserLoginError,
    ensure_playwright_chromium_installed,
    prepare_browser_session_dir,
)

__all__ = [
    "async_cg_device_login",
    "default_device_prompt",
    "default_device_ready_prompt",
]


def default_device_prompt(authorization: CgDeviceAuthorization) -> None:
    """Tell the user what to check on the approval page, before it opens.

       Printed to stderr so that it never pollutes a command's real output, and flushed, because
       Python block-buffers stderr whenever it is not a terminal--so without this the instructions
       arrive after the approval they were meant to guide.

       The user code is shown deliberately, on a line of its own: checking it against the page is
       what stops an attacker's request being approved instead of ours, and it can only be checked
       if it is legible. The device code is never shown."""
    print(
        f"\nApprove this request at:\n"
        f"    {authorization.approval_url}\n"
        f"\n"
        f"    Approval code:  {authorization.user_code}\n"
        f"\n"
        f"The page must show that same code. Check it, then click Accept.",
        file=sys.stderr,
        flush=True,
    )


def default_device_ready_prompt(authorization: CgDeviceAuthorization) -> None:
    """Repeat the code once the approval page is actually in front of the user.

       The first prompt necessarily comes before the browser exists, and opening it takes several
       seconds of Chromium startup--which may print its own noise, and ends with a window on top of
       the terminal. Saying the code again here puts it on screen at the moment it has to be
       compared, rather than leaving the user to find it scrolled off behind a dialog."""
    print(
        f"\nApproval page opened. It must show the code {authorization.user_code} -- "
        f"check it, then click Accept.",
        file=sys.stderr,
        flush=True,
    )


async def async_cg_device_login(
            *,
            app_name: str | None = None,
            profile_name: str | None = None,
            browser_login_subdir: str | None = None,
            client_name: str = DEFAULT_CLIENT_NAME,
            scopes: str | Iterable[str] | None = None,
            timeout: float | None = None,
            clean: bool = False,
            save: bool = True,
            open_browser: bool = True,
            on_prompt: Callable[[CgDeviceAuthorization], None] | None = None,
            on_ready: Callable[[CgDeviceAuthorization], None] | None = None,
        ) -> CgCredentials:
    """Run the OAuth device flow and store the resulting API token for a profile.

    Opens the profile's sandboxed browser on the approval page, waits for the user to approve, and
    saves the token alongside that profile's other credentials.

    Args:
        app_name:             App namespace isolating private storage. If None, the client's own.
        profile_name:         Profile to store the token under, and whose browser session is used.
                              If None, the default profile.
        browser_login_subdir: Override for the browser session subdirectory name. Rarely useful.
        client_name:          Name shown to the user on the approval page.
        scopes:               Scopes to request. If None, the server's default (every scope).
        timeout:              Maximum seconds to wait for approval. If None, the server's own
                              device-code lifetime (15 minutes) bounds the wait.
        clean:                If True, wipe the browser session state first, forcing a fresh
                              sign-in rather than reusing the profile's stored one.
        save:                 If True (the default), commit the token to persistent storage.
        open_browser:         If False, don't open a browser--just print the approval URL and poll.
                              For headless or remote use, where the user opens the link themselves.
        on_prompt:            Called with the authorization so the caller can show the URL and code
                              its own way. If None, `default_device_prompt` prints to stderr.
        on_ready:             Called once the approval page is open, so the code can be repeated
                              where the user is actually looking. Not called in `--no-browser` mode,
                              where there is no page to have opened. If None,
                              `default_device_ready_prompt` prints to stderr.

    Returns:
        The profile's credentials including the new token. Any stored session cookies are preserved
        and returned alongside it.

    Raises:
        CgDeviceFlowError:   The user refused, the code expired, or the flow otherwise failed.
        CgBrowserLoginError: The browser could not be opened, or was closed before approval.
    """
    app_name = CLIENT_APP_NAME if app_name is None else app_name
    profile_name = DEFAULT_PROFILE_NAME if profile_name is None else profile_name
    validate_profile_name(profile_name)
    prompt = default_device_prompt if on_prompt is None else on_prompt
    ready = default_device_ready_prompt if on_ready is None else on_ready

    # One session for both the authorization request and the polling, and deliberately cookie-free:
    # the device flow authenticates by approval in the browser, not by any session this client holds.
    async with aiohttp.ClientSession() as http:
        authorization = await start_device_authorization(
                client_name=client_name, scopes=scopes, session=http,
            )
        prompt(authorization)

        if not open_browser:
            token = await poll_for_device_token(authorization, session=http, timeout=timeout)
        else:
            token = await _approve_in_browser(
                    authorization,
                    http=http,
                    app_name=app_name,
                    profile_name=profile_name,
                    browser_login_subdir=browser_login_subdir,
                    timeout=timeout,
                    clean=clean,
                    on_ready=ready,
                )

    return _store_token(
            token,
            app_name=app_name,
            profile_name=profile_name,
            save=save,
        )


async def _approve_in_browser(
            authorization: CgDeviceAuthorization,
            *,
            http: aiohttp.ClientSession,
            app_name: str,
            profile_name: str,
            browser_login_subdir: str | None,
            timeout: float | None,
            clean: bool,
            on_ready: Callable[[CgDeviceAuthorization], None],
        ) -> CgDeviceToken:
    """Open the approval page in the profile's browser and poll until the user acts."""
    logger.debug("Ensuring Playwright Chromium is installed...")
    await ensure_playwright_chromium_installed()

    from playwright.async_api import async_playwright

    user_data_dir = prepare_browser_session_dir(
            app_name=app_name,
            profile_name=profile_name,
            browser_login_subdir=browser_login_subdir,
            clean=clean,
        )
    logger.debug("Opening browser for CodinGame device authorization...")
    try:
        async with async_playwright() as pw:
            context = await pw.chromium.launch_persistent_context(
                user_data_dir,
                headless=False,
                args=["--disable-blink-features=AutomationControlled"],
                user_agent=BROWSER_USER_AGENT,
            )
            await context.add_init_script(
                "Object.defineProperty(navigator, 'webdriver', {get: () => undefined})"
            )
            try:
                page = await context.new_page()
                await page.goto(authorization.approval_url)
                # Only now is there a page to compare the code against, and the window is on top of
                # the terminal--so this is where saying the code again is actually useful.
                on_ready(authorization)
                # Closing the window is how a user says "not now"; without this the flow would sit
                # polling an approval page that no longer exists until the code expired.
                token = await poll_for_device_token(
                        authorization,
                        session=http,
                        timeout=timeout,
                        should_continue=lambda: bool(context.pages),
                    )
            finally:
                with contextlib.suppress(Exception):
                    await context.close()
    except (CgDeviceFlowError, CgBrowserLoginError):
        raise
    except Exception as e:
        raise CgBrowserLoginError("Could not open a browser for CodinGame device authorization.") from e
    return token


def _store_token(
            token: CgDeviceToken,
            *,
            app_name: str,
            profile_name: str,
            save: bool,
        ) -> CgCredentials:
    """Merge a new API token into the profile's stored credentials.

       Read-modify-write rather than overwrite: the profile's session cookies authenticate a
       different API surface and must survive getting a token."""
    try:
        profile_store = get_credentials_store(app_name=app_name)
        credentials = profile_store.get_credentials(profile_name) or CgCredentials()
        credentials.api_token = token.access_token
        credentials.api_token_scopes = list(token.scopes) or None
        credentials.api_token_expires_at = token.expires_at
        profile_store.set_credentials(profile_name, credentials)
        if save:
            profile_store.commit()
    except Exception as e:
        raise CgDeviceFlowError("The API token was approved but could not be saved.") from e
    scopes = " ".join(token.scopes) if token.scopes else "<server default>"
    logger.info(f"CodinGame API token stored for profile {profile_name!r} (scopes: {scopes})")
    return credentials
