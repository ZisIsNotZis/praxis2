"""Sign in with ChatGPT for a local OAuth public client."""

import base64
import errno
import json
import os
import secrets
import tempfile
import time
import webbrowser
from contextlib import contextmanager
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener
from uuid import uuid4

ISSUER = "https://auth.openai.com"
RESOURCE = "https://api.openai.com/v1"
DYNAMIC_CLIENT = "dynamic_agent_client"
PLAN_SCOPE = "chatgpt.tokens.use.direct"
SCOPES = "openid profile email offline_access resource.invoke " + PLAN_SCOPE
CALLBACK_PATH = "/auth/callback"
TERMINAL_REFRESH_ERRORS = {
    "invalid_grant", "invalid_refresh_token", "token_expired", "refresh_token_expired",
    "refresh_token_invalidated", "refresh_token_reused",
}


class ChatGPTAuthError(Exception):
    pass


class TokenError(ChatGPTAuthError):
    def __init__(self, status, code):
        super().__init__(f"ChatGPT OAuth token exchange failed (HTTP {status}).")
        self.status = status
        self.code = code


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def chatgpt_opener():
    proxy = os.environ.get("PRAXIS2_CHATGPT_HTTPS_PROXY", "").strip()
    if not proxy:
        return None
    try:
        parsed = urlsplit(proxy)
        valid = (parsed.scheme in {"http", "https"} and parsed.hostname in {"127.0.0.1", "localhost", "::1"}
                 and parsed.port and parsed.path in {"", "/"} and not (
                     parsed.username or parsed.password or parsed.query or parsed.fragment))
    except ValueError:
        valid = False
    if not valid:
        raise ChatGPTAuthError("The configured ChatGPT proxy must be a loopback HTTP(S) endpoint.")
    return build_opener(ProxyHandler({"https": proxy}), NoRedirect())


def exchange(**form):
    request = Request(
        ISSUER + "/api/accounts/oauth/token",
        data=urlencode({**form, "resource": RESOURCE}).encode(),
        headers={"Accept": "application/json", "Content-Type": "application/x-www-form-urlencoded"},
    )
    try:
        with (chatgpt_opener() or build_opener(NoRedirect())).open(request, timeout=20) as response:
            result = json.load(response)
    except HTTPError as exc:
        with exc:
            try:
                code = json.loads(exc.read(8192)).get("error")
            except (ValueError, AttributeError, OSError):
                code = None
        raise TokenError(exc.code, code if isinstance(code, str) else None) from None
    except (OSError, URLError, ValueError):
        raise ChatGPTAuthError("Could not read the ChatGPT OAuth token response. Try again.") from None
    if not isinstance(result, dict):
        raise ChatGPTAuthError("Invalid ChatGPT OAuth token response.")
    return result


def verify_id_token(token, client_id, nonce):
    try:
        import jwt  # type: ignore[import-untyped]
    except ImportError:
        raise ChatGPTAuthError("Install Praxis2 requirements before signing in with ChatGPT.") from None

    try:
        key = jwt.PyJWKClient(ISSUER + "/.well-known/jwks.json", timeout=15).get_signing_key_from_jwt(token)
        identity = jwt.decode(
            token, key.key, algorithms=["RS256"], audience=client_id, issuer=ISSUER,
            options={"require": ["sub", "iat", "exp"]}, leeway=5,
        )
    except (jwt.PyJWTError, ValueError, TypeError, OSError):
        raise ChatGPTAuthError("Could not verify the ChatGPT ID token.") from None
    if identity.get("nonce") != nonce or not identity["sub"]:
        raise ChatGPTAuthError("The ChatGPT ID token does not match this sign-in.")
    audience = identity["aud"]
    if isinstance(audience, list) and len(audience) != 1 and identity.get("azp") != client_id:
        raise ChatGPTAuthError("The ChatGPT ID token does not identify this client.")
    return identity


def token_record(result):
    scopes = result.get("scope", "")
    expires = result.get("expires_in")
    access = result.get("access_token")
    refresh = result.get("refresh_token")
    token_type = result.get("token_type")
    if not isinstance(scopes, str):
        raise ChatGPTAuthError("Invalid ChatGPT OAuth scopes.")
    if PLAN_SCOPE in scopes.split() and (
        type(expires) is not int or expires <= 0 or not isinstance(access, str) or not access
        or not isinstance(refresh, str) or not refresh
        or not isinstance(token_type, str) or token_type.lower() != "bearer"
    ):
        raise ChatGPTAuthError("ChatGPT did not issue a usable renewable session.")
    return {"scopes": scopes.split(), "access_token": access, "refresh_token": refresh,
            "expires_at": time.time() + (expires if type(expires) is int else 0)}


def authorize(client_id, host_id, require_consent=False):
    state, nonce, verifier = (secrets.token_urlsafe(32) for _ in range(3))
    received = {}

    class Callback(BaseHTTPRequestHandler):
        def setup(self):
            self.request.settimeout(2)
            super().setup()

        def log_message(self, format, *args):
            pass

        def do_GET(self):
            url = urlsplit(self.path)
            if url.path != CALLBACK_PATH:
                self.send_error(404)
                return
            port = getattr(self.server, "server_port", 0)
            if self.headers.get("Host") != f"127.0.0.1:{port}":
                self.send_error(400, "Invalid callback host")
                return
            params = parse_qs(url.query, keep_blank_values=True)
            if params.get("state") != [state] or any(len(values) != 1 for values in params.values()):
                self.send_error(400, "Invalid callback state")
                return
            received.update({name: values[0] for name, values in params.items()})
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            self.end_headers()
            self.wfile.write(b"Return to Praxis2 to finish signing in.")

    with HTTPServer(("127.0.0.1", 0), Callback) as server:
        redirect_uri = f"http://127.0.0.1:{server.server_port}{CALLBACK_PATH}"
        params = {
            "client_id": client_id, "ext_agent_host_id": host_id, "response_type": "code",
            "redirect_uri": redirect_uri, "scope": SCOPES, "resource": RESOURCE, "state": state,
            "nonce": nonce, "code_challenge_method": "S256",
            "code_challenge": base64.urlsafe_b64encode(sha256(verifier.encode()).digest()).decode().rstrip("="),
        }
        if client_id == DYNAMIC_CLIENT:
            params["agent_name_hint"] = "Praxis2"
        elif require_consent:
            params["prompt"] = "consent"
        url = ISSUER + "/api/accounts/authorize?" + urlencode(params)
        print("Continue with ChatGPT in your browser.", flush=True)
        if not webbrowser.open(url):
            print(f"Open this link in a browser on this host:\n{url}", flush=True)
        deadline = time.monotonic() + 300
        server.timeout = 1
        while not received and time.monotonic() < deadline:
            server.handle_request()

    if not received:
        raise ChatGPTAuthError("ChatGPT sign-in timed out.")
    if "error" in received or not received.get("code"):
        raise ChatGPTAuthError("ChatGPT sign-in was declined or could not be completed.")
    issued = received.get("client_id", "" if client_id == DYNAMIC_CLIENT else client_id)
    if (not issued or issued == DYNAMIC_CLIENT
            or client_id != DYNAMIC_CLIENT and issued != client_id):
        raise ChatGPTAuthError("ChatGPT returned an unexpected OAuth client ID.")
    return issued, nonce, {
        "grant_type": "authorization_code", "client_id": issued, "code": received["code"],
        "redirect_uri": redirect_uri, "code_verifier": verifier,
    }


class ChatGPTAuth:
    def __init__(self, path=None):
        config = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
        if path is not None:
            self.path = Path(path).expanduser()
            return
        self.path = Path(os.environ.get("PRAXIS2_CHATGPT_AUTH_FILE") or config / "praxis2/chatgpt.json").expanduser()

    @contextmanager
    def locked(self):
        try:
            self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            fd = os.open(self.path.with_suffix(self.path.suffix + ".lock"), os.O_CREAT | os.O_RDWR, 0o600)
            with os.fdopen(fd, "r+") as lock:
                if os.name == "nt":
                    import msvcrt

                    try:
                        msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
                    except OSError as exc:
                        if exc.errno == errno.EINVAL:
                            raise ChatGPTAuthError("This filesystem cannot lock the ChatGPT credential store. "
                                                   "Use a Windows-local configuration directory.") from None
                        if exc.errno not in (errno.EACCES, errno.EAGAIN):
                            raise
                        msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
                else:
                    import fcntl
                    fcntl.flock(lock, fcntl.LOCK_EX)
                yield
        except OSError:
            raise ChatGPTAuthError("Could not access the local ChatGPT credential store.") from None

    def read(self):
        try:
            with self.path.open(encoding="utf-8") as source:
                if os.name != "nt" and os.fstat(source.fileno()).st_mode & 0o077:
                    raise ChatGPTAuthError("ChatGPT credentials must have owner-only permissions.")
                result = json.load(source)
        except FileNotFoundError:
            return {}
        except ValueError:
            raise ChatGPTAuthError("The local ChatGPT credentials are invalid.") from None
        if not isinstance(result, dict):
            raise ChatGPTAuthError("The local ChatGPT credentials are invalid.")
        return result

    def write(self, record):
        fd, name = tempfile.mkstemp(dir=self.path.parent, prefix=self.path.name + ".")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as target:
                json.dump(record, target)
                target.flush()
                os.fsync(target.fileno())
            os.replace(name, self.path)
        finally:
            Path(name).unlink(missing_ok=True)

    def headers(self):
        access, _ = self.session()
        return {"Authorization": "Bearer " + access}

    def session(self):
        with self.locked():
            record = self.read()
            if PLAN_SCOPE not in (record.get("scopes") or []):
                raise ChatGPTAuthError("Run python -m praxis2 chatgpt-login to authorize ChatGPT plan usage.")
            access = record.get("access_token")
            expires_at = record.get("expires_at")
            identity = tuple(record.get(name) for name in ("issuer", "client_id", "subject", "ext_agent_host_id"))
            scope = sha256(json.dumps(identity).encode()).hexdigest() if all(identity) else None
            if isinstance(access, str) and access and isinstance(expires_at, (int, float)) and expires_at > time.time() + 30:
                return access, scope
            if not record.get("refresh_token") or not record.get("client_id"):
                raise ChatGPTAuthError("Run python -m praxis2 chatgpt-login to renew ChatGPT plan access.")
            try:
                result = exchange(grant_type="refresh_token", client_id=record["client_id"],
                                  refresh_token=record["refresh_token"])
            except TokenError as exc:
                if exc.code not in TERMINAL_REFRESH_ERRORS:
                    raise
                for key in ("access_token", "refresh_token", "expires_at"):
                    record.pop(key, None)
                self.write(record)
                raise ChatGPTAuthError("ChatGPT session expired. Run python -m praxis2 chatgpt-login.") from None
            updated = token_record(result)
            self.write({**record, **updated})
            if PLAN_SCOPE not in updated["scopes"]:
                raise ChatGPTAuthError("Run python -m praxis2 chatgpt-login to authorize ChatGPT plan usage.")
            return updated["access_token"], scope


def login(*, client_id=None, host_id=None, path=None):
    auth = ChatGPTAuth(path)
    with auth.locked():
        current = auth.read()
        previous_client = current.get("client_id")
        previous_host = current.get("ext_agent_host_id")
        if previous_client and client_id and previous_client != client_id:
            raise ChatGPTAuthError("Use a separate PRAXIS2_CHATGPT_AUTH_FILE for another ChatGPT registration.")
        if previous_host and host_id and previous_host != host_id:
            raise ChatGPTAuthError("This registration uses a different ChatGPT host ID.")
        host_id = host_id or previous_host or uuid4().urn
        if not previous_host:
            auth.write({**current, "ext_agent_host_id": host_id})

    selected_client = client_id or previous_client or DYNAMIC_CLIENT
    require_consent = bool(previous_client and PLAN_SCOPE not in current.get("scopes", []))
    issued, nonce, grant = authorize(selected_client, host_id, require_consent)
    try:
        result = exchange(**grant)
    except TokenError as exc:
        if exc.code != "invalid_grant":
            raise
        issued, nonce, grant = authorize(issued, host_id, require_consent)
        result = exchange(**grant)
    id_token = result.get("id_token")
    if not isinstance(id_token, str):
        raise ChatGPTAuthError("ChatGPT did not return an ID token.")
    identity = verify_id_token(id_token, issued, nonce)
    updated = token_record(result)

    with auth.locked():
        latest = auth.read()
        if (latest.get("ext_agent_host_id") != host_id
                or latest.get("client_id") not in (None, issued)
                or latest.get("subject") not in (None, identity["sub"])):
            raise ChatGPTAuthError("The signed-in ChatGPT account does not match the selected registration.")
        auth.write({
            "client_id": issued, "ext_agent_host_id": host_id, "issuer": ISSUER, "subject": identity["sub"],
            "email": identity.get("email"), "id_token": id_token, **updated,
        })
    if PLAN_SCOPE not in updated["scopes"]:
        raise ChatGPTAuthError("ChatGPT sign-in was saved. Grant ChatGPT plan usage by running chatgpt-login again.")
    print("ChatGPT plan usage authorized.")
