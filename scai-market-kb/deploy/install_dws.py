"""Install a pinned DingTalk Workspace CLI without running remote install scripts."""
import argparse
import hashlib
import platform
import shutil
import tarfile
import tempfile
import time
import zipfile
from http.client import HTTPException
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import urlopen


VERSION = "1.0.73"
RELEASE_ROOT = "https://github.com/DingTalk-Real-AI/dingtalk-workspace-cli/releases/download"
SHA256 = {
    "linux-amd64": "6234addaf2f46f077b3e7b1f25ec488cc0de6efa440164c72d4133b9353ec325",
    "linux-arm64": "246735f0301f440e7f0539ec37f5a36da8d552a96a51bf340abf779b035b4874",
    "windows-amd64": "a90d6322215adcadd8e3e340300731b6f706683741e1556b2c8ecf9fe330e0b4",
    "windows-arm64": "d6c784ab7d3b924b3674955bcd7db403b33744c6e326cfc6f62d1819cfacf191",
}


def download(asset: str, path: Path, base_url: str, retries: int, timeout: int) -> None:
    root = (base_url or RELEASE_ROOT).rstrip("/")
    parsed = urlsplit(root)
    if (parsed.scheme != "https" or not parsed.hostname or parsed.username is not None
            or parsed.query or parsed.fragment or any(c.isspace() for c in root)):
        raise ValueError("Expected an HTTPS DWS release root without credentials or parameters")
    url = f"{root}/v{VERSION}/{asset}"
    for attempt in range(retries + 1):
        try:
            with urlopen(url, timeout=timeout) as response, path.open("wb") as output:
                shutil.copyfileobj(response, output)
                size = response.headers.get("Content-Length")
                if size and output.tell() != int(size):
                    raise HTTPException("Incomplete DWS archive")
            return
        except (OSError, HTTPException) as error:
            if isinstance(error, HTTPError) and error.code not in (408, 429, 500, 502, 503, 504):
                raise
            if attempt == retries:
                raise
            print(f"DWS download: {type(error).__name__}, retry {attempt + 1}/{retries}", flush=True)
            time.sleep(min(2 ** attempt, 20))


def install(directory: Path, archive: Path | None = None, *, base_url: str = "",
            retries: int = 5, timeout: int = 90) -> Path:
    if not 0 <= retries <= 10 or not 1 <= timeout <= 600:
        raise ValueError("Expected retries 0..10 and timeout 1..600")
    arch = platform.machine().lower()
    target = platform.system().lower() + "-" + {"x86_64": "amd64", "aarch64": "arm64"}.get(arch, arch)
    if target not in SHA256:
        raise SystemExit(f"Unsupported platform: {target}")
    windows = target.startswith("windows")
    name = "dws.exe" if windows else "dws"
    asset = f"dws-{target}" + (".zip" if windows else ".tar.gz")
    directory.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=directory) as tmp:
        if archive is None:
            archive = Path(tmp) / asset
            download(asset, archive, base_url, retries, timeout)
        with archive.open("rb") as src:
            if hashlib.file_digest(src, "sha256").hexdigest() != SHA256[target]:
                raise SystemExit(f"Invalid SHA-256 for {asset}")
            src.seek(0)
            binary = Path(tmp) / name
            with binary.open("wb") as output:
                if windows:
                    with zipfile.ZipFile(src) as package:
                        member, = [m for m in package.namelist() if Path(m).name.lower() == name]
                        with package.open(member) as data:
                            shutil.copyfileobj(data, output)
                else:
                    with tarfile.open(fileobj=src, mode="r:gz") as package:
                        member, = [m for m in package if m.isfile() and Path(m.name).name == name]
                        with package.extractfile(member) as data:
                            shutil.copyfileobj(data, output)
        binary.chmod(0o755)
        binary.replace(directory / name)
    return (directory / name).resolve()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--directory", type=Path, default=Path(".local-dws/bin"))
    parser.add_argument("--archive", type=Path, help="Pre-downloaded official archive for offline installation")
    parser.add_argument("--base-url", default="", help="Release root above v<version>/<asset>")
    parser.add_argument("--retries", type=int, default=5)
    parser.add_argument("--timeout", type=int, default=90)
    args = parser.parse_args()
    print(f"DWS_EXECUTABLE={install(**vars(args)).as_posix()}")
