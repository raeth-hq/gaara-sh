"""CPU sandbox compatibility. All operations use the configured Gaara client."""
from __future__ import annotations

import asyncio
import base64
import codecs
import contextvars
import inspect
import io
import json
import posixpath
import tempfile
import math
import threading
import uuid
import os
import re
import time
import warnings
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import quote, urlsplit

from ._create_options import feature
from .client import _REASONS, _SCRIPTS, _STARTING, _UNSET, Gaara, GaaraError, _encode
from .files import _MissingPath
from .snapshots import Snapshot


class GaaraSandboxError(GaaraError):
    def __init__(self, message, status_code=None, headers=None, code=None, source=None):
        super().__init__(code, message)
        self.message = message
        self.status_code = status_code
        self.headers = dict(headers or {})
        self.code = code
        self.source = source
        self.sandbox_id = self.command_id = None

    @property
    def error_code(self):
        return self.code


class GaaraNotFoundError(GaaraSandboxError):
    pass


class GaaraAuthenticationError(GaaraSandboxError):
    pass


class GaaraForbiddenError(GaaraSandboxError):
    pass


class GaaraPlanRequiredError(GaaraForbiddenError):
    pass


class GaaraRateLimitError(GaaraSandboxError):
    pass


class GaaraConflictError(GaaraSandboxError):
    pass


class GaaraBadRequestError(GaaraSandboxError):
    pass


class GaaraValidationError(GaaraBadRequestError):
    pass


class GaaraTimeoutError(GaaraSandboxError):
    pass


class GaaraConnectionError(GaaraSandboxError):
    pass


class GaaraInternalServerError(GaaraSandboxError):
    pass


class GaaraServiceUnavailableError(GaaraSandboxError):
    pass


class GaaraFileNotFoundError(GaaraNotFoundError):
    pass


class GaaraFileAccessDeniedError(GaaraForbiddenError):
    pass


class GaaraInvalidFilePathError(GaaraBadRequestError):
    pass


class GaaraFileReadFailedError(GaaraInternalServerError):
    pass


class GaaraProcessExecutionTimeoutError(GaaraTimeoutError):
    pass


class GaaraProcessNotFoundError(GaaraNotFoundError):
    pass


class GaaraGoneError(GaaraSandboxError):
    pass


class GaaraSessionEndedError(GaaraGoneError):
    pass


class GaaraCommandAlreadyCompletedError(GaaraGoneError):
    pass


def _auto_stop(config):
    """auto_stop_interval is the pause. Without a limit of their own these sandboxes run on.

    An account that can't turn auto-stop off gets the longest time that it can have.
    """
    limits = config.get("auto_stop")
    most = limits.get("most_seconds", _UNSET) if isinstance(limits, dict) else _UNSET
    if most is None or type(most) is int and most >= 60:
        return most
    return None


_ERRORS = {}
_COMMAND_ERRORS = {}


def _register(codes, cls, status, message):
    for code in codes.split():
        _ERRORS[code] = cls, status
        _COMMAND_ERRORS[code] = message


_register("not_found", GaaraNotFoundError, 404, "The sandbox was not found.")
_register("not_logged_in", GaaraAuthenticationError, 401, "Check your Gaara API key.")
_register("key_no_right", GaaraForbiddenError, 403, "This API key can't do that. Create one with more permissions in the dashboard.")
# Not a missing sandbox. A caller may take that for a finished deletion.
_register("environment_not_found", GaaraBadRequestError, 404, "This environment doesn't exist in the workspace of your API key.")
_register("command_not_found", GaaraProcessNotFoundError, 404, "The command was not found.")
_register("name_taken already_exists", GaaraConflictError, 409, "The requested name is already in use.")
_register("not_empty", GaaraConflictError, 409, "The directory is not empty.")
_register("sandbox_busy desktop_busy", GaaraConflictError, 409, "The sandbox is busy.")
_register("sandbox_stopped sandbox_ended sandbox_queued queue_abandoned", GaaraConflictError, 409, "The sandbox is not running.")
_register("capacity no_room no_capacity small_available", GaaraServiceUnavailableError, 503,
          "There is no available capacity for this sandbox.")
_register("not_ready desktop_starting", GaaraServiceUnavailableError, 503, "The sandbox is not ready yet.")
_register("server_busy creates_paused", GaaraServiceUnavailableError, 503,
          "Gaara is temporarily unavailable.")
_register("network_unverified", GaaraServiceUnavailableError, 503, "Internet access could not be verified.")
_register("sandbox_failed server_error", GaaraInternalServerError, 500, "The sandbox could not run the command.")
_register("server_unreachable", GaaraConnectionError, None, "Could not reach the Gaara server.")
_register("queue_timeout timeout", GaaraTimeoutError, None, "The command request timed out.")
_register("plan_required", GaaraPlanRequiredError, 402, "You need a plan to start a sandbox.")
_register("start_limit too_many_requests rate_limited state_change_limit", GaaraRateLimitError, 429,
          "Too many requests. Try again later.")
_register("traffic_limit", GaaraRateLimitError, 429, "The account traffic limit was reached.")
_register("command_record_limit", GaaraRateLimitError, 429, "The sandbox command limit was reached.")
_register("stored_limit", GaaraForbiddenError, 403, "The account storage limit was reached.")
_register("running_limit key_limit", GaaraForbiddenError, 403, "An account limit was reached.")
_register("no_credit low_credit vm_paused_no_credit", GaaraForbiddenError, 403, "The account has insufficient credit.")
_register("spending_limit", GaaraForbiddenError, 403, "The account spending limit was reached.")
_register("network_blocked", GaaraForbiddenError, 403, "This sandbox has no internet access.")
_register("account_suspended not_open payments_closed size_restricted", GaaraForbiddenError, 403,
          "This account cannot perform the requested operation.")
_register("is_directory not_directory", GaaraInvalidFilePathError, 400, "The file or directory type is incorrect.")
_register("too_large picture_too_large", GaaraBadRequestError, 413, "The request is too large.")
_register("not_supported cannot_pause", GaaraBadRequestError, 400, "This sandbox does not support that operation.")
_register("invalid_request", GaaraBadRequestError, 400, "Invalid command or environment.")
_register("permission_denied", GaaraFileAccessDeniedError, 403, "Permission denied.")
_register("file_not_found", GaaraFileNotFoundError, 404, "The file was not found.")
_register("input_closed", GaaraCommandAlreadyCompletedError, 410, "The command input is closed.")
_register("output_expired", GaaraGoneError, 410, "The command output has expired.")
# Not a conflict. A caller may repeat after one of those, and these commands may have run.
for _code in ("output_lost", "outcome_unknown"):
    _register(_code, GaaraSandboxError, 409, _REASONS[_code])


def _safe(exc, fallback):
    """Words for a command that don't repeat what the server said, and don't claim that it never ran."""
    if exc._told:
        return exc.message
    if exc.command_id and exc.code not in ("output_lost", "command_not_found", "output_expired"):
        return _COMMAND_ERRORS["outcome_unknown"]
    return _COMMAND_ERRORS.get(exc.code, fallback)


def _call(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except GaaraSandboxError:
        raise
    except (ValueError, TypeError, OverflowError):
        raise GaaraValidationError("Invalid arguments for the Gaara SDK.") from None
    except TimeoutError:
        raise GaaraTimeoutError("The Gaara request timed out.") from None
    except OSError:
        raise GaaraConnectionError("Gaara could not complete the request.") from None
    except _MissingPath as exc:
        raise GaaraFileNotFoundError(exc.message, 404, code="file_not_found") from None
    except GaaraError as exc:
        cls, status = _ERRORS.get(exc.code, (GaaraSandboxError, None))
        message = exc.message
        if "keep_background" in kwargs or "pty" in kwargs:
            # A rejected payload may echo argv, including command-scoped credentials.
            message = _safe(exc, "Gaara could not start the command.")
        elif kwargs.get("env") or "set" in kwargs:
            if exc.code == "not_supported" and message == _OLD_VM_ENV:
                status = 422
            else:
                message = _safe(exc, "Gaara could not set the sandbox environment.")
        if exc.sandbox_id and exc.sandbox_id not in message:
            if "The new sandbox was deleted." in exc.message:
                message += f" Deleted sandbox ID {exc.sandbox_id}."
            elif exc.message == _STARTING:
                message += f" Its ID is {exc.sandbox_id}."
            else:
                message += f" Sandbox {exc.sandbox_id} may still exist and cost money. Check client.list()."
        error = cls(message, status, code=exc.code)
        error.retry_after = exc.retry_after
        error.reason = exc.reason
        error.window = exc.window
        error.limit = exc.limit
        error.sandbox_id = exc.sandbox_id
        error.command_id = exc.command_id
        raise error from None


def _unsupported(feature):
    raise GaaraSandboxError(f"Gaara CPU sandboxes do not support {feature}.", code="not_supported")


def _only_default(name, value, default=None):
    if value is not None and value != default:
        _unsupported(name)


def _deadline(timeout, name="timeout"):
    if timeout is None:
        return None
    if type(timeout) not in (int, float) or timeout < 0 or (type(timeout) is float and not math.isfinite(timeout)):
        raise GaaraValidationError(name + " must be a nonnegative number of seconds")
    if timeout == 0:
        return None
    return time.monotonic() + min(timeout, 1e300)


def _remaining(end, message):
    if end is None:
        return None
    remaining = end - time.monotonic()
    if remaining <= 0:
        raise GaaraTimeoutError(message)
    return remaining


class CodeLanguage(str, Enum):
    PYTHON = "python"
    JAVASCRIPT = "javascript"
    TYPESCRIPT = "typescript"


class SandboxState(str, Enum):
    STARTED = "started"
    STOPPED = "stopped"
    STARTING = "starting"
    STOPPING = "stopping"
    DELETED = "deleted"
    ERROR = "error"

    def __str__(self):
        return self.value


def _warn_target(target, stacklevel):
    if target is not None:
        warnings.warn("target has no effect. Sandboxes run in Gaara's own location.", stacklevel=stacklevel)


@dataclass
class Config:
    api_key: str | None = field(default=None, repr=False)
    api_url: str | None = None
    server_url: str | None = None
    target: str | None = None
    jwt_token: str | None = field(default=None, repr=False)
    organization_id: str | None = None
    connection_pool_maxsize: int | None = 250
    otel_enabled: bool | None = None
    use_deprecated_polling: bool = False
    _experimental: dict | None = None

    def __post_init__(self):
        _warn_target(self.target, 4)


@dataclass
class Resources:
    cpu: int | None = None
    memory: int | None = None
    disk: int | None = None


@dataclass
class CreateSandboxResources(Resources):
    cpu_per_node: list[int] | None = None
    memory_per_node: list[int] | None = None
    disk_per_node: list[int] | None = None


@dataclass
class VolumeMount:
    volume_id: str
    mount_path: str
    subpath: str | None = None


@dataclass
class CreateSandboxBaseParams:
    name: str | None = None
    language: CodeLanguage | str | None = None
    os_user: str | None = None
    env_vars: dict | None = field(default=None, repr=False)
    labels: dict | None = None
    public: bool | None = None
    timeout: float | None = None
    auto_stop_interval: int | None = None
    auto_pause_interval: int | None = None
    auto_archive_interval: int | None = None
    auto_delete_interval: int | None = None
    ttl_minutes: float | None = None
    queue_timeout: int | None = None
    volumes: list | None = None
    secrets: dict | None = field(default=None, repr=False)
    network_block_all: bool | None = None
    kvm: bool | None = None
    network_allow_list: str | None = None
    domain_allow_list: str | None = None
    outbound_proxy_url: str | None = field(default=None, repr=False)
    otel_endpoint_override: str | None = None
    ephemeral: bool | None = None
    spot: bool | None = None
    linked_sandbox: str | None = None
    target: str | None = None
    resources: Resources | None = None


@dataclass
class CreateSandboxFromSnapshotParams(CreateSandboxBaseParams):
    snapshot: str | None = None


@dataclass
class CreateSandboxFromImageParams(CreateSandboxBaseParams):
    image: str | Image | None = None


class _ImageFactories(type):
    def __getattr__(cls, name):
        if name.startswith("__"):
            raise AttributeError(name)
        _unsupported("image." + name)


_IMAGE_ERROR = "Gaara uses its standard image with Ubuntu 24.04 and Python 3.12."
_MODULE_LABEL = "gaara.sh/module"
_LANGUAGE_LABEL = "gaara.sh/code-language"


class Image(metaclass=_ImageFactories):
    def __init__(self, name):
        self.name = name

    @classmethod
    def debian_slim(cls, python_version=None):
        if python_version != "3.12":
            raise GaaraValidationError(_IMAGE_ERROR)
        return cls("python:3.12")

    @classmethod
    def base(cls, name):
        return cls(name)

    def __getattr__(self, name):
        _unsupported("image." + name)


@dataclass
class ListSandboxesQuery:
    limit: int | None = None
    id: str | None = None
    name: str | None = None
    labels: dict | None = None
    states: list | None = None
    snapshots: list | None = None
    targets: list | None = None
    min_cpu: int | None = None
    max_cpu: int | None = None
    min_memory_gib: int | None = None
    max_memory_gib: int | None = None
    min_disk_gib: int | None = None
    max_disk_gib: int | None = None
    is_public: bool | None = None
    is_recoverable: bool | None = None
    created_at_after: datetime | None = None
    created_at_before: datetime | None = None
    last_activity_after: datetime | None = None
    last_activity_before: datetime | None = None
    auto_destroy_at_after: datetime | None = None
    auto_destroy_at_before: datetime | None = None
    sort: str | None = None
    order: str | None = None

    def _validate(self):
        if self.limit is not None and (type(self.limit) is not int or self.limit < 1):
            raise GaaraValidationError("limit must be a positive page size")
        for name in ("name", "id"):
            value = getattr(self, name)
            if value is not None and not isinstance(value, str):
                raise GaaraValidationError(name + " must be text")
        for name in ("min_cpu", "max_cpu", "min_memory_gib", "max_memory_gib", "min_disk_gib", "max_disk_gib"):
            value = getattr(self, name)
            if value is not None and (type(value) is not int or value < 0):
                raise GaaraValidationError(name + " must be a nonnegative integer")
        if self.states is not None and (not isinstance(self.states, list) or
                                        not all(isinstance(item, str) for item in self.states)):
            raise GaaraValidationError("states must be a list of strings")
        if self.labels is not None:
            _validate_labels(self.labels)
        for name in ("snapshots", "targets", "is_recoverable", "created_at_after", "created_at_before",
                     "last_activity_after", "last_activity_before", "auto_destroy_at_after",
                     "auto_destroy_at_before", "sort", "order"):
            _only_default("list query " + name, getattr(self, name))

    def _matches(self, box):
        if self.id and not box.id.casefold().startswith(self.id.casefold()):
            return False
        if self.name and not (box.name or "").casefold().startswith(self.name.casefold()):
            return False
        if self.is_public or (self.states and box.state not in self.states):
            return False
        for key, attr in (("cpu", "cpu"), ("memory_gib", "memory"), ("disk_gib", "disk")):
            low, high = getattr(self, "min_" + key), getattr(self, "max_" + key)
            if low is None and high is None:
                continue
            value = getattr(box, attr)
            if value is None:
                _unsupported("filter with unknown " + key)
            if (low is not None and value < low) or (high is not None and value > high):
                return False
        return True


def _mode(interval):
    if type(interval) is not int or not 0 <= interval <= 1440:
        raise GaaraValidationError("auto_stop_interval must be an integer from 0 to 1440 minutes")
    if interval == 0:
        return {"mode": "always-on"}
    return {"mode": "standby", "idle_minutes": interval}


def _capacities(config):
    sizes = {}
    for row in config.get("sizes") or ():
        if not isinstance(row, dict) or row.get("fits") is False:
            continue
        name = row.get("size")
        cpu, ram = row.get("vcpu"), row.get("memory_mb")
        if not isinstance(name, str) or not name or not all(type(v) is int and v > 0 for v in (cpu, ram)):
            continue
        # Only for choosing and showing: these sizes have at least this disk, also where the service doesn't say it.
        disk = row.get("disk_gb", {"small": 25, "default": 50}.get(name))
        if disk is not None and (type(disk) is not int or disk <= 0):
            continue
        sizes[name] = cpu, ram / 1024, disk
    return sizes


def _asked(resources):
    """The resources asked for, or None. Without any, the service gives the account's own size."""
    read = resources.get if isinstance(resources, dict) else lambda key: getattr(resources, key, None)
    values = tuple(read(key) for key in ("cpu", "memory", "disk"))
    return None if resources is None or values == (None, None, None) else values


def _size(resources, sizes):
    if resources is None:
        resources = Resources()
    if isinstance(resources, dict):
        resources = _call(CreateSandboxResources, **resources)
    if not isinstance(resources, Resources):
        raise GaaraValidationError("Expected Resources")
    for key in ("cpu_per_node", "memory_per_node", "disk_per_node"):
        _only_default(key, getattr(resources, key, None))
    values = (resources.cpu, resources.memory, resources.disk)
    requested = tuple(d if v is None else v for v, d in zip(values, (1, 1, 1)))
    if not all(type(n) is int and n >= 1 for n in requested):
        raise GaaraValidationError("Resources cpu, memory and disk must be positive integers")
    candidates = []
    for name, (cpu, memory, disk) in sizes.items():
        if cpu < requested[0] or memory < requested[1]:
            continue
        if resources.disk is not None and (disk is None or disk < resources.disk):
            continue
        candidates.append((cpu, memory, disk or float("inf"), name))
    if candidates:
        return min(candidates)[-1]
    raise GaaraValidationError("No Gaara CPU size fits the requested cpu, memory and disk")


_METADATA = {
    "env_count": 100, "env_name": re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,127}"),
    "reserved": {"HOME", "USER", "LOGNAME", "SHELL"}, "prefix": "GAARA_", "bytes": 64 * 1024,
    "label_count": 18, "label_key": re.compile(r"[A-Za-z0-9._/-]{1,63}"), "label_length": 255,
}
_OLD_VM_ENV = "This VM was made before variables were available. Create a new VM to use them."


def _validate_labels(labels):
    if not isinstance(labels, dict):
        raise GaaraValidationError("labels must be a dictionary")
    if any(isinstance(k, str) and k.startswith("gaara.sh/") for k in labels):
        raise GaaraValidationError("Labels starting with gaara.sh/ are reserved")
    if len(labels) > _METADATA["label_count"]:
        raise GaaraValidationError("At most 18 labels are supported")
    for name, value in labels.items():
        if not isinstance(name, str) or not _METADATA["label_key"].fullmatch(name):
            raise GaaraValidationError("Invalid label key. Use 1 to 63 letters, digits or . _ / -")
        if not isinstance(value, str) or len(value) > _METADATA["label_length"] or "\0" in value:
            raise GaaraValidationError(f"Invalid label value for {name}. Use at most 255 characters.")


def _with_language(labels, language):
    _validate_labels(labels)
    result = {**labels, _MODULE_LABEL: "cpu"}
    if language and language != CodeLanguage.PYTHON:
        result[_LANGUAGE_LABEL] = language.value
    return result


def _create_metadata(client, params, language):
    options = {}
    if params.env_vars is not None:
        _validate_environment(params.env_vars, vm=True)
        if params.env_vars:
            if not _supported(client, "env"):
                _unsupported("env_vars without VM environment support in the SDK and server")
            options["env"] = dict(params.env_vars)
    labels = {} if params.labels is None else params.labels
    _validate_labels(labels)
    if _supported(client, "labels"):
        options["labels"] = _with_language(labels, language)
    elif labels:
        _unsupported("labels without label support in the SDK and server")
    return options


def _archive_warning(interval):
    if type(interval) is not int or interval < 0:
        raise GaaraValidationError("auto_archive_interval must be a nonnegative integer")
    warnings.warn("auto_archive_interval has no effect. The paused sandbox and its price stay unchanged.",
                  UserWarning, stacklevel=3)


def _supported(client, feature):
    return _call(client.supports, feature)


def _ttl_seconds(minutes):
    if type(minutes) not in (int, float) or not 0 <= minutes <= 1440:
        raise GaaraValidationError("ttl_minutes must be nonnegative and at most 24 hours")
    seconds = minutes * 60
    if seconds >= 30 and seconds != int(seconds):
        raise GaaraValidationError("Specify a TTL in whole seconds")
    return seconds


def _idle_seconds(stop, delete):
    if type(delete) is not int or delete < -1:
        raise GaaraValidationError("auto_delete_interval must be -1 or a nonnegative integer")
    if delete == -1:
        return None
    if not stop:
        raise GaaraValidationError("auto_delete_interval and ephemeral require auto_stop_interval of at least 1")
    if stop + delete > 1440:
        raise GaaraValidationError("Combined auto-stop and auto-delete cannot exceed 24 hours")
    return (stop + delete) * 60


def _settings(params, config, sizes, client):
    if params is None:
        params = CreateSandboxFromSnapshotParams()
    if not isinstance(params, CreateSandboxBaseParams):
        raise GaaraValidationError("Expected CreateSandboxFromSnapshotParams or CreateSandboxFromImageParams")
    image = getattr(params, "image", None)
    if isinstance(image, Image):
        image = image.name
        if image is None:
            raise GaaraValidationError(_IMAGE_ERROR)
    if image is not None and image not in ("ubuntu:24.04", "python:3.12", "python:3.12-slim"):
        raise GaaraValidationError(_IMAGE_ERROR)
    if params.ephemeral is not None and type(params.ephemeral) is not bool:
        raise GaaraValidationError("ephemeral must be a boolean")
    stop = 15 if params.auto_stop_interval is None else params.auto_stop_interval
    mode = _mode(stop)
    delete = -1 if params.auto_delete_interval is None else params.auto_delete_interval
    idle = _idle_seconds(stop, 0 if params.ephemeral else delete)
    ttl = _ttl_seconds(0 if params.ttl_minutes is None else params.ttl_minutes)
    defaults = {"public": False, "kvm": False, "spot": False, "auto_pause_interval": 0,
                "os_user": "gaara", "secrets": {}, "volumes": []}
    for key, value in vars(params).items():
        if key in ("name", "language", "snapshot", "resources", "auto_stop_interval", "target", "timeout",
                   "env_vars", "labels", "image", "network_block_all", "ttl_minutes",
                   "auto_delete_interval", "ephemeral"):
            continue
        if key == "auto_archive_interval" and value is not None:
            _archive_warning(value)
            continue
        _only_default(key, value, defaults.get(key))
    try:
        language = CodeLanguage("python" if params.language is None else params.language)
    except ValueError:
        raise GaaraValidationError("language must be python, javascript or typescript") from None
    options = _create_metadata(client, params, language)
    if params.network_block_all is not None:
        if type(params.network_block_all) is not bool:
            raise GaaraValidationError("network_block_all must be a boolean")
        options["internet"] = not params.network_block_all
    if idle is not None:
        options["idle_timeout"] = idle
    if ttl:
        options["timeout"] = max(30, int(ttl))
    reference = getattr(params, "snapshot", None)
    if reference is not None:
        snap = SnapshotService(client).get(reference)
        if snap.size not in sizes:
            _unsupported("the snapshot's CPU size")
        cpu, memory, _ = sizes[snap.size]
        sizes = {snap.size: (cpu, memory, snap.disk_gb)}
        options["from_snapshot"] = snap.id
    size, asked = _size(params.resources, sizes), _asked(params.resources)
    settings = dict(name=params.name, size=size if asked or reference is not None else None, **mode, **options)
    return language, settings, ttl, snap.disk_gb if reference is not None else asked and asked[2]


def _confirms(info, size, disk, sizes, config):
    """Whether the new sandbox has what its size promises. A bigger disk is fine."""
    if info.get("size") not in sizes or size not in (None, info["size"]):
        return False
    cpu, memory, _ = sizes[info["size"]]
    for key, want in (("vcpu", cpu), ("memory_mb", memory * 1024)):
        if info.get(key) is not None and (type(info[key]) is not int or info[key] != want):
            return False
    if config:
        stated = next(row.get("disk_gb") for row in config["sizes"] if isinstance(row, dict) and row.get("size") == info["size"])
        disk = max(filter(None, (disk, stated)), default=None)
    have = info.get("disk_gb")
    return have is None or disk is None or type(have) is int and have >= disk


class _Unavailable:
    def __init__(self, prefix):
        self.prefix = prefix

    def __getattr__(self, name):
        _unsupported(self.prefix + "." + name)


def _discard_unconfirmed(box, field):
    deleted = False
    try:
        receipt = _call(box.delete)
        deleted = isinstance(receipt, dict) and (receipt.get("ok") is True or receipt.get("deleted") is True)
    except GaaraSandboxError:
        pass
    action = ("The new sandbox was deleted." if deleted else
              "Deletion was not confirmed. Check client.list() and delete it to avoid further charges.")
    error = GaaraSandboxError(f"Gaara did not confirm {field} for sandbox {box.id}. {action}")
    error.sandbox_id = box.id
    raise error


@dataclass
class PaginatedSnapshots:
    items: list[Snapshot]
    page: int
    total: int
    total_pages: int


class SnapshotService:
    def __init__(self, client):
        self._api = client

    def _collection(self):
        if not _supported(self._api, "snapshot"):
            _unsupported("snapshots on this server")
        return self._api.snapshots

    def get(self, name):
        return _call(self._collection().get, name)

    def list(self, page=None, limit=None, source_sandbox_id=None):
        page = 1 if page is None else page
        if any(type(n) is not int or n < 1 for n in (page, limit) if n is not None):
            raise GaaraValidationError("Use a positive page and limit")
        items = _call(self._collection().list)
        if source_sandbox_id is not None:
            items = [item for item in items if item.source_id == source_sandbox_id]
        limit = limit or max(1, len(items))
        start = (page - 1) * limit
        return PaginatedSnapshots(items[start:start + limit], page, len(items), math.ceil(len(items) / limit))

    def delete(self, snapshot):
        _call(self._collection().delete, snapshot.id if isinstance(snapshot, Snapshot) else snapshot)

    def create(self, *args, **kwargs):
        _unsupported("snapshot creation from an image")

    def activate(self, *args, **kwargs):
        _unsupported("snapshot activation")


def _same_network(source, copy):
    if "network" not in source.info:
        return True
    before, after = source.info["network"], copy.info.get("network")
    if not isinstance(before, dict) or not isinstance(after, dict):
        return False
    mode = before.get("mode")
    if mode not in ("open", "none", "allow") or after.get("mode") != mode:
        return False
    entries = [policy.get("allow", [] if mode != "allow" else None) for policy in (before, after)]
    if not all(isinstance(items, list) and all(isinstance(item, str) for item in items) for items in entries):
        return False
    return set(entries[0]) == set(entries[1])


def _copy_limits(source):
    options = {}
    if source.idle_timeout is not None:
        options["idle_timeout"] = source.idle_timeout
    if source.expires_at is not None:
        try:
            expires = datetime.fromisoformat(source.expires_at.replace("Z", "+00:00"))
            seconds = math.floor((expires - datetime.now(timezone.utc)).total_seconds())
        except (ValueError, TypeError, AttributeError):
            _unsupported("fork with an unreadable expiry")
        if not 30 <= seconds <= 86400:
            _unsupported("fork with a remaining lifetime outside 30 seconds to 24 hours")
        options["timeout"] = seconds
    return options


class Client:
    def __init__(self, config: Config | None = None):
        if config is not None and not isinstance(config, Config):
            raise GaaraValidationError("Expected Config")
        config = config or Config()
        for field_name in ("jwt_token", "organization_id", "api_url", "server_url", "_experimental"):
            _only_default(field_name, getattr(config, field_name))
        _only_default("otel_enabled", config.otel_enabled, False)
        key = config.api_key if config.api_key is not None else os.environ.get("GAARA_API_KEY")
        if not key:
            raise GaaraAuthenticationError("Set GAARA_API_KEY or provide Config(api_key=...)")
        url = os.environ.get("GAARA_URL") or "https://app.gaara.sh"
        try:
            endpoint = urlsplit(url)
            local = endpoint.hostname in ("localhost", "127.0.0.1", "::1")
            official = (endpoint.scheme == "https" and endpoint.hostname == "app.gaara.sh"
                        and endpoint.port in (None, 443))
        except ValueError:
            raise GaaraValidationError("Invalid GAARA_URL") from None
        if not (local or official) or endpoint.username is not None:
            raise GaaraValidationError("GAARA_URL must point to Gaara or a local test server")
        self._client = _call(Gaara, api_key=key, url=url)
        self._short_timers: dict[str, threading.Timer] = {}
        self._desktops: set[str] = set()
        self._languages: dict[str, str | None] = {}
        self._sessions: dict[str, dict[str, _Session]] = {}
        self._ptys: dict[str, dict[str, PtyHandle]] = {}
        self._sizes: dict[str, tuple[int, float, int | None]] = {}
        self.snapshot = SnapshotService(self._client)
        self.volume = _Unavailable("volume")

    @property
    def v0(self):
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        self.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def close(self):
        """The synchronous client closes each connection at the end of its request."""

    def create(self, params=None, *, timeout=60, on_snapshot_create_logs=None):
        end = _deadline(timeout)
        _warn_target(getattr(params, "target", None), 3)
        params_end = _deadline(getattr(params, "timeout", None), "params.timeout")
        if params_end is not None and (end is None or params_end < end):
            end = params_end
        try:
            # With the key, so that the sizes, their disks and what the account gets without a size are its own.
            config = _call(self._client._request, "GET", "/api/config", config="create", max_json=65536,
                           deadline=min(end, time.monotonic() + 60) if end else None)
        except GaaraTimeoutError:
            raise GaaraTimeoutError("Configuration timed out. No sandbox was requested.") from None
        sizes = _capacities(config)
        language, settings, ttl, disk = _settings(params, config, sizes, self._client)
        self._sizes = sizes
        _remaining(end, "Create timed out before requesting a sandbox.")
        try:
            # The SDK checks the account-specific lifetime feature and confirms both limits.
            box = _call(self._client.create, auto_stop=_auto_stop(config), _deadline=end, **settings)
        except GaaraTimeoutError as exc:
            if "from_snapshot" in settings and exc.sandbox_id or exc.message.startswith(_STARTING):
                raise
            identity = "ID " + exc.sandbox_id if exc.sandbox_id else "no ID returned"
            if settings["name"]:
                identity += f", requested name {settings['name']}"
            error = GaaraTimeoutError(
                f"Create timed out ({identity}). Check client.list() before retrying. "
                "A sandbox may still be running and incurring charges.", code="timeout")
            error.sandbox_id = exc.sandbox_id
            raise error from None
        except GaaraSandboxError as exc:
            if exc.code == "not_supported" and ("timeout" in settings or "idle_timeout" in settings):
                error = GaaraBadRequestError(
                    "Gaara lifetime support is required for ttl_minutes, ephemeral and auto_delete_interval. "
                    + exc.message, code=exc.code)
                error.sandbox_id = exc.sandbox_id
                raise error from None
            raise
        offline_restore = "from_snapshot" in settings and settings.get("internet") is False
        if offline_restore and box.internet is not False:
            _discard_unconfirmed(box, "disabled internet")
        # A copy has the disk of its snapshot, whatever a new sandbox of this size gets.
        if not _confirms(box.info, settings["size"], disk, sizes, config if "from_snapshot" not in settings else None):
            _discard_unconfirmed(box, "the CPU size")
        # A create response can be abbreviated. Verify missing metadata with
        # a read by the new ID before exposing the sandbox to this client.
        if settings.get("env") or settings.get("labels"):
            try:
                fetched = _call(self._client.get, box.id)
            except GaaraSandboxError:
                _discard_unconfirmed(box, "sandbox metadata")
            if fetched.id != box.id:
                _discard_unconfirmed(box, "sandbox metadata")
            if offline_restore and fetched.internet is not False:
                _discard_unconfirmed(box, "disabled internet")
            box = fetched
            names = box.info.get("env_names")
            if settings.get("env") and (not isinstance(names, list) or
                                        not all(key in names for key in settings["env"])):
                _discard_unconfirmed(box, "the requested environment variable names")
            if settings.get("labels") and box.info.get("labels") != settings["labels"]:
                _discard_unconfirmed(box, "the requested labels")
        self._languages[box.id] = language
        sandbox = Sandbox(self, box)
        sandbox.snapshot = getattr(params, "snapshot", None)
        if 0 < ttl < 30:
            sandbox._short_ttl(time.monotonic() + ttl)
        return sandbox

    def get(self, sandbox_id_or_name, request_timeout=None):
        _deadline(request_timeout, "request_timeout")
        return Sandbox(self, _call(self._client.get, sandbox_id_or_name))

    def list(self, query=None, request_timeout=None, *args, **kwargs):
        if args or kwargs or isinstance(query, dict):
            raise GaaraValidationError("Use ListSandboxesQuery. Separate labels, page and limit are unsupported.")
        _deadline(request_timeout, "request_timeout")
        if query is None:
            query = ListSandboxesQuery()
        if not isinstance(query, ListSandboxesQuery):
            raise GaaraValidationError("Expected ListSandboxesQuery")
        query._validate()
        return self._iter_sandboxes(query)

    def _iter_sandboxes(self, query):
        filters = {}
        if query.labels:
            if not _supported(self._client, "labels"):
                _unsupported("labels filtering without SDK and server support")
            filters["labels"] = dict(query.labels)
        boxes = _call(self._client.list, **filters)
        if filters:
            for box in boxes:
                labels = box.info.get("labels")
                if not isinstance(labels, dict) or any(labels.get(k) != v for k, v in filters["labels"].items()):
                    raise GaaraSandboxError("Gaara did not apply all requested label filters.")
        for box in boxes:
            sandbox = Sandbox(self, box, listed=True)
            if query._matches(sandbox):
                yield sandbox

    def start(self, sandbox, timeout=60):
        sandbox.start(timeout)

    def stop(self, sandbox, timeout=60):
        sandbox.stop(timeout)

    def delete(self, sandbox, timeout=60, wait=False):
        sandbox.delete(timeout, wait)

    def fork(self, *args, **kwargs):
        _unsupported("fork")


class Sandbox:
    def __init__(self, client, box, *, listed=False):
        self._listed = listed
        self._client = client
        self._box = box
        self.language = client._languages.get(box.id)
        labels = box.info.get("labels")
        if box.id not in client._languages and isinstance(labels, dict):
            try:
                self.language = CodeLanguage(labels.get(_LANGUAGE_LABEL, "python"))
            except ValueError:
                self.language = None
        self.process = Process(self)
        self.fs = FileSystem(self)
        self.git = Git(self)
        self.computer_use = ComputerUse(self)
        self.code_interpreter = _Unavailable("code_interpreter")
        self.user = box.info.get("user", "gaara")
        self.public = False
        self.snapshot = box.info.get("from_snapshot_id")

    @property
    def network_block_all(self):
        return None if self._box.internet is None else not self._box.internet

    def create_snapshot(self, name, timeout=60, include_memory=False):
        """Capture files and VM variables, including any passwords or keys."""
        _deadline(timeout)
        if include_memory is not False:
            _unsupported("memory snapshots")
        if not isinstance(name, str) or not name.strip():
            raise GaaraValidationError("Supply a snapshot name")
        if not _supported(self._client._client, "snapshot"):
            _unsupported("create_snapshot on this server")
        _call(self._box.snapshot, name)

    def fork(self, name=None, timeout=60):
        """Copy files and VM variables, including passwords and keys, into a new billed sandbox."""
        end = _deadline(timeout)
        api = self._client._client
        config = _call(api._request, "GET", "/api/config", config="create")
        if not feature(config, "fork"):
            _unsupported("fork on this server")
        labels = feature(config, "labels")
        source = _call(api.get, self.id)
        if source.id != self.id:
            raise GaaraSandboxError("Unexpected fork source")
        language = Sandbox(self._client, source).language
        internet = source.internet is True
        options = _copy_limits(source)
        _remaining(end, "Fork timed out before requesting a copy")
        # An explicit internet=True would override a restricted source with open access.
        copy = _call(source.fork, name=name, auto_stop=_auto_stop(config), _deadline=end, **options)
        if copy.id == self.id:
            raise GaaraSandboxError("Unexpected fork identity. Check client.list().")
        if copy.internet is not internet:
            _discard_unconfirmed(copy, "the source internet setting")
        if not _same_network(source, copy):
            _discard_unconfirmed(copy, "the source network rules")
        if copy.size != source.size or copy.mode != source.mode or copy.idle_minutes != source.idle_minutes:
            _discard_unconfirmed(copy, "the source size and pause mode")
        if labels:
            wanted = _with_language({}, language)
            try:
                _call(copy.set_labels, wanted)
            except GaaraSandboxError:
                _discard_unconfirmed(copy, "copy labels")
            if copy.info.get("labels") != wanted:
                _discard_unconfirmed(copy, "copy labels")
        self._client._languages[copy.id] = language
        return Sandbox(self._client, copy)

    @property
    def labels(self):
        labels = self._box.info.get("labels")
        if not isinstance(labels, dict):
            _unsupported("labels on this sandbox")
        return {key: value for key, value in labels.items() if not key.startswith("gaara.sh/")}

    def update_env(self, env, *, unset=None):
        _validate_environment(env, vm=True)
        if unset is None:
            unset = []
        if not isinstance(unset, list) or not all(isinstance(k, str) for k in unset):
            raise GaaraValidationError("Supply variable names to unset")
        _validate_environment({key: "" for key in unset}, vm=True)
        if not _supported(self._client._client, "env"):
            _unsupported("update_env on this server")
        # Removals precede assignments, so an assignment wins on overlap.
        remove = sorted(set(unset).difference(env))
        if env or remove:
            _call(self._box.set_env, set=dict(env), unset=remove)

    def set_labels(self, labels, request_timeout=None):
        _deadline(request_timeout, "request_timeout")
        _validate_labels(labels)
        if not _supported(self._client._client, "labels"):
            _unsupported("set_labels without SDK and server support")
        if self.language is None:
            _unsupported("set_labels with unknown code language")
        internal = {key: value for key, value in (self._box.info.get("labels") or {}).items()
                    if key.startswith("gaara.sh/")}
        updated = {**labels, **internal}
        if self.id in self._client._languages:
            updated.update(_with_language(labels, self.language))
        if len(updated) > 20:
            raise GaaraValidationError("Too many labels including reserved labels")
        result = _call(self._box.set_labels, updated)
        if isinstance(result, dict) and result.get("labels") == updated:
            self._box.info["labels"] = dict(updated)
        if self._box.info.get("labels") != updated:
            raise GaaraSandboxError("Gaara did not confirm the requested labels.")
        return self.labels

    @property
    def env(self):
        raise GaaraSandboxError("Environment values are private. Please read them inside the VM.",
                                code="not_supported")

    @property
    def id(self):
        return self._box.id

    @property
    def name(self):
        return self._box.name

    @property
    def state(self):
        return {"running": SandboxState.STARTED, "ready": SandboxState.STARTED,
                "frozen": SandboxState.STOPPED, "paused": SandboxState.STOPPED,
                "saved": SandboxState.STOPPED, "stopped": SandboxState.STOPPED,
                "stopping": SandboxState.STOPPING, "starting": SandboxState.STARTING,
                "waking": SandboxState.STARTING, "freezing": SandboxState.STOPPING,
                "deleted": SandboxState.DELETED, "failed": SandboxState.ERROR,
                "damaged": SandboxState.ERROR}.get(self._box.state, self._box.state)

    @property
    def auto_stop_interval(self):
        return 0 if self._box.mode == "always-on" else self._box.idle_minutes

    @property
    def auto_delete_interval(self):
        idle = self._box.idle_timeout
        if idle is None:
            return -1
        stop = self.auto_stop_interval
        if not stop or idle % 60 or idle < stop * 60:
            _unsupported("inferring auto_delete_interval from an independent idle_timeout")
        return idle // 60 - stop

    def _capacity(self, index):
        value = self._box.info.get(("vcpu", "memory_mb", "disk_gb")[index])
        if value is not None:
            return value / 1024 if index == 1 else value
        if self._box.size not in self._client._sizes:
            self._client._sizes = _capacities(_call(self._client._client.config))
        return self._client._sizes.get(self._box.size, (None, None, None))[index]

    cpu = property(lambda self: self._capacity(0))
    memory = property(lambda self: self._capacity(1))
    disk = property(lambda self: self._capacity(2))

    def to_dict(self):
        return dict(id=self.id, name=self.name, state=self.state, cpu=self.cpu, memory=self.memory,
                    disk=self.disk, auto_stop_interval=self.auto_stop_interval)

    def refresh_data(self, request_timeout=None):
        self._box = self._client.get(self.id, request_timeout)._box

    def get_work_dir(self):
        return "/workspace"

    def get_user_home_dir(self):
        result = self.process._run(["sh", "-c", 'printf %s "$HOME"'], 30)
        if result.exit_code or not result.result:
            raise GaaraSandboxError("Cannot determine sandbox home directory")
        return result.result

    def start(self, timeout=60):
        end = _deadline(timeout)
        try:
            _call(self._box.wake)
        except GaaraSandboxError as exc:
            if exc.code != "sandbox_stopped":
                raise
            _call(self._box.start)
        if self.state != "started":
            self._wait_until("started", end)
        if self._box.idle_timeout is not None:
            # A wake by itself does not count as activity for idle expiry.
            if self.process._run(["true"], 30).exit_code:
                raise GaaraSandboxError("The sandbox woke but could not reset its idle timer.")

    def _ours(self):
        if self.id in self._client._languages:
            return True
        labels = self._box.info.get("labels")
        return (isinstance(labels, dict) and labels.get(_MODULE_LABEL) == "cpu"
                and _supported(self._client._client, "labels"))

    def stop(self, timeout=60, force=False):
        end = _deadline(timeout)
        _only_default("force", force, False)
        # Another client may have changed the deletion policy since get().
        self.refresh_data()
        if (self._box.mode == "standby" and self.auto_stop_interval
                and self._box.idle_timeout == self.auto_stop_interval * 60 and self._ours()):
            self.delete(_remaining(end, "Stop timed out before deletion"))
            return
        _call(self._box.pause)
        if self.state != "stopped":
            self._wait_until("stopped", end)

    pause = stop
    resume = start

    def delete(self, timeout=60, wait=False):
        end = _deadline(timeout)
        if self._listed and not self._ours():
            raise GaaraForbiddenError("This sandbox was not made by this module. "
                                      "Open it with client.get(ID) to delete it.")
        _call(self._box.delete)
        self._short_ttl(None)
        self._client._languages.pop(self.id, None)
        self._client._sessions.pop(self.id, None)
        self._client._desktops.discard(self.id)
        self._client._ptys.pop(self.id, None)
        if wait:
            self._wait_until("deleted", end)
        self._box.info["state"] = "deleted"

    def _wait_for(self, state, timeout):
        self._wait_until(state, _deadline(timeout))

    def _wait_until(self, state, end):
        message = f"Sandbox {self.id} did not reach {state}"
        while True:
            if self.state in ("error", "deleted"):
                if self.state == state:
                    return
                raise GaaraSandboxError(f"{message}. Current state is {self.state}.")
            try:
                self.refresh_data(_remaining(end, message))
            except GaaraNotFoundError:
                if state == "deleted":
                    return
                raise
            if self.state == state:
                return
            if self.state in ("error", "deleted"):
                raise GaaraSandboxError(f"{message}. Current state is {self.state}.")
            remaining = _remaining(end, message)
            time.sleep(min(0.25, remaining) if remaining is not None else 0.25)

    def wait_for_sandbox_start(self, timeout=60):
        self._wait_for("started", timeout)

    def wait_for_sandbox_stop(self, timeout=60):
        self._wait_for("stopped", timeout)

    def set_auto_archive_interval(self, interval, request_timeout=None):
        _deadline(request_timeout, "request_timeout")
        _archive_warning(interval)

    def _short_ttl(self, deadline):
        timers = self._client._short_timers
        prior = timers.pop(self.id, None)
        if prior is not None:
            prior.cancel()
        if deadline is None:
            return
        expires = self._box.expires_at

        def expire():
            try:
                current = self._client.get(self.id)
                if timers.get(self.id) is timer and current._box.expires_at == expires:
                    current.delete()
            except GaaraNotFoundError:
                pass
            except GaaraSandboxError:
                warnings.warn(f"Short TTL cleanup failed for {self.id}. The server limit remains.", RuntimeWarning)
            finally:
                if timers.get(self.id) is timer:
                    timers.pop(self.id, None)

        timer = threading.Timer(max(0, deadline - time.monotonic()), expire)
        timer.daemon = True
        timers[self.id] = timer
        timer.start()

    def _require_lifetime(self, operation):
        if not _supported(self._client._client, "lifetime"):
            _unsupported(operation + " without SDK and server lifetime support")

    def set_ttl(self, ttl_minutes, request_timeout=None):
        _deadline(request_timeout, "request_timeout")
        seconds = _ttl_seconds(ttl_minutes)
        self._require_lifetime("set_ttl")
        deadline = time.monotonic() + seconds if 0 < seconds < 30 else None
        _call(self._box.set_lifetime, timeout=max(30, int(seconds)) if seconds else None)
        self._short_ttl(deadline)

    def set_auto_delete_interval(self, interval, request_timeout=None):
        _deadline(request_timeout, "request_timeout")
        self._require_lifetime("set_auto_delete_interval")
        self.refresh_data()
        idle = _idle_seconds(self.auto_stop_interval, interval)
        _call(self._box.set_lifetime, idle_timeout=idle)

    def set_autostop_interval(self, interval, request_timeout=None):
        _deadline(request_timeout, "request_timeout")
        new_mode = _mode(interval)
        self.refresh_data()
        if self._box.idle_timeout is None:
            _call(self._box.set_mode, **new_mode)
            return
        self._require_lifetime("changing auto-stop with idle_timeout")
        old_stop = self.auto_stop_interval
        old_idle = self._box.idle_timeout
        idle = _idle_seconds(interval, self.auto_delete_interval)
        if idle == old_idle:
            _call(self._box.set_mode, **new_mode)
            return

        # Extend the expiry first, shorten it last. Roll back the first call
        # on failure so a rejected mode change cannot silently move expiry.
        if interval > old_stop:
            first = (self._box.set_lifetime, {"idle_timeout": idle})
            second = (self._box.set_mode, new_mode)
            undo = {"idle_timeout": old_idle}
        else:
            first = (self._box.set_mode, new_mode)
            second = (self._box.set_lifetime, {"idle_timeout": idle})
            undo = _mode(old_stop)
        _call(first[0], **first[1])
        try:
            _call(second[0], **second[1])
        except GaaraSandboxError as exc:
            try:
                _call(first[0], **undo)
            except GaaraSandboxError:
                raise GaaraSandboxError(
                    f"Could not restore sandbox {self.id}. Check its mode and idle_timeout.") from None
            raise exc

    def __getattr__(self, name):
        if name in {
            "create_ssh_access", "revoke_ssh_access", "validate_ssh_access",
            "archive", "recover", "resize", "wait_for_resize_complete",
            "get_preview_link", "create_signed_preview_url", "expire_signed_preview_url",
            "set_public", "update_secrets", "update_network_settings",
            "set_auto_pause_interval",
            "refresh_activity", "get_metrics_latest", "get_metrics", "download_url", "upload_url",
            "rotate_signing_key", "create_lsp_server",
        }:
            _unsupported(name)
        raise AttributeError(name)


@dataclass
class CodeRunParams:
    argv: list[str] | None = None
    env: dict[str, str] | None = field(default=None, repr=False)


@dataclass
class ExecutionArtifacts:
    stdout: str

    @property
    def charts(self):
        _unsupported("artifacts.charts")


@dataclass
class ExecuteResponse:
    exit_code: int
    result: str
    artifacts: ExecutionArtifacts
    stderr: str = ""


def _validate_environment(env, *, vm=False):
    if not isinstance(env, dict):
        raise GaaraValidationError("Expected a dictionary of environment variables")
    if vm and len(env) > _METADATA["env_count"]:
        raise GaaraValidationError("At most 100 VM environment variables are supported")
    total = 0
    for name, value in env.items():
        if not isinstance(name, str) or not _METADATA["env_name"].fullmatch(name):
            raise GaaraValidationError("Invalid environment variable name")
        if vm and (name in _METADATA["reserved"] or name.startswith(_METADATA["prefix"])):
            raise GaaraValidationError(f"Reserved VM environment variable {name}")
        if not isinstance(value, str) or "\0" in value:
            raise GaaraValidationError(f"Invalid environment variable {name}")
        try:
            total += len(name) + len(value.encode("utf-8"))
        except UnicodeError:
            raise GaaraValidationError(f"Invalid UTF-8 in {name}") from None
        if vm and total > _METADATA["bytes"]:
            raise GaaraValidationError(f"VM environment exceeds 64 KiB at {name}")


def _argv(argv, cwd=None):
    if cwd is not None:
        if not isinstance(cwd, str) or not cwd:
            raise GaaraValidationError("Invalid cwd")
        directory = cwd if cwd.startswith("/") else "./" + cwd
        argv = ["sh", "-c", 'CDPATH="" cd -- "$1" && shift && exec "$@"', "cwd", directory, *argv]
    if len(_call(_encode, argv)) > 30000:
        raise GaaraValidationError("Code or command arguments exceed the 30,000-byte encoded limit. "
                                   "Upload a file and run it instead.")
    return argv


_LOGIN_SHELL = 'for s in zsh bash sh; do if command -v "$s" >/dev/null; then exec "$s" -c "$1"; fi; done'
_SCRIPTS.append(_LOGIN_SHELL)


def _shell(command):
    if not isinstance(command, str):
        raise GaaraValidationError("command must be a string")
    return ["sh", "-c", _LOGIN_SHELL, "shell", command]


def _drain(handle):
    out, err = bytearray(), bytearray()
    for chunk in handle:
        out.extend(chunk["stdout"])
        err.extend(chunk["stderr"])
    return dict(handle.wait(), stdout=out.decode(errors="replace"), stderr=err.decode(errors="replace"))


@dataclass
class SessionExecuteRequest:
    command: str = field(repr=False)
    run_async: bool | None = None
    var_async: bool | None = None
    suppress_input_echo: bool = False


@dataclass
class SessionExecuteResponse:
    cmd_id: str
    stdout: str | None = None
    stderr: str | None = None
    output: str | None = None
    exit_code: int | None = None


@dataclass
class SessionCommandLogsResponse:
    output: str
    stdout: str
    stderr: str


@dataclass
class Command:
    id: str
    command: str = field(repr=False)
    exit_code: int | None = None


@dataclass
class Session:
    session_id: str
    commands: list[Command] = field(default_factory=list)


# Each request has its own Gaara command ID. Save cwd and changed exports
# privately in the VM, never in logs or on the client disk.
_SESSION_SHELL = r"""
readonly _gs_dir="$1"
if [ "$2" = first ]; then
    /bin/mkdir -m 700 -- "$_gs_dir" || exit 125
fi
_gs_names=$(compgen -e)
for _gs_name in $_gs_names; do
    printf -v "_gs_initial_$_gs_name" '%s' "${!_gs_name}"
done
if [ "$2" != first ]; then
    source "$_gs_dir/state" || exit 125
fi
_gs_save() {
    umask 077
    {
        printf 'cd -- %q || exit 125\n' "$PWD"
        for _gs_name in $(compgen -e); do
            case $_gs_name in PWD|OLDPWD|SHLVL|_) continue;; esac
            _gs_before="_gs_initial_$_gs_name"
            if [[ -z ${!_gs_before+x} || ${!_gs_before} != "${!_gs_name}" ]]; then
                printf 'export %s=%q\n' "$_gs_name" "${!_gs_name}"
            fi
        done
        for _gs_name in $_gs_names; do
            if [[ -z ${!_gs_name+x} ]]; then printf 'unset %s\n' "$_gs_name"; fi
        done
    } > "$_gs_dir/next" && /bin/mv -f -- "$_gs_dir/next" "$_gs_dir/state"
}
trap _gs_save EXIT
_gs_command=$3
shift 3
eval -- "$_gs_command"
"""


def _identifier(value):
    if not isinstance(value, str) or not value or "\0" in value:
        raise GaaraValidationError("Use a nonempty session ID")
    return value


def _check_command(data):
    reason = data.get("end_reason")
    if data.get("timed_out") or reason == "time_limit":
        raise GaaraProcessExecutionTimeoutError("Sandbox command timed out")
    if data.get("truncated") or data.get("skipped"):
        raise GaaraSandboxError("Gaara command output was truncated")
    if reason and reason != "exited":
        detail = {"vm_paused_no_credit": "insufficient credit", "vm_deleted": "sandbox deleted",
                  "stopped": "command stopped"}.get(reason, "unexpected termination")
        raise GaaraSandboxError("Gaara command ended early: " + detail, code=reason)


# Bound a snapshot of two 8 MiB streams even if the writer never stops.
_LOG_WINDOW = 16 << 20


def _warn_lost_logs():
    warnings.warn("Older command output is missing. Only retained logs are available.", stacklevel=3)


def _log_result(data):
    return SessionCommandLogsResponse(data["stdout"] + data["stderr"], data["stdout"], data["stderr"])


class _Session:
    def __init__(self, name):
        self.name = name
        self.path = "/tmp/gaara-session-" + uuid.uuid4().hex
        self.commands = {}
        self.handles = {}

    def command(self, identifier):
        if _identifier(identifier) not in self.commands:
            raise GaaraProcessNotFoundError("Unknown command in this session")
        return self.commands[identifier]

    def refresh(self, api):
        pending = [cmd for cmd in self.commands.values() if cmd.exit_code is None]
        if pending:
            running = {r["command_id"] for r in _call(api.list) if r["state"] == "running"}
            for cmd in pending:
                if cmd.id not in running:
                    cmd.exit_code = _call(self.handles[cmd.id].wait)["exit_code"]
        return Session(self.name, [replace(c) for c in self.commands.values()])


async def _deliver(callback, value):
    if value and callback:
        result = callback(value)
        if inspect.isawaitable(result):
            await result


class _Sessions:
    @property
    def _commands(self):
        return self._sandbox._box.commands

    @property
    def _sessions(self):
        return self._sandbox._client._sessions.setdefault(self._sandbox.id, {})

    def _session(self, session_id, request_timeout=None):
        _deadline(request_timeout, "request_timeout")
        if _identifier(session_id) not in self._sessions:
            raise GaaraNotFoundError("Unknown session in this client")
        return self._sessions[session_id]

    def create_session(self, session_id, request_timeout=None):
        _deadline(request_timeout, "request_timeout")
        if _identifier(session_id) in self._sessions:
            raise GaaraConflictError("Session already exists")
        self._sessions[session_id] = _Session(session_id)

    def get_session(self, session_id, request_timeout=None):
        return self._session(session_id, request_timeout).refresh(self._commands)

    def list_sessions(self, request_timeout=None):
        _deadline(request_timeout, "request_timeout")
        return [s.refresh(self._commands) for s in self._sessions.values()]

    def get_session_command(self, session_id, command_id, request_timeout=None):
        session = self._session(session_id, request_timeout)
        command = session.command(command_id)
        session.refresh(self._commands)
        return replace(command)

    def execute_session_command(self, session_id, req, timeout=None):
        session = self._session(session_id)
        if not isinstance(req, SessionExecuteRequest) or not isinstance(req.command, str):
            raise GaaraValidationError("Expected SessionExecuteRequest with a shell command")
        if req.run_async is not None and req.var_async is not None and req.run_async != req.var_async:
            raise GaaraValidationError("Conflicting run_async and var_async")
        background = req.run_async if req.run_async is not None else req.var_async
        if background is not None and type(background) is not bool:
            raise GaaraValidationError("run_async must be a boolean")
        if any(c.exit_code is None for c in session.refresh(self._commands).commands):
            raise GaaraConflictError("Another command is running. Use a separate session.")
        argv = ["bash", "--noprofile", "--norc", "-c", _SESSION_SHELL, "session", session.path,
                "next" if session.commands else "first", req.command]
        # A pipe does not echo input, including when suppress_input_echo is set.
        options = {"stdin": True} if background else {}
        handle = _call(self._commands.start, _argv(argv),
                       timeout=timeout, keep_background=True, **options)
        session.handles[handle.id] = handle
        cmd = session.commands[handle.id] = Command(handle.id, req.command)
        if background:
            return SessionExecuteResponse(handle.id)
        data = _call(_drain, handle)
        cmd.exit_code = data["exit_code"]
        _check_command(data)
        logs = _log_result(data)
        return SessionExecuteResponse(cmd.id, logs.stdout, logs.stderr, logs.output, cmd.exit_code)

    def get_session_command_logs(self, session_id, command_id, request_timeout=None):
        session = self._session(session_id, request_timeout)
        cmd = session.command(command_id)
        handle = _call(self._commands.attach, command_id)
        out, err = bytearray(), bytearray()
        skipped = False
        while len(out) + len(err) < _LOG_WINDOW:
            part = _call(handle.read, wait=0)
            if part is None:
                break
            skipped |= bool(part.get("skipped"))
            out.extend(part["stdout"])
            err.extend(part["stderr"])
            if part["state"] == "finished":
                cmd.exit_code = _call(handle.wait)["exit_code"]
                break
            if not part["stdout"] and not part["stderr"]:
                break
        if skipped:
            _warn_lost_logs()
        return _log_result(dict(stdout=out.decode(errors="replace"), stderr=err.decode(errors="replace")))

    async def get_session_command_logs_async(self, session_id, command_id, on_stdout, on_stderr):
        cmd = self._session(session_id).command(command_id)
        handle = _call(self._commands.attach, command_id)
        skipped = False
        decoders = {s: codecs.getincrementaldecoder("utf8")("replace") for s in ("stdout", "stderr")}
        while True:
            part = await _offload(_call, handle.read)
            if part is None:
                break
            skipped |= bool(part.get("skipped"))
            done = part["state"] == "finished"
            for key, callback in (("stdout", on_stdout), ("stderr", on_stderr)):
                await _deliver(callback, decoders[key].decode(part[key], final=done))
            if done:
                break
        status = await _offload(_call, handle.wait)
        cmd.exit_code = status["exit_code"]
        if skipped or status.get("skipped"):
            _warn_lost_logs()

    def send_session_command_input(self, session_id, command_id, data, request_timeout=None):
        session = self._session(session_id, request_timeout)
        cmd = session.command(command_id)
        handle = session.handles[command_id]
        if cmd.exit_code is not None:
            raise GaaraCommandAlreadyCompletedError("Command has already completed")
        if not _supported(self._sandbox._client._client, "commands"):
            _unsupported("stdin for running commands on this server")
        if not isinstance(data, str):
            raise GaaraValidationError("Expected text for session input")
        _call(handle.write, data if data.endswith("\n") else data + "\n")

    def delete_session(self, session_id, request_timeout=None):
        session = self._session(session_id, request_timeout)
        for cmd in session.commands.values():
            if cmd.exit_code is None:
                handle = session.handles[cmd.id]
                _call(handle.stop)
                cmd.exit_code = _call(handle.wait)["exit_code"]
        if session.commands:
            result = self._run(["sh", "-c", 'rm -f -- "$1/state" "$1/next" && '
                                '{ [ ! -d "$1" ] || rmdir -- "$1"; }', "cleanup", session.path], 30)
            if result.exit_code:
                raise GaaraSandboxError("Could not remove session state")
        del self._sessions[session_id]

    def __getattr__(self, name):
        if name in ("get_entrypoint_session", "get_entrypoint_logs", "get_entrypoint_logs_async"):
            _unsupported(name)
        raise AttributeError(name)


@dataclass
class PtySize:
    cols: int = 80
    rows: int = 24

    def __post_init__(self):
        if not all(type(n) is int and 1 <= n <= 65535 for n in (self.cols, self.rows)):
            raise GaaraValidationError("PTY columns and rows must be positive terminal dimensions")


@dataclass
class PtySessionInfo:
    id: str
    cwd: str
    cols: int
    rows: int
    created_at: datetime
    active: bool = True
    lazy_start: bool = False
    exit_code: int | None = None


class PtyHandle:
    def __init__(self, handle, info):
        self._handle = handle
        self._info = info
        self._connected = True
        self._lock = threading.RLock()
        self._pending = bytearray()
        self._timer = None
        self._write_error = None

    @property
    def id(self):
        return self._info.id

    @property
    def exit_code(self):
        return self._info.exit_code

    def _check(self):
        if not self._connected or not self._info.active:
            raise GaaraSessionEndedError("PTY is disconnected or finished")

    def _flush(self):
        with self._lock:
            if self._timer:
                self._timer.cancel()
                self._timer = None
            if self._write_error:
                raise self._write_error
            if self._pending:
                data = bytes(self._pending)
                self._pending.clear()
                _call(self._handle.write, data)

    def _scheduled_flush(self):
        with self._lock:
            try:
                self._flush()
            except GaaraSandboxError as exc:
                self._write_error = exc

    def send_input(self, data):
        if not isinstance(data, (str, bytes, bytearray)):
            raise GaaraValidationError("PTY input must be text or bytes")
        data = _call(data.encode) if isinstance(data, str) else bytes(data)
        with self._lock:
            self._check()
            if self._write_error:
                raise self._write_error
            self._pending.extend(data)
            if len(data) != 1 or data in (b"\r", b"\n", b"\x03") or len(self._pending) >= 64:
                self._flush()
            elif self._timer is None:
                self._timer = threading.Timer(0.015, self._scheduled_flush)
                self._timer.daemon = True
                self._timer.start()

    def resize(self, pty_size):
        self._check()
        if not isinstance(pty_size, PtySize):
            raise GaaraValidationError("Expected PtySize")
        size = PtySize(pty_size.cols, pty_size.rows)
        self._flush()
        _call(self._handle.resize, size.cols, size.rows)
        self._info.cols, self._info.rows = size.cols, size.rows
        return replace(self._info)

    def _finish(self):
        status = _call(self._handle.wait)
        self._info.exit_code = status["exit_code"]
        self._info.active = False
        if status.get("skipped"):
            raise GaaraSandboxError("PTY output was truncated")
        return self.exit_code

    def _next(self):
        if not self._connected or not self._info.active:
            return None
        if self._write_error:
            raise self._write_error
        part = _call(self._handle.read)
        if part is None or part["state"] == "finished":
            self._finish()
        if part is None:
            return None
        if part["skipped"]:
            raise GaaraSandboxError("PTY output was truncated")
        return part["stdout"]

    def __iter__(self):
        while True:
            data = self._next()
            if data is None:
                return
            if data:
                yield data

    def wait(self, on_data=None, timeout=None):
        end = _deadline(timeout)
        self._flush()
        while self._connected and self._info.active:
            if end is not None and time.monotonic() >= end:
                raise GaaraTimeoutError("PTY wait timed out")
            data = self._next()
            if data and on_data:
                on_data(data)
        return self.exit_code

    def disconnect(self):
        self._flush()
        self._connected = False

    def kill(self):
        with self._lock:
            if self._timer:
                self._timer.cancel()
                self._timer = None
            self._pending.clear()
            if self._info.active:
                _call(self._handle.stop)
                self._finish()
            self._connected = False


class _Terminals:
    @property
    def _ptys(self):
        return self._sandbox._client._ptys.setdefault(self._sandbox.id, {})

    def _pty(self, session_id, request_timeout=None):
        _deadline(request_timeout, "request_timeout")
        if _identifier(session_id) not in self._ptys:
            raise GaaraNotFoundError("Unknown PTY in this client")
        return self._ptys[session_id]

    def create_pty_session(self, id, cwd=None, envs=None, pty_size=None):
        if not _supported(self._sandbox._client._client, "commands"):
            _unsupported("PTY on this server")
        if _identifier(id) in self._ptys and self._ptys[id]._info.active:
            raise GaaraConflictError("PTY already exists")
        if pty_size is not None and not isinstance(pty_size, PtySize):
            raise GaaraValidationError("Expected PtySize")
        size = PtySize() if pty_size is None else PtySize(pty_size.cols, pty_size.rows)
        argv, options = self._command_args(["bash", "-i"], cwd, envs)
        handle = _call(self._commands.start, argv, pty=(size.cols, size.rows), **options)
        info = PtySessionInfo(id, cwd or self._sandbox.get_work_dir(), size.cols, size.rows,
                              datetime.now(timezone.utc))
        self._ptys[id] = PtyHandle(handle, info)
        return self._ptys[id]

    def connect_pty_session(self, session_id):
        current = self._pty(session_id)
        if not current._info.active:
            raise GaaraSessionEndedError("PTY has finished")
        current.disconnect()
        handle = _call(self._commands.attach, current._handle.id)
        self._ptys[session_id] = PtyHandle(handle, current._info)
        return self._ptys[session_id]

    def list_pty_sessions(self, request_timeout=None):
        _deadline(request_timeout, "request_timeout")
        active = [handle for handle in self._ptys.values() if handle._info.active]
        if active:
            running = {r["command_id"] for r in _call(self._commands.list) if r["state"] == "running"}
            for terminal in active:
                if terminal._handle.id not in running:
                    status = _call(_call(self._commands.attach, terminal._handle.id).wait)
                    terminal._info.exit_code = status["exit_code"]
                    terminal._info.active = False
        return [replace(h._info) for h in self._ptys.values()]

    def get_pty_session_info(self, session_id, request_timeout=None):
        terminal = self._pty(session_id, request_timeout)
        self.list_pty_sessions()
        return replace(terminal._info)

    def resize_pty_session(self, session_id, pty_size, request_timeout=None):
        return self._pty(session_id, request_timeout).resize(pty_size)

    def kill_pty_session(self, session_id, request_timeout=None):
        self._pty(session_id, request_timeout).kill()


class Process(_Sessions, _Terminals):
    def __init__(self, sandbox):
        self._sandbox = sandbox

    def _command_args(self, argv, cwd, env):
        options = {}
        if env is not None:
            _validate_environment(env, vm=True)
            if env:
                if not _supported(self._sandbox._client._client, "command_env"):
                    _unsupported("command environment variables without command_env")
                options["env"] = dict(env)
        return _argv(argv, cwd), options

    def _run(self, argv, timeout, *, cwd=None, env=None):
        if timeout is not None and (type(timeout) is not int or not 1 <= timeout <= 86400):
            raise GaaraValidationError("Command timeout must be 1 to 86400 seconds")
        box = self._sandbox._box
        argv, options = self._command_args(argv, cwd, env)
        handle = _call(box.commands.start, argv, timeout=timeout, keep_background=True, **options)
        data = _call(_drain, handle)
        _check_command(data)
        return ExecuteResponse(data["exit_code"], data["stdout"], ExecutionArtifacts(data["stdout"]),
                               data["stderr"])

    def exec(self, command, cwd=None, env=None, timeout=None):
        return self._run(_shell(command), timeout, cwd=cwd, env=env)

    def code_run(self, code, params=None, timeout=None):
        if params is None:
            params = CodeRunParams()
        if not isinstance(params, CodeRunParams):
            raise GaaraValidationError("Expected CodeRunParams")
        if params.argv is not None and (not isinstance(params.argv, list)
                                        or not all(isinstance(s, str) for s in params.argv)):
            raise GaaraValidationError("argv must be a list of strings")
        language = self._sandbox.language
        if language is None:
            raise GaaraSandboxError("Unknown sandbox language. Use process.exec with an explicit interpreter.")
        runner = {CodeLanguage.PYTHON: ["python3", "-c"],
                  CodeLanguage.JAVASCRIPT: ["node", "-e"],
                  CodeLanguage.TYPESCRIPT: ["node", "--input-type=commonjs-typescript", "-e"]}[language]
        if not isinstance(code, str):
            raise GaaraValidationError("code must be a string")
        argv = [*runner, code]
        if language != CodeLanguage.PYTHON:
            argv[-1] = "\n" + code  # Node treats a leading dash as an option, even after -e.
            argv += ["--", "code"]
        result = self._run([*argv, *(params.argv or [])], timeout, env=params.env)
        if result.exit_code == 127 and "not found" in result.stderr:
            _unsupported(language.value + " runtime on this image")
        if language == CodeLanguage.TYPESCRIPT and "--input-type must be" in result.stderr:
            _unsupported("TypeScript on this Node version")
        return result


@dataclass
class FileUpload:
    source: bytes | str
    destination: str


@dataclass
class FileDownloadRequest:
    source: str
    destination: str | None = None


@dataclass
class FileDownloadResponse:
    source: str
    result: str | bytes | None = None
    error: str | None = None
    error_details: dict | None = None



@dataclass
class FileInfo:
    name: str
    is_dir: bool
    size: int
    mode: int
    mod_time: str
    permissions: str
    owner: str
    group: str
    path: str


@dataclass
class Match:
    file: str
    line: int
    content: str


@dataclass
class ReplaceResult:
    file: str
    success: bool
    error: str | None = None


@dataclass
class SearchFilesResponse:
    files: list[str]


@dataclass
class UploadProgress:
    bytes_sent: int


@dataclass
class DownloadProgress:
    bytes_received: int
    total_bytes: int


def _check_transfer(event, end):
    if event is not None and event.is_set():
        raise GaaraSandboxError("File transfer cancelled")
    _remaining(end, "File transfer timed out")


class _Reader:
    def __init__(self, source, callback, event, end):
        self.source, self.callback, self.event, self.end = source, callback, event, end
        self.sent = 0

    def read(self, count):
        _check_transfer(self.event, self.end)
        chunk = self.source.read(count)
        if chunk and self.callback:
            self.sent += len(chunk)
            self.callback(UploadProgress(self.sent))
        return chunk


def _permissions(mode):
    if not isinstance(mode, str) or not re.fullmatch(r"0?[0-7]{3}", mode):
        raise GaaraValidationError("Use octal permissions such as 755")
    return int(mode, 8)


def _file_info(row, path):
    return FileInfo(row.name, row.type == "dir", row.size, row.mode, row.modified,
                    format(row.mode, "03o"), row.owner, row.group, path)


_FILE_QUERY = r"""
import fnmatch, json, os, stat, sys, tempfile
from pathlib import Path
op, pattern, value, *paths = sys.argv[1:]
out = []
def fail(error):
    raise error
if op == "replace":
    for path in paths:
        try:
            p = Path(path)
            meta = p.lstat()
            if not stat.S_ISREG(meta.st_mode):
                raise OSError()
            data = p.read_bytes()
            result = data.replace(pattern.encode(), value.encode())
            if result != data:
                tmp = None
                try:
                    with tempfile.NamedTemporaryFile(dir=p.parent, delete=False) as f:
                        tmp = f.name
                        f.write(result)
                        f.flush()
                        os.fchown(f.fileno(), meta.st_uid, meta.st_gid)
                        os.fchmod(f.fileno(), stat.S_IMODE(meta.st_mode))
                        os.fsync(f.fileno())
                    os.replace(tmp, p)
                    tmp = None
                finally:
                    if tmp is not None:
                        os.unlink(tmp)
            out.append(dict(file=path, success=True))
        except OSError:
            out.append(dict(file=path, success=False, error="Could not replace file contents"))
else:
    root = paths[0]
    tree = os.walk(root, onerror=fail) if os.path.isdir(root) else [(os.path.dirname(root), [], [os.path.basename(root)])]
    for folder, dirs, files in tree:
        for name in sorted(dirs + files):
            path = os.path.join(folder, name)
            if op == "search":
                if fnmatch.fnmatchcase(name, pattern):
                    out.append(path)
            elif stat.S_ISREG(os.lstat(path).st_mode):
                with open(path, encoding="utf-8", errors="replace") as source:
                    for number, line in enumerate(source, 1):
                        if pattern in line:
                            out.append(dict(file=path, line=number, content=line.rstrip("\r\n")))
print(json.dumps(out))
"""


@dataclass
class GitCommitResponse:
    sha: str


@dataclass
class ListBranchResponse:
    branches: list[str]


@dataclass
class GitFileStatus:
    name: str
    staging: str
    worktree: str
    extra: str = ""


@dataclass
class GitStatus:
    current_branch: str
    file_status: list[GitFileStatus]
    ahead: int
    behind: int
    branch_published: bool


@dataclass
class GitRemote:
    name: str
    url: str


@dataclass
class ListRemotesResponse:
    remotes: list[GitRemote]


def _command_timeout(timeout, default):
    _deadline(timeout, "request_timeout")
    return default if timeout is None else math.ceil(timeout) or None


# Git appends get, store or erase to this fixed shell function. Never persist credentials.
_GIT_HELPER = (
    'credential.helper=!f() { [ "$1" = get ] || return 0; p= h=; '
    'while IFS= read -r line && [ -n "$line" ]; do '
    'case "$line" in protocol=*) p=${line#protocol=} ;; host=*) h=${line#host=} ;; esac; done; '
    'if [ "$p" = https ] && [ "$h" = "$CPU_GIT_HOST" ]; then '
    "printf 'username=%s\\npassword=%s\\n' \"$CPU_GIT_USER\" \"$CPU_GIT_PASSWORD\"; fi; }; f"
)
_SCRIPTS.append(_GIT_HELPER)


def _git_error(result, env=None):
    detail = result.stderr or result.result
    if env:
        password = env["CPU_GIT_PASSWORD"]
        basic = base64.b64encode((env["CPU_GIT_USER"] + ":" + password).encode()).decode()
        detail = detail.replace(basic, "[redacted]")
        for safe in ("", "!'()*", "/"):
            encoded = quote(password, safe=safe)
            lower = re.sub(r"%[A-F0-9]{2}", lambda m: m[0].lower(), encoded)
            detail = detail.replace(encoded, "[redacted]").replace(lower, "[redacted]")
        detail = detail.replace(password, "[redacted]")
    detail = re.sub(r"(?i)([a-z][a-z0-9+.-]*://)[^/\s]*@", r"\1", detail)
    detail = re.sub(r"(?i)(https?://[^\s?#]+)[?#]\S+", r"\1", detail)
    detail = re.sub(r"(?i)(authorization:|password:|token:)[^\n]*", "[redacted]", detail)
    detail = re.sub(r"[\x00-\x09\x0b-\x1f\x7f]", "", detail).strip()[-1000:]
    return GaaraSandboxError(f"Git command failed with exit code {result.exit_code}. {detail}".rstrip())


def _git_name(value):
    if not isinstance(value, str) or not value or value.startswith("-") or any(c in value for c in "\0\n\r"):
        raise GaaraValidationError("Invalid git argument")
    return value


def _git_url(value):
    _git_name(value)
    if re.match(r"^[^:/]+://[^/]*@", value) or "?" in value or "#" in value:
        raise GaaraValidationError("Pass username and password instead of putting them in the URL.")
    url = _call(urlsplit, value)
    if (url.scheme != "https" or not url.hostname or "@" in url.netloc or _call(getattr, url, "port") == 0
            or url.netloc.endswith(":") or "%" in url.netloc or "\\" in value
            or re.search(r"[\s\x00-\x1f\x7f]", value)):
        _unsupported("git URLs other than plain HTTPS without credentials")
    return value


class Git:
    def __init__(self, sandbox):
        self._sandbox = sandbox

    def _run(self, path, args, timeout=None, absent=None, *, auth=None, url=None):
        env = None
        if auth:
            env = dict(auth, CPU_GIT_HOST=urlsplit(_git_url(url)).netloc, GIT_TRACE_REDACT="1")
            args = ["-c", "credential.helper=", "-c", _GIT_HELPER, *args]
        result = self._sandbox.process._run(["env", "GIT_TERMINAL_PROMPT=0", "git", *args],
                                            _command_timeout(timeout, 1800), cwd=path, env=env)
        if result.exit_code:
            if result.exit_code == absent:
                return None
            raise _git_error(result, env)
        return result.result.rstrip("\n")

    def _internet(self, username=None, password=None):
        if self._sandbox._box.internet is not True:
            raise GaaraSandboxError("This sandbox has no internet access.")
        if username is None and password is None:
            return None
        if username is None:
            username = "git"
        if any(not isinstance(v, str) or not v or re.search(r"[\0\r\n]", v) for v in (username, password)):
            raise GaaraValidationError("Supply a password or token and an optional single-line username.")
        if not _supported(self._sandbox._client._client, "command_env"):
            _unsupported("git credentials without command_env")
        return {"CPU_GIT_USER": username, "CPU_GIT_PASSWORD": password}

    def clone(self, url, path, branch=None, commit_id=None, username=None, password=None,
              insecure_skip_tls=None, depth=None, request_timeout=None):
        auth = self._internet(username, password)
        _only_default("insecure_skip_tls", insecure_skip_tls, False)
        args = ["clone"]
        if branch is not None:
            args.extend(["--branch", _git_name(branch)])
        if depth is not None:
            if type(depth) is not int or depth < 1:
                raise GaaraValidationError("Use a positive clone depth")
            args.extend(["--depth", str(depth)])
        if commit_id is not None:
            _git_name(commit_id)
        self._run(None, [*args, "--", _git_url(url), path], request_timeout, auth=auth, url=url)
        if commit_id is not None:
            self.checkout_branch(path, commit_id, request_timeout)

    def _sync(self, action, path, username, password, branch, remote, upstream, timeout):
        auth = self._internet(username, password)
        args = [action]
        if upstream:
            args.append("--set-upstream")
        url = None
        if remote is not None or branch is not None or upstream or auth:
            name = _git_name("origin" if remote is None else remote)
            if not re.fullmatch(r"[\w.-]+", name):
                raise GaaraValidationError("Expected a remote name")
            if auth:
                flags = ["--push", "--all"] if action == "push" else []
                url = self._run(path, ["remote", "get-url", *flags, name], timeout)
            args.append(name)
        if branch is not None:
            args.append(_git_name(branch))
        elif upstream:
            args.append("HEAD")
        self._run(path, args, timeout, auth=auth, url=url)

    def push(self, path, username=None, password=None, branch=None, remote=None, set_upstream=False,
             request_timeout=None):
        self._sync("push", path, username, password, branch, remote, set_upstream, request_timeout)

    def pull(self, path, username=None, password=None, branch=None, remote=None, request_timeout=None):
        self._sync("pull", path, username, password, branch, remote, False, request_timeout)

    def init(self, path, bare=False, initial_branch=None, request_timeout=None):
        args = ["init"]
        if bare:
            args.append("--bare")
        if initial_branch is not None:
            args.extend(["--initial-branch", _git_name(initial_branch)])
        self._run(None, [*args, "--", path], request_timeout)

    def add(self, path, files, request_timeout=None):
        if not isinstance(files, list) or not files:
            raise GaaraValidationError("Specify files to add")
        self._run(path, ["add", "--", *files], request_timeout)

    def commit(self, path, message, author, email, allow_empty=False, request_timeout=None):
        args = ["-c", "user.name=" + author, "-c", "user.email=" + email, "commit", "-m", message]
        if allow_empty:
            args.append("--allow-empty")
        self._run(path, args, request_timeout)
        return GitCommitResponse(self._run(path, ["rev-parse", "HEAD"], request_timeout))

    def branches(self, path, request_timeout=None):
        data = self._run(path, ["branch", "--format=%(refname:short)"], request_timeout)
        return ListBranchResponse(data.splitlines())

    def create_branch(self, path, name, request_timeout=None):
        self._run(path, ["branch", _git_name(name)], request_timeout)

    def checkout_branch(self, path, branch, request_timeout=None):
        self._run(path, ["checkout", _git_name(branch), "--"], request_timeout)

    def delete_branch(self, path, name, request_timeout=None):
        self._run(path, ["branch", "-d", _git_name(name)], request_timeout)

    def status(self, path, request_timeout=None):
        rows = iter(self._run(path, ["status", "--porcelain=v1", "-bz"], request_timeout).split("\0"))
        header = next(rows)
        if not header.startswith("## "):
            raise GaaraSandboxError("Invalid git status")
        branch, sep, upstream = header[3:].partition("...")
        branch = branch.removeprefix("No commits yet on ").removeprefix("Initial commit on ")
        counts = dict(re.findall(r"(ahead|behind) (\d+)", upstream))
        files = []
        for row in rows:
            if row:
                if len(row) < 4:
                    raise GaaraSandboxError("Invalid git status entry")
                original = next(rows, "") if set(row[:2]) & {"R", "C"} else ""
                files.append(GitFileStatus(row[3:], row[0], row[1], original))
        return GitStatus(branch, files, int(counts.get("ahead", 0)), int(counts.get("behind", 0)),
                         bool(sep) and "[gone]" not in upstream)

    def reset(self, path, mode=None, target=None, files=None, request_timeout=None):
        if mode not in (None, "soft", "mixed", "hard", "merge", "keep"):
            raise GaaraValidationError("Unknown reset mode")
        if files is not None and (not isinstance(files, list) or not files or mode not in (None, "mixed")):
            raise GaaraValidationError("Specify a nonempty list of paths for a mixed reset")
        args = ["reset"]
        if mode and not files:
            args.append("--" + mode)
        self._run(path, [*args, _git_name(target or "HEAD"), "--", *(files or [])], request_timeout)

    def restore(self, path, files, staged=None, worktree=None, source=None, request_timeout=None):
        if not isinstance(files, list) or not files or (worktree is False and not staged):
            raise GaaraValidationError("Specify files and a restore destination")
        args = ["restore"]
        if staged:
            args.append("--staged")
        if worktree:
            args.append("--worktree")
        if source is not None:
            args.extend(["--source", _git_name(source)])
        self._run(path, [*args, "--", *files], request_timeout)

    def remote_add(self, path, name, url, fetch=False, overwrite=False, request_timeout=None):
        if fetch:
            self._internet()
        _git_url(url)
        _git_name(name)
        op = "set-url" if overwrite and self.remote_get(path, name, request_timeout) else "add"
        self._run(path, ["remote", op, name, url], request_timeout)
        if fetch:
            self._run(path, ["fetch", name], request_timeout)

    def remote_get(self, path, name, request_timeout=None):
        value = self._run(path, ["remote", "get-url", _git_name(name)], request_timeout, absent=2)
        return _git_url(value) if value else None

    def remotes(self, path, request_timeout=None):
        names = self._run(path, ["remote"], request_timeout).splitlines()
        return ListRemotesResponse([GitRemote(name, self.remote_get(path, name, request_timeout)) for name in names])

    def _config(self, key, value, scope, path, timeout):
        if scope not in ("global", "local", "system") or (scope == "local" and not path):
            raise GaaraValidationError("Use a valid config scope and a path for local config")
        if key not in ("user.name", "user.email", "init.defaultBranch", "core.autocrlf"):
            _unsupported("this git config key")
        args = ["config", "--" + scope]
        if value is None:
            return self._run(path, [*args, "--get", key], timeout, absent=1)
        self._run(path, [*args, key, value], timeout)

    def set_config(self, key, value, scope="global", path=None, request_timeout=None):
        if not isinstance(value, str):
            raise GaaraValidationError("Expected a text config value")
        self._config(key, value, scope, path, request_timeout)

    def get_config(self, key, scope="global", path=None, request_timeout=None):
        return self._config(key, None, scope, path, request_timeout)

    def configure_user(self, name, email, scope="global", path=None, request_timeout=None):
        self.set_config("user.name", name, scope, path, request_timeout)
        self.set_config("user.email", email, scope, path, request_timeout)

    def dangerously_authenticate(self, *args, **kwargs):
        _unsupported("storing git credentials")


class FileSystem:
    def __init__(self, sandbox):
        self._sandbox = sandbox

    def download_file(self, remote_path, local_path=None, timeout=1800):
        _deadline(timeout, "file transfer timeout")
        if local_path is None:
            return _call(self._files.read_bytes, remote_path)
        _call(self._files.download, remote_path, local_path, overwrite=True)

    def download_files(self, files, timeout=1800):
        end = _deadline(timeout, "file transfer timeout")
        results = []
        for req in _call(iter, files):
            if not isinstance(req, FileDownloadRequest):
                raise GaaraValidationError("Expected FileDownloadRequest")
            remaining = _remaining(end, "File transfers timed out")
            try:
                data = self.download_file(req.source, req.destination, remaining)
                results.append(FileDownloadResponse(req.source, req.destination if data is None else data))
            except GaaraSandboxError as exc:
                results.append(FileDownloadResponse(req.source, error=exc.message, error_details={"code": exc.code}))
        return results

    def upload_file(self, file=None, remote_path=None, timeout=1800, *, local_path=None):
        _deadline(timeout, "file transfer timeout")
        if local_path is not None:
            if file is not None:
                raise GaaraValidationError("Specify only one upload source")
            file = local_path
        self.upload_file_stream(file, remote_path, timeout)

    def upload_files(self, files, timeout=1800):
        end = _deadline(timeout, "file transfer timeout")
        for upload in _call(iter, files):
            if not isinstance(upload, FileUpload):
                raise GaaraValidationError("Expected FileUpload")
            remaining = _remaining(end, "File transfers timed out")
            self.upload_file(upload.source, upload.destination, remaining)

    @property
    def _files(self):
        return self._sandbox._box.files

    def upload_file_stream(self, source, remote_path, timeout=1800, on_progress=None, cancel_event=None):
        end = _deadline(timeout)
        _check_transfer(cancel_event, end)
        if isinstance(source, (bytes, bytearray, memoryview)):
            source = io.BytesIO(source)
        if isinstance(source, (str, os.PathLike)):
            if on_progress is None and cancel_event is None:
                _call(self._files.upload, source, remote_path, overwrite=True)
                return
            with _call(open, source, "rb") as stream:
                _call(self._files.upload, _Reader(stream, on_progress, cancel_event, end), remote_path, overwrite=True)
            return
        if not hasattr(source, "read"):
            raise GaaraValidationError("Expected bytes, file path or binary stream")
        _call(self._files.upload, _Reader(source, on_progress, cancel_event, end), remote_path, overwrite=True)

    def download_file_stream(self, remote_path, timeout=1800, on_progress=None, cancel_event=None):
        end = _deadline(timeout)
        _check_transfer(cancel_event, end)
        with _call(tempfile.TemporaryDirectory) as folder:
            path = Path(folder) / "data"
            self.download_file(remote_path, path, timeout)
            total = _call(path.stat).st_size
            with _call(path.open, "rb") as source:
                while True:
                    _check_transfer(cancel_event, end)
                    data = _call(source.read, 65536)
                    if not data:
                        break
                    if on_progress:
                        on_progress(DownloadProgress(source.tell(), total))
                    yield data

    def create_folder(self, path, mode, request_timeout=None):
        _deadline(request_timeout)
        bits = _permissions(mode)
        _call(self._files.mkdir, path, parents=True)
        _call(self._files.chmod, path, bits)

    def delete_file(self, path, recursive=False, request_timeout=None):
        _deadline(request_timeout)
        _call(self._files.remove, path, recursive=recursive)

    def move_files(self, source, destination, request_timeout=None):
        _deadline(request_timeout)
        _call(self._files.move, source, destination, overwrite=True)

    def set_file_permissions(self, path, mode=None, owner=None, group=None, request_timeout=None):
        _deadline(request_timeout)
        bits = None if mode is None else _permissions(mode)
        if owner is not None or group is not None:
            for item in (owner, group):
                if item is not None and (not isinstance(item, str) or not re.fullmatch(r"[\w.-]+", item)):
                    raise GaaraValidationError("Invalid owner or group")
            who = (owner or "") + (":" + group if group else "")
            result = _call(self._sandbox._box.commands.run, ["chown", "-h", "--", who, path], root=True)
            if result["exit_code"]:
                raise GaaraFileAccessDeniedError("Could not change file ownership as root")
        if bits is not None:
            _call(self._files.chmod, path, bits, root=owner is not None)

    def _full(self, path):
        return _call(posixpath.join, self._sandbox.get_work_dir(), path)

    def get_file_info(self, path, request_timeout=None):
        _deadline(request_timeout)
        return _file_info(_call(self._files.stat, path), self._full(path))

    def list_files(self, path, depth=None, request_timeout=None):
        end = _deadline(request_timeout)
        if depth is None:
            depth = 1
        if type(depth) is not int or depth < 1:
            raise GaaraValidationError("depth must be at least 1")
        results = []
        pending = [(self._full(path), depth)]
        for directory, levels in pending:
            _remaining(end, "Directory listing timed out")
            for row in _call(self._files.list, directory):
                info = _file_info(row, posixpath.join(directory, row.name))
                results.append(info)
                if info.is_dir and levels > 1:
                    pending.append((info.path, levels - 1))
        return results

    def _query(self, op, paths, pattern, value, timeout):
        _deadline(timeout)
        if not isinstance(pattern, str) or not pattern or not isinstance(value, str):
            raise GaaraValidationError("Expected a nonempty pattern and text replacement")
        args = ["python3", "-ISB", "-c", _FILE_QUERY, op, pattern, value, *paths]
        output = self._sandbox.process._run(args, _command_timeout(timeout, 300))
        if output.exit_code:
            raise GaaraFileReadFailedError("Could not " + op + " the specified files")
        return _call(json.loads, output.result)

    def find_files(self, path, pattern, request_timeout=None):
        return [Match(**row) for row in self._query("find", [path], pattern, "", request_timeout)]

    def search_files(self, path, pattern, request_timeout=None):
        return SearchFilesResponse(self._query("search", [path], pattern, "", request_timeout))

    def replace_in_files(self, files, pattern, new_value, request_timeout=None):
        if not isinstance(files, list):
            raise GaaraValidationError("Expected a list of paths")
        return [ReplaceResult(**row) for row in self._query("replace", files, pattern, new_value, request_timeout)]


# Grow on demand. Keep lifecycle calls independent of long command reads.
_IO = ThreadPoolExecutor(max_workers=256, thread_name_prefix="gaara-io")
_CONTROL = ThreadPoolExecutor(max_workers=16, thread_name_prefix="gaara-control")


def _submit(pool, fn, *args, **kwargs):
    return pool.submit(contextvars.copy_context().run, fn, *args, **kwargs)


async def _offload(fn, *args, **kwargs):
    return await asyncio.wrap_future(_submit(_IO, fn, *args, **kwargs))


def _cleanup_cancelled_create(operation):
    # The caller's event loop may already have closed by the time create finishes.
    if operation.cancelled() or operation.exception() is not None:
        return
    box = operation.result()
    try:
        box.delete()
    except GaaraSandboxError:
        warnings.warn(f"Check sandbox {box.id}. Cleanup after cancelled creation failed.", RuntimeWarning)


class _Async:
    """Keep synchronous SDK I/O off the event loop."""
    def __init__(self, sync):
        self._sync = sync

    def __getattr__(self, name):
        attr = getattr(self._sync, name)
        if not callable(attr) or name == "to_dict" or inspect.iscoroutinefunction(attr):
            return attr

        async def invoke(*args, **kwargs):
            pool = _CONTROL if isinstance(self._sync, (Client, Sandbox)) else _IO
            return await asyncio.wrap_future(_submit(pool, attr, *args, **kwargs))
        return invoke


class AsyncPtyHandle(_Async):
    async def __aiter__(self):
        while True:
            data = await _offload(self._sync._next)
            if data is None:
                return
            if data:
                yield data

    async def wait(self, on_data=None, timeout=None):
        _deadline(timeout)

        async def drain():
            await _offload(self._sync._flush)
            async for chunk in self:
                await _deliver(on_data, chunk)
            return self._sync.exit_code
        try:
            return await asyncio.wait_for(drain(), timeout or None)
        except asyncio.TimeoutError:
            raise GaaraTimeoutError("PTY wait timed out") from None


class AsyncProcess(_Async):
    async def create_pty_session(self, id, cwd=None, envs=None, pty_size=None):
        return AsyncPtyHandle(await _offload(self._sync.create_pty_session, id, cwd, envs, pty_size))

    async def connect_pty_session(self, session_id):
        return AsyncPtyHandle(await _offload(self._sync.connect_pty_session, session_id))


class AsyncFileSystem(_Async):
    async def download_file_stream(self, *args, **kwargs):
        stream = self._sync.download_file_stream(*args, **kwargs)
        try:
            while True:
                data = await _offload(next, stream, None)
                if data is None:
                    return
                yield data
        finally:
            await _offload(stream.close)


@dataclass
class ScreenshotOptions:
    format: str = "png"
    quality: int | None = None
    scale: float = 1
    show_cursor: bool = False


@dataclass
class ScreenshotRegion:
    x: int
    y: int
    width: int
    height: int


@dataclass
class ScreenshotResponse:
    width: int
    height: int
    screenshot: str = field(repr=False)
    format: str = "png"

    @property
    def data(self):
        return self.screenshot


class _DesktopPart(_Unavailable):
    def __init__(self, sandbox):
        super().__init__("computer_use." + type(self).__name__.lower())
        self._desktop = sandbox._box.desktop

    def _picture(self, timeout=None, fmt="png"):
        _deadline(timeout, "request_timeout")
        picture = _call(self._desktop.screenshot, format=fmt, max_width=4096, max_height=4096)
        if (picture.width, picture.height) != (picture.screen_width, picture.screen_height):
            _unsupported("desktop coordinates on a scaled screen")
        return picture


class Mouse(_DesktopPart):
    def move(self, x, y, request_timeout=None):
        _call(self._desktop.move, self._picture(request_timeout), x, y)
        return SimpleNamespace(x=x, y=y)

    def click(self, x, y, button="left", double=False, request_timeout=None, *, clicks=None, modifiers=None):
        if modifiers:
            _unsupported("mouse modifiers")
        if clicks is not None:
            if type(clicks) is not int or clicks not in (1, 2) or (double and clicks != 2):
                _unsupported("this mouse click count")
            double = clicks == 2
        action = self._desktop.double_click if double else self._desktop.click
        _call(action, self._picture(request_timeout), x, y, button)
        return SimpleNamespace(x=x, y=y, button=button, double=double, success=True)

    def drag(self, start_x, start_y, end_x, end_y, button="left", request_timeout=None, *, modifiers=None):
        if modifiers or button != "left":
            _unsupported("drag modifiers or alternate drag buttons")
        _call(self._desktop.drag, self._picture(request_timeout), (start_x, start_y), (end_x, end_y))
        return SimpleNamespace(start_x=start_x, start_y=start_y, end_x=end_x, end_y=end_y, success=True)

    def scroll(self, x, y, direction, amount=1, request_timeout=None, *, modifiers=None):
        if modifiers:
            _unsupported("scroll modifiers")
        if type(amount) is not int or amount <= 0 or direction not in ("left", "right", "up", "down"):
            raise GaaraValidationError("Invalid scroll direction or amount")
        dx, dy = {"left": (-amount, 0), "right": (amount, 0), "up": (0, -amount), "down": (0, amount)}[direction]
        _call(self._desktop.scroll, self._picture(request_timeout), x, y, dx, dy)
        return True


class Keyboard(_DesktopPart):
    def type(self, text, delay=None, request_timeout=None):
        end = _deadline(request_timeout)
        if not delay:
            _call(self._desktop.type, text)
            return
        if type(delay) is not int or delay < 0 or not isinstance(text, str):
            raise GaaraValidationError("Expected text and a nonnegative delay in milliseconds")
        # The desktop turns CR LF into one Enter only when both arrive together.
        for index, step in enumerate(re.findall(r"\r\n|.", text, re.DOTALL)):
            if index:
                time.sleep(delay / 1000)
            _remaining(end, "Typing timed out")
            _call(self._desktop.type, step)

    def press(self, key, modifiers=None, request_timeout=None):
        self.hotkey(_call("+".join, [*(modifiers or []), key]), request_timeout)

    def hotkey(self, keys, request_timeout=None):
        _deadline(request_timeout)
        _call(self._desktop.key, keys)


class Screenshot(_DesktopPart):
    def take_full_screen(self, show_cursor=False, request_timeout=None):
        return self.take_compressed(ScreenshotOptions(show_cursor=show_cursor), request_timeout)

    def take_compressed(self, options=None, request_timeout=None):
        if options is None:
            options = ScreenshotOptions()
        if not isinstance(options, ScreenshotOptions):
            raise GaaraValidationError("Expected ScreenshotOptions")
        if options.show_cursor or options.quality is not None or options.scale != 1:
            _unsupported("screenshot cursor, quality or scaling")
        picture = self._picture(request_timeout, options.format)
        return ScreenshotResponse(picture.width, picture.height, base64.b64encode(picture.data).decode(), picture.format)


class _Window:
    def __init__(self, title):
        self.title = title

    @property
    def id(self):
        _unsupported("desktop window IDs")


class Display(_DesktopPart):
    def get_windows(self, request_timeout=None):
        _deadline(request_timeout)
        windows = [_Window(name) for name in _call(self._desktop.windows)["windows"]]
        return SimpleNamespace(count=len(windows), windows=windows)

    def get_info(self, request_timeout=None):
        picture = self._picture(request_timeout)
        display = SimpleNamespace(width=picture.width, height=picture.height, x=0, y=0)
        return SimpleNamespace(primary_display=display, displays=[display], display_count=1)


class ComputerUse(_DesktopPart):
    def __init__(self, sandbox):
        super().__init__(sandbox)
        self._started = sandbox._client._desktops
        self._id = sandbox.id
        self.prefix = "computer_use"
        self.mouse = Mouse(sandbox)
        self.keyboard = Keyboard(sandbox)
        self.screenshot = Screenshot(sandbox)
        self.display = Display(sandbox)
        self.recording = _Unavailable("computer_use.recording")
        self.accessibility = _Unavailable("computer_use.accessibility")

    def start(self, request_timeout=None):
        self._picture(request_timeout)
        self._started.add(self._id)
        return SimpleNamespace(message="Desktop is ready")


    def stop(self, request_timeout=None):
        _deadline(request_timeout)
        message = "The desktop stays available at no extra charge. Normal sandbox rates still apply."
        warnings.warn(message, stacklevel=2)
        return SimpleNamespace(message=message)

    def get_status(self, request_timeout=None):
        _deadline(request_timeout)
        if self._id not in self._started:
            _unsupported("checking desktop status before start() in this client")
        self._picture(request_timeout)
        return SimpleNamespace(status="active")


class AsyncComputerUse(_Async):
    def __init__(self, sync):
        super().__init__(sync)
        for name in ("mouse", "keyboard", "screenshot", "display"):
            setattr(self, name, _Async(getattr(sync, name)))


async def _created(operation):
    try:
        return AsyncSandbox(await asyncio.wrap_future(operation))
    except asyncio.CancelledError:
        if not operation.cancel():
            # If already finished, add_done_callback would block the event loop.
            if operation.done():
                _CONTROL.submit(_cleanup_cancelled_create, operation)
            else:
                operation.add_done_callback(_cleanup_cancelled_create)
        raise

class AsyncSandbox(_Async):
    def __init__(self, sandbox):
        super().__init__(sandbox)
        self.process = AsyncProcess(sandbox.process)
        self.fs = AsyncFileSystem(sandbox.fs)
        self.git = _Async(sandbox.git)
        self.computer_use = AsyncComputerUse(sandbox.computer_use)

    async def fork(self, name=None, timeout=60):
        return await _created(_submit(_CONTROL, self._sync.fork, name, timeout))


class AsyncClient(_Async):
    def __init__(self, config=None):
        super().__init__(Client(config))

    @property
    def snapshot(self):
        return _Async(self._sync.snapshot)

    @property
    def v0(self):
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        await self.close()

    async def create(self, params=None, *, timeout=60, on_snapshot_create_logs=None):
        operation = _submit(_CONTROL, self._sync.create, params, timeout=timeout,
                            on_snapshot_create_logs=on_snapshot_create_logs)
        return await _created(operation)

    async def get(self, sandbox_id_or_name, request_timeout=None):
        operation = _submit(_CONTROL, self._sync.get, sandbox_id_or_name, request_timeout)
        return AsyncSandbox(await asyncio.wrap_future(operation))

    async def list(self, query=None, request_timeout=None, *args, **kwargs):
        rows = await _offload(list, self._sync.list(query, request_timeout, *args, **kwargs))
        for row in rows:
            yield AsyncSandbox(row)

    async def start(self, sandbox, timeout=60):
        await sandbox.start(timeout)

    async def stop(self, sandbox, timeout=60):
        await sandbox.stop(timeout)

    async def delete(self, sandbox, timeout=60, wait=False):
        await sandbox.delete(timeout, wait)
