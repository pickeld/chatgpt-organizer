"""The provider interface exactly as the executor and rollback use it (ARCHITECTURE.md "Write adapters", spec §11).

``integrations/provider.py`` (importer part) owns the real ``ChatGPTProvider`` ABC, ``ProviderCapabilities`` and
the typed errors. This module re-exports those errors when that module is importable and otherwise defines
structurally identical fallbacks, so execution code can be built and tested on its own. The executor only relies on
the documented surface:

* ``name: str`` (``"manual"`` for the human write path), ``enabled`` (bool, or a zero-arg callable),
  ``capabilities`` (object or mapping with boolean ``read``, ``move_conversation``, ``remove_from_project``,
  ``rename_project``, ``verify``);
* async (or plain) ``get_conversation(id)``, ``get_project(id)``, ``move_conversation(id, project_id)``,
  ``remove_from_project(id)``, ``rename_project(id, new_name)``, ``list_projects()``, ``list_conversations()``;
* typed errors ``CapabilityNotSupported``, ``PermissionDenied``, ``NotFound``, ``RateLimited``, ``StaleState``,
  ``UnknownOutcome``, ``ProviderError``. Writes return only after the provider re-read the postcondition.

Read results may be mappings or objects. A conversation exposes its membership as ``project_id`` (or
``current_project_id``; ``None`` = not in a project) and optionally ``membership_known``; a project exposes
``name`` (or ``current_name``) and optionally ``sharing_status``. ``None`` from a getter means "not found".
"""

from __future__ import annotations

import inspect
from typing import Any, Protocol, runtime_checkable

CAPABILITIES = ("read", "move_conversation", "remove_from_project", "rename_project", "verify")
_ERROR_NAMES = ("ProviderError", "CapabilityNotSupported", "PermissionDenied", "NotFound", "RateLimited",
                "StaleState", "UnknownOutcome")


class _FallbackProviderError(Exception):
    """Base class for provider failures."""


class _FallbackCapabilityNotSupported(_FallbackProviderError):
    pass


class _FallbackPermissionDenied(_FallbackProviderError):
    pass


class _FallbackNotFound(_FallbackProviderError):
    pass


class _FallbackRateLimited(_FallbackProviderError):
    pass


class _FallbackStaleState(_FallbackProviderError):
    pass


class _FallbackUnknownOutcome(_FallbackProviderError):
    """The write may or may not have happened; reconcile before any retry."""


def _load_errors() -> dict[str, type[Exception]]:
    try:
        from ..integrations import provider as real  # type: ignore[attr-defined]
    except ImportError:
        real = None
    if real is not None and all(isinstance(getattr(real, n, None), type) for n in _ERROR_NAMES):
        return {n: getattr(real, n) for n in _ERROR_NAMES}
    return {
        "ProviderError": _FallbackProviderError,
        "CapabilityNotSupported": _FallbackCapabilityNotSupported,
        "PermissionDenied": _FallbackPermissionDenied,
        "NotFound": _FallbackNotFound,
        "RateLimited": _FallbackRateLimited,
        "StaleState": _FallbackStaleState,
        "UnknownOutcome": _FallbackUnknownOutcome,
    }


_errors = _load_errors()
ProviderError: type[Exception] = _errors["ProviderError"]
CapabilityNotSupported: type[Exception] = _errors["CapabilityNotSupported"]
PermissionDenied: type[Exception] = _errors["PermissionDenied"]
NotFound: type[Exception] = _errors["NotFound"]
RateLimited: type[Exception] = _errors["RateLimited"]
StaleState: type[Exception] = _errors["StaleState"]
UnknownOutcome: type[Exception] = _errors["UnknownOutcome"]


@runtime_checkable
class WriteProvider(Protocol):
    """Structural type of a ``ChatGPTProvider`` (spec §11)."""

    name: str
    capabilities: Any

    async def list_projects(self) -> Any: ...
    async def list_conversations(self) -> Any: ...
    async def get_conversation(self, conversation_id: str) -> Any: ...
    async def get_project(self, project_id: str) -> Any: ...
    async def rename_project(self, project_id: str, new_name: str) -> Any: ...
    async def move_conversation(self, conversation_id: str, project_id: str) -> Any: ...
    async def remove_from_project(self, conversation_id: str) -> Any: ...


# --------------------------------------------------------------------------- tolerant accessors


async def call(fn: Any, *args: Any) -> Any:
    """Call a provider method that may be sync or async."""
    out = fn(*args)
    if inspect.isawaitable(out):
        out = await out
    return out


def _get(obj: Any, *keys: str, default: Any = None) -> Any:
    for k in keys:
        if isinstance(obj, dict):
            if k in obj:
                return obj[k]
        elif hasattr(obj, k):
            return getattr(obj, k)
    return default


def provider_name(provider: Any) -> str:
    name = _get(provider, "name", default=None)
    return str(name) if name else type(provider).__name__


def provider_enabled(provider: Any) -> bool:
    """Fail closed: a provider without an ``enabled`` flag is not enabled."""
    v = _get(provider, "enabled", "is_enabled", default=False)
    if callable(v):
        v = v()
    return v is True


def is_manual_provider(provider: Any) -> bool:
    """True for the human write path (``ManualProvider``), which is never an authorized automated adapter."""
    if provider is None:
        return True
    if provider_name(provider).lower() == "manual":
        return True
    return any(c.__name__ == "ManualProvider" for c in type(provider).__mro__)


def has_capability(provider: Any, capability: str) -> bool:
    caps = _get(provider, "capabilities", default=None)
    if caps is None:
        return False
    return _get(caps, capability, default=False) is True


def conversation_membership(obj: Any) -> tuple[bool, str | None]:
    """``(known, project_id)`` from a ``get_conversation`` result. ``(False, None)`` when not found/unknown."""
    if obj is None:
        return False, None
    if _get(obj, "membership_known", default=True) is False:
        return False, None
    pid = _get(obj, "project_id", "current_project_id", default=None)
    return True, (str(pid) if pid else None)


def project_name(obj: Any) -> str | None:
    if obj is None:
        return None
    v = _get(obj, "name", "current_name", default=None)
    return None if v is None else str(v)


def project_sharing(obj: Any) -> str | None:
    """``"private" | "shared" | "unknown"`` or ``None`` when the provider does not say."""
    if obj is None:
        return None
    v = _get(obj, "sharing_status", "sharing", default=None)
    if v is None:
        return None
    v = getattr(v, "value", v)
    return str(v).lower()
