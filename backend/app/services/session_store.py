from __future__ import annotations

import asyncio
import base64
import hashlib
import secrets
import threading
import time
from dataclasses import dataclass, field
from typing import Optional

from cryptography.fernet import Fernet
from fastapi import Depends, HTTPException, Request, Response, WebSocket, status

from app.config import Settings, get_settings
from app.schemas.auth import UserProfile
from app.schemas.runtime import GpuInfo, RuntimeState

MAX_OAUTH_STATES = 5000
MAX_SESSIONS = 1000
ABSOLUTE_SESSION_TTL_SECONDS = 7 * 86400


def derive_fernet_key(secret_key: str) -> bytes:
    """Derive a 32-byte URL-safe base64 Fernet key from SESSION_SECRET_KEY via SHA-256."""
    digest = hashlib.sha256(secret_key.encode("utf-8")).digest()
    return base64.urlsafe_b64encode(digest)


def _create_fernet(secret_key: Optional[str] = None) -> Fernet:
    key_material = secret_key if secret_key else get_settings().session_secret_key
    return Fernet(derive_fernet_key(key_material))


@dataclass
class OAuthStateRecord:
    state: str
    code_verifier: str
    created_at: float = field(default_factory=time.time)
    redirect_uri: Optional[str] = None
    frontend_origin: Optional[str] = None


class SessionData:
    """
    Server-side user session with Fernet-encrypted OAuth tokens at rest in memory.
    Plaintext access_token and refresh_token are NEVER stored as raw attributes.
    """

    def __init__(
        self,
        *,
        session_id: str,
        user: UserProfile,
        access_token: str,
        refresh_token: Optional[str] = None,
        token_expires_at: Optional[float] = None,
        created_at: Optional[float] = None,
        updated_at: Optional[float] = None,
        runtime_state: RuntimeState = "disconnected",
        runtime_session_id: Optional[str] = None,
        runtime_endpoint: Optional[str] = None,
        notebook_id: Optional[str] = None,
        gpu: Optional[GpuInfo] = None,
        system_ram_total_gb: Optional[float] = None,
        active_model_id: Optional[str] = None,
        llama_server_healthy: bool = False,
        llama_server_url: str = "http://127.0.0.1:8080",
        last_activity_ts: Optional[float] = None,
        warning_active: bool = False,
        runtime_message: Optional[str] = None,
        fernet: Optional[Fernet] = None,
    ) -> None:
        now = time.time()
        self._fernet: Fernet = fernet or _create_fernet()
        self.session_id: str = session_id
        self.user: UserProfile = user
        self._encrypted_access_token: bytes = b""
        self._encrypted_refresh_token: Optional[bytes] = None
        self.set_access_token(access_token)
        self.set_refresh_token(refresh_token)

        self.token_expires_at: Optional[float] = token_expires_at
        self.created_at: float = created_at if created_at is not None else now
        self.updated_at: float = updated_at if updated_at is not None else now

        # Colab runtime state scoped to this user session
        self.runtime_state: RuntimeState = runtime_state
        self.runtime_session_id: Optional[str] = runtime_session_id
        self.runtime_endpoint: Optional[str] = runtime_endpoint
        self.notebook_id: Optional[str] = notebook_id
        self.gpu: Optional[GpuInfo] = gpu
        self.system_ram_total_gb: Optional[float] = system_ram_total_gb
        self.active_model_id: Optional[str] = active_model_id
        self.llama_server_healthy: bool = llama_server_healthy
        self.llama_server_url: str = llama_server_url
        self.last_remote_llama_health_ts: float = 0.0
        self.chat_history: list[dict[str, str]] = []
        self.last_activity_ts: float = last_activity_ts if last_activity_ts is not None else now
        self.warning_active: bool = warning_active
        self.runtime_message: Optional[str] = runtime_message

    def get_access_token(self) -> str:
        return self._fernet.decrypt(self._encrypted_access_token).decode("utf-8")

    def set_access_token(self, plaintext_token: str) -> None:
        self._encrypted_access_token = self._fernet.encrypt(plaintext_token.encode("utf-8"))

    def get_refresh_token(self) -> Optional[str]:
        if self._encrypted_refresh_token is None:
            return None
        return self._fernet.decrypt(self._encrypted_refresh_token).decode("utf-8")

    def set_refresh_token(self, plaintext_token: Optional[str]) -> None:
        if not plaintext_token:
            self._encrypted_refresh_token = None
            return
        self._encrypted_refresh_token = self._fernet.encrypt(plaintext_token.encode("utf-8"))

    @property
    def access_token(self) -> str:
        return self.get_access_token()

    @access_token.setter
    def access_token(self, value: str) -> None:
        self.set_access_token(value)

    @property
    def refresh_token(self) -> Optional[str]:
        return self.get_refresh_token()

    @refresh_token.setter
    def refresh_token(self, value: Optional[str]) -> None:
        self.set_refresh_token(value)


class SessionStore:
    """Thread-safe server-side encrypted session and OAuth PKCE/CSRF state store."""

    def __init__(
        self,
        ttl_seconds: int = 86400,
        oauth_state_ttl_seconds: int = 600,
        secret_key: Optional[str] = None,
        *,
        max_sessions: int = MAX_SESSIONS,
        max_oauth_states: int = MAX_OAUTH_STATES,
        absolute_ttl_seconds: int = ABSOLUTE_SESSION_TTL_SECONDS,
    ) -> None:
        self._ttl_seconds = ttl_seconds
        self._oauth_state_ttl_seconds = oauth_state_ttl_seconds
        self._max_sessions = max_sessions
        self._max_oauth_states = max_oauth_states
        self._absolute_ttl_seconds = absolute_ttl_seconds
        self._fernet = _create_fernet(secret_key)
        self._sessions: dict[str, SessionData] = {}
        self._oauth_states: dict[str, OAuthStateRecord] = {}
        self._refresh_locks: dict[str, asyncio.Lock] = {}
        self._lifecycle_locks: dict[str, asyncio.Lock] = {}
        self._deploy_locks: dict[str, asyncio.Lock] = {}
        self._expired_runtime_sessions: list[SessionData] = []
        self._lock = threading.RLock()

    def create_oauth_state(
        self,
        *,
        redirect_uri: Optional[str] = None,
        frontend_origin: Optional[str] = None,
    ) -> OAuthStateRecord:
        now = time.time()
        record = OAuthStateRecord(
            state=secrets.token_urlsafe(32),
            code_verifier=secrets.token_urlsafe(64),
            created_at=now,
            redirect_uri=redirect_uri,
            frontend_origin=frontend_origin,
        )
        with self._lock:
            self._prune_oauth_states_locked(now)
            while len(self._oauth_states) >= self._max_oauth_states:
                oldest_state = next(iter(self._oauth_states))
                self._oauth_states.pop(oldest_state, None)
            self._oauth_states[record.state] = record
        return record

    def consume_oauth_state(self, state: str) -> Optional[OAuthStateRecord]:
        now = time.time()
        with self._lock:
            self._prune_oauth_states_locked(now)
            record = self._oauth_states.pop(state, None)
            if record is None:
                return None
            if now - record.created_at > self._oauth_state_ttl_seconds:
                return None
            return record

    def create_session(
        self,
        *,
        user: UserProfile,
        access_token: str,
        refresh_token: Optional[str] = None,
        expires_in: Optional[int] = None,
        llama_server_url: str = "http://127.0.0.1:8080",
    ) -> SessionData:
        now = time.time()
        session_id = secrets.token_urlsafe(32)
        expires_at = (now + expires_in) if expires_in is not None else None
        session = SessionData(
            session_id=session_id,
            user=user,
            access_token=access_token,
            refresh_token=refresh_token,
            token_expires_at=expires_at,
            created_at=now,
            updated_at=now,
            last_activity_ts=now,
            llama_server_url=llama_server_url,
            fernet=self._fernet,
        )
        with self._lock:
            self._prune_sessions_locked(now)
            while len(self._sessions) >= self._max_sessions:
                oldest_sid = next(iter(self._sessions))
                self._remove_session_locked(oldest_sid)
            self._sessions[session_id] = session
        return session

    def get_session(self, session_id: Optional[str]) -> Optional[SessionData]:
        if not session_id:
            return None
        now = time.time()
        with self._lock:
            session = self._sessions.get(session_id)
            if session is None:
                return None
            if self._is_session_expired(session, now):
                self._expire_session_locked(session_id, session)
                return None
            return session

    def get_and_touch_session(self, session_id: Optional[str]) -> Optional[SessionData]:
        if not session_id:
            return None
        now = time.time()
        with self._lock:
            session = self._sessions.get(session_id)
            if session is None:
                return None
            if self._is_session_expired(session, now):
                self._expire_session_locked(session_id, session)
                return None
            session.updated_at = now
            return session

    def touch_session(self, session_id: str) -> Optional[SessionData]:
        now = time.time()
        with self._lock:
            session = self._sessions.get(session_id)
            if session is None:
                return None
            if self._is_session_expired(session, now):
                self._expire_session_locked(session_id, session)
                return None
            session.updated_at = now
            return session

    def update_tokens(
        self,
        session_id: str,
        *,
        access_token: str,
        refresh_token: Optional[str] = None,
        expires_in: Optional[int] = None,
    ) -> Optional[SessionData]:
        now = time.time()
        with self._lock:
            session = self._sessions.get(session_id)
            if session is None:
                return None
            if self._is_session_expired(session, now):
                self._expire_session_locked(session_id, session)
                return None
            session.set_access_token(access_token)
            if refresh_token:
                session.set_refresh_token(refresh_token)
            if expires_in is not None:
                session.token_expires_at = now + expires_in
            session.updated_at = now
            return session

    def get_refresh_lock(self, session_id: str) -> asyncio.Lock:
        now = time.time()
        with self._lock:
            session = self._sessions.get(session_id)
            if session is None:
                return asyncio.Lock()
            if self._is_session_expired(session, now):
                self._expire_session_locked(session_id, session)
                return asyncio.Lock()
            lock = self._refresh_locks.get(session_id)
            if lock is None:
                lock = asyncio.Lock()
                self._refresh_locks[session_id] = lock
            return lock

    def get_lifecycle_lock(self, session_id: str) -> asyncio.Lock:
        now = time.time()
        with self._lock:
            session = self._sessions.get(session_id)
            if session is None:
                return asyncio.Lock()
            if self._is_session_expired(session, now):
                self._expire_session_locked(session_id, session)
                return asyncio.Lock()
            lock = self._lifecycle_locks.get(session_id)
            if lock is None:
                lock = asyncio.Lock()
                self._lifecycle_locks[session_id] = lock
            return lock

    def get_deploy_lock(self, session_id: str) -> asyncio.Lock:
        now = time.time()
        with self._lock:
            session = self._sessions.get(session_id)
            if session is None:
                return asyncio.Lock()
            if self._is_session_expired(session, now):
                self._expire_session_locked(session_id, session)
                return asyncio.Lock()
            lock = self._deploy_locks.get(session_id)
            if lock is None:
                lock = asyncio.Lock()
                self._deploy_locks[session_id] = lock
            return lock

    def drain_expired_runtime_sessions(self) -> list[SessionData]:
        with self._lock:
            drained = list(self._expired_runtime_sessions)
            self._expired_runtime_sessions.clear()
            return drained

    def delete_session(self, session_id: Optional[str]) -> bool:
        if not session_id:
            return False
        with self._lock:
            return self._remove_session_locked(session_id)

    def list_active_sessions(self) -> list[SessionData]:
        now = time.time()
        with self._lock:
            self._prune_sessions_locked(now)
            return list(self._sessions.values())

    def clear(self) -> None:
        with self._lock:
            self._sessions.clear()
            self._oauth_states.clear()
            self._refresh_locks.clear()
            self._lifecycle_locks.clear()
            self._deploy_locks.clear()
            self._expired_runtime_sessions.clear()

    def _is_session_expired(self, session: SessionData, now: float) -> bool:
        return (
            (now - session.updated_at) > self._ttl_seconds
            or (now - session.created_at) > self._absolute_ttl_seconds
        )

    def _expire_session_locked(self, session_id: str, session: SessionData) -> None:
        if session.runtime_session_id:
            self._expired_runtime_sessions.append(session)
        self._remove_session_locked(session_id)

    def _remove_session_locked(self, session_id: str) -> bool:
        self._refresh_locks.pop(session_id, None)
        self._lifecycle_locks.pop(session_id, None)
        self._deploy_locks.pop(session_id, None)
        return self._sessions.pop(session_id, None) is not None

    def _prune_sessions_locked(self, now: float) -> None:
        expired = [
            (sid, sess)
            for sid, sess in self._sessions.items()
            if self._is_session_expired(sess, now)
        ]
        for sid, sess in expired:
            self._expire_session_locked(sid, sess)

    def _prune_oauth_states_locked(self, now: float) -> None:
        expired = [
            state
            for state, rec in self._oauth_states.items()
            if (now - rec.created_at) > self._oauth_state_ttl_seconds
        ]
        for state in expired:
            self._oauth_states.pop(state, None)


_default_session_store: Optional[SessionStore] = None
_default_session_store_lock = threading.Lock()


def get_session_store() -> SessionStore:
    global _default_session_store
    if _default_session_store is None:
        with _default_session_store_lock:
            if _default_session_store is None:
                settings = get_settings()
                _default_session_store = SessionStore(
                    ttl_seconds=settings.session_ttl_seconds,
                    secret_key=settings.session_secret_key,
                )
    return _default_session_store


def set_session_cookie(response: Response, session_id: str, settings: Settings) -> None:
    cookie_kwargs: dict[str, object] = {
        "key": settings.session_cookie_name,
        "value": session_id,
        "httponly": True,
        "samesite": "lax",
        "secure": settings.cookie_secure,
        "path": "/",
        "max_age": settings.session_ttl_seconds,
    }
    if settings.cookie_domain:
        cookie_kwargs["domain"] = settings.cookie_domain
    response.set_cookie(**cookie_kwargs)


def clear_session_cookie(response: Response, settings: Settings) -> None:
    cookie_kwargs: dict[str, object] = {
        "key": settings.session_cookie_name,
        "httponly": True,
        "samesite": "lax",
        "secure": settings.cookie_secure,
        "path": "/",
    }
    if settings.cookie_domain:
        cookie_kwargs["domain"] = settings.cookie_domain
    response.delete_cookie(**cookie_kwargs)


def reject_sid_in_query(query_params: object) -> None:
    """Strictly forbid passing session IDs via URL query string (?sid=)."""
    if "sid" in query_params:  # type: ignore[operator]
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Session ID in URL query string (?sid=) is forbidden. Use HttpOnly cookie.",
        )


def extract_session_id_from_request(request: Request, settings: Settings) -> Optional[str]:
    reject_sid_in_query(request.query_params)
    return request.cookies.get(settings.session_cookie_name)


def extract_session_id_from_websocket(websocket: WebSocket, settings: Settings) -> Optional[str]:
    if "sid" in websocket.query_params:
        raise ValueError("Session ID in WebSocket query string (?sid=) is forbidden")
    return websocket.cookies.get(settings.session_cookie_name)


def require_authenticated_session(
    request: Request,
    settings: Settings = Depends(get_settings),
    store: SessionStore = Depends(get_session_store),
) -> SessionData:
    session_id = extract_session_id_from_request(request, settings)
    session = store.get_and_touch_session(session_id)
    if session is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication required. Sign in via Central Auth Proxy.",
        )
    return session
