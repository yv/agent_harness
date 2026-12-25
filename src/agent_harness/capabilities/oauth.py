"""Signing in to remote MCP servers with OAuth.

`harness mcp login` runs the sign-in in the browser. A session never does: without valid
tokens it reports the server as one to sign in to. Tokens are in a store that processes share,
so a sign-in reaches sessions that are already running, and they are refreshed when needed.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path

from mcp.client.oauth import (
    AuthorizationRequiredError,
    FileOAuthStore,
    OAuthApp,
    PreRegistrationRequiredError,
    RegisteredClient,
    ServerSettings,
    UserAuth,
)

from agent_harness.permissions import user_policy_file

CLIENT_NAME = "Agent Harness"


def store_dir() -> Path:
    """The directory of the tokens. The file in it is listed as a credential in commands.yaml."""
    return user_policy_file().with_name("oauth")


def _settings(options: Mapping[str, str]) -> ServerSettings:
    """The `oauth` object of a server, with its variables filled in."""
    port = options.get("callbackPort", "0")
    scopes = options["scope"].split() if options.get("scope") else None
    if not options.get("clientId"):
        # The path tells authorization servers apart, as the server chooses which one it is.
        return ServerSettings(
            redirect_uri=f"http://127.0.0.1:{port}/{{issuer_hash}}/callback", scopes=scopes
        )
    return ServerSettings(
        client=RegisteredClient(
            issuer=options["issuer"],
            client_id=options["clientId"],
            client_secret=options.get("clientSecret"),
        ),
        # One that a person can register. The issuer is fixed by the entry, so there is no
        # other authorization server that a code could come from.
        redirect_uri=options.get("callbackUrl") or f"http://127.0.0.1:{port}/callback",
        allow_fixed_redirect_uri=True,
        scopes=scopes,
    )


def server_auth(name: str, url: str, options: Mapping[str, str]) -> UserAuth:
    """What adds the user's token to requests to a server, if there is one. Entries with the
    same URL sign in separately, for example with two accounts."""
    # Unencrypted, but readable by the user only: a key would have to lie next to it.
    app = OAuthApp(
        options.get("clientName") or CLIENT_NAME,
        store=FileOAuthStore(store_dir(), encryption_key=None),
        server_settings={url: _settings(options)},
    )
    return app.auth(url, user_id="local", account=name)


def find_error[E: BaseException](exc: BaseException, kind: type[E]) -> E | None:
    """The error of that type in an exception, which may be a group."""
    if isinstance(exc, kind):
        return exc
    if isinstance(exc, BaseExceptionGroup):
        return next((e for part in exc.exceptions if (e := find_error(part, kind))), None)
    return None


def sign_in_hint(name: str, exc: BaseException) -> str | None:
    """What the user has to do about an error, if it is about signing in."""
    required = find_error(exc, AuthorizationRequiredError)
    if required is None:
        return None
    command = f"harness mcp login {name}"
    if required.reason == "insufficient_scope":
        scopes = required.challenge.scopes if required.challenge else ()
        if scopes:
            command += f' --scope "{" ".join(scopes)}"'
        return f"it needs more rights. The user can grant them with `{command}`"
    return f"it needs a sign-in. The user can do that with `{command}`"


def registration_hint(name: str, error: PreRegistrationRequiredError) -> str:
    return (
        f"The authorization server {error.issuer} does not register clients by itself. Register "
        "one there, with the redirect URI http://127.0.0.1:PORT/callback, and add the server "
        f"again: harness mcp add {name} --url URL --oauth-client-id ID "
        f"--oauth-issuer {error.issuer} --oauth-callback-port PORT"
    )
