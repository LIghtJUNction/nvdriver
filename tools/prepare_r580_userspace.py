#!/usr/bin/env python3
"""Prepare verified R580 userspace in a private directory without installing it.

Only the four fixed NVIDIA package URLs in the sibling source manifest are used.
No package scripts, nvidia-smi, CUDA libraries, or system installation tools run.
"""

import argparse
import hashlib
import io
import json
import os
from pathlib import Path
import signal
import stat
import tarfile
import tempfile
import urllib.request


VERSION = "580.178.04"
REPOSITORY = "https://developer.download.nvidia.com/compute/cuda/repos/debian12/x86_64/"
PACKAGES = {"libcuda1", "libnvidia-ml1", "nvidia-driver-cuda", "libnvidia-pkcs11-openssl3"}
SOURCE = Path(__file__).with_name("r580_userspace_manifest.json")
CHUNK = 1024 * 1024


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def verify_file(path, expected, elf=False):
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"refusing non-regular file: {path}")
    if path.stat().st_size != expected["bytes"] or digest(path) != expected["sha256"]:
        raise ValueError(f"refusing different bytes at {path}")
    if elf:
        with path.open("rb") as stream:
            if stream.read(4) != b"\x7fELF":
                raise ValueError(f"payload is not ELF: {path}")


def read_source():
    raw = SOURCE.read_bytes()
    source = json.loads(raw)
    if source.get("nvidia_version") != VERSION or source.get("repository") != REPOSITORY:
        raise ValueError("unexpected source manifest version or repository")
    packages = source["packages"]
    if len(packages) != 4 or {item["package"] for item in packages} != PACKAGES:
        raise ValueError("source manifest must contain the four fixed packages")
    for package in packages:
        filename = f"{package['package']}_{VERSION}-1_amd64.deb"
        if package["filename"] != filename or package["url"] != REPOSITORY + filename:
            raise ValueError("package URL is outside the fixed NVIDIA source list")
        for payload in package["payloads"]:
            if Path(payload["path"]).name != payload["filename"] or "/" in payload["filename"]:
                raise ValueError("payload output must be a flat filename")
    return source, hashlib.sha256(raw).hexdigest()


def private_directory(path):
    if path.is_symlink():
        raise ValueError(f"refusing a symlink directory: {path}")
    path = path.resolve()
    if path == Path("/") or path.parts[1] in {"bin", "boot", "dev", "etc", "lib", "lib64", "proc", "run", "sbin", "sys", "usr"}:
        raise ValueError(f"output/cache must be a private directory: {path}")
    path.mkdir(parents=True, exist_ok=True)
    return path


def publish_file(staged, destination, expected, elf=False):
    """Link a verified file atomically; never replace an existing path."""
    try:
        os.link(staged, destination)
        return "created"
    except FileExistsError:
        verify_file(destination, expected, elf)
        return "reused"


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, file_pointer, code, message, headers, new_url):
        raise ValueError("refusing a redirect away from the fixed package URL")


def download_timed_out(_signum, _frame):
    raise TimeoutError("package download exceeded its time limit")


def package_file(package, cache):
    destination = cache / package["filename"]
    if os.path.lexists(destination):
        verify_file(destination, package)
        return destination, False
    with tempfile.NamedTemporaryFile(prefix=".r580-download-", dir=cache) as temporary:
        opener = urllib.request.build_opener(NoRedirect())
        total = 0
        previous_handler = signal.signal(signal.SIGALRM, download_timed_out)
        try:
            signal.setitimer(signal.ITIMER_REAL, 45)
            with opener.open(package["url"], timeout=8) as response:
                while chunk := response.read(CHUNK):
                    total += len(chunk)
                    if total > package["bytes"]:
                        raise ValueError("package download exceeded its byte limit")
                    temporary.write(chunk)
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0)
            signal.signal(signal.SIGALRM, previous_handler)
        temporary.flush()
        staged = Path(temporary.name)
        verify_file(staged, package)
        publish_file(staged, destination, package)
    return destination, True


def data_member(stream):
    if stream.read(8) != b"!<arch>\n":
        raise ValueError("package is not an ar archive")
    while header := stream.read(60):
        if len(header) != 60 or header[58:] != b"`\n":
            raise ValueError("invalid ar member header")
        name = header[:16].decode("ascii").strip().rstrip("/")
        size = int(header[48:58])
        if size < 0:
            raise ValueError("invalid ar member size")
        if name in {"data.tar", "data.tar.gz", "data.tar.xz"}:
            return size
        stream.seek(size + size % 2, 1)
    raise ValueError("package contains no supported data.tar member")


class LimitedReader(io.RawIOBase):
    def __init__(self, stream, remaining):
        self.stream = stream
        self.remaining = remaining

    def readable(self):
        return True

    def read(self, size=-1):
        count = self.remaining if size < 0 else min(size, self.remaining)
        data = self.stream.read(count)
        self.remaining -= len(data)
        return data


def extract_payloads(package, archive_path, staging):
    wanted = {item["path"]: item for item in package["payloads"]}
    with archive_path.open("rb") as stream:
        reader = LimitedReader(stream, data_member(stream))
        with tarfile.open(fileobj=reader, mode="r|*") as archive:
            for member in archive:
                name = member.name.removeprefix("./")
                if name not in wanted:
                    continue
                payload = wanted.pop(name)
                if not member.isfile() or member.size != payload["bytes"]:
                    raise ValueError(f"unexpected payload type or size: {name}")
                destination = staging / payload["filename"]
                with archive.extractfile(member) as source, destination.open("xb") as output:
                    while chunk := source.read(CHUNK):
                        output.write(chunk)
                verify_file(destination, payload, elf=True)
                destination.chmod(int(payload["mode"], 8))
                if not wanted:
                    break
    if wanted:
        raise ValueError("missing payloads: " + ", ".join(wanted))


def check_existing(output, payloads, links, manifest_bytes):
    for payload in payloads:
        destination = output / payload["filename"]
        if os.path.lexists(destination):
            verify_file(destination, payload, elf=True)
            if payload["filename"] == "nvidia-smi" and not destination.stat().st_mode & stat.S_IXUSR:
                raise ValueError(f"existing nvidia-smi is not executable: {destination}")
    for name, target in links.items():
        if Path(name).name != name or Path(target).name != target:
            raise ValueError("links must remain inside the flat private directory")
        destination = output / name
        if os.path.lexists(destination) and (not destination.is_symlink() or os.readlink(destination) != target):
            raise ValueError(f"refusing different file/link at {destination}")
    destination = output / "MANIFEST.json"
    if os.path.lexists(destination) and (destination.is_symlink() or not destination.is_file() or destination.read_bytes() != manifest_bytes):
        raise ValueError(f"refusing different manifest at {destination}")


def prepare(source, source_hash, output, cache):
    payloads = [payload for package in source["packages"] for payload in package["payloads"]]
    receipt = {"schema": "nvdriver-r580-userspace-prepared-v1", "nvidia_version": VERSION,
               "architecture": source["architecture"], "source_manifest_sha256": source_hash,
               "packages": source["packages"], "links": source["links"],
               "runtime_execution": "not performed", "installation": "private files only"}
    manifest_bytes = (json.dumps(receipt, indent=2, sort_keys=True) + "\n").encode()
    check_existing(output, payloads, source["links"], manifest_bytes)
    downloaded_bytes = 0
    verified_package_bytes = 0
    files = []
    with tempfile.TemporaryDirectory(prefix=".r580-staging-", dir=output) as temporary:
        staging = Path(temporary)
        for package in source["packages"]:
            needed = [payload for payload in package["payloads"] if not (output / payload["filename"]).exists()]
            if not needed:
                continue
            archive, downloaded = package_file(package, cache)
            verified_package_bytes += package["bytes"]
            if downloaded:
                downloaded_bytes += package["bytes"]
            extract_payloads({**package, "payloads": needed}, archive, staging)
        # Recheck the entire destination set before publishing any prepared file.
        check_existing(output, payloads, source["links"], manifest_bytes)
        for payload in payloads:
            destination = output / payload["filename"]
            staged = staging / payload["filename"]
            state = publish_file(staged, destination, payload, elf=True) if staged.exists() else "reused"
            files.append({"filename": payload["filename"], "sha256": payload["sha256"], "state": state})
        for name, target in source["links"].items():
            try:
                (output / name).symlink_to(target)
            except FileExistsError:
                if not (output / name).is_symlink() or os.readlink(output / name) != target:
                    raise ValueError(f"refusing different file/link at {output / name}")
        staged_manifest = staging / "MANIFEST.json"
        staged_manifest.write_bytes(manifest_bytes)
        manifest_hash = hashlib.sha256(manifest_bytes).hexdigest()
        publish_file(staged_manifest, output / "MANIFEST.json", {"bytes": len(manifest_bytes), "sha256": manifest_hash})
    return {"output": str(output), "nvidia_version": VERSION, "downloaded_bytes": downloaded_bytes,
            "verified_package_bytes": verified_package_bytes,
            "files": files, "links": source["links"], "manifest_sha256": manifest_hash,
            "runtime_execution": "not performed"}


def main():
    root = Path(__file__).resolve().parents[1]
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=root / "target/r580-userspace" / VERSION)
    parser.add_argument("--package-cache", type=Path, default=root / "target/r580-userspace/downloads")
    args = parser.parse_args()
    try:
        source, source_hash = read_source()
        result = prepare(source, source_hash, private_directory(args.output), private_directory(args.package_cache))
    except (OSError, ValueError, tarfile.TarError) as error:
        parser.exit(1, f"R580 preparation stopped: {error}\n")
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
