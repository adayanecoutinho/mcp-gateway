"""Process logs on stderr without content (ADR 003).

The SDK, the HTTP client and the ASGI server put parts of a message in what
they log: a piece of a response body, a redirect address, a header value. Their
texts are often built before they reach `logging`, so no filter can tell the
fixed part from the content. This module therefore never prints a text, an
argument or an exception message that it did not write. It prints where the
line came from, the types of the exceptions with the code locations they went
through, and the backend and request id of the call in progress.

The audit log and the auth events have their own handlers and are not affected.
"""

from __future__ import annotations

import errno
import logging
import sys
import threading
import traceback
import warnings
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime
from pathlib import Path
from typing import TextIO

LOGGER_NAME = "mcp_gateway"
MAX_FRAMES = 30
MAX_ERRORS = 10
MAX_GROUP_MEMBERS = 1000

UNCLASSIFIED = "an error that could not be classified"

_logger = logging.getLogger(LOGGER_NAME)
_call: ContextVar[tuple[str, str] | None] = ContextVar("mcp_gateway_backend_call", default=None)
_quiet: ContextVar[bool] = ContextVar("mcp_gateway_quiet", default=False)


@contextmanager
def backend_call(backend: str, request_id: str) -> Iterator[None]:
    """Lines logged inside, also by the SDK's tasks, name this backend and request."""
    token = _call.set((backend, request_id))
    try:
        yield
    finally:
        _call.reset(token)


@contextmanager
def quiet() -> Iterator[None]:
    """Lines about a backend are dropped inside, also the SDK's, and only for this task and its children."""
    token = _quiet.set(True)
    try:
        yield
    finally:
        _quiet.reset(token)


def type_name(exc: BaseException) -> str:
    """The exception's class, and the errno name of a system error. Never its text."""
    cls = type(exc)
    name = cls.__qualname__ if cls.__module__ == "builtins" else f"{cls.__module__}.{cls.__qualname__}"
    code = errno.errorcode.get(exc.errno) if isinstance(exc, OSError) and isinstance(exc.errno, int) else None
    return f"{name}[{code}]" if code else name


def _members(exc: BaseException) -> tuple[list[BaseException], bool]:
    """`exc` and, for a group, all that it holds at any depth; and whether the search was cut."""
    members, waiting = [], [exc]
    while waiting and len(members) < MAX_GROUP_MEMBERS:
        current = waiting.pop()
        members.append(current)
        if isinstance(current, BaseExceptionGroup):
            waiting.extend(reversed(current.exceptions))
    return members, bool(waiting)


def error_types(exc: BaseException) -> str:
    """The types behind `exc`; an exception group hides them, so it is opened."""
    members, cut = _members(exc)
    leaves = [member for member in members if not isinstance(member, BaseExceptionGroup)]
    names = list(dict.fromkeys(type_name(leaf) for leaf in leaves or [exc]))
    return ",".join([*names, "...cut"] if cut else names)


def only_code(exc: BaseException, kind: type[BaseException]) -> int | None:
    """The numeric `code` of `exc`, or of its group, when every error in it is a `kind` with that code."""
    members, cut = _members(exc)
    leaves = [member for member in members if not isinstance(member, BaseExceptionGroup)]
    codes = {leaf.code if isinstance(leaf, kind) else None for leaf in leaves}
    code = codes.pop() if len(codes) == 1 and not cut else None
    return code if isinstance(code, int) else None


def raised_by_gateway(exc: BaseException) -> bool:
    """Whether the gateway's own code raised `exc`, directly or in a standard library call.

    For a group, it is enough that the gateway raised the group or one of its members.

    A failure of the backend is raised by the SDK or the HTTP client instead, or
    by the gateway with an exception class of its own.
    """
    for member in _members(exc)[0]:
        if type(member).__module__.partition(".")[0] == __package__:
            continue
        modules = [str(frame.f_globals.get("__name__")).partition(".")[0]
                   for frame, _ in traceback.walk_tb(member.__traceback__)]
        origin = next((name for name in reversed(modules) if name not in sys.stdlib_module_names), None)
        if origin == __package__:
            return True
    return False


def place(exc: BaseException) -> str:
    """The last step in the gateway's own code that `exc` went through, as module.function:line."""
    for member in reversed(_members(exc)[0]):
        steps = [f"{module}.{frame.f_code.co_name}:{line}" for frame, line in traceback.walk_tb(member.__traceback__)
                 if (module := str(frame.f_globals.get("__name__"))).partition(".")[0] == __package__]
        if steps:
            return steps[-1]
    return "unknown"


def cause(exc: BaseException) -> str:
    """The types of an error of the gateway and its place. It never fails, because it runs while an error is handled."""
    try:
        return f"{error_types(exc)} at {place(exc)}"
    except Exception:  # noqa: BLE001 - the state of a backend must not depend on this text
        return UNCLASSIFIED


def _describe(exc: BaseException) -> Iterator[str]:
    """Each error behind `exc` with its code locations, without recursion and up to a limit."""
    waiting, seen = [("error", exc)], set()
    while waiting:
        label, current = waiting.pop()
        if id(current) in seen:
            continue
        if len(seen) == MAX_ERRORS:
            yield f"  ... cut: only the first {MAX_ERRORS} errors are shown"
            return
        seen.add(id(current))
        yield f"  {label} {type_name(current)}"
        frames = [(frame.f_globals.get("__name__", "?"), frame.f_code.co_name, line)
                  for frame, line in traceback.walk_tb(current.__traceback__)]
        if len(frames) > MAX_FRAMES:
            yield f"    ... {len(frames) - MAX_FRAMES} earlier calls"
        for module, function, line in frames[-MAX_FRAMES:]:
            yield f"    at {module}.{function}:{line}"
        # The last one added is shown first: the members of a group, then the cause.
        if current.__cause__ is not None:
            waiting.append(("caused by", current.__cause__))
        elif current.__context__ is not None and not current.__suppress_context__:
            waiting.append(("while handling", current.__context__))
        if isinstance(current, BaseExceptionGroup):
            waiting.extend(("contains", inner) for inner in reversed(current.exceptions))


class ContentFreeFormatter(logging.Formatter):
    """'<UTC time> <LEVEL> <logger> <module.function:line> [backend= request=] [status=] [error=]'.

    A line of this module has a fixed text in place of the code location.

    `record.msg` and `record.args` are not printed. The one exception is
    `fixed_text`, which only this module sets.
    """

    def format(self, record: logging.LogRecord) -> str:
        stamp = datetime.fromtimestamp(record.created, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        parts = [stamp, record.levelname, record.name]
        text = getattr(record, "fixed_text", None)
        parts.append(text or f"{record.module}.{record.funcName}:{record.lineno}")
        call = getattr(record, "backend_call", None) or _call.get()
        if call:
            parts.append(f"backend={call[0]} request={call[1]}")
        status = getattr(record, "status", None)
        if isinstance(status, int):
            parts.append(f"status={status}")
        errors = [record.msg, *(record.args if isinstance(record.args, tuple) else ())]
        types = [error_types(value) for value in errors if isinstance(value, BaseException)]
        exc = record.exc_info[1] if isinstance(record.exc_info, tuple) else None
        if exc is None and not types and record.levelno >= logging.ERROR:
            # Some libraries put the traceback in the text while they handle the error.
            exc = sys.exception()
        if exc is not None:
            types.append(error_types(exc))
        failure = getattr(record, "failure", None)
        if failure is not None:
            types.append(error_types(failure))
        if types:
            parts.append(f"error={','.join(dict.fromkeys(types))}")
        lines = [" ".join(parts)]
        if exc is not None:
            lines.extend(_describe(exc))
        return "\n".join(lines)


class _StderrHandler(logging.StreamHandler):
    """A line that cannot be built or written is lost, and the caller goes on."""

    def emit(self, record: logging.LogRecord) -> None:
        # An error outside any backend call, such as one in a finalizer, is never dropped.
        if _quiet.get() and not (record.name == LOGGER_NAME and getattr(record, "backend_call", None) is None):
            return
        try:
            super().emit(record)
        except RecursionError:  # the one error that logging gives back to the caller
            self.handleError(record)

    def handleError(self, record: logging.LogRecord) -> None:  # noqa: N802 - the name logging calls
        """The default prints the record's message and arguments; this prints neither."""
        _line_lost(self.stream)


def _line_lost(stream: TextIO) -> None:
    try:
        stream.write("mcp-gateway: a log line could not be written\n")
    except Exception:  # noqa: BLE001, S110 - stderr is gone, so nothing can be reported
        pass


def attempt(report: Callable[..., None], *args: object, **kwargs: object) -> None:
    """Call one of the functions below. An error in it loses the line and changes nothing for the caller."""
    try:
        report(*args, **kwargs)
    except Exception:  # noqa: BLE001 - the answer and the checks go on without the line
        _line_lost(sys.stderr)


def _log(level: int, text: str, *, exc: BaseException | None = None, **extra: object) -> None:
    _logger.log(level, text, exc_info=exc, extra={"fixed_text": text, **extra})


def backend_failed(backend: str, request_id: str, exc: BaseException, status: int | None = None) -> None:
    """One line for a failed backend call: backend, request, HTTP status if it answered, type of error."""
    _log(logging.WARNING, "backend call failed", backend_call=(backend, request_id), status=status, failure=exc)


def check_failed(backend: str, request_id: str, reason: str) -> None:
    """The first failed check of an active backend that did answer. `reason` follows the rule of `backend_state`."""
    _log(logging.WARNING, f"backend check failed: {reason}", backend_call=(backend, request_id))


def backend_state(backend: str, request_id: str, state: str, reason: str | None, status: int | None = None) -> None:
    """One line when a backend changes state, or when the reason changes.

    `reason` is a text of the gateway: it may name types, code and configured names, never what a backend sent.
    """
    text = f"backend is {state}" + (f": {reason}" if reason else "")
    _log(logging.WARNING, text, backend_call=(backend, request_id), status=status)


def unexpected_error(exc: BaseException | None, *, backend: str | None = None,
                     request_id: str | None = None) -> None:
    """An error the gateway did not foresee: its types and the code it went through."""
    call = (backend, request_id) if backend and request_id else None
    _log(logging.ERROR, "unexpected gateway error", exc=exc, backend_call=call)


def _show_warning(message, category, filename, lineno, file=None, line=None) -> None:
    # A warning's text can hold a value, such as the ones pydantic writes.
    _log(logging.WARNING, f"python warning {category.__name__} at {Path(filename).name}:{lineno}")


def configure() -> None:
    """Make stderr content-free for the whole process. Called once, before anything else runs."""
    root = logging.getLogger()
    if not any(isinstance(handler, _StderrHandler) for handler in root.handlers):
        handler = _StderrHandler(sys.stderr)
        handler.setFormatter(ContentFreeFormatter())
        root.addHandler(handler)
    root.setLevel(logging.WARNING)
    warnings.showwarning = _show_warning
    # Python prints the exception text on these three paths, outside `logging`.
    sys.excepthook = lambda _type, exc, _tb: unexpected_error(exc)
    sys.unraisablehook = lambda args: unexpected_error(args.exc_value)
    threading.excepthook = lambda args: unexpected_error(args.exc_value)
