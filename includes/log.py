"""Logging and reporting for self-contained command-line tools.

Mirrors the semantics of bash-includes' log.sh, so a Python tool's output reads
the same as the shell tools it sits beside: timestamped status lines to stderr,
colour only when the stream is a tty, NO_COLOR and TERM=dumb honoured.

Anything whose output *is* the answer goes to stdout via `emit()` with no
decoration, so it stays greppable and pipeable. Everything else is progress and
goes to stderr.

Verbosity is one integer, set once with `set_verbosity()`:

    ERROR (-1)  errors only
    WARN  (0)   + warnings
    INFO  (1)   + info, success and section headings  (the default)
    DEBUG (2)   + debug

`add_verbosity_args()` puts the fleet's `-v` / `-q` options on an argparse
parser and `apply_verbosity()` sets the tier from the parsed result: `-v` is
DEBUG, `-q` WARN, `-qq` ERROR, neither INFO. A tool with a repeatable `-v` flag
that should be quiet by default can instead pass the count straight to
`set_verbosity()`: 0, 1, 2.

Every status message has control characters stripped before it is printed (see
`_sanitize`). Redacting secrets is the caller's job: this module prints what it
is given.

A status line never changes what the tool does. When stderr cannot take it --
the reader of the pipe has gone, the stream is closed, or the process was
started without one -- the line is dropped and the caller carries on, so a
cleanup path that reports its progress still runs to its end. `emit()` is the
opposite on purpose: a tool whose output cannot be written has failed, and the
error is raised.
"""

from __future__ import annotations

import argparse
import datetime
import os
import sys
from typing import NoReturn, TextIO

_RED = "\033[0;31m"
_GRN = "\033[0;32m"
_YEL = "\033[0;33m"
_MAG = "\033[0;35m"
_CYN = "\033[0;36m"
_RST = "\033[0m"

ERROR = -1
WARN = 0
INFO = 1
DEBUG = 2

_verbosity = INFO

# Strip C0 control bytes (0x00-0x1F) except tab, DEL, the C1 controls (0x80-0x9F)
# and the Unicode line-breaking and bidirectional-control characters
# from every status *message* before printing. Messages are routinely built from
# input the tool does not control -- a field from a network service, an SSID off
# the air, a filename. Without this, an embedded ESC could inject terminal escape
# sequences, and a newline could spoof a log line on the operator's terminal. The
# tool's own colour codes are added
# AFTER sanitization (they wrap the sanitized message), so they are unaffected.
# emit() is intentionally exempt -- it is the byte-exact stdout data channel.
_CONTROL_STRIP = {c: None for c in range(0x20) if c != 0x09}
_CONTROL_STRIP.update(dict.fromkeys(range(0x7F, 0xA0)))  # DEL and the C1 controls
# Not control bytes, but they do the same damage on a terminal that honours
# them: the line and paragraph separators break a line, and the bidirectional
# embeddings, overrides and isolates reorder the text that follows.
_CONTROL_STRIP.update(dict.fromkeys((0x2028, 0x2029)))
_CONTROL_STRIP.update(dict.fromkeys(range(0x202A, 0x202F)))
_CONTROL_STRIP.update(dict.fromkeys(range(0x2066, 0x206A)))


def _sanitize(message: str) -> str:
    return message.translate(_CONTROL_STRIP)


def set_verbosity(level: int) -> None:
    """Set the stderr verbosity: ERROR, WARN, INFO or DEBUG (or a -v count)."""
    global _verbosity
    _verbosity = level


def add_verbosity_args(parser: argparse.ArgumentParser) -> None:
    """Add the fleet's verbosity options to *parser*: `-v/--verbose`, `-q/--quiet`.

    The two are mutually exclusive, so `-v -q` is a usage error. `-q` counts:
    one is warnings only, two or more errors only. Read the result with
    `apply_verbosity()` (or `verbosity_from_args()`) once the parser has run.
    """
    group = parser.add_mutually_exclusive_group()
    group.add_argument("-v", "--verbose", action="store_true", help="debug detail on stderr")
    group.add_argument(
        "-q", "--quiet", action="count", default=0, help="warnings only; -qq errors only"
    )


def verbosity_from_args(args: argparse.Namespace) -> int:
    """The tier the options from `add_verbosity_args()` selected.

    DEBUG for `-v`, ERROR for `-qq` or more, WARN for `-q`, INFO for neither.
    """
    if args.verbose:
        return DEBUG
    if args.quiet >= 2:
        return ERROR
    if args.quiet == 1:
        return WARN
    return INFO


def apply_verbosity(args: argparse.Namespace) -> int:
    """`set_verbosity()` from the parsed options; returns the tier it set."""
    level = verbosity_from_args(args)
    set_verbosity(level)
    return level


def use_colour(stream: TextIO) -> bool:
    """Whether escape sequences are safe to write to *stream*.

    Public so a tool that colours its own stdout report makes the same decision
    as the status lines do: no colour under NO_COLOR or TERM=dumb, or when the
    stream is not a terminal.
    """
    if os.environ.get("NO_COLOR") is not None:
        return False
    # TERM=dumb means the terminal cannot render escape sequences, so a tty
    # check alone is not enough -- `TERM=dumb` is how you ask a program to stop
    # colourising without unsetting NO_COLOR semantics elsewhere.
    if os.environ.get("TERM", "") == "dumb":
        return False
    return stream.isatty()


def _stamp() -> str:
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _status(stream: TextIO | None, text: str, coloured: str | None = None) -> None:
    """Write one status line to *stream*, or drop it if the stream cannot take it.

    *coloured* is the same line with escape sequences, used when the stream is
    a terminal. A missing stream (Python sets sys.stderr to None when file
    descriptor 2 is closed at startup, and print(file=None) would then write
    to stdout, the data channel), a closed one (ValueError) and a failed write
    (OSError: the reader of the pipe has gone, the terminal has been closed)
    all end the same way: nothing is written and nothing is raised.
    """
    if stream is None:
        return
    try:
        line = coloured if coloured is not None and use_colour(stream) else text
        print(line, file=stream, flush=True)
    except ValueError:
        return
    except OSError:
        _abandon(stream)


def _abandon(stream: TextIO) -> None:
    """Point the file descriptor of a stream that can no longer be written at /dev/null.

    The line that failed is still in the stream's buffer, and every later
    flush would fail on it again. The interpreter's own flush at exit is one of
    them, and a failure there replaces the tool's exit status with 120. With the
    descriptor on /dev/null the buffer drains, later lines go the same way, and
    the tool exits with the status it chose. Only this one descriptor changes:
    a stdout that shares the dead pipe (`2>&1`) is left alone, so `emit()`
    still fails. A stream with no descriptor of its own is left as it is.
    """
    try:
        fd = stream.fileno()
        devnull = os.open(os.devnull, os.O_WRONLY)
    except (OSError, ValueError):
        return
    try:
        os.dup2(devnull, fd)
    except OSError:
        pass
    finally:
        os.close(devnull)


def _log(colour: str, label: str, stream: TextIO | None, message: str, min_level: int) -> None:
    if stream is sys.stderr and _verbosity < min_level:
        return
    stamp, text = _stamp(), _sanitize(message)
    _status(stream, f"{stamp} [{label}] {text}", f"{stamp} {colour}[{label}]{_RST} {text}")


def info(message: str) -> None:
    _log(_CYN, "INFO", sys.stderr, message, INFO)


def success(message: str) -> None:
    _log(_GRN, "SUCCESS", sys.stderr, message, INFO)


def debug(message: str) -> None:
    _log(_MAG, "DEBUG", sys.stderr, message, DEBUG)


def warn(message: str) -> None:
    _log(_YEL, "WARN", sys.stderr, message, WARN)


def error(message: str) -> None:
    _log(_RED, "ERROR", sys.stderr, message, ERROR)


def section(title: str) -> None:
    if _verbosity < INFO:
        return
    safe = _sanitize(title)
    _status(sys.stderr, f"\n{'=' * 68}\n  {safe}\n{'=' * 68}")


def die(message: str) -> NoReturn:
    """Fatal error. The message should say what to do next, not just what broke."""
    error(message)
    raise SystemExit(1)


def emit(text: str = "") -> None:
    """Report output. Plain stdout, no decoration -- this is the data channel."""
    print(text, file=sys.stdout)
