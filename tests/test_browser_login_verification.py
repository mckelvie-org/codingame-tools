"""Tests for how browser login decides that a session is authenticated.

Regression cover for the bug where `cg login` reported success without the user signing in:
it waited for the `rememberMe` and `cgSession` cookies to both be *present*, which proves nothing.
`cgSession` is session state handed to anonymous visitors within seconds of a page load, and
`rememberMe` is persisted on disk, so a profile holding a stale one from an earlier login satisfied
both conditions the moment the window opened -- and the saved credentials were then rejected by the
server. Success is now established by a live request instead.

Pure/local: the Playwright page is a stub, so no browser and no network.
"""

from __future__ import annotations

import time
from typing import Any

import pytest

from codingame_tools.credentials.browser_login.common import (
    LOGIN_PROBE_URL,
    PUZZLE_PROGRESS_NOT_OWNER_ERROR_ID,
    CgBrowserLoginError,
    browser_session_is_authenticated,
    login_session_is_authenticated,
    wait_for_authenticated_session,
)
from codingame_tools.credentials.cg_credentials import (
    CODINGAMER_ID_DIGITS,
    codingamer_id_from_remember_me,
)

NOT_OWNER_BODY = {"id": PUZZLE_PROGRESS_NOT_OWNER_ERROR_ID,
                  "message": "Only the owner can access puzzles progress"}
"""What `LOGIN_PROBE_URL` really answers to a session that is not the codingamer it asks about."""


class StubPage:
    """Stands in for a Playwright `Page`, recording what the probe asked for.

       Answers in the shape the in-page script returns: a status plus whatever body came with it."""

    def __init__(self, status: Any, body: Any = None) -> None:
        self._status = status
        self._body = body
        self.calls: list[list[Any]] = []

    async def evaluate(self, script: str, arg: list[Any]) -> Any:
        self.calls.append(arg)
        if isinstance(self._status, Exception):
            raise self._status
        return {"status": self._status, "body": self._body}


# --- the codingamer ID carried by the rememberMe cookie -----------------------------------------

def test_codingamer_id_parsed_from_remember_me() -> None:
    assert codingamer_id_from_remember_me("1486857" + "a" * 32) == 1486857


def test_codingamer_id_keeps_leading_zeros_as_a_number() -> None:
    assert codingamer_id_from_remember_me("0001234" + "b" * 32) == 1234


@pytest.mark.parametrize(
    "value",
    [
        None,
        "",
        "123",                    # too short to carry an ID
        "abcdefg" + "x" * 32,     # not digits
        "12345",                  # one digit short
        "148685" "x" * 10,        # digits run out before the ID is complete
    ],
)
def test_codingamer_id_rejects_unusable_cookies(value: str | None) -> None:
    """A cookie that carries no ID must report None rather than a wrong number.

       This is also the test for whether a cookie is the right shape at all, so guessing here
       would make login accept a cookie it cannot use."""
    assert codingamer_id_from_remember_me(value) is None


def test_codingamer_id_accepts_exactly_the_id_digits() -> None:
    assert codingamer_id_from_remember_me("1" * CODINGAMER_ID_DIGITS) == int("1" * CODINGAMER_ID_DIGITS)


# --- the authentication probe --------------------------------------------------------------------

async def test_probe_reports_authenticated_only_on_200() -> None:
    assert await browser_session_is_authenticated(StubPage(200), 1486857) is True  # type: ignore[arg-type]


async def test_probe_rejects_the_not_the_owner_response() -> None:
    """422 is what the endpoint answers for a session that is not logged in.

       This is the exact response that made the old flow's saved credentials useless."""
    assert await browser_session_is_authenticated(StubPage(422, NOT_OWNER_BODY), 1486857) is False  # type: ignore[arg-type]


@pytest.mark.parametrize("status", [0, 204, 301, 401, 403, 404, 429, 500, 503])
async def test_probe_rejects_every_other_status(status: int) -> None:
    assert await browser_session_is_authenticated(StubPage(status), 1486857) is False  # type: ignore[arg-type]


async def test_probe_asks_about_the_right_user_and_endpoint() -> None:
    page = StubPage(200)
    await browser_session_is_authenticated(page, 1486857)  # type: ignore[arg-type]
    assert page.calls == [[LOGIN_PROBE_URL, 1486857]]


async def test_probe_uses_an_ownership_gated_endpoint() -> None:
    """A probe on a public endpoint would answer 200 while logged out, so login would never wait.

       `findAllMinimalProgress` is ownership-gated, which is the whole point of choosing it."""
    assert LOGIN_PROBE_URL.endswith("/Puzzle/findAllMinimalProgress")


# --- the login loop's success condition -----------------------------------------------------------

async def test_both_cookies_present_is_not_success() -> None:
    """THE regression. A stale `rememberMe` on disk plus the anonymous `cgSession` satisfies a
       presence check instantly, which is how `cg login` used to "succeed" with nobody signed in."""
    cookies = {"rememberMe": "1486857" + "stale" * 7, "cgSession": "s" * 36}
    page = StubPage(422, NOT_OWNER_BODY)  # the server's answer for a session that is not logged in
    assert await login_session_is_authenticated(page, cookies) is False  # type: ignore[arg-type]


async def test_both_cookies_present_and_authenticated_is_success() -> None:
    cookies = {"rememberMe": "1486857" + "fresh" * 7, "cgSession": "s" * 36}
    assert await login_session_is_authenticated(StubPage(200), cookies) is True  # type: ignore[arg-type]


async def test_anonymous_session_cookie_alone_is_not_success() -> None:
    """`cgSession` appears a few seconds after the page loads, with nobody signed in."""
    assert await login_session_is_authenticated(StubPage(200), {"cgSession": "s" * 36}) is False  # type: ignore[arg-type]


async def test_no_cookies_is_not_success() -> None:
    assert await login_session_is_authenticated(StubPage(200), {}) is False  # type: ignore[arg-type]


async def test_unusable_remember_me_is_not_probed() -> None:
    """With no ID to ask about there is nothing to verify, so no request should be made."""
    page = StubPage(200)
    assert await login_session_is_authenticated(page, {"rememberMe": "garbage"}) is False  # type: ignore[arg-type]
    assert page.calls == []


async def test_success_is_probed_for_the_cookie_s_own_user() -> None:
    """The ID comes from the cookie, so re-logging in as another account is picked up."""
    page = StubPage(200)
    await login_session_is_authenticated(page, {"rememberMe": "9999999" + "z" * 32})  # type: ignore[arg-type]
    assert page.calls == [[LOGIN_PROBE_URL, 9999999]]


# --- the wait loop ---------------------------------------------------------------------------


class StubContext:
    """Stands in for a Playwright browser context, serving a scripted sequence of cookie states."""

    def __init__(self, states: list[dict[str, str]], *, pages: bool = True) -> None:
        self._states = states
        self.pages = [object()] if pages else []
        self.reads = 0

    async def cookies(self, url: str) -> list[dict[str, str]]:
        state = self._states[min(self.reads, len(self._states) - 1)]
        self.reads += 1
        return [{"name": n, "value": v} for n, v in state.items()]


class ScriptedPage:
    """A page whose probe answers 422 until `authenticates_after` probes have been made."""

    def __init__(self, authenticates_after: int) -> None:
        self._after = authenticates_after
        self.probes = 0
        self.probe_times: list[float] = []

    async def evaluate(self, script: str, arg: list[Any]) -> dict[str, Any]:
        self.probes += 1
        self.probe_times.append(time.monotonic())
        if self.probes > self._after:
            return {"status": 200, "body": []}
        return {"status": 422, "body": NOT_OWNER_BODY}

    @property
    def probe_gaps(self) -> list[float]:
        return [b - a for a, b in zip(self.probe_times, self.probe_times[1:], strict=False)]


STALE = {"rememberMe": "1486857" + "stale" * 7, "cgSession": "s" * 36}
FRESH = {"rememberMe": "1486857" + "fresh" * 7, "cgSession": "s" * 36}


async def test_waiter_returns_once_the_session_authenticates() -> None:
    ctx = StubContext([STALE, STALE, FRESH])
    page = ScriptedPage(authenticates_after=2)
    cookies = await wait_for_authenticated_session(
        ctx, page, timeout=5.0, poll_interval=0.0, min_probe_interval=0.0, max_probe_interval=0.0)  # type: ignore[arg-type]
    assert cookies["rememberMe"] == FRESH["rememberMe"]
    assert page.probes == 3


async def test_waiter_does_not_return_on_stale_cookies_alone() -> None:
    """The reported bug: both cookies present from the first moment, nobody signed in."""
    ctx = StubContext([STALE])
    page = ScriptedPage(authenticates_after=10**6)  # never authenticates
    with pytest.raises(CgBrowserLoginError, match="never became authenticated"):
        await wait_for_authenticated_session(ctx, page, timeout=0.05, poll_interval=0.0)  # type: ignore[arg-type]
    assert page.probes > 0  # it really did ask the server, rather than trusting the cookies


async def test_waiter_returns_immediately_when_already_signed_in() -> None:
    """A still-valid stored browser session must need no interaction."""
    ctx = StubContext([FRESH])
    page = ScriptedPage(authenticates_after=0)
    cookies = await wait_for_authenticated_session(ctx, page, timeout=5.0, poll_interval=0.0)  # type: ignore[arg-type]
    assert page.probes == 1
    assert cookies == FRESH


async def test_waiter_rejects_a_closed_window() -> None:
    ctx = StubContext([FRESH], pages=False)
    with pytest.raises(CgBrowserLoginError, match="closed"):
        await wait_for_authenticated_session(ctx, ScriptedPage(0), timeout=5.0, poll_interval=0.0)  # type: ignore[arg-type]


async def test_waiter_waits_out_a_missing_session_cookie() -> None:
    """`cgSession` normally precedes sign-in; the grace window only covers the write race."""
    no_session = {"rememberMe": FRESH["rememberMe"]}
    ctx = StubContext([no_session, no_session, FRESH])
    cookies = await wait_for_authenticated_session(
        ctx, ScriptedPage(0), timeout=5.0, poll_interval=0.0, session_grace=5.0)  # type: ignore[arg-type]
    assert cookies["cgSession"] == FRESH["cgSession"]


async def test_waiter_tolerates_a_permanently_missing_session_cookie() -> None:
    """It must not hang or raise here--the caller decides what a missing cgSession means."""
    no_session = {"rememberMe": FRESH["rememberMe"]}
    cookies = await wait_for_authenticated_session(
        StubContext([no_session]), ScriptedPage(0), timeout=5.0, poll_interval=0.0, session_grace=0.02)  # type: ignore[arg-type]
    assert "cgSession" not in cookies


# --- probe rate: failed credentials must not be retried in a tight loop ------------------------
#
# The probe is a *failed authentication attempt* at a real site. Firing one per cookie read means
# hundreds of identical rejected logins from a single IP over one sign-in wait, which is both
# pointless -- the answer cannot change while the cookies do not -- and indistinguishable from
# credential stuffing to anything watching for abuse.


async def test_waiter_does_not_reprobe_unchanged_credentials() -> None:
    """Cookies may be read freely (it is local); the server may not be re-asked the same question."""
    ctx = StubContext([STALE])
    page = ScriptedPage(authenticates_after=10**6)
    with pytest.raises(CgBrowserLoginError, match="never became authenticated"):
        await wait_for_authenticated_session(
            ctx, page, timeout=0.3, poll_interval=0.0,
            min_probe_interval=1.0, max_probe_interval=1.0)  # type: ignore[arg-type]
    assert page.probes == 1       # one attempt, not one per iteration
    assert ctx.reads > 10         # ...despite having looped many times


async def test_waiter_probes_at_once_when_the_cookies_change() -> None:
    """Throttling must not delay the signal that matters: new cookies mean a new answer."""
    ctx = StubContext([STALE, STALE, FRESH])
    page = ScriptedPage(authenticates_after=1)
    cookies = await wait_for_authenticated_session(
        ctx, page, timeout=5.0, poll_interval=0.0,
        min_probe_interval=10.0, max_probe_interval=10.0)  # type: ignore[arg-type]
    assert cookies == FRESH
    assert page.probes == 2       # the stale set once, then the fresh set immediately


async def test_waiter_backs_off_while_nothing_changes() -> None:
    """Heartbeat gaps grow, so a long unattended wait costs a handful of attempts, not hundreds."""
    page = ScriptedPage(authenticates_after=10**6)
    with pytest.raises(CgBrowserLoginError):
        await wait_for_authenticated_session(
            StubContext([STALE]), page, timeout=0.5, poll_interval=0.0,
            min_probe_interval=0.02, max_probe_interval=1.0)  # type: ignore[arg-type]
    assert len(page.probe_gaps) >= 3
    assert page.probe_gaps[-1] > page.probe_gaps[0] * 2.0


async def test_waiter_heartbeat_is_capped() -> None:
    """Backoff must stop growing, so a session that authenticates late is still noticed."""
    ctx = StubContext([STALE])
    page = ScriptedPage(authenticates_after=2)
    cookies = await wait_for_authenticated_session(
        ctx, page, timeout=5.0, poll_interval=0.0,
        min_probe_interval=0.01, max_probe_interval=0.02)  # type: ignore[arg-type]
    assert cookies == STALE
    assert all(gap < 0.5 for gap in page.probe_gaps)
