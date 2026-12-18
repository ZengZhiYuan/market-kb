"""Install runtime packages with temporary Debian sources and BuildKit caches."""
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit


def sources(text: str, mirror: str, security: str) -> str:
    for original, replacement in (("debian-security", security), ("debian", mirror)):
        if not replacement:
            continue
        url = urlsplit(replacement)
        if (url.scheme not in {"https", "http"} or not url.hostname or url.username is not None
                or url.query or url.fragment or any(c.isspace() for c in replacement)):
            raise ValueError("Expected a Debian mirror URL without credentials or parameters")
        old = f"deb.debian.org/{original}"
        found = False
        lines = text.splitlines()
        for index, line in enumerate(lines):
            if line.strip() in (f"URIs: http://{old}", f"URIs: https://{old}"):
                lines[index] = f"URIs: {replacement.rstrip('/')}"
                found = True
        if not found:
            raise ValueError(f"Cannot locate {old} in debian.sources")
        text = "\n".join(lines) + "\n"
    return text


# apt does not classify every transient gateway response (notably 502) as retryable.
TRANSIENT = re.compile(r"\b(408|429|500|502|503|504)\b|timed out|timeout|connection (reset|failed|refused)"
                       r"|temporary failure|could not (connect|resolve)|unexpected eof|could not handshake", re.I)


def fetch(command: list[str], retries: int) -> None:
    for attempt in range(retries + 1):
        transient = False
        with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              text=True, errors="replace", env={**os.environ, "LC_ALL": "C"}) as proc:
            for line in proc.stdout:
                print(line, end="", flush=True)
                if line.startswith(("E:", "W:", "Err:", "  ")) and TRANSIENT.search(line):
                    transient = True
        if proc.returncode == 0:
            return
        if not transient or attempt == retries:
            raise subprocess.CalledProcessError(proc.returncode, command)
        print(f"Debian download retry {attempt + 1}/{retries}", flush=True)
        time.sleep(min(2 ** attempt, 20))


def main() -> None:
    retries, timeout = int(os.environ["DOWNLOAD_RETRIES"]), int(os.environ["DOWNLOAD_TIMEOUT"])
    if not 0 <= retries <= 10 or not 1 <= timeout <= 600:
        raise ValueError("Expected retries 0..10 and timeout 1..600")
    apt = ["apt-get", "-o", "Acquire::Retries=0", "-o", f"Acquire::https::Timeout={timeout}",
           "-o", f"Acquire::http::Timeout={timeout}"]
    config = Path("/etc/apt/sources.list.d/debian.sources")
    clean = Path("/etc/apt/apt.conf.d/docker-clean")
    original = config.read_text()
    config.write_text(sources(original, os.getenv("DEBIAN_MIRROR", ""), os.getenv("DEBIAN_SECURITY_MIRROR", "")))
    # The slim image normally deletes all cached .debs on every apt operation.
    if clean.exists():
        clean.rename("/tmp/docker-clean")
    fetch([*apt, "update", "--error-on=any"], retries)
    packages = ["install", "-y", "--no-install-recommends", *sys.argv[1:]]
    fetch([*apt, "--download-only", *packages], retries)
    subprocess.run([*apt, "--no-download", *packages], check=True)
    config.write_text(original)
    if Path("/tmp/docker-clean").exists():
        Path("/tmp/docker-clean").rename(clean)


if __name__ == "__main__":
    main()
