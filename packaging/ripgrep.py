"""Stage the pinned native ripgrep executable and upstream distribution notices."""

from hashlib import sha256
from io import BytesIO
from pathlib import Path, PurePosixPath
import platform
import sys
import tarfile
from urllib.request import urlopen
import zipfile


VERSION = "16.0.0"
ASSETS = {
    ("Windows", "amd64"): ("x86_64-pc-windows-msvc.zip",
                           "f418ae83e63046a94a7b5f3a44bf3a169f66e689164856ecee02547131c73931"),
    ("Linux", "x86_64"): ("x86_64-unknown-linux-musl.tar.gz",
                         "54268ab4643c00a290a29b0086066d64b3f56236dd805ec64629a86f9bd29fd0"),
    ("Darwin", "arm64"): ("aarch64-apple-darwin.tar.gz",
                         "5a145656d5067144001bfce6648767fd3254599aa736f1ffdb7fb907760b8ca1"),
}


def extract_selected(names, read, destination):
    for item in names:
        name = PurePosixPath(item).name
        if name in {"rg", "rg.exe", "LICENSE-MIT", "UNLICENSE", "COPYING"}:
            output = destination / name
            output.write_bytes(read(item))
            if name == "rg":
                output.chmod(0o755)


def main():
    destination = Path(sys.argv[1])
    destination.mkdir(parents=True, exist_ok=True)
    suffix, checksum = ASSETS[platform.system(), platform.machine().lower()]
    name = f"ripgrep-{VERSION}-{suffix}"
    url = f"https://github.com/BurntSushi/ripgrep/releases/download/{VERSION}/{name}"
    with urlopen(url, timeout=60) as download:
        data = download.read()
    if sha256(data).hexdigest() != checksum:
        raise SystemExit("ripgrep archive checksum mismatch.")
    if suffix.endswith(".zip"):
        with zipfile.ZipFile(BytesIO(data)) as archive:
            extract_selected(archive.namelist(), archive.read, destination)
    else:
        with tarfile.open(fileobj=BytesIO(data)) as archive:
            extract_selected(archive.getnames(), lambda item: archive.extractfile(item).read(), destination)
    executable = destination / ("rg.exe" if platform.system() == "Windows" else "rg")
    if not executable.is_file():
        raise SystemExit("ripgrep executable missing from the upstream archive.")


if __name__ == "__main__":
    main()
