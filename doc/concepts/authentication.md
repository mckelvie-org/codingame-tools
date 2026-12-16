# Authentication

CodinGame has two API surfaces, and they authenticate differently. `cg` holds a credential for each,
per [profile](profiles.md), and sends whichever the endpoint in front of it expects.

| | Authenticated by | Covers |
| --- | --- | --- |
| `/services/`, `/servlet` | the `cgSession` + `rememberMe` cookie pair | everything `cg` does: classic puzzles, contributions, uploads |
| `/api/v1/` | an `Authorization: Bearer` token | the official REST API: bot programming, optimization and code golf games, plus contributions |

Neither substitutes for the other. A profile normally wants both, and getting one never disturbs the
other — they're obtained by separate commands and stored side by side.

Both are stored per profile, and both are the whole of your identity to the service — treat the file
holding them the way you'd treat an SSH private key.

## Cookie login (the default)

```bash
cg login
```

This opens a real browser window, lets you log in however you normally do — password, Google,
GitHub, whatever your account uses — and captures the resulting cookies. Driving a browser is not a
convenience here; it's the only approach that works across every sign-in method, including ones
involving a third-party identity provider or a CAPTCHA.

Two cookie values are captured, and they are not equals:

| | |
| --- | --- |
| `rememberMe` | **The credential.** Issued when you sign in, persistent (about a year), and what actually authorises a request. Its first 7 characters are your numeric codingamer ID, which is the only place `cg` can learn it. |
| `cgSession` | Session *state*, not proof of anything. The site hands one to anonymous visitors within seconds of a page load. Captured and sent because some endpoints want it, but its presence says nothing about being logged in. |

That asymmetry matters more than it looks: **cookie presence is not a test of being logged in.**
`cg login` therefore confirms the session by making a real ownership-gated request and waiting for a
`200`, rather than waiting for cookies to appear.

There is no refresh endpoint to call and no expiry timestamp to inspect. Cookies are either accepted
or they aren't, so `cg` doesn't try to predict staleness: it uses what it has and reports the failure
if the server rejects it. `cg login --force` is how you replace them.

Useful flags:

- `--clean` forces a fresh browser profile and a full sign-in flow. Without it, existing browser
  session state is reused, so repeat logins for the same profile are usually automatic and
  non-interactive.
- `--timeout SECONDS` bounds the wait for you to finish (default 300).
- `--force` re-logs-in even when credentials already exist. Without it, `cg login` is a no-op when
  the profile already has credentials — note it does *not* check whether they still work.
- `--no-validate` skips the post-login check that the credentials are actually usable.

## API token login

Plain `cg login` gets a token as well as the cookies. If the profile has no valid token, it opens
CodinGame's approval page and waits for you to accept:

```bash
cg login
```

```
Approve this request at: https://www.codingame.com/authorize?code=NMPC-DQMM
Check that the code shown is NMPC-DQMM, then click Accept.
```

This is the OAuth 2.0 device flow (RFC 8628), run in the same per-profile browser as the cookie
login — so you're normally already signed in as that profile's account. You choose the token's
lifetime on the approval page.

**Check the code before accepting.** Matching it is what stops you approving somebody else's
request instead of this one.

**This is the only way to create a token.** CodinGame's
[token settings page](https://www.codingame.com/settings/tokens) lists and revokes tokens but has no
create action, so there is nothing to copy from the website.

A token that is already stored and still works is left alone, and so is one already cached for the
account (see below), so you only ever approve one when there is genuinely nothing to reuse. Tokens
last about two years by default.

To get a token without redoing the cookie login — say, after revoking one:

```bash
cg login --device
```

Tokens are created with every scope. There's no flag to narrow that: CodinGame validates scope
names but whether a narrowed token is actually *refused* when it writes is unverified, so it would
advertise a safety boundary that may not exist — and a narrow token, cached and reused as described
below, would resurface later as a puzzling `403` on an unrelated command.

Useful flags:

- `--no-browser` prints the approval URL and code and polls, without opening a browser — for
  headless or remote sessions where you'll open the link yourself.
- `--new-api-token` creates a brand new token even when a working one is available, for rotating a
  token you think is compromised. (`--force` redoes the *cookie* login and deliberately does not
  create a token — see below for why creating one isn't free.)
- `--no-api-token` logs in for cookies only. `cg login` also skips the token step on its own when
  stdin isn't a terminal, since both ways of getting one need a person.

### Tokens are reused, not re-created

A token can be created but never recovered: the device flow hands it over exactly once, there is no
endpoint that lists or revokes tokens, and the settings page can revoke but not create. So a token
`cg` creates and then forgets stays live in your account until you delete it by hand — and creating
a fresh one on every login would leave a growing pile of them for you to clean up.

So `cg` keeps a cache of tokens on this machine, in the app's private directory, keyed by
**codingamer ID**:

```bash
cg api-token list              # what's cached, and which profiles use it
cg api-token discard 1486857   # stop reusing one account's token
cg api-token discard --all
```

Two consequences worth knowing:

- **`cg logout` keeps the token cached.** It's removed from the *profile*, so nothing uses it and
  the profile can be pointed at a different account — but logging back in to the same account reuses
  it instead of creating another. `cg logout --purge-api-token` is the full wipe. This means a
  credential remains on disk after a command called "logout"; that's the trade for not accumulating
  dead tokens, and `cg logout` says so.
- **Profiles signed in as the same codingamer share one token.** That's the same reasoning applied
  across profiles rather than across time. The token carries no session state -- `/api/v1/` is pure
  bearer auth with no session identifier anywhere in it, and everything it exposes is scoped to the
  account -- so sharing one is harmless. Two things *are* shared, though: the rate budget
  (120 requests/minute with a token, against 60/minute per IP without), and revocation, which kills
  the token for every profile using it at once.

The key is the codingamer ID rather than the nickname because the ID never changes and
`PUT /api/v1/me/nickname` means the nickname does. The ID is only available on the cookie
side — the `rememberMe` cookie starts with it, and `/api/v1/` exposes no numeric ID anywhere — so a
profile with no cookie session can't look its token up, and `cg login --device` on a bare profile
creates one.

That key is also what makes reuse safe without any server-side ownership check: an entry is only
ever written for the codingamer whose own browser session approved the authorization, and only ever
read back for a profile holding that same ID's cookies. A nickname that no longer matches therefore
means a rename, and `cg` refreshes the label rather than treating it as a mismatch.

Each entry also records the **agent name** the token was created under — `codingame-tools (cg)` by
default — because that is how the settings page labels the row, and the API never reports it back.
A token pasted in rather than created here has no name to record, and shows as `(unrecorded)`.

Nothing here ever prints a token. Where `cg` has to name one — because you may want to revoke it —
it prints a prefix like `cgp_qSX7CM...` together with the agent name when it knows it: enough to
find the row on the settings page, and far too little to use.

### A token from somewhere else

For a token created on another machine, two ways to hand it over:

```bash
cg login --paste-token      # prompts, without echoing
cg login --api-token TOKEN
```

Neither creates a token. Prefer `--paste-token`: a token given with `--api-token` is visible to
other processes and lands in your shell history.

Whichever route it arrives by, a token is **verified with CodinGame before it is saved**, so one
copied incompletely fails where you entered it rather than much later. `cg` never prints a token —
not on login, not in `cg whoami`, not in logs.

These are the only routes where the token's account is genuinely unknown, so they're the only ones
where `cg` cross-checks it: it compares the nickname `GET /api/v1/me` reports against the one the
cookie session belongs to. A difference is reported, not refused — a profile is allowed to hold one
account's cookies and another's token, and only you can say which you meant — but a token that
doesn't match isn't cached, since the cache is keyed by the cookie session's ID.

### The two credentials are independent

They authenticate different API surfaces, are obtained by different flows, and fail on unrelated
schedules: a token lasts for the lifetime you chose when you approved it — up to two years — or
until you revoke it, while a cookie session goes stale on its own. So
each is stored, verified and discarded on its own, and `cg whoami` reports both separately:

```bash
cg logout --cookies-only    # keep the token
cg logout --api-token-only  # keep the cookies and the browser session
cg logout                   # both
```

Getting one never disturbs the other, and losing one is no reason to redo the other's login.

## Manual cookie login

If you can't or don't want to run a browser — a headless server, a container, CI — extract the two
cookies yourself from a logged-in browser's dev tools and pass them in:

```bash
cg login --remember-me "$REMEMBER_ME" --cg-session "$CG_SESSION"
```

`--manual` is implied by either flag. This is the same credential material by a different route;
nothing downstream can tell the difference.

## Environment overrides

Credentials can come from the environment instead of the stored profile, which is the usual approach
in CI:

| | |
| --- | --- |
| `CODINGAME_REMEMBER_ME` + `CODINGAME_SESSION` | the cookie pair; both must be set |
| `CODINGAME_API_TOKEN` | the `/api/v1/` bearer token |

These are resolved independently of one another, so a token in the environment combines with stored
cookies, or either stands alone. They're never written back to the profile.

## Checking and clearing

```bash
cg whoami     # who am I, on this profile? -- includes which credentials it holds
cg status     # the above plus profile details and points/rank stats -- always live, never cached
cg logout     # discard this profile's stored credentials, both kinds
```

`cg status` deliberately has no offline mode, unlike `cg contribution status` and `cg puzzle status`
— reporting a possibly-stale login state would defeat its purpose.

`cg logout` clears the browser session state too, so the next login is a full sign-in; `--keep-browser-session`
leaves it in place. The API token is removed from the profile but kept in this machine's token
cache, so a later login reuses it; `--purge-api-token` removes that too.

## When authentication fails

Failures are raised as `CgClientHttpError` subclasses, named for what went wrong rather than for
which status code arrived:

| | |
| --- | --- |
| `CgUnauthenticatedError` | 401 — the credential is missing, expired or revoked |
| `CgPermissionDeniedError` | 403 — accepted, but not allowed to do this |
| `CgRateLimitedError` | 429 — too many requests; `retry_after` says how long to wait |

Two of these are worth knowing apart, because the remedy differs. `CgUnauthenticatedError` means
log in again — and it is not worth retrying first, which CodinGame's own hint says outright ("Do not
retry with this token"). `CgPermissionDeniedError` means the credential was fine: on `/api/v1/`,
`problem_slug == "insufficient-scope"` is fixed by getting a token with the scope named in `hint`,
while `"arcade-game"` cannot be fixed at all, since the official API will not play classic puzzles
by design.

`is_credential_problem` answers "do I need to log in again?" without matching on classes, and
`hint` carries the API's own advice when it gave any. Catching `CgClientHttpError` still catches all
of them.

## What needs a login and what doesn't

Most of the interesting surface needs one. A few things genuinely don't — some file downloads are
public, as are `/api/v1/`'s puzzle listings — and the client is written to let the *server* decide
rather than refusing up front.

The commands that are entirely local touch no credentials at all: `cg puzzle play` and
`cg contribution play` run your solution against downloaded test cases with no network access
whatsoever, as do `build`, `description`, `where`, and the merge machinery.
