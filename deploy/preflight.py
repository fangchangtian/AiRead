"""Check a direct HTTPS deployment locally. Does not publish ports or contact DNS."""

import json
import os
from pathlib import Path
import re
import ssl
import subprocess

HERE = Path(__file__).resolve().parent


def require(condition, message):
    if not condition:
        raise SystemExit(message)


def main():
    env = os.environ
    host = env.get("READER_DOMAIN", "")
    label = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
    require(
        len(host) <= 253 and re.fullmatch(rf"(?:{label}\.)+[a-z]{{2,63}}", host),
        "Set READER_DOMAIN to the lowercase public hostname",
    )
    passwords = [
        env.get(k, "") for k in ("READER_ADMIN_PASSWORD", "READER_DB_PASSWORD")
    ]
    require(
        len(set(passwords)) == 2
        and all(re.fullmatch("[a-zA-Z0-9]{32,128}", p) for p in passwords),
        "Use two distinct random 32-128 character alphanumeric database passwords",
    )
    require(
        not env.get("READER_API_KEY")
        and env.get("READER_MODEL", "disabled") == "disabled",
        "Remove any operator model credentials from the public deployment",
    )
    folder = Path(env.get("READER_CERT_DIR", ""))
    require(folder.is_absolute() and folder.is_dir(), "Set absolute READER_CERT_DIR")
    cert, key = folder / "fullchain.pem", folder / "privkey.pem"
    require(
        all(p.is_file() and not p.is_symlink() for p in (cert, key)),
        "Use regular certificate and key files in the dedicated directory",
    )
    require(not key.stat().st_mode & 0o077, "Restrict private key permissions to owner")
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert, key, password=lambda: "")
    result = subprocess.run(
        ["openssl", "x509", "-in", cert, "-noout", "-checkend", "604800"]
    )
    require(result.returncode == 0, "Certificate expires within seven days")
    subprocess.run(
        [
            "openssl",
            "verify",
            "-purpose",
            "sslserver",
            "-verify_hostname",
            host,
            "-untrusted",
            cert,
            cert,
        ],
        check=True,
    )
    dist = HERE.parent / "frontend" / "dist"
    assets = re.findall(
        r'"/assets/([\w.-]+)"', (dist / "index.html").read_text(encoding="utf8")
    )
    require(
        assets and all((dist / "assets" / name).is_file() for name in assets),
        "Rebuild frontend",
    )
    config = json.loads(
        subprocess.check_output(
            [
                "docker",
                "compose",
                "--env-file",
                os.devnull,
                "-p",
                "readerlive",
                "-f",
                "compose.yaml",
                "-f",
                "public.yaml",
                "config",
                "--format",
                "json",
            ],
            cwd=HERE,
        )
    )["services"]
    ports = [
        (name, p["published"], p["target"])
        for name, s in config.items()
        for p in s.get("ports", [])
    ]
    require(ports == [("web", "443", 443)], "Expected only web:443")
    api = config["api"]["environment"]
    require(
        api["APP_GUEST_ORIGIN"] == "https://" + host
        and not api["DEEPSEEK_API_KEY"]
        and api["APP_READING_MODEL"] == "disabled",
        "Unexpected public API settings",
    )
    print("PASS public configuration, certificate, assets and published ports")


if __name__ == "__main__":
    main()
