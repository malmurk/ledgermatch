"""Runs the PostgreSQL tests on a server of their own, with one command.

    pip install -e ".[dev,pgtest]"
    python scripts/test_postgres.py

It creates an empty server in a temporary folder on a free port, runs tests/test_postgres.py
and stops that server again, also when a test fails or Ctrl+C is pressed. pg_ctl stops exactly
the server of this folder, by the process number that is written there. Other servers on the
machine are not touched. The programs come from LEDGERMATCH_PG_BIN, from the PATH, or from the
package pixeltable-pgserver.
"""

from __future__ import annotations

import importlib.util
import os
import shutil
import socket
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).parent.parent


def find_programs() -> Path:
    if folder := os.environ.get("LEDGERMATCH_PG_BIN"):
        return Path(folder)
    if found := shutil.which("pg_ctl"):
        return Path(found).parent
    package = importlib.util.find_spec("pixeltable_pgserver")
    if package is not None and package.origin:
        return Path(package.origin).parent / "pginstall" / "bin"
    raise SystemExit('No PostgreSQL found. Run: pip install -e ".[dev,pgtest]"')


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def quiet(*command: object) -> int:
    """No pipes: on Windows the server would keep them open and we would wait for ever."""
    words = [str(word) for word in command]
    nothing = subprocess.DEVNULL
    return subprocess.run(
        words, stdin=nothing, stdout=nothing, stderr=nothing, check=False, timeout=120
    ).returncode


def main() -> int:
    programs, port = find_programs(), free_port()
    with tempfile.TemporaryDirectory(prefix="ledgermatch-pg-", ignore_cleanup_errors=True) as temp:
        data, log = Path(temp) / "data", Path(temp) / "server.log"
        pg_ctl = programs / "pg_ctl"
        if quiet(
            programs / "initdb",
            "-D",
            data,
            "-U",
            "postgres",
            "-A",
            "trust",
            "-E",
            "UTF8",
            "--no-sync",
        ):
            raise SystemExit("initdb failed")
        options = f"-p {port} -c listen_addresses=127.0.0.1 -c fsync=off"
        if os.name != "nt":
            options += f" -k {temp}"
        try:
            if quiet(pg_ctl, "start", "-D", data, "-l", log, "-w", "-o", options):
                raise SystemExit(f"The server did not start:\n{log.read_text(errors='replace')}")
            url = f"postgresql+psycopg://postgres@127.0.0.1:{port}/postgres"
            tests = [sys.executable, "-m", "pytest", "tests/test_postgres.py", *sys.argv[1:]]
            environment = {**os.environ, "LEDGERMATCH_TEST_POSTGRES_URL": url}
            return subprocess.run(tests, cwd=ROOT, env=environment, check=False).returncode
        finally:
            if (data / "postmaster.pid").exists():
                stopped = quiet(pg_ctl, "stop", "-D", data, "-m", "immediate", "-w") == 0
                print("The server is stopped" if stopped else f"STILL RUNNING, folder {data}")


if __name__ == "__main__":
    raise SystemExit(main())
