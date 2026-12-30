"""Which backends answer, and the catalog that follows from it (ADR 011).

Every backend is asked for its lists at start and again from time to time, one
loop for each. A good answer makes a new catalog, which replaces the old one in
a single assignment; a request keeps the catalog it began with.
"""

from __future__ import annotations

import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, nullcontext
from dataclasses import dataclass, replace
from typing import Any

import anyio
from starlette.requests import Request
from starlette.responses import JSONResponse

from . import safe_logging
from .backend import BackendClient, BackendError, BackendRedirect, BackendSnapshot, BackendTimeout
from .catalog import Catalog, CatalogError, State, build_catalog, check_snapshot
from .config import GatewayConfig

ACTIVE_SECONDS = 60.0  # between two checks of a backend that answered the last one
RETRY_SECONDS = 15.0  # after a check that failed
STALE_SECONDS = 150.0  # with no finished check for this long, a loop is taken as stuck

UNDECLARED = "it offers resources with a URI scheme that is not in its 'resource_schemes'; they are left out"


@dataclass(frozen=True)
class Record:
    """What the last checks of one backend say."""

    state: State = State.UNSEEN
    snapshot: BackendSnapshot | None = None
    failures: int = 0  # in a row
    misfits: int = 0  # in a row, of the kind that only a change of configuration ends
    undeclared: bool = False
    reason: str | None = None
    status: int | None = None

    def passed(self, snapshot: BackendSnapshot, undeclared: bool) -> Record:
        return Record(State.ACTIVE, snapshot, undeclared=undeclared, reason=UNDECLARED if undeclared else None)

    def failed(self, reason: str, *, misfit: bool, status: int | None = None) -> Record:
        failures, misfits = self.failures + 1, self.misfits + 1 if misfit else 0
        state = self.state
        if state is State.UNSEEN and misfit or misfits >= 2:
            state = State.ISOLATED
        elif state is State.ACTIVE and failures >= 2:
            state = State.DOWN
        snapshot = None if state is State.ISOLATED else self.snapshot
        return replace(self, state=state, snapshot=snapshot, failures=failures, misfits=misfits, reason=reason,
                       status=status)

    @property
    def line(self) -> tuple[State, str | None, int | None]:
        """What the log says about the backend. One failure of an active backend does not change it."""
        if self.state is State.ACTIVE:
            return self.state, UNDECLARED if self.undeclared else None, None
        return self.state, self.reason, self.status


def explain(error: BackendError) -> tuple[str, bool]:
    """The reason to log, without anything a backend sent, and whether the configuration must change."""
    if isinstance(error, BackendRedirect):
        reason = "its configured URL answers with a redirect. Configure the URL that answers directly"
        return (f"{reason}. Also, the error is in the gateway: {error.cause}" if error.by_gateway else reason), True
    if error.by_gateway:
        return f"the error is in the gateway: {error.cause}", False
    if isinstance(error, BackendTimeout):
        return "it did not answer in time", False
    if error.status in (401, 403):
        return "it refused the gateway's key or scopes", True
    return f"the check failed with {error.cause or type(error).__name__}", False


class Services:
    def __init__(self, config: GatewayConfig, backends: dict[str, BackendClient]) -> None:
        self.config = config
        self.backends = backends
        self.catalog = Catalog()
        self._records = {name: Record() for name in backends}
        self._logged = dict.fromkeys(backends, Record(State.ACTIVE).line)  # a healthy start logs nothing
        self._checked: dict[str, float] = {}
        self._unexpected: dict[str, str] = {}  # the last unforeseen error of each loop, already logged

    async def start(self) -> None:
        """Ask every backend at the same time, then build the first catalog."""
        records: dict[str, tuple[Record, str]] = {}

        async def ask(name: str) -> None:
            records[name] = await self._check(name)

        async with anyio.create_task_group() as tasks:
            for name in self.backends:
                tasks.start_soon(ask, name)
        self._replace(records)

    @asynccontextmanager
    async def lifespan(self, _server: Any) -> AsyncIterator[dict[str, Any]]:
        """The loops live as long as the HTTP application."""
        async with anyio.create_task_group() as tasks:
            for name in self.backends:
                tasks.start_soon(self._watch, name)
            try:
                yield {}
            finally:
                tasks.cancel_scope.cancel()

    async def health(self, _: Request) -> JSONResponse:
        """The last known state. It asks no backend and names none."""
        now = time.monotonic()
        affected = sum(record.state is not State.ACTIVE or record.undeclared
                       or now - self._checked.get(name, float("-inf")) > STALE_SECONDS
                       for name, record in self._records.items())
        return JSONResponse({"status": "degraded" if affected else "ok", "affected": affected},
                            status_code=503 if affected else 200)

    async def _watch(self, name: str) -> None:
        while True:
            await anyio.sleep(RETRY_SECONDS if self._records[name].failures else ACTIVE_SECONDS)
            try:
                self._replace({name: await self._check(name)})
                self._unexpected.pop(name, None)
            except Exception as exc:  # noqa: BLE001 - an error that left this loop would stop /mcp for good
                # The old catalog stays. With no finished check, the health answer changes in time.
                where = f"{safe_logging.error_types(exc)} at {safe_logging.place(exc)}"
                if self._unexpected.get(name) != where:
                    self._unexpected[name] = where
                    safe_logging.unexpected_error(exc)

    async def _check(self, name: str) -> tuple[Record, str]:
        """One complete discovery. After a failure, the next ones are quiet: `_replace` logs what changes."""
        record, request_id = self._records[name], uuid.uuid4().hex
        try:
            with safe_logging.quiet() if record.failures else nullcontext():
                snapshot = await self.backends[name].discover(request_id)
            return record.passed(snapshot, check_snapshot(self.config, name, snapshot)), request_id
        except BackendError as exc:
            reason, misfit = explain(exc)
            return record.failed(reason, misfit=misfit, status=exc.status), request_id
        except CatalogError as exc:
            return record.failed(exc.public, misfit=True), request_id

    def _replace(self, checked: dict[str, tuple[Record, str]]) -> None:
        """Everything changes together: nothing here waits, so no request runs in between."""
        records = {**self._records, **{name: record for name, (record, _) in checked.items()}}
        catalog = build_catalog(self.config, {name: r.snapshot for name, r in records.items() if r.snapshot},
                                {name: r.state for name, r in records.items()})
        self._records, self.catalog = records, catalog
        for name, (record, request_id) in checked.items():
            self._checked[name] = time.monotonic()
            if record.line != self._logged[name]:
                self._logged[name] = record.line
                state, reason, status = record.line
                safe_logging.backend_state(name, request_id, state.value, reason, status)
