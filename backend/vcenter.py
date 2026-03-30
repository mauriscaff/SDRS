from __future__ import annotations

import logging
import ssl
import threading
import time
from functools import wraps
from typing import Any, Callable, TypeVar

from .config import Settings, get_settings

try:
    from pyVim.connect import Disconnect, SmartConnect, SmartConnectNoSSL
    from pyVmomi import vim
except ImportError:  # pragma: no cover - depends on runtime environment
    Disconnect = None
    SmartConnect = None
    SmartConnectNoSSL = None
    vim = None


logger = logging.getLogger(__name__)
F = TypeVar("F", bound=Callable[..., Any])


class VCenterSessionError(RuntimeError):
    pass


class VCenterSession:
    _instance: "VCenterSession | None" = None
    _instance_lock = threading.Lock()

    def __new__(cls, settings: Settings | None = None):
        if cls._instance is None:
            with cls._instance_lock:
                if cls._instance is None:
                    cls._instance = super().__new__(cls)
        return cls._instance

    def __init__(self, settings: Settings | None = None) -> None:
        if getattr(self, "_initialized", False):
            if settings is not None:
                self.settings = settings
            return

        self.settings = settings or get_settings()
        self._lock = threading.RLock()
        self._si = None
        self._last_login_monotonic = 0.0
        self._initialized = True

    @property
    def si(self):
        return self.ensure_connected()

    @property
    def session(self):
        return self.si

    def connect(self, force: bool = False):
        with self._lock:
            if not self.settings.has_vcenter_credentials:
                raise VCenterSessionError(
                    "VCENTER_HOST, VCENTER_USER and VCENTER_PASS must be configured."
                )

            if SmartConnect is None:
                raise VCenterSessionError("pyVmomi is not installed in this environment.")

            if not force and self._si and not self._session_expired():
                return self._si

            if force:
                logger.info(
                    "Attempting vCenter reconnection host=%s port=%s verify_ssl=%s",
                    self.settings.vcenter_host,
                    self.settings.vcenter_port,
                    self.settings.vcenter_verify_ssl,
                )
            else:
                logger.info(
                    "Attempting vCenter connection host=%s port=%s verify_ssl=%s",
                    self.settings.vcenter_host,
                    self.settings.vcenter_port,
                    self.settings.vcenter_verify_ssl,
                )

            self._disconnect_unsafe()

            try:
                self._si = self._create_service_instance()
                self._last_login_monotonic = time.monotonic()
                version = self._safe_vcenter_version(self._si)
                logger.info("Connected to vCenter version=%s", version)
                return self._si
            except Exception as exc:
                logger.exception("vCenter connection failed")
                raise VCenterSessionError(f"Failed to connect to vCenter: {exc}") from exc

    def ensure_connected(self):
        return self.connect(force=False)

    def reconnect(self):
        return self.connect(force=True)

    def disconnect(self) -> None:
        with self._lock:
            self._disconnect_unsafe()

    def with_auto_reconnect(self, action: Callable[..., Any], *args, **kwargs) -> Any:
        try:
            return action(*args, **kwargs)
        except Exception as exc:
            if not _is_not_authenticated_error(exc):
                raise

            logger.warning("NotAuthenticated captured; reconnecting and retrying once")
            self.reconnect()
            return action(*args, **kwargs)

    def _create_service_instance(self):
        kwargs = {
            "host": self.settings.vcenter_host,
            "port": int(self.settings.vcenter_port),
            "user": self.settings.vcenter_user,
            "pwd": self.settings.vcenter_pass,
        }

        if self.settings.vcenter_verify_ssl:
            ssl_context = ssl.create_default_context()
            return SmartConnect(sslContext=ssl_context, **kwargs)

        if SmartConnectNoSSL is not None:
            return SmartConnectNoSSL(**kwargs)

        # Compatibility fallback when SmartConnectNoSSL is unavailable.
        ssl_context = ssl._create_unverified_context()
        return SmartConnect(sslContext=ssl_context, **kwargs)

    def _disconnect_unsafe(self) -> None:
        if self._si is not None and Disconnect is not None:
            try:
                Disconnect(self._si)
            except Exception:
                logger.exception("Error while disconnecting current vCenter session")
            finally:
                self._si = None

    def _session_expired(self) -> bool:
        elapsed = time.monotonic() - self._last_login_monotonic
        return elapsed >= self.settings.vcenter_session_ttl_seconds

    @staticmethod
    def _safe_vcenter_version(si: Any) -> str:
        try:
            content = si.RetrieveContent()
            about = getattr(content, "about", None)
            version = getattr(about, "version", None)
            return str(version) if version else "unknown"
        except Exception:
            return "unknown"


def _is_not_authenticated_error(exc: Exception) -> bool:
    if vim is not None and hasattr(vim, "fault") and hasattr(vim.fault, "NotAuthenticated"):
        if isinstance(exc, vim.fault.NotAuthenticated):
            return True

    name = exc.__class__.__name__
    return name in {"NotAuthenticated", "SessionExpiredException"}


def renew_session_on_not_authenticated(func: F) -> F:
    @wraps(func)
    def wrapper(self, *args, **kwargs):
        try:
            return func(self, *args, **kwargs)
        except Exception as exc:
            if not _is_not_authenticated_error(exc):
                raise

            client = getattr(self, "vcenter_client", None)
            if client is None or not hasattr(client, "reconnect"):
                raise

            logger.warning("NotAuthenticated in %s; reconnecting and retrying", func.__name__)
            client.reconnect()
            return func(self, *args, **kwargs)

    return wrapper  # type: ignore[return-value]


# Backward-compatible alias for existing imports.
VCenterClient = VCenterSession
