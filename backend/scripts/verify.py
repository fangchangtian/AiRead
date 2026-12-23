"""Run the offline suite against fresh loopback-only PostgreSQL databases."""

import os
import shutil
import socket
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DATABASES = (
    "reading_recovery",
    "empty_app",
    "reading",
    "task_recovery",
    "books",
    "empty_task",
    "handoff",
    "http_task",
    "guest",
    "harness",
)


def main():
    binary = os.getenv("PG_BIN")
    if not binary:
        init = shutil.which("initdb")
        binary = (
            Path(init).parent if init else Path(r"C:\Program Files\PostgreSQL\18\bin")
        )
    env = os.environ.copy()

    def run(*args):
        subprocess.run(args, check=True, cwd=ROOT, env=env)

    def pg(command, *args):
        run(Path(binary) / (command + (".exe" if os.name == "nt" else "")), *args)

    run(
        sys.executable,
        "-m",
        "ruff",
        "check",
        "app",
        "tests",
        "packages/harness/ai_read_harness",
    )
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = str(sock.getsockname()[1])
    cluster = Path(tempfile.mkdtemp(prefix="ai744_"))
    print("Temporary cluster:", cluster, flush=True)
    pg(
        "initdb",
        "-D",
        cluster,
        "-U",
        "pgtest",
        "-A",
        "trust",
        "--encoding=UTF8",
        "--locale=C",
    )
    pg(
        "pg_ctl",
        "-D",
        cluster,
        "-l",
        cluster / "log",
        "-o",
        f"-h 127.0.0.1 -p {port}",
        "-w",
        "start",
    )
    try:
        for db in DATABASES:
            pg("createdb", "-h", "127.0.0.1", "-p", port, "-U", "pgtest", db)
            env[f"TEST_{db.upper()}_POSTGRES_URL"] = (
                f"postgresql://pgtest@127.0.0.1:{port}/{db}"
            )
        run(
            sys.executable,
            "-m",
            "pytest",
            "-rs",
            "-W",
            "error",
            "-q",
            "--tb=short",
            "tests",
        )
    finally:
        pg("pg_ctl", "-D", cluster, "-m", "fast", "-w", "stop")


if __name__ == "__main__":
    main()
