"""Per-browser Entra sign-in; tokens remain in server-side sessions."""

import logging
import os
import secrets
import tempfile
from datetime import timedelta
from urllib.parse import urlparse

import msal
import requests
from cachelib.file import FileSystemCache
from flask import redirect, request, session
from flask_session import Session

logger = logging.getLogger(__name__)
SCOPES = ["https://database.windows.net/user_impersonation"]
ADMIN_ROLE = "PI.TagAdmin"
REQUIRED_SETTINGS = (
    "AZURE_TENANT_ID", "AZURE_CLIENT_ID", "AZURE_CLIENT_SECRET",
    "AZURE_REDIRECT_URI", "FLASK_SECRET_KEY",
)


class SignInRequired(RuntimeError):
    pass


class PermissionDenied(RuntimeError):
    pass


def missing_settings() -> list[str]:
    return [name for name in REQUIRED_SETTINGS if not os.getenv(name)]


def _client(cache=None):
    return msal.ConfidentialClientApplication(
        os.environ["AZURE_CLIENT_ID"],
        authority="https://login.microsoftonline.com/" + os.environ["AZURE_TENANT_ID"],
        client_credential=os.environ["AZURE_CLIENT_SECRET"],
        token_cache=cache,
    )


def current_user() -> str | None:
    return session.get("user")


def is_admin() -> bool:
    return bool(current_user()) and ADMIN_ROLE in session.get("roles", [])


def admin_token() -> str:
    if not current_user():
        raise SignInRequired("Sign in with Microsoft to access administration.")
    if not is_admin():
        logger.warning("Rejected PI registry admin operation without the required role")
        raise PermissionDenied("Administrator access is required.")
    return access_token()


def access_token() -> str:
    if missing_settings() or not current_user():
        raise SignInRequired("Sign in with Microsoft to access Azure SQL.")
    cache = msal.SerializableTokenCache()
    cache.deserialize(session.get("token_cache", ""))
    client = _client(cache)
    accounts = client.get_accounts()
    result = client.acquire_token_silent(SCOPES, account=accounts[0]) if accounts else None
    if cache.has_state_changed:
        session["token_cache"] = cache.serialize()
    if not result or "access_token" not in result:
        raise SignInRequired("Your Microsoft session has expired. Sign in again.")
    return result["access_token"]


def init_app(server):
    configured = not missing_settings()
    redirect_uri = os.getenv("AZURE_REDIRECT_URI", "")
    parsed = urlparse(redirect_uri)
    if configured and (
        parsed.path != "/auth/callback" or parsed.query or parsed.fragment
        or not parsed.netloc
        or (parsed.scheme != "https" and not (
            parsed.scheme == "http" and parsed.hostname in ("localhost", "127.0.0.1")
        ))
    ):
        raise ValueError("AZURE_REDIRECT_URI must be an HTTPS URL ending in /auth/callback (HTTP allowed on localhost).")
    session_directory = tempfile.TemporaryDirectory(prefix="pi-tag-sessions-")
    session_dir = session_directory.name
    os.chmod(session_dir, 0o700)
    server.extensions["pi_tag_session_directory"] = session_directory
    server.config.update(
        SECRET_KEY=os.getenv("FLASK_SECRET_KEY") or secrets.token_hex(32),
        SESSION_TYPE="cachelib",
        SESSION_CACHELIB=FileSystemCache(session_dir, threshold=500, mode=0o600),
        SESSION_COOKIE_NAME="pi_tag_session",
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SECURE=bool(os.getenv("DATABRICKS_APP_URL")) or parsed.scheme == "https",
        SESSION_COOKIE_SAMESITE="Lax",
        PERMANENT_SESSION_LIFETIME=timedelta(hours=8),
    )
    Session(server)

    @server.get("/auth/login")
    def login():
        if missing_settings():
            return "Microsoft sign-in is not configured. See the app setup instructions.", 503
        session.clear()
        server.session_interface.regenerate(session)
        try:
            flow = _client().initiate_auth_code_flow(SCOPES, redirect_uri=redirect_uri)
        except (ValueError, msal.exceptions.MsalServiceError, requests.RequestException) as exc:
            logger.error("Could not start Microsoft sign-in (%s)", type(exc).__name__)
            session["auth_error"] = "Could not start Microsoft sign-in. Check the Entra configuration."
            return redirect("/")
        if "auth_uri" not in flow:
            session["auth_error"] = "Microsoft did not return a sign-in URL. Contact your administrator."
            return redirect("/")
        session["auth_flow"] = flow
        return redirect(flow["auth_uri"])

    @server.get("/auth/callback")
    def callback():
        flow = session.pop("auth_flow", None)
        if missing_settings() or not flow:
            session["auth_error"] = "Sign-in session is missing or expired. Please try again."
            return redirect("/")
        cache = msal.SerializableTokenCache()
        try:
            result = _client(cache).acquire_token_by_auth_code_flow(flow, request.args)
        except (ValueError, msal.exceptions.MsalServiceError, requests.RequestException) as exc:
            logger.error("Microsoft callback rejected (%s)", type(exc).__name__)
            session["auth_error"] = "Microsoft sign-in could not be verified. Please try again."
            return redirect("/")
        if "access_token" not in result:
            logger.warning("Microsoft sign-in failed: %s", result.get("error", "missing_token"))
            session["auth_error"] = "Microsoft sign-in was not completed. Check tenant, consent and app registration."
            return redirect("/")
        claims = result.get("id_token_claims", {})
        actor = claims.get("preferred_username") or claims.get("oid")
        if not actor:
            session["auth_error"] = "Microsoft did not provide a user identity."
            return redirect("/")
        session.clear()
        session["user"] = actor
        session["roles"] = [
            role for role in claims.get("roles", []) if isinstance(role, str)
        ]
        session["token_cache"] = cache.serialize()
        server.session_interface.regenerate(session)
        return redirect("/")

    @server.post("/auth/logout")
    def logout():
        session.clear()
        return redirect("/")
