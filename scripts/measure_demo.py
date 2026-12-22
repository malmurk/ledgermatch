"""Lets many visitors use the demo at once and measures pages, memory and disk.

    python scripts/measure_demo.py                40 visitors, writes docs/DEMO-LOAD.txt
    python scripts/measure_demo.py 40 --only-show the same without writing the file

Every visitor comes from an address of their own, as behind a proxy, and does what a curious
person does: looks at the lists, imports the sample files, runs the matching, decides as two
people, downloads a report. The server is a program of its own, stopped at the end.
"""

from __future__ import annotations

import os
import re
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path

import httpx

ROOT = Path(__file__).parent.parent
PORT = 4365
BASE = f"http://127.0.0.1:{PORT}"
PAUSE = 0.5  # seconds between two clicks; a person takes longer


class Visitor:
    def __init__(self, number: int, times: dict[str, list[float]], wrong: list[str]) -> None:
        forwarded = {"X-Forwarded-For": f"198.51.100.{number}", "Origin": BASE}
        self.http = httpx.Client(base_url=BASE, headers=forwarded, timeout=120)
        self.times, self.wrong, self.secret = times, wrong, ""

    def ask(self, what: str, method: str, path: str, **more: object) -> httpx.Response:
        start = time.perf_counter()
        answer = self.http.request(method, path, **more)  # type: ignore[arg-type]
        self.times[what].append(time.perf_counter() - start)
        if answer.status_code >= 400:
            self.wrong.append(f"{method} {path}: {answer.status_code}")
        time.sleep(PAUSE)
        return answer

    def get(self, what: str, path: str) -> httpx.Response:
        return self.ask(what, "GET", path, follow_redirects=True)

    def post(self, what: str, path: str, files: object = None, **data: str) -> httpx.Response:
        return self.ask(what, "POST", path, data={"form_token": self.secret, **data}, files=files)

    def become(self, name: str) -> None:
        page = self.get("other pages", "/sign-in").text
        password = re.findall(
            rf'value="{name}"><input type="hidden" name="password" value="(.*?)"', page
        )
        self.post("sign in", "/sign-in", name=name, password=password[0])
        page = self.get("other pages", "/people").text
        self.secret = re.findall(r'name="form_token" value="(\w+)"', page)[0]

    def visit(self) -> None:
        self.become("Pat")
        for path in ("/review", "/lines", "/lines?show=unmatched", "/invoices", "/month"):
            self.get("other pages", path)
        samples = ("invoices-december.csv", "invoices"), ("statement-december.csv", "statement")
        for name, kind in samples:
            file = self.http.get(f"/samples/{name}").content
            sent = self.post(
                "upload", "/import", {"file": (name, file)}, kind=kind, profile="Demo bank"
            )
            place = sent.headers.get("location", "/import")
            self.get("preview of a file", place)
            self.post("import", f"{place}/confirm")
        self.become("Ana")
        self.post("run the matching", "/match")
        for _ in range(3):
            page = self.get("other pages", "/review").text
            wanted = re.findall(r'action="(/matches/\d+/accept)"', page)
            if wanted:
                self.post("accept", wanted[0])
        self.get("report as PDF", "/month/2026-11/report.pdf")
        self.get("report as XLSX", "/month/2026-11/report.xlsx")
        self.get("history with the check", "/history?check=1")


def memory_mb(pids: list[int]) -> float:
    """Memory of these programs right now. Windows and Linux only."""
    found = 0
    for pid in pids:
        if sys.platform == "win32":
            import ctypes
            from ctypes import wintypes

            class Counters(ctypes.Structure):
                _fields_ = (
                    ("size", wintypes.DWORD), ("faults", wintypes.DWORD),
                    ("peak", ctypes.c_size_t), ("now", ctypes.c_size_t),
                    ("others", ctypes.c_size_t * 6),
                )  # fmt: skip

            kernel = ctypes.WinDLL("kernel32")
            kernel.OpenProcess.restype = wintypes.HANDLE
            handle = wintypes.HANDLE(kernel.OpenProcess(0x1000, False, pid))
            counters = Counters(size=ctypes.sizeof(Counters))
            kernel.K32GetProcessMemoryInfo(handle, ctypes.byref(counters), counters.size)
            kernel.CloseHandle(handle)
            found += counters.now
        else:
            pages = Path(f"/proc/{pid}/statm").read_text(encoding="ascii").split()[1]
            found += int(pages) * os.sysconf("SC_PAGE_SIZE")
    return found / 1e6


def disk_mb(folder: Path) -> float:
    total = 0
    for file in folder.rglob("*"):
        try:
            total += file.stat().st_size
        except OSError:  # removed a moment ago
            continue
    return total / 1e6


def measure(count: int) -> str:
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
        names = dict.fromkeys(("TEMP", "TMP", "TMPDIR"), folder)
        # The program itself, not the launcher of the virtual environment, so that its memory counts.
        code = (
            "import os, sys; print(os.getpid(), flush=True); from ledgermatch.cli import main; "
            f"sys.exit(main(['demo', '--port', '{PORT}', '--proxy', '127.0.0.1']))"
        )
        server = subprocess.Popen(
            [sys.executable, "-c", code], cwd=ROOT, env={**os.environ, **names},
            stdout=subprocess.PIPE, text=True,
        )  # fmt: skip
        assert server.stdout is not None
        pid = int(server.stdout.readline())
        try:
            return _measure(count, pid, Path(folder))
        finally:
            os.kill(pid, 15)
            server.wait(30)


def _measure(count: int, pid: int, folder: Path) -> str:
    for _ in range(300):
        try:
            httpx.get(f"{BASE}/healthz", timeout=2)
            break
        except httpx.HTTPError:
            time.sleep(0.2)
    memory, disk, done = [memory_mb([pid])], [disk_mb(folder)], threading.Event()

    def watch() -> None:
        while not done.wait(0.2):
            memory.append(memory_mb([pid]))
            disk.append(disk_mb(folder))

    watcher = threading.Thread(target=watch)
    watcher.start()
    times: dict[str, list[float]] = defaultdict(list)
    wrong: list[str] = []
    start = time.perf_counter()
    try:
        with ThreadPoolExecutor(count) as pool:
            list(pool.map(lambda n: Visitor(n + 1, times, wrong).visit(), range(count)))
    finally:
        done.set()
        watcher.join()
    lasted = time.perf_counter() - start
    everything = sorted(x for some in times.values() for x in some)
    said = [
        f"Command: python scripts/measure_demo.py {count}",
        f"Date: {datetime.now(UTC):%Y-%m-%d}. The visitors and the server share one computer.",
        "",
        f"{count} visitors at once, each {len(everything) // count} requests in {lasted:.0f} s, with "
        + f"a pause of {PAUSE} s after each",
        f"  refused or failed requests:      {len(wrong)}",
        f"  memory of the server:            {memory[0]:.0f} MB at the start, {max(memory):.0f} MB at most",
        f"  disk:                            {disk[0]:.1f} MB at the start, {max(disk):.0f} MB at most",
        f"  typical request (median):        {statistics.median(everything) * 1000:.0f} ms",
        f"  19 of 20 requests are below:     {everything[int(len(everything) * 0.95)] * 1000:.0f} ms",
        f"  slowest request:                 {everything[-1] * 1000:.0f} ms",
        "",
        "  request                     median   slowest",
    ]
    for what, some in sorted(times.items(), key=lambda pair: -max(pair[1])):
        said.append(
            f"  {what:<24} {statistics.median(some) * 1000:6.0f} ms {max(some) * 1000:6.0f} ms"
        )
    said += [f"  not in order: {line}" for line in sorted(set(wrong))[:10]]
    said.append("  Reading a file adds a process of its own with at most 300 MB, three at once.")
    return "\n".join(said)


def main() -> None:
    words = [word for word in sys.argv[1:] if word.isdecimal()]
    text = measure(int(words[0]) if words else 40)
    print(text)
    if "--only-show" not in sys.argv:
        (ROOT / "docs" / "DEMO-LOAD.txt").write_text(text + "\n", encoding="utf-8", newline="\n")


if __name__ == "__main__":
    main()
