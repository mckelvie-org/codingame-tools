"""
Common definitions for sync/async browser-based login for CodinGame.
"""

from __future__ import annotations

import asyncio
import sys
import time
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from private_files import get_private_files

if TYPE_CHECKING:
    from json_data_types import JsonDict
    from playwright.async_api import Page

from ....client.common import BROWSER_LOGIN_SUBDIR, CLIENT_APP_NAME, DEFAULT_PROFILE_NAME, PROFILES_SUBDIR, logger
from ....client.common.api_error import (
    CgClientErrorResponse,
    CgErrorKind,
    classify_status,
    looks_like_service_error,
)
from ...cg_credentials import (
    CgCredentials,
    codingamer_id_from_remember_me,
    get_credentials_store,
    validate_profile_name,
)

__all__ = [
    "BROWSER_LOGIN_SUBDIR",
    "BROWSER_USER_AGENT",
    "LOGIN_PROBE_URL",
    "browser_session_is_authenticated",
    "probe_browser_session",
    "probe_login_session",
    "classify_login_probe",
    "CgLoginProbeResult",
    "PUZZLE_PROGRESS_NOT_OWNER_ERROR_ID",
    "login_session_is_authenticated",
    "wait_for_authenticated_session",
    "read_codingame_cookies",
    "CODINGAME_COOKIE_URL",
    "CLIENT_APP_NAME",
    "DEFAULT_PROFILE_NAME",
    "PROFILES_SUBDIR",
    "CgCredentials",
    "get_credentials_store",
    "validate_profile_name",
    "logger",
    "browser_session_subpath",
    "prepare_browser_session_dir",
]

class CgBrowserLoginError(Exception):
    """Raised when the browser login process fails."""
    pass

DEFAULT_TIMEOUT_SECS: float = 300.0
"""The default time to wait for the user to successfully log in."""

CG_SESSION_GRACE_TIMEOUT_SECS: float = 10.0
"""The time to wait for the cgSession cookie to appear after the rememberMe cookie has been detected.
   This is to allow for the case where the user logs in with a new account and the cgSession cookie
   is not immediately available."""

POLL_INTERVAL_SECS: float = 0.5
"""The interval at which to read the browser's cookies, which is a local operation."""

MIN_PROBE_INTERVAL_SECS: float = 2.0
"""Shortest gap between two *network* login probes against an unchanged cookie set."""

MAX_PROBE_INTERVAL_SECS: float = 30.0
"""Longest gap between heartbeat probes, reached by backing off while nothing changes."""


LOGIN_PROBE_URL: str = "https://www.codingame.com/services/Puzzle/findAllMinimalProgress"
"""Endpoint used to verify that a browser session is actually authenticated.

   Chosen because it is a side-effect-free read that *requires* being the owner of the data: called
   without a logged-in session it answers 422 `{"id":511,"message":"Only the owner can access
   puzzles progress"}`, and 200 only once the session genuinely authenticates. Cookie *presence* is
   not a usable test -- see `wait_for_authenticated_session`."""


PUZZLE_PROGRESS_NOT_OWNER_ERROR_ID: int = 511
"""The `/services/` error id for "Only the owner can access puzzles progress".

   `LOGIN_PROBE_URL` answers `422 {"id": 511, "message": ...}` to anyone who is not the codingamer
   being asked about (observed live, 2026-12-15). Since the probe always asks about *itself*, that
   id is this endpoint's way of saying "you are not signed in as them"--which is a definitive answer,
   unlike a 422 for any other reason."""


class CgLoginProbeResult(str, Enum):
    """What one login probe established. Four outcomes, not two.

       Collapsing these to a boolean is what makes a login loop fragile in both directions: an
       inconclusive probe read as "no" either hangs until timeout or, worse, is taken as proof the
       user is not logged in; and a throttled probe read as "no" keeps the throttling going."""

    AUTHENTICATED = "authenticated"
    """The session is logged in as the codingamer asked about. Definitive."""

    UNAUTHENTICATED = "unauthenticated"
    """The server understood and said no. Definitive for these credentials: asking again with the
       same cookies cannot change it."""

    RATE_LIMITED = "rate_limited"
    """The server is throttling us. Says nothing about the credentials, and asking again soon makes
       it worse."""

    INCONCLUSIVE = "inconclusive"
    """No usable answer: the request was torn down, the server failed, or the endpoint answered
       something that is not about authentication at all. Worth retrying shortly; emphatically not
       evidence of being logged out."""

    @property
    def is_definitive(self) -> bool:
        """True if this answer will not change until something about the request changes."""
        return self in (CgLoginProbeResult.AUTHENTICATED, CgLoginProbeResult.UNAUTHENTICATED)


_PROBE_SCRIPT: str = """async ([url, cid]) => {
    try {
        const r = await fetch(url, {
            method: "POST",
            headers: {"Content-Type": "application/json"},
            body: JSON.stringify([cid]),
            credentials: "include",
        });
        let body = null;
        try { body = await r.json(); } catch (e) { body = null; }
        return {status: r.status, body: body};
    } catch (e) {
        // Network failure, or the page navigated out from under the request. Not an answer.
        return {status: 0, error: String(e && e.name)};
    }
}"""
"""Issued inside the page, so the request carries exactly the session the browser holds--cookies,
   headers and all--rather than a reconstruction of it. Returns the body as well as the status,
   because on the `/services/` surface the status alone does not say whether a refusal was about
   authentication."""


def classify_login_probe(raw: Any) -> CgLoginProbeResult:
    """Interpret one raw probe response, using the same status semantics as the HTTP client.

       Shares `classify_status` with `CgClientHttpError` deliberately: the probe cannot catch an
       exception--it runs in the browser and gets back a status and a body--but there is no reason
       for it to disagree with the rest of the client about what a 429 or a 403 means.

    Args:
        raw: What `_PROBE_SCRIPT` returned: `{"status": int, "body": ...}`, or `{"status": 0,
             "error": ...}` if the request never completed.

    Returns:
        What this probe established.
    """
    status = raw.get("status") if isinstance(raw, dict) else None
    if not isinstance(status, int) or isinstance(status, bool):
        return CgLoginProbeResult.INCONCLUSIVE
    if status == 200:
        return CgLoginProbeResult.AUTHENTICATED
    kind = classify_status(status)
    if kind is None:
        # A success that is not 200: the endpoint did not answer the question we asked, so nothing
        # about the session has been established.
        return CgLoginProbeResult.INCONCLUSIVE
    if kind is CgErrorKind.RATE_LIMITED:
        return CgLoginProbeResult.RATE_LIMITED
    if kind in (CgErrorKind.AUTHENTICATION, CgErrorKind.PERMISSION):
        return CgLoginProbeResult.UNAUTHENTICATED
    if kind is CgErrorKind.REJECTED:
        # A 4xx that is not about credentials *in general* -- but this endpoint's refusal of a
        # non-owner lands here, and that one is about credentials. Only the body tells them apart,
        # so a 422 for any other reason stays inconclusive rather than being read as "logged out".
        body = raw.get("body")
        if looks_like_service_error(body):
            error = CgClientErrorResponse.from_dict(cast("JsonDict", body))
            if error.id == PUZZLE_PROGRESS_NOT_OWNER_ERROR_ID:
                return CgLoginProbeResult.UNAUTHENTICATED
        return CgLoginProbeResult.INCONCLUSIVE
    # NOT_FOUND, SERVER, TRANSPORT: the endpoint moved or the server broke. Either way this says
    # nothing about the session, and reporting "not logged in" here would be a confident lie.
    return CgLoginProbeResult.INCONCLUSIVE


async def probe_browser_session(page: Page, codingamer_id: int) -> CgLoginProbeResult:
    """Ask the server, from inside the browser, whether this session is `codingamer_id`."""
    return classify_login_probe(await page.evaluate(_PROBE_SCRIPT, [LOGIN_PROBE_URL, codingamer_id]))


async def browser_session_is_authenticated(page: Page, codingamer_id: int) -> bool:
    """Return True if `page`'s browser session can read the codingamer's own puzzle progress.

       The boolean view of `probe_browser_session`, for callers that genuinely only need to know
       whether they are logged in. Anything deciding what to *do* about a negative wants the
       probe result itself, since "no" and "could not tell" need different responses."""
    return await probe_browser_session(page, codingamer_id) is CgLoginProbeResult.AUTHENTICATED


async def probe_login_session(page: Page, cookie_map: dict[str, str]) -> CgLoginProbeResult:
    """Probe whether the browser's current cookies represent a *logged-in* CodinGame session.

       Deliberately not "are the cookies present": that question cannot distinguish logged in from
       logged out, and answering it is what made `cg login` report success without the user signing
       in. `cgSession` is session state the site gives anonymous visitors within seconds of a page
       load, and `rememberMe` persists on disk, so a profile holding a stale one from an earlier
       login satisfies a presence check immediately and yields credentials the server rejects.

       So the cookies are used only to find out *which* user to ask about, and the answer comes from
       a live ownership-gated request. A cookie set with no usable `rememberMe` carries no
       credential at all, which is a definitive `UNAUTHENTICATED` without troubling the server.
    """
    codingamer_id = codingamer_id_from_remember_me(cookie_map.get("rememberMe"))
    if codingamer_id is None:
        return CgLoginProbeResult.UNAUTHENTICATED
    return await probe_browser_session(page, codingamer_id)


async def login_session_is_authenticated(page: Page, cookie_map: dict[str, str]) -> bool:
    """Decide whether the browser's current cookies represent a *logged-in* CodinGame session.

       The boolean view of `probe_login_session`; see there for why cookie presence is not the
       question.
    """
    return await probe_login_session(page, cookie_map) is CgLoginProbeResult.AUTHENTICATED


CODINGAME_COOKIE_URL: str = "https://www.codingame.com"
"""Origin whose cookies carry the CodinGame session."""


async def read_codingame_cookies(context: Any) -> dict[str, str]:
    """Return the CodinGame cookies a browser context currently holds, as name -> value."""
    cookies = await context.cookies(CODINGAME_COOKIE_URL)
    return {n: v for c in cookies if (n := c.get("name")) and (v := c.get("value"))}


_TIMEOUT_REASONS: dict[CgLoginProbeResult, str] = {
        CgLoginProbeResult.UNAUTHENTICATED:
            "the browser session never became authenticated.",
        CgLoginProbeResult.RATE_LIMITED:
            "the server is rate-limiting the login check. Wait a few minutes and try again.",
        CgLoginProbeResult.INCONCLUSIVE:
            "the login check never got a usable answer from the server, so whether the session is "
            "authenticated could not be established. This is a problem reaching CodinGame, not a "
            "rejected login.",
        CgLoginProbeResult.AUTHENTICATED:
            "the browser session never became authenticated.",  # unreachable; kept total
    }
"""Why the wait ran out, phrased for whoever has to act on it. A rejected credential, a throttled
   check and an unreachable server all used to report the first of those."""


async def wait_for_authenticated_session(
            context: Any,
            page: Page,
            *,
            timeout: float,
            poll_interval: float = 0.5,
            session_grace: float = 0.0,
            min_probe_interval: float = MIN_PROBE_INTERVAL_SECS,
            max_probe_interval: float = MAX_PROBE_INTERVAL_SECS,
        ) -> dict[str, str]:
    """Wait until the browser session is genuinely logged in, and return its CodinGame cookies.

       Returns as soon as the session authenticates, which is immediate when the profile's stored
       session is still valid (so a repeat login needs no interaction) and otherwise once the user
       has signed in.

       Cookies are read locally and often, but the network probe only fires when there is a reason
       to believe the answer could have changed: the cookies differ from those last probed, or a
       heartbeat has elapsed. Re-asking the server about credentials it has already rejected proves
       nothing and, at the cookie-read rate over a full sign-in wait, amounts to hundreds of
       identical requests. The heartbeat backs off from `min_probe_interval` to
       `max_probe_interval` while nothing changes, and resets the moment the cookies do.

    Args:
        context:       The Playwright browser context, for its cookies and open pages.
        page:          The page the verification request is issued from.
        timeout:       Maximum seconds to wait for the session to become authenticated.
        poll_interval: Seconds between reads of the browser's cookies, which are local and free.
        session_grace: Seconds to keep waiting for `cgSession` if it is somehow still absent once
                       authenticated. It normally precedes sign-in, so this only covers a race.
        min_probe_interval: Shortest gap between two network probes of an unchanged cookie set.
        max_probe_interval: Longest gap between heartbeat probes of an unchanged cookie set.

    Returns:
        The cookie map, guaranteed to contain a `rememberMe` that authenticates.

    Raises:
        CgBrowserLoginError: If the window is closed first, or the session never authenticates.
    """
    deadline = time.monotonic() + timeout
    cookie_map: dict[str, str] = {}
    authenticated = False
    probed: dict[str, str] | None = None
    probe_interval = min_probe_interval
    next_probe = 0.0
    last_result = CgLoginProbeResult.INCONCLUSIVE
    while time.monotonic() < deadline:
        if not context.pages:
            raise CgBrowserLoginError("Browser window was closed before CodingGame login completed.")
        cookie_map = await read_codingame_cookies(context)
        changed = cookie_map != probed
        if changed or time.monotonic() >= next_probe:
            probed = cookie_map
            last_result = await probe_login_session(page, cookie_map)
            if last_result is CgLoginProbeResult.AUTHENTICATED:
                logger.debug("Browser session verified as authenticated.")
                authenticated = True
                break
            if last_result is CgLoginProbeResult.RATE_LIMITED:
                # The one answer that gets worse for being retried: go straight to the longest gap
                # rather than climbing to it.
                probe_interval = max_probe_interval
            elif last_result is CgLoginProbeResult.INCONCLUSIVE or changed:
                # Either no answer yet rather than a negative one, or a credential set the server
                # has not judged before. Both deserve a prompt second look.
                probe_interval = min_probe_interval
            else:
                probe_interval = min(probe_interval * 2.0, max_probe_interval)
            logger.debug(f"Login probe: {last_result.value}; next probe in {probe_interval}s")
            next_probe = time.monotonic() + probe_interval
        await asyncio.sleep(poll_interval)

    if not authenticated:
        raise CgBrowserLoginError(
                "Timed out waiting for CodinGame login to complete: "
                + _TIMEOUT_REASONS[last_result]
            )

    if "cgSession" not in cookie_map and session_grace > 0:
        grace_deadline = time.monotonic() + session_grace
        while "cgSession" not in cookie_map and time.monotonic() < grace_deadline:
            await asyncio.sleep(poll_interval)
            cookie_map = await read_codingame_cookies(context)
    return cookie_map


BROWSER_USER_AGENT: str = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)
"""User agent presented by the sandboxed browser."""


async def ensure_playwright_chromium_installed() -> None:
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-m", "playwright", "install", "chromium",
    )
    returncode = await proc.wait()
    if returncode != 0:
        raise RuntimeError(f"playwright install chromium failed with code {returncode}")


def browser_session_subpath(
            *,
            profile_name: str,
            browser_login_subdir: str | None = None,
        ) -> Path:
    """Return the private-storage subpath holding one profile's browser session state.

       Every login flow resolves its browser session through this, so that all of them share one
       signed-in browser session per profile: approving a device-flow token and capturing session
       cookies happen in the same browser, under the same CodinGame account."""
    validate_profile_name(profile_name)
    subdir = BROWSER_LOGIN_SUBDIR if browser_login_subdir is None else browser_login_subdir
    return Path(PROFILES_SUBDIR) / profile_name / subdir


def prepare_browser_session_dir(
            *,
            app_name: str,
            profile_name: str,
            browser_login_subdir: str | None = None,
            clean: bool = False,
        ) -> Path:
    """Resolve (and create) the per-profile browser user-data directory, optionally wiping it first.

       Args:
           app_name:             App namespace that isolates private storage.
           profile_name:         Profile whose browser session is wanted.
           browser_login_subdir: Override for the subdirectory name. Rarely useful--there is
                                 already one browser session per profile.
           clean:                If True, delete any existing session state first, forcing a fresh
                                 sign-in rather than reusing the stored one.

       Returns:
           The user-data directory to hand to Playwright.
    """
    pf = get_private_files(app_name=app_name)
    subpath = browser_session_subpath(profile_name=profile_name, browser_login_subdir=browser_login_subdir)
    session_dir = pf.get_private_dir(subpath)
    if session_dir.is_dir():
        logger.debug(f"Found existing browser session directory: {session_dir}")
    else:
        logger.debug(f"No existing browser session directory; sign-in will be required: {session_dir}")
    if clean:
        logger.debug("Forcing a clean browser session directory...")
        pf.delete_private_dir(subpath)
    return pf.create_private_dir(subpath)

def cg_browser_delete_session(
            *,
            app_name: str | None = None,
            profile_name: str | None = None,
            browser_login_subdir: str | None = None,
            delete_credentials: bool = True,
        ) -> None:
    """Deletes the persistent browser session state and optionally the persistent credentials for a given profile."""
    app_name = CLIENT_APP_NAME if app_name is None else app_name
    profile_name = DEFAULT_PROFILE_NAME if profile_name is None else profile_name
    validate_profile_name(profile_name)
    browser_login_subdir = BROWSER_LOGIN_SUBDIR if browser_login_subdir is None else browser_login_subdir
    pf = get_private_files(app_name=app_name)
    browser_login_dir_subpath = Path(PROFILES_SUBDIR) / profile_name / browser_login_subdir
    browser_login_dir = pf.get_private_dir(browser_login_dir_subpath)
    if delete_credentials:
        try:
            profile_store = get_credentials_store(app_name=app_name)
            profile_store.set_credentials(profile_name, None)
            profile_store.commit()
        except Exception as e:
            raise CgBrowserLoginError(f"Failed to delete credentials for profile {profile_name}.") from e
    if browser_login_dir.is_dir():
        try:
            pf.delete_private_dir(browser_login_dir_subpath)
        except Exception as e:
            raise CgBrowserLoginError(f"Failed to delete browser session state for profile {profile_name}.") from e
