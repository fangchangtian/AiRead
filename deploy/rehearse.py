"""Offline HTTPS rehearsal, with a disposable local Compose project and synthetic data."""

import http.client
import json
import os
from pathlib import Path
import secrets
import socket
import ssl
import subprocess
import tempfile
import time

HERE = Path(__file__).resolve().parent


def verify(port, cert, pdf):
    context = ssl.create_default_context(cafile=str(cert))
    origin = f"https://localhost:{port}"
    api = "/api/v1"

    def check(path, status=200, *, cookie="", body=None, **headers):
        conn = http.client.HTTPSConnection(
            "localhost", port, context=context, timeout=10
        )
        try:
            conn.request(
                "GET" if body is None else "POST",
                path,
                body,
                {"Cookie": cookie, "Origin": origin, **headers},
            )
            response = conn.getresponse()
            data = response.read()
            assert response.status == status, (path, response.status)
            assert response.getheader("Strict-Transport-Security")
            assert "frame-ancestors 'none'" in response.getheader(
                "Content-Security-Policy"
            )
            assert response.getheader("Cache-Control") == "no-store"
            return response.headers, data
        finally:
            conn.close()

    def identity():
        headers, _ = check(
            api + "/books/workspace/identity", **{"X-Reader-Bootstrap": "1"}
        )
        cookie = headers["set-cookie"]
        assert all(
            s in cookie.lower()
            for s in ["__host-reader=", "secure", "httponly", "samesite=strict"]
        )
        return cookie.split(";")[0]

    assert b"/assets/" in check("/")[1]
    check(api + "/books", 401, **{"X-User-Id": "spoof"})
    a, b = identity(), identity()
    assert a != b
    check(api + "/books", 401, cookie=a, Origin="https://other.invalid")
    check(api + "/books", 401, cookie=a, **{"Sec-Fetch-Site": "cross-site"})
    books = api + "/books"

    def upload(content, status, kind="txt", mime="text/plain"):
        form = (
            (
                f'--demo\r\nContent-Disposition: form-data; name="file"; filename="sample.{kind}"\r\n'
                f"Content-Type: {mime}\r\n\r\n"
            ).encode()
            + content
            + b"\r\n--demo--\r\n"
        )
        return check(
            books,
            status,
            cookie=a,
            body=form,
            **{"Content-Type": "multipart/form-data; boundary=demo"},
        )[1]

    book = json.loads(upload(b"a" * 256, 200))["data"]["book_id"]
    check(books + "/" + book, 404, cookie=b)
    assert json.loads(check(books, cookie=b)[1])["data"] == []
    upload(b"a" * 1048576, 429)
    book = json.loads(upload(pdf, 200, "pdf", "application/pdf"))["data"]["book_id"]
    path = books + "/" + book
    ingest = json.dumps(
        {"task_type": "books.ingest", "input": {"book_id": book}}
    ).encode()
    check(
        api + "/tasks",
        202,
        cookie=a,
        body=ingest,
        **{"Content-Type": "application/json", "Idempotency-Key": "rehearsal-pdf"},
    )
    for _ in range(30):
        version = json.loads(check(path, cookie=a)[1])["data"]["version_id"]
        if version:
            break
        time.sleep(0.5)
    assert version
    page = json.loads(check(path + "/pages/0?version_id=" + version, cookie=a)[1])[
        "data"
    ]
    text = json.loads(check(path + "/text?version_id=" + version, cookie=a)[1])["data"]
    assert "Offline sample" in text[page["start"] : page["end"]]
    assert page["image"].startswith("iVBOR") and page["boxes"]
    print("PASS PDF ingestion and rendering")
    print("PASS HTTPS, SPA, headers, guest isolation, origin, upload and storage quota")


def main():
    if not __debug__:
        raise RuntimeError("Run without -O")
    project = "reader83test" + secrets.token_hex(6)
    with tempfile.TemporaryDirectory() as directory, socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        folder = Path(directory)
        cert = folder / "fullchain.pem"
        conf = folder / "test.cnf"
        conf.write_text("[req]\ndistinguished_name=dn\n[dn]\n")
        empty = folder / "empty.env"
        empty.touch()
        subprocess.run(
            [
                "openssl",
                "req",
                "-config",
                conf,
                "-x509",
                "-newkey",
                "rsa:2048",
                "-nodes",
                "-days",
                "1",
                "-subj",
                "/CN=localhost",
                "-addext",
                "subjectAltName=DNS:localhost",
                "-keyout",
                folder / "privkey.pem",
                "-out",
                cert,
            ],
            check=True,
            stderr=subprocess.PIPE,
        )
        env = {
            k: v
            for k, v in os.environ.items()
            if not k.startswith(("READER_", "COMPOSE_"))
        }
        env.update(
            READER_DOMAIN="localhost",
            READER_CERT_DIR=folder.as_posix(),
            READER_DB_PASSWORD=secrets.token_hex(24),
            READER_ADMIN_PASSWORD=secrets.token_hex(24),
            READER_HTTPS_BIND=f"127.0.0.1:{port}",
            READER_UPLOAD_MIB="1",
        )
        override = folder / "local.json"
        mount = ["../backend/app:/srv/app:ro"]
        override.write_text(
            json.dumps(
                {
                    "services": {
                        "api": {
                            "environment": {
                                "APP_GUEST_ORIGIN": f"https://localhost:{port}"
                            },
                            "volumes": mount,
                        },
                        "migrate": {"volumes": mount},
                    }
                }
            )
        )

        def compose(*cmd, capture=False):
            return subprocess.run(
                [
                    "docker",
                    "compose",
                    "--env-file",
                    empty,
                    "-p",
                    project,
                    "-f",
                    "compose.yaml",
                    "-f",
                    "public.yaml",
                    "-f",
                    override,
                    *cmd,
                ],
                cwd=HERE,
                env=env,
                check=True,
                capture_output=capture,
            ).stdout

        config = json.loads(compose("config", "--format", "json", capture=True))[
            "services"
        ]
        ports = [p for s in config.values() for p in s.get("ports", [])]
        assert (
            len(ports) == 1
            and ports[0]["host_ip"] == "127.0.0.1"
            and ports[0]["target"] == 443
        )
        sock.close()
        try:
            compose(
                "up",
                "--no-build",
                "--pull",
                "never",
                "-d",
                "--wait",
                "--wait-timeout",
                "90",
            )
            compose("exec", "-T", "web", "nginx", "-t")
            role = compose(
                "exec",
                "-T",
                "db",
                "psql",
                "-U",
                "reader",
                "-d",
                "reader",
                "-Atc",
                "SHOW is_superuser",
                capture=True,
            )
            assert role.strip() == b"off"
            pdf = compose(
                "exec",
                "-T",
                "api",
                "python",
                "-c",
                "import pymupdf,sys; d=pymupdf.open(); d.new_page().insert_text((50,50),'Offline sample'); sys.stdout.buffer.write(d.tobytes())",
                capture=True,
            )
            verify(port, cert, pdf)
        finally:
            compose("down", "-v")


if __name__ == "__main__":
    main()
