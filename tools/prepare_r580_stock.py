#!/usr/bin/env python3
"""Prepare pinned R580 stock build inputs and GA10x firmware in target/.

Downloads resume from retained .part files, with one 300-second curl attempt.
No package scripts, compiler, installer, module loader or GPU program is run.
Use --offline to require the three verified inputs in the package cache.
"""

import argparse
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import stat
import subprocess
import tarfile
import tempfile

from prepare_r580_userspace import (
    CHUNK, LimitedReader, data_member, private_directory,
    publish_file, verify_file,
)


VERSION = "580.178.04"
SOURCE = Path(__file__).with_name("r580_stock_manifest.json")
SOURCE_SHA256 = "b4fc096c6331ec0f4c3d6ee3bfca4e36d2dd308970f7bafb9197f08ec858318e"


def read_source():
    raw = SOURCE.read_bytes()
    if hashlib.sha256(raw).hexdigest() != SOURCE_SHA256:
        raise ValueError("source manifest differs from the fixed R580 input list")
    return json.loads(raw)


def check_parents(path):
    for parent in path.parents:
        if os.path.lexists(parent) and (parent.is_symlink() or not parent.is_dir()):
            raise ValueError(f"refusing non-directory/symlink parent: {parent}")


def private_dir(path):
    path = Path(os.path.abspath(path))
    check_parents(path)
    return private_directory(path)


def tree_digest(files):
    raw = json.dumps(files, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(raw).hexdigest()


def safe_name(name):
    name = name.removeprefix("./")
    path = PurePosixPath(name)
    if path.is_absolute() or ".." in path.parts or "\\" in name:
        raise ValueError(f"unsafe archive path: {name}")
    return path.as_posix()


def cache_state(asset, cache):
    final = cache / asset["filename"]
    partial = cache / (asset["filename"] + ".part")
    if os.path.lexists(final):
        verify_file(final, asset)
        return final, partial, True
    if os.path.lexists(partial):
        if partial.is_symlink() or not partial.is_file() or partial.stat().st_size > asset["bytes"]:
            raise ValueError(f"conflicting partial download: {partial}")
        if partial.stat().st_size == asset["bytes"]:
            verify_file(partial, asset)
    return final, partial, False


def cached_asset(asset, cache, offline):
    final, partial, ready = cache_state(asset, cache)
    if ready:
        return final, 0
    previous = partial.stat().st_size if partial.exists() else 0
    if previous < asset["bytes"]:
        if offline:
            raise ValueError(f"offline cache is incomplete: {final}")
        command = [
            "curl", "--disable", "--fail", "--silent", "--show-error", "--proto", "=https",
            "--connect-timeout", "15", "--max-time", "300", "--retry", "0",
            "--max-filesize", str(asset["bytes"]), "--continue-at", "-",
            "--output", str(partial), "--url", asset["url"],
        ]
        try:
            result = subprocess.run(command, check=False, timeout=300)
        except subprocess.TimeoutExpired as error:
            raise ValueError(f"300-second download limit; partial retained: {partial}") from error
        if result.returncode:
            raise ValueError(f"curl exited {result.returncode}; partial retained: {partial}")
    verify_file(partial, asset)
    publish_file(partial, final, asset)
    partial.unlink()
    return final, asset["bytes"] - previous


def extract_selected(package, staging, select):
    """Read only the ar data member; never ask tar to extract paths or links."""
    files = []
    seen = set()
    with package.open("rb") as stream:
        reader = LimitedReader(stream, data_member(stream))
        with tarfile.open(fileobj=reader, mode="r|*") as archive:
            for member in archive:
                name = safe_name(member.name)
                if member.type not in (tarfile.REGTYPE, tarfile.AREGTYPE, tarfile.DIRTYPE):
                    raise ValueError(f"unsupported archive member type: {name}")
                if member.mode & 0o7000:
                    raise ValueError(f"unexpected special permission bits: {name}")
                relative = select(name)
                if relative is None:
                    continue
                relative = safe_name(relative)
                if relative in seen:
                    raise ValueError(f"duplicate selected archive path: {name}")
                seen.add(relative)
                destination = staging / relative
                if member.isdir():
                    destination.mkdir(parents=True, exist_ok=True)
                    continue
                destination.parent.mkdir(parents=True, exist_ok=True)
                hashed = hashlib.sha256()
                count = 0
                with archive.extractfile(member) as source, destination.open("xb") as output:
                    while chunk := source.read(CHUNK):
                        output.write(chunk)
                        hashed.update(chunk)
                        count += len(chunk)
                if count != member.size:
                    raise ValueError(f"short archive payload: {name}")
                mode = member.mode & 0o777
                destination.chmod(mode)
                files.append({"path": relative, "bytes": count,
                              "sha256": hashed.hexdigest(), "mode": f"{mode:04o}"})
    return files


def verify_prepared(output, source):
    check_parents(output / "MANIFEST.json")
    receipt_path = output / "MANIFEST.json"
    if receipt_path.is_symlink() or not receipt_path.is_file():
        raise ValueError(f"existing output has no regular preparation receipt: {output}")
    receipt = json.loads(receipt_path.read_bytes())
    files = receipt.get("files", [])
    if (receipt.get("schema") != "nvdriver-r580-stock-prepared-v1"
            or receipt.get("source_manifest_sha256") != SOURCE_SHA256
            or len(files) != source["prepared_file_count"]
            or tree_digest(files) != source["prepared_tree_sha256"]):
        raise ValueError(f"existing output has a different preparation receipt: {output}")
    for record in files:
        path = output / safe_name(record["path"])
        check_parents(path)
        verify_file(path, record)
        if stat.S_IMODE(path.stat().st_mode) != int(record["mode"], 8):
            raise ValueError(f"existing payload has different permissions: {path}")
    return receipt


def prepare(source, output, cache, offline):
    check_parents(output)
    if os.path.lexists(output):
        verify_prepared(output, source)
        return "reused", 0
    if cache == output or output in cache.parents:
        raise ValueError("download cache must be outside the prepared output directory")
    # Detect every existing cache conflict before making any network request.
    for asset in source["assets"]:
        cache_state(asset, cache)
    archives = {}
    downloaded = 0
    for asset in source["assets"]:
        archives[asset["id"]], added = cached_asset(asset, cache, offline)
        downloaded += added
    private_dir(output.parent)
    with tempfile.TemporaryDirectory(prefix=".r580-stock-staging-", dir=output.parent) as temporary:
        staging = Path(temporary) / "prepared"
        staging.mkdir()
        prefix = source["source_prefix"]

        def source_path(name):
            if name == prefix:
                return "source"
            return "source/" + name[len(prefix) + 1:] if name.startswith(prefix + "/") else None

        files = extract_selected(archives["source"], staging, source_path)
        if len(files) != source["source_file_count"]:
            raise ValueError("unexpected number of source files")
        helper = source["key_payloads"]["pahole"]
        with archives["pahole"].open("rb") as src, (staging / helper["path"]).open("xb") as dst:
            while chunk := src.read(CHUNK):
                dst.write(chunk)
        (staging / helper["path"]).chmod(int(helper["mode"], 8))
        files.append(dict(helper))
        firmware = source["key_payloads"]["firmware"]
        files += extract_selected(
            archives["firmware"], staging,
            lambda name: firmware["path"] if name == source["firmware_member"] else None,
        )
        files.sort(key=lambda item: item["path"])
        if len(files) != source["prepared_file_count"] or tree_digest(files) != source["prepared_tree_sha256"]:
            raise ValueError("extracted files differ from the pinned R580 source/firmware tree")
        for record in source["key_payloads"].values():
            verify_file(staging / record["path"], record)
        receipt = {"schema": "nvdriver-r580-stock-prepared-v1", "nvidia_version": VERSION,
                   "source_manifest_sha256": SOURCE_SHA256, "files": files,
                   "build_execution": "not performed", "installation": "not performed",
                   "runtime_execution": "not performed"}
        (staging / "MANIFEST.json").write_text(json.dumps(receipt, indent=2, sort_keys=True) + "\n")
        # Publish a complete version directory; never merge into an unknown tree.
        if os.path.lexists(output):
            verify_prepared(output, source)
            return "reused", downloaded
        staging.rename(output)
    return "prepared", downloaded


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo-root", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--package-cache", type=Path)
    parser.add_argument("--offline", action="store_true", help="never download; require verified cached inputs")
    args = parser.parse_args()
    try:
        source = read_source()
        root = private_dir(args.repo_root)
        output = root / "target/r580-stock" / VERSION
        cache_path = Path(os.path.abspath(args.package_cache or root / "target/r580-stock/downloads"))
        if cache_path == output or output in cache_path.parents:
            raise ValueError("download cache must be outside the prepared output directory")
        # An existing output is checked before creating a cache or downloading.
        check_parents(output)
        if os.path.lexists(output):
            verify_prepared(output, source)
            state, downloaded = "reused", 0
        else:
            state, downloaded = prepare(source, output, private_dir(cache_path), args.offline)
    except (OSError, ValueError, tarfile.TarError) as error:
        parser.exit(1, f"R580 stock preparation stopped: {error}\n")
    kernel = "/usr/lib/modules/7.3.6-arch1-1/build"
    print(json.dumps({
        "state": state, "output": str(output), "downloaded_bytes": downloaded,
        "prepared_files": source["prepared_file_count"],
        "prepared_tree_sha256": source["prepared_tree_sha256"],
        "key_payloads": source["key_payloads"],
        "build_execution": "not performed", "runtime_execution": "not performed",
        "build_argv": ["make", "-C", str(output / "source"), "-j2",
                       "KERNEL_UNAME=7.3.6-arch1-1", f"SYSSRC={kernel}", f"SYSOUT={kernel}",
                       "ARCH=x86_64", "NV_KERNEL_MODULES=nvidia nvidia-uvm", "NV_VERBOSE=1", "modules"],
    }, indent=2))


if __name__ == "__main__":
    main()
