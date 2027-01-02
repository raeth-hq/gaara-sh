"""Named file snapshots and sandbox copies."""
from __future__ import annotations

import re
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime

from . import _create_options as creation, mode as pause
from .client import _WAKING, GaaraError, _invalid, _route, _unexpected


def _text(value):
    return isinstance(value, str) and bool(value.strip()) and value.isprintable()


def _identifier(value):
    return _text(value) and value not in (".", "..") and "/" not in value and "\\" not in value


def _count(value):
    return type(value) is int and 0 <= value < 2**53


def _path(reference):
    if not _identifier(reference):
        raise _invalid("Supply a snapshot name or ID.")
    return _route(reference)


def _name(value):
    if not _identifier(value) or not re.fullmatch(r"[\w .-]{1,40}", value, re.ASCII) or not _identifier(value.strip()):
        raise _invalid("Use 1 to 40 letters, numbers, spaces, dots, hyphens or underscores for the name.")
    return value.strip()


def _available(client, word, settings=None):
    try:
        config = client._request("GET", "/api/config", config="create", deadline=time.monotonic() + 5)
    except GaaraError:
        config = {}
    features = config.get("features")
    if not isinstance(features, list) or word not in features:
        message = ("Sandbox copies aren't available for this account." if word == "fork"
                   else "Snapshots aren't available for this account.")
        raise GaaraError("not_supported", message)
    for field in ("env", "labels"):
        if settings and field in settings:
            creation.require(config, field)
    if creation.timed(settings or {}) and "lifetime" not in features:
        raise GaaraError("not_supported", "This server doesn't support sandbox time limits. No sandbox was created.")
    creation.check_auto_stop(config, settings or {})
    return config


def _lost(snapshot, code="server_error"):
    message = ("The snapshot may exist. Check client.snapshots.list() before trying again." if snapshot else
               "The new sandbox may exist and cost money. Check client.list() before trying again.")
    return GaaraError(code, message)


def _request(client, method, path, body=None, *, deadline=None, lost=None):
    # Keep one key and one resolved source across every attempt.
    create = method == "POST"
    key = str(uuid.uuid4()) if create else None
    started = time.monotonic()
    if deadline is None:
        deadline = started + _WAKING
    cuts = 0
    while True:
        try:
            data = client._request(method, path, body, create_key=key, snapshots=not create, deadline=deadline)
            if create and not _identifier(data.get("id")):
                raise _unexpected()
            return data
        except GaaraError as error:
            if error.code == "snapshot_not_ready":
                deadline = min(deadline, started + 10)
                delay = error.retry_after if error.retry_after is not None else 0.5
                if error.retry_after_ms is not None:
                    delay = error.retry_after_ms / 1000
                delay = max(0.1, delay)
                if time.monotonic() + delay >= deadline:
                    raise
            else:
                if (not create or getattr(error, "retryable", None) is False
                        or error.code not in ("server_error", "server_unreachable", "timeout")):
                    raise
                # A silent try may still be working. The same key gets its result, until the time is over.
                silent = error.code == "timeout"
                cuts += not silent
                delay = 0.2 * (1 if silent else cuts)
                if cuts > 2 or time.monotonic() + delay >= deadline:
                    if lost:
                        raise GaaraError(error.code, lost) from None
                    raise _lost(path.endswith("/snapshots"), error.code) from None
            time.sleep(delay)


@dataclass(frozen=True)
class Snapshot:
    id: str
    name: str
    source_id: str
    source_name: str
    created_at: str
    size: str
    disk_gb: int
    bytes_used: int
    _collection: Snapshots = field(repr=False, compare=False)
    internet: bool | None = None

    def delete(self) -> None:
        self._collection.delete(self.id)


class Snapshots:
    def __init__(self, client):
        self._client = client

    def _parse(self, data):
        if (not isinstance(data, dict) or not _identifier(data.get("id")) or not _identifier(data.get("source_id"))
                or not all(_text(data.get(k)) for k in ("name", "source_name", "size"))
                or not _text(data.get("created_at"))
                or not all(_count(data.get(k)) for k in ("disk_gb", "bytes_used"))):
            raise _unexpected()
        try:
            datetime.fromisoformat(data["created_at"].replace("Z", "+00:00"))
        except ValueError:
            raise _unexpected() from None
        return Snapshot(data["id"], data["name"], data["source_id"], data["source_name"], data["created_at"],
                        data["size"], data["disk_gb"], data["bytes_used"], self,
                        internet=data["internet"] if isinstance(data.get("internet"), bool) else None)

    def _all(self):
        _available(self._client, "snapshot")
        data = self._client._request("GET", "", snapshots=True)
        if not isinstance(data.get("snapshots"), list):
            raise _unexpected()
        return data

    def list(self) -> list[Snapshot]:
        return [self._parse(row) for row in self._all()["snapshots"]]

    def _lookup(self, reference, deadline=None):
        data = _request(self._client, "GET", _path(reference), deadline=deadline)
        snapshot = self._parse(data)
        if reference not in (snapshot.id, snapshot.name):
            raise _unexpected()
        return snapshot

    def get(self, id_or_name: str) -> Snapshot:
        _path(id_or_name)
        _available(self._client, "snapshot")
        return self._lookup(id_or_name)

    def delete(self, id_or_name: str) -> None:
        path = _path(id_or_name)
        _available(self._client, "snapshot")
        receipt = _request(self._client, "DELETE", path)
        if receipt.get("ok") is not True:
            raise _unexpected()

    def usage(self) -> dict[str, int]:
        data = self._all()
        keys = ("max_snapshots", "used_bytes", "max_bytes")
        if not all(_count(data.get(k)) for k in keys):
            raise _unexpected()
        return dict(count=len(data["snapshots"]), **{k: data[k] for k in keys})

    def _take(self, source, name):
        if name is None:
            name = (source.name or "sandbox")[:28] + time.strftime("-%m%d-%H%M%S")
        name = _name(name)
        body = {"name": name}
        _available(self._client, "snapshot")
        data = _request(self._client, "POST", _route(source.id) + "/snapshots", body)
        try:
            snapshot = self._parse(data)
            if snapshot.source_id != source.id or snapshot.name != name:
                raise _unexpected()
            return snapshot
        except GaaraError:
            raise _lost(True) from None

    def _restore(self, reference, body, asked, settings, deadline):
        _path(reference)
        config = _available(self._client, "snapshot", settings)
        if asked:
            pause.available(self._client, asked, config)
        source = self._lookup(reference, deadline)
        options = dict(body, from_snapshot=source.id)
        data = _request(self._client, "POST", "", options, deadline=deadline)
        return self._finish(data, source.source_id, data.get("from_snapshot_id"), source.id, options, asked)

    def _fork(self, identifier, name, timeout, idle_timeout, internet, deadline, sign_in, auto_stop):
        settings = creation.settings(timeout, idle_timeout, internet, sign_in=sign_in)
        settings.update(creation.auto_stop(auto_stop))
        body = dict(settings)
        if name is not None:
            body["name"] = _name(name)
        _available(self._client, "fork", settings)
        data = _request(self._client, "POST", _route(identifier) + "/fork", body, deadline=deadline)

        # Check the POST and every readiness response against the original pair of IDs.
        def verify(info):
            creation.confirm(self._client, info, settings, fork=(data["id"], identifier))

        try:
            verify(data)
            return self._client._ready(data, time.monotonic() + 60, verify=verify)
        except GaaraError as error:
            creation.unusable(error, data)
            raise

    def _finish(self, data, original_id, reported, expected, settings, asked=None):
        # Never delete the original, even if a malformed success response sends it back.
        if data["id"] == original_id:
            raise _lost(False)
        try:
            if not _identifier(reported):
                raise GaaraError("server_error", f"Couldn't confirm the copy in sandbox {data['id']}. "
                                 "It was kept and may cost money. Check client.list() before trying again.")
            if reported != expected:
                deleted = False
                try:
                    receipt = self._client._request("DELETE", _route(data["id"]))
                    deleted = receipt.get("ok") is True or receipt.get("deleted") is True
                except GaaraError:
                    pass
                message = ("The new sandbox was deleted." if deleted else
                           "Deletion could not be confirmed. The sandbox may cost money. Check client.list() and call sandbox.delete().")
                raise GaaraError("server_error", "The server reported a different copy source. " + message)
            creation.confirm(self._client, data, settings)
            if "mode" in data:
                pause.verify(data, asked, data.get("name"))
            info = self._client._ready(data, time.monotonic() + 60, settings=settings)
            pause.verify(info, asked, data.get("name"))
            return info
        except GaaraError as error:
            creation.unusable(error, data)
            raise
