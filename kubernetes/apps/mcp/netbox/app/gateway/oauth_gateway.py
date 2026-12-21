"""OAuth front door for an MCP server that only checks one static bearer token.

claude.ai custom connectors sign in with OAuth: dynamic client registration,
then the authorization code flow with PKCE. netbox-mcp-server-extended only
checks a fixed bearer token (MCP_AUTH_TOKEN), so this gateway runs beside it in
the same pod (kubernetes/apps/mcp/netbox) and:

- is the OAuth authorization server for its one owner. A client may register
  with an allowed redirect URI only (claude.ai's connector callback by
  default), and only someone who enters the gateway's secret on the consent
  page can approve it: the model amazon-orders-mcp uses with --public-url.
- requires an access token it issued (or the secret itself, as a bearer token,
  for clients that cannot sign in) on every request to /mcp, and proxies the
  request to the server on 127.0.0.1 with the server's own token in place of
  the client's. The client never sees that token or the NetBox token.

It uses only what the server's image already carries: the MCP SDK's OAuth
handlers (client registration, PKCE, redirect URI and client checks),
Starlette, httpx and uvicorn. Registered clients and token hashes persist in
GATEWAY_STATE_FILE, so a connector stays signed in across restarts.

Configuration, from the environment:
  GATEWAY_PUBLIC_URL      https URL that clients reach the gateway at (issuer)
  GATEWAY_SECRET          the owner's secret: approves clients on the consent
                          page, and works as a bearer token on its own
  GATEWAY_UPSTREAM_URL    the MCP server's base URL (http://127.0.0.1:8000)
  GATEWAY_UPSTREAM_TOKEN  the bearer token the MCP server requires
  GATEWAY_STATE_FILE      where clients and token hashes are kept
  GATEWAY_SERVER_NAME     the server's name on the consent page
  GATEWAY_REDIRECT_URIS   comma-separated redirect URIs a client may register
                          (default: claude.ai's and claude.com's callback)
  GATEWAY_HOST, GATEWAY_PORT  where to listen (default 0.0.0.0:8080)
"""

import hashlib
import hmac
import html
import json
import logging
import os
import secrets
import tempfile
import threading
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

import anyio
import httpx
import uvicorn
from mcp.server.auth.middleware.auth_context import AuthContextMiddleware
from mcp.server.auth.middleware.bearer_auth import BearerAuthBackend, RequireAuthMiddleware
from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    ProviderTokenVerifier,
    RefreshToken,
    RegistrationError,
    construct_redirect_uri,
)
from mcp.server.auth.routes import (
    build_metadata,
    build_resource_metadata_url,
    cors_middleware,
    create_auth_routes,
    create_protected_resource_routes,
)
from mcp.server.auth.settings import ClientRegistrationOptions, RevocationOptions
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from pydantic import AnyHttpUrl
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.middleware.authentication import AuthenticationMiddleware
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response, StreamingResponse
from starlette.routing import Route
from starlette.types import Receive, Scope, Send

logger = logging.getLogger("oauth-gateway")

MCP_PATH = "/mcp"
CONSENT_PATH = "/oauth/consent"
METADATA_PATH = "/.well-known/oauth-authorization-server"

#: claude.ai custom connectors send the browser back here after sign-in
DEFAULT_REDIRECT_URIS = (
    "https://claude.ai/api/mcp/auth_callback",
    "https://claude.com/api/mcp/auth_callback",
)

ACCESS_TOKEN_SECONDS = 60 * 60
REFRESH_TOKEN_SECONDS = 60 * 60 * 24 * 90
#: How long an authorization code, or a client waiting for approval, lasts
AUTHORIZATION_SECONDS = 10 * 60
MAX_CLIENTS = 50
MAX_PENDING = 20
MAX_ATTEMPTS = 5
MAX_BODY_BYTES = 8 * 1024 * 1024

HOP_BY_HOP = frozenset({
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
    "te", "trailer", "transfer-encoding", "upgrade",
})
#: Never passed to the server: the client's credential is replaced with the
#: server's own, and httpx sets Host and Content-Length itself
DROPPED_REQUEST_HEADERS = HOP_BY_HOP | {"host", "authorization", "content-length", "cookie"}
DROPPED_RESPONSE_HEADERS = HOP_BY_HOP | {"set-cookie", "www-authenticate"}


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _expired(expires_at: float | None) -> bool:
    return expires_at is not None and expires_at < time.time()


@dataclass
class _Pending:
    expires_at: float
    client: OAuthClientInformationFull
    params: AuthorizationParams
    attempts: int = 0


class OwnerProvider:
    """An OAuth authorization server for the one person who holds the secret.

    Implements the MCP SDK's OAuthAuthorizationServerProvider protocol; the
    SDK's handlers do the request validation (PKCE, redirect URIs, client
    authentication, expiry) and call these methods.
    """

    def __init__(self, public_url: str, secret: str, state_file: str | None,
                 redirect_uris: list[str], server_name: str) -> None:
        self.public_url = public_url.rstrip("/")
        self.server_name = server_name
        self.redirect_uris = set(redirect_uris)
        self._secret = secret.encode("utf-8")
        self._state_file = state_file
        self._lock = threading.Lock()
        self._clients: dict[str, OAuthClientInformationFull] = {}
        self._access: dict[str, AccessToken] = {}
        self._refresh: dict[str, RefreshToken] = {}
        self._pending: dict[str, _Pending] = {}
        self._codes: dict[str, AuthorizationCode] = {}
        self._load()

    # --- the SDK's provider protocol --------------------------------------

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        return self._clients.get(client_id)

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        requested = {str(uri) for uri in client_info.redirect_uris or []}
        if not requested or not requested <= self.redirect_uris:
            logger.warning("Refused to register %r: redirect URIs %s are not allowed",
                           client_info.client_name, sorted(requested))
            raise RegistrationError(
                error="invalid_redirect_uri",
                error_description="This server only accepts clients with an allowed redirect URI.",
            )
        with self._lock:
            client_id = str(client_info.client_id)
            self._clients[client_id] = client_info
            # Some clients register again on every connect: keep the newest, and
            # every client that still holds a refresh token
            connected = {t.client_id for t in self._refresh.values() if not _expired(t.expires_at)}
            unconnected = [cid for cid in self._clients if cid not in connected and cid != client_id]
            for cid in unconnected[:max(0, len(self._clients) - MAX_CLIENTS)]:
                del self._clients[cid]
            self._save()
        logger.info("Registered client %s (%r)", client_id, client_info.client_name)

    async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        request_id = secrets.token_urlsafe(32)
        with self._lock:
            now = time.time()
            for key in [k for k, p in self._pending.items() if p.expires_at < now]:
                del self._pending[key]
            self._pending[request_id] = _Pending(now + AUTHORIZATION_SECONDS, client, params)
            for key in list(self._pending)[:-MAX_PENDING]:
                del self._pending[key]
        return f"{self.public_url}{CONSENT_PATH}?request={request_id}"

    async def load_authorization_code(self, client: OAuthClientInformationFull,
                                      authorization_code: str) -> AuthorizationCode | None:
        code = self._codes.get(authorization_code)
        if code is None or code.client_id != client.client_id or code.expires_at < time.time():
            return None
        return code

    async def exchange_authorization_code(self, client: OAuthClientInformationFull,
                                          authorization_code: AuthorizationCode) -> OAuthToken:
        with self._lock:
            self._codes.pop(authorization_code.code, None)
            token = self._issue(str(client.client_id), authorization_code.scopes, authorization_code.resource)
        logger.info("Issued tokens to client %s (%r)", client.client_id, client.client_name)
        return token

    async def load_refresh_token(self, client: OAuthClientInformationFull,
                                 refresh_token: str) -> RefreshToken | None:
        token = self._refresh.get(_hash(refresh_token))
        if token is None or token.client_id != client.client_id or _expired(token.expires_at):
            return None
        return token.model_copy(update={"token": refresh_token})

    async def exchange_refresh_token(self, client: OAuthClientInformationFull, refresh_token: RefreshToken,
                                     scopes: list[str]) -> OAuthToken:
        with self._lock:
            # Rotation: a refresh token works once
            self._refresh.pop(_hash(refresh_token.token), None)
            return self._issue(str(client.client_id), scopes or refresh_token.scopes, None)

    async def load_access_token(self, token: str) -> AccessToken | None:
        if hmac.compare_digest(hashlib.sha256(token.encode("utf-8", "surrogatepass")).digest(),
                               hashlib.sha256(self._secret).digest()):
            return AccessToken(token=token, client_id="owner", scopes=[])
        access = self._access.get(_hash(token))
        if access is None or _expired(access.expires_at):
            return None
        return access.model_copy(update={"token": token})

    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        with self._lock:
            self._access.pop(_hash(token.token), None)
            if self._refresh.pop(_hash(token.token), None) is not None:
                # A revoked grant takes its access tokens with it (RFC 7009)
                self._access = {h: t for h, t in self._access.items() if t.client_id != token.client_id}
            self._save()
        logger.info("Revoked a token of client %s", token.client_id)

    # --- the consent page --------------------------------------------------

    async def consent(self, request: Request) -> Response:
        form = await request.form() if request.method == "POST" else None
        request_id = str(form.get("request", "")) if form else request.query_params.get("request", "")
        pending = self._pending.get(request_id)
        if pending is None or pending.expires_at < time.time():
            return _page_response("This link expired. Start connecting again from your assistant.", 400)
        redirect_uri = str(pending.params.redirect_uri)

        if form is None:
            return _page_response(self._consent_body(request_id, pending), 200, redirect_uri)

        if form.get("action") == "deny":
            with self._lock:
                self._pending.pop(request_id, None)
            logger.info("Owner denied client %s (%r)", pending.client.client_id, pending.client.client_name)
            return RedirectResponse(construct_redirect_uri(redirect_uri, error="access_denied",
                                                           state=pending.params.state), 302)

        supplied = str(form.get("secret", "")).strip().encode("utf-8")
        if not hmac.compare_digest(hashlib.sha256(supplied).digest(), hashlib.sha256(self._secret).digest()):
            with self._lock:
                pending.attempts += 1
                if pending.attempts >= MAX_ATTEMPTS:
                    self._pending.pop(request_id, None)
            logger.warning("Wrong secret for client %s (%d attempts)", pending.client.client_id, pending.attempts)
            if pending.attempts >= MAX_ATTEMPTS:
                return _page_response("Too many wrong secrets. Start connecting again from your assistant.", 403)
            return _page_response(self._consent_body(request_id, pending, "That secret isn't right."), 401,
                                  redirect_uri)

        code = AuthorizationCode(
            code=secrets.token_urlsafe(32),
            scopes=pending.params.scopes or [],
            expires_at=time.time() + AUTHORIZATION_SECONDS,
            client_id=str(pending.client.client_id),
            code_challenge=pending.params.code_challenge,
            redirect_uri=pending.params.redirect_uri,
            redirect_uri_provided_explicitly=pending.params.redirect_uri_provided_explicitly,
            resource=pending.params.resource,
        )
        with self._lock:
            self._pending.pop(request_id, None)
            now = time.time()
            self._codes = {k: c for k, c in self._codes.items() if c.expires_at >= now}
            self._codes[code.code] = code
        logger.info("Owner approved client %s (%r)", pending.client.client_id, pending.client.client_name)
        return RedirectResponse(construct_redirect_uri(redirect_uri, code=code.code, state=pending.params.state),
                                302)

    def _consent_body(self, request_id: str, pending: _Pending, error: str | None = None) -> str:
        name = html.escape(pending.client.client_name or str(pending.client.client_id))
        server = html.escape(self.server_name)
        back_to = html.escape(urlsplit(str(pending.params.redirect_uri)).netloc)
        error_html = f'<p class="error">{html.escape(error)}</p>' if error else ""
        return f"""
        <h1>Connect {name} to {server}?</h1>
        <p><strong>{name}</strong> wants to use {server} through this server, with everything the server's own
        account there may do. After you allow it, you'll be sent back to <strong>{back_to}</strong>.</p>
        <p>Only allow it if you just started connecting from your own account. To allow it, enter the server's
        secret.</p>
        {error_html}
        <form method="post" action="{CONSENT_PATH}">
          <input type="hidden" name="request" value="{html.escape(request_id)}">
          <input type="password" name="secret" placeholder="Server secret" autocomplete="current-password" autofocus>
          <button type="submit" name="action" value="allow">Allow</button>
          <button type="submit" name="action" value="deny" class="secondary">Deny</button>
        </form>"""

    # --- tokens and state ---------------------------------------------------

    def _issue(self, client_id: str, scopes: list[str], resource: str | None) -> OAuthToken:
        """Issue a token pair; the caller holds the lock."""
        access_token = secrets.token_urlsafe(32)
        refresh_token = secrets.token_urlsafe(32)
        now = int(time.time())
        self._access = {h: t for h, t in self._access.items() if not _expired(t.expires_at)}
        self._refresh = {h: t for h, t in self._refresh.items() if not _expired(t.expires_at)}
        self._access[_hash(access_token)] = AccessToken(token="", client_id=client_id, scopes=scopes,
                                                        expires_at=now + ACCESS_TOKEN_SECONDS, resource=resource)
        self._refresh[_hash(refresh_token)] = RefreshToken(token="", client_id=client_id, scopes=scopes,
                                                           expires_at=now + REFRESH_TOKEN_SECONDS)
        self._save()
        return OAuthToken(access_token=access_token, token_type="Bearer", expires_in=ACCESS_TOKEN_SECONDS,
                          scope=" ".join(scopes) or None, refresh_token=refresh_token)

    def _load(self) -> None:
        if not self._state_file or not os.path.exists(self._state_file):
            return
        try:
            with open(self._state_file, encoding="utf-8") as f:
                state = json.load(f)
            self._clients = {cid: OAuthClientInformationFull.model_validate(c)
                             for cid, c in state.get("clients", {}).items()}
            self._access = {h: AccessToken.model_validate({**t, "token": ""})
                            for h, t in state.get("access_tokens", {}).items()}
            self._refresh = {h: RefreshToken.model_validate({**t, "token": ""})
                             for h, t in state.get("refresh_tokens", {}).items()}
            logger.info("Loaded %d clients and %d refresh tokens", len(self._clients), len(self._refresh))
        except (OSError, ValueError) as e:
            logger.warning("Could not read %s, clients will have to connect again: %s", self._state_file, e)

    def _save(self) -> None:
        """Write the state atomically, readable only by this user; the caller holds the lock."""
        if not self._state_file:
            return
        state = {
            "clients": {cid: c.model_dump(mode="json", exclude_none=True) for cid, c in self._clients.items()},
            "access_tokens": {h: t.model_dump(mode="json", exclude={"token"}, exclude_none=True)
                              for h, t in self._access.items() if not _expired(t.expires_at)},
            "refresh_tokens": {h: t.model_dump(mode="json", exclude={"token"}, exclude_none=True)
                               for h, t in self._refresh.items() if not _expired(t.expires_at)},
        }
        directory = os.path.dirname(self._state_file) or "."
        try:
            fd, tmp = tempfile.mkstemp(dir=directory, prefix=".oauth-state-")
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(state, f)
            os.chmod(tmp, 0o600)
            os.replace(tmp, self._state_file)
        except OSError as e:
            logger.error("Could not save %s, clients will have to connect again after a restart: %s",
                         self._state_file, e)


def _page_response(body: str, status_code: int, redirect_uri: str | None = None) -> HTMLResponse:
    # The form posts here and is then redirected to the client, which
    # form-action has to allow too
    form_action = "'self'"
    if redirect_uri:
        parts = urlsplit(redirect_uri)
        form_action += f" {parts.scheme}://{parts.netloc}"
    headers = {
        "Content-Security-Policy": f"default-src 'none'; style-src 'unsafe-inline'; form-action {form_action}; "
                                   "frame-ancestors 'none'; base-uri 'none'",
        "X-Frame-Options": "DENY",
        "Referrer-Policy": "no-referrer",
        "Cache-Control": "no-store",
    }
    page = f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Connect a client</title>
<style>
  body {{ font-family: -apple-system, system-ui, sans-serif; max-width: 32rem; margin: 3rem auto; padding: 0 1rem;
         line-height: 1.5; color: #1a1a1a; background: #fff; }}
  input {{ width: 100%; box-sizing: border-box; padding: .6rem; margin: .5rem 0 1rem; font-size: 1rem; }}
  button {{ padding: .6rem 1.2rem; font-size: 1rem; margin-right: .5rem; }}
  .secondary {{ background: none; border: 1px solid #999; }}
  .error {{ color: #b00020; }}
  @media (prefers-color-scheme: dark) {{ body {{ color: #eee; background: #121212; }} }}
</style></head><body>{body}</body></html>"""
    return HTMLResponse(page, status_code=status_code, headers=headers)


class UpstreamProxy:
    """Relays a request to the MCP server with its own token, streaming the answer back."""

    def __init__(self, base_url: str, token: str) -> None:
        self._authorization = f"Bearer {token}".encode("latin-1")
        # No read timeout: a server-sent event stream stays open
        self.client = httpx.AsyncClient(base_url=base_url, follow_redirects=False,
                                        timeout=httpx.Timeout(connect=5.0, read=None, write=60.0, pool=10.0))

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        request = Request(scope, receive)
        body = bytearray()
        async for chunk in request.stream():
            body += chunk
            if len(body) > MAX_BODY_BYTES:
                await PlainTextResponse("Request body too large", status_code=413)(scope, receive, send)
                return
        headers = [(k, v) for k, v in request.headers.raw
                   if k.decode("latin-1").lower() not in DROPPED_REQUEST_HEADERS]
        headers.append((b"authorization", self._authorization))
        query = scope.get("query_string", b"").decode("latin-1")
        upstream = self.client.build_request(request.method, MCP_PATH + (f"?{query}" if query else ""),
                                             headers=headers, content=bytes(body))
        try:
            response = await self.client.send(upstream, stream=True)
        except httpx.TimeoutException:
            logger.error("The MCP server did not answer in time")
            await PlainTextResponse("Upstream timeout", status_code=504)(scope, receive, send)
            return
        except httpx.HTTPError as e:
            logger.error("Could not reach the MCP server: %s", e)
            await PlainTextResponse("Upstream unavailable", status_code=502)(scope, receive, send)
            return

        if response.status_code in (401, 403):
            # The server refused the gateway's own token: a configuration error.
            # Passing it on would make the client sign in again, in a loop.
            await response.aclose()
            logger.error("The MCP server refused the gateway's token (HTTP %d): check GATEWAY_UPSTREAM_TOKEN",
                         response.status_code)
            await PlainTextResponse("Upstream refused the gateway", status_code=502)(scope, receive, send)
            return

        response_headers = [(k.decode("latin-1"), v.decode("latin-1")) for k, v in response.headers.raw
                            if k.decode("latin-1").lower() not in DROPPED_RESPONSE_HEADERS]

        async def relay():
            try:
                async for chunk in response.aiter_raw():
                    yield chunk
            finally:
                with anyio.CancelScope(shield=True):
                    await response.aclose()

        relayed = StreamingResponse(relay(), status_code=response.status_code)
        relayed.raw_headers = [(k.encode("latin-1"), v.encode("latin-1")) for k, v in response_headers]
        await relayed(scope, receive, send)


def build_app(public_url: str, secret: str, upstream_url: str, upstream_token: str, state_file: str | None,
              redirect_uris: list[str], server_name: str) -> Starlette:
    provider = OwnerProvider(public_url, secret, state_file, redirect_uris, server_name)
    proxy = UpstreamProxy(upstream_url, upstream_token)
    issuer = AnyHttpUrl(provider.public_url)
    resource = AnyHttpUrl(provider.public_url + MCP_PATH)
    registration = ClientRegistrationOptions(enabled=True)
    revocation = RevocationOptions(enabled=True)

    # The SDK's metadata, plus public clients ("none"), which its handlers
    # support but its metadata does not advertise
    metadata = build_metadata(issuer, None, registration, revocation)
    metadata.token_endpoint_auth_methods_supported = ["none", "client_secret_post", "client_secret_basic"]
    metadata_json = metadata.model_dump(mode="json", exclude_none=True)

    async def authorization_server_metadata(request: Request) -> Response:
        return JSONResponse(metadata_json, headers={"Cache-Control": "public, max-age=3600"})

    resource_routes = create_protected_resource_routes(resource, [issuer], resource_name=server_name)
    upstream_host = urlsplit(upstream_url)

    async def livez(request: Request) -> Response:
        return PlainTextResponse("ok")

    async def readyz(request: Request) -> Response:
        # Ready once the MCP server accepts connections
        try:
            with anyio.fail_after(2):
                stream = await anyio.connect_tcp(upstream_host.hostname, upstream_host.port or 80)
                await stream.aclose()
        except (OSError, TimeoutError):
            return PlainTextResponse("upstream not reachable", status_code=503)
        return PlainTextResponse("ok")

    protected = RequireAuthMiddleware(proxy, [], build_resource_metadata_url(resource))
    routes = [
        Route(METADATA_PATH, endpoint=cors_middleware(authorization_server_metadata, ["GET", "OPTIONS"]),
              methods=["GET", "OPTIONS"]),
        *[route for route in create_auth_routes(provider, issuer, None, registration, revocation)
          if route.path != METADATA_PATH],
        *resource_routes,
        # Clients that look for the resource metadata at the root as well
        Route("/.well-known/oauth-protected-resource", endpoint=resource_routes[0].endpoint,
              methods=["GET", "OPTIONS"]),
        Route(CONSENT_PATH, endpoint=provider.consent, methods=["GET", "POST"]),
        Route(MCP_PATH, endpoint=protected),
        Route(MCP_PATH + "/", endpoint=protected),
        Route("/livez", endpoint=livez),
        Route("/readyz", endpoint=readyz),
    ]

    @asynccontextmanager
    async def lifespan(app: Starlette):
        yield
        await proxy.client.aclose()

    return Starlette(
        routes=routes,
        middleware=[
            Middleware(AuthenticationMiddleware, backend=BearerAuthBackend(ProviderTokenVerifier(provider))),
            Middleware(AuthContextMiddleware),
        ],
        lifespan=lifespan,
    )


def _required(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise SystemExit(f"{name} is not set")
    return value


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    # One line per proxied request is uvicorn's access log already
    logging.getLogger("httpx").setLevel(logging.WARNING)
    public_url = _required("GATEWAY_PUBLIC_URL")
    secret = _required("GATEWAY_SECRET")
    if len(secret) < 32:
        raise SystemExit("GATEWAY_SECRET must be at least 32 characters")
    redirect_uris = [u.strip() for u in os.environ.get("GATEWAY_REDIRECT_URIS", "").split(",") if u.strip()]
    app = build_app(
        public_url=public_url,
        secret=secret,
        upstream_url=_required("GATEWAY_UPSTREAM_URL"),
        upstream_token=_required("GATEWAY_UPSTREAM_TOKEN"),
        state_file=os.environ.get("GATEWAY_STATE_FILE") or None,
        redirect_uris=redirect_uris or list(DEFAULT_REDIRECT_URIS),
        server_name=os.environ.get("GATEWAY_SERVER_NAME", "MCP server"),
    )
    uvicorn.run(app, host=os.environ.get("GATEWAY_HOST", "0.0.0.0"), port=int(os.environ.get("GATEWAY_PORT", "8080")),
                proxy_headers=False, server_header=False, log_level="info")


if __name__ == "__main__":
    main()
