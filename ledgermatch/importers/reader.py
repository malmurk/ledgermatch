"""Reads a file from a stranger in a process of its own.

A file can be built to take minutes or gigabytes. The process has a limit on both, so the worst
such a file can do is to be refused. File and answer go through pipes, nothing is written to disk.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

from ledgermatch.domain.errors import ImportRefused, LedgermatchError
from ledgermatch.domain.money import Money
from ledgermatch.domain.statement import Statement, StatementLine
from ledgermatch.importers.invoices import NewInvoice, read_invoices

_DAMAGED = "The file is damaged or not what its name says, so it cannot be read"


@dataclass(frozen=True, slots=True)
class Limits:
    max_rows: int
    seconds: int
    memory_mb: int


@dataclass(frozen=True, slots=True)
class Content:
    """A file after reading: either statements or invoices."""

    statements: tuple[Statement, ...] = ()
    invoices: tuple[NewInvoice, ...] = ()


def read_file(kind: str, filename: str, data: bytes, limits: Limits, **options: Any) -> Content:
    """Read "statement" or "invoices" in a new process. Refuses the file if that goes wrong.

    A CSV statement needs `profile` and `currency`, and may have `opening` and `closing`.
    """
    job = {"kind": kind, "filename": filename, "limits": asdict(limits), **options}
    package = Path(__file__).parent.parent.parent
    # The process gets nothing from our environment that it has no use for, such as passwords.
    wanted = ("PATH", "SYSTEMROOT", "LD_LIBRARY_PATH")
    environment = {name: os.environ[name] for name in wanted if name in os.environ}
    try:
        done = subprocess.run(
            [sys.executable, "-s", "-P", "-m", "ledgermatch.importers.reader"],
            input=json.dumps(job).encode() + b"\n" + data,
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            timeout=limits.seconds, check=False,
            env={**environment, "PYTHONPATH": str(package), "PYTHONUTF8": "1"},
        )  # fmt: skip
    except subprocess.TimeoutExpired:  # the process is stopped by now
        raise ImportRefused(
            f"Reading this file took more than {limits.seconds} seconds, so it was stopped"
        ) from None
    if done.returncode != 0:
        raise ImportRefused("This file needs too much time or memory to read, so it was stopped")
    answer = json.loads(done.stdout)
    if "refused" in answer:
        raise ImportRefused(answer["refused"])
    return Content(
        tuple(_to_statement(s) for s in answer["statements"]),
        tuple(_to_invoice(i) for i in answer["invoices"]),
    )


def _to_money(pair: list[str]) -> Money:
    return Money(Decimal(pair[0]), pair[1])


def _to_statement(raw: Mapping[str, Any]) -> Statement:
    lines = (
        StatementLine(date.fromisoformat(x[0]), _to_money(x[1]), x[2], x[3], x[4])
        for x in raw["lines"]
    )
    first, last = date.fromisoformat(raw["first_day"]), date.fromisoformat(raw["last_day"])
    opening, closing = _to_money(raw["opening"]), _to_money(raw["closing"])
    return Statement(raw["account"], first, last, opening, closing, tuple(lines))


def _to_invoice(raw: list[Any]) -> NewInvoice:
    return NewInvoice(raw[0], raw[1], date.fromisoformat(raw[2]), _to_money(raw[3]), raw[4])


# The other side: what the new process does


def main() -> None:
    job = json.loads(sys.stdin.buffer.readline())
    limits = Limits(**job["limits"])
    limit_this_process(limits)
    try:
        answer = _read(job, sys.stdin.buffer.read(), limits.max_rows)
    except LedgermatchError as error:
        answer = {"refused": str(error)}
    except MemoryError:
        raise SystemExit(1) from None
    except Exception:  # noqa: BLE001  (whatever a damaged file does to the libraries)
        answer = {"refused": _DAMAGED}
    sys.stdout.write(json.dumps(answer))


def _read(job: Mapping[str, Any], data: bytes, max_rows: int) -> dict[str, Any]:
    if job["kind"] == "invoices":
        rows = read_invoices(data, job["filename"], max_rows=max_rows)
        listed = [
            (i.number, i.customer, i.issued_on.isoformat(), _from_money(i.amount), i.payout_batch)
            for i in rows
        ]
        return {"statements": [], "invoices": listed}
    if job["filename"].lower().endswith(".xml"):
        from ledgermatch.importers.camt053 import read_camt053

        statements = read_camt053(data, max_rows=max_rows)
    else:
        from ledgermatch.importers.csv_statement import ColumnProfile, read_csv_statement

        opening, closing = job.get("opening"), job.get("closing")
        statements = [
            read_csv_statement(
                data, ColumnProfile(**job["profile"]), job["currency"], max_rows=max_rows,
                opening=Decimal(opening) if opening else None,
                closing=Decimal(closing) if closing else None,
            )
        ]  # fmt: skip
    return {"statements": [_from_statement(s) for s in statements], "invoices": []}


def _from_money(amount: Money) -> tuple[str, str]:
    return str(amount.amount), amount.currency


def _from_statement(s: Statement) -> dict[str, Any]:
    return {
        "account": s.account,
        "first_day": s.first_day.isoformat(),
        "last_day": s.last_day.isoformat(),
        "opening": _from_money(s.opening),
        "closing": _from_money(s.closing),
        "lines": [
            (x.booked_on.isoformat(), _from_money(x.amount), x.payer, x.text, x.bank_id)
            for x in s.lines
        ],
    }


def limit_this_process(limits: Limits) -> None:
    """The operating system enforces both limits, whatever the libraries do."""
    memory = limits.memory_mb * 1_000_000
    if sys.platform == "win32":
        _limit_on_windows(memory, limits.seconds)
    else:
        import resource

        resource.setrlimit(resource.RLIMIT_AS, (memory, memory))
        resource.setrlimit(resource.RLIMIT_CPU, (limits.seconds, limits.seconds))
        resource.setrlimit(resource.RLIMIT_FSIZE, (0, 0))  # it has no reason to write a file


def _limit_on_windows(memory: int, seconds: int) -> None:
    """A job object holds the limits. This process puts itself into one."""
    if sys.platform != "win32":
        return
    import ctypes
    from ctypes import wintypes

    class Basic(ctypes.Structure):
        _fields_ = (
            ("process_time", ctypes.c_int64), ("job_time", ctypes.c_int64),
            ("flags", wintypes.DWORD), ("least", ctypes.c_size_t), ("most", ctypes.c_size_t),
            ("processes", wintypes.DWORD), ("affinity", ctypes.c_size_t),
            ("priority", wintypes.DWORD), ("scheduling", wintypes.DWORD),
        )  # fmt: skip

    class Extended(ctypes.Structure):
        _fields_ = (
            ("basic", Basic), ("io", ctypes.c_uint64 * 6), ("process_memory", ctypes.c_size_t),
            ("job_memory", ctypes.c_size_t), ("peak_process", ctypes.c_size_t),
            ("peak_job", ctypes.c_size_t),
        )  # fmt: skip

    process_time, process_memory, extended_limits = 0x2, 0x100, 9
    wanted = Extended()
    wanted.basic.flags = process_time | process_memory
    wanted.basic.process_time = seconds * 10_000_000  # in steps of 100 nanoseconds
    wanted.process_memory = memory
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateJobObjectW.restype = kernel.GetCurrentProcess.restype = wintypes.HANDLE
    kernel.SetInformationJobObject.argtypes = (
        wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD,
    )  # fmt: skip
    kernel.AssignProcessToJobObject.argtypes = (wintypes.HANDLE, wintypes.HANDLE)
    job = kernel.CreateJobObjectW(None, None)
    size = ctypes.sizeof(wanted)
    if not (
        kernel.SetInformationJobObject(job, extended_limits, ctypes.byref(wanted), size)
        and kernel.AssignProcessToJobObject(job, kernel.GetCurrentProcess())
    ):
        raise OSError(ctypes.get_last_error(), "This process could not limit itself")


if __name__ == "__main__":
    main()
