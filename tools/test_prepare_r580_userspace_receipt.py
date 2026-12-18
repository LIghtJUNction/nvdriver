#!/usr/bin/env python3
"""Test preparation receipt accounting with local fixture packages only.

The real prepare, package verification and extraction paths run on tiny ar/tar
archives. HTTP responses are supplied from memory; no network or GPU is used.
"""

import hashlib
import importlib.util
import io
import json
from pathlib import Path
import tarfile
import tempfile
import unittest
from unittest import mock


SOURCE = Path(__file__).with_name("prepare_r580_userspace.py")
SPEC = importlib.util.spec_from_file_location("prepare_r580_userspace", SOURCE)
PREPARE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(PREPARE)


def ar_member(name, data):
    header = f"{name + '/':<16}{0:<12}{0:<6}{0:<6}{'100644':<8}{len(data):<10}`\n"
    return header.encode("ascii") + data + (b"\n" if len(data) % 2 else b"")


def fixture_package(name):
    filename = f"{name}.so"
    data = b"\x7fELF" + name.encode("ascii")
    payload = {
        "filename": filename, "path": f"usr/lib/{filename}", "mode": "0644",
        "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest(),
    }
    contents = io.BytesIO()
    with tarfile.open(fileobj=contents, mode="w") as archive:
        member = tarfile.TarInfo(payload["path"])
        member.size = len(data)
        member.mode = 0o644
        archive.addfile(member, io.BytesIO(data))
    archive_bytes = (
        b"!<arch>\n"
        + ar_member("debian-binary", b"2.0\n")
        + ar_member("data.tar", contents.getvalue())
    )
    package = {
        "package": name, "filename": f"{name}.deb",
        "url": f"https://example.invalid/{name}.deb",
        "bytes": len(archive_bytes),
        "sha256": hashlib.sha256(archive_bytes).hexdigest(),
        "payloads": [payload],
    }
    return package, archive_bytes, data


class PreparationReceiptTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="nv-r580-receipt-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.output = self.root / "output"
        self.cache = self.root / "cache"
        self.output.mkdir()
        self.cache.mkdir()
        fixtures = [fixture_package(name) for name in ("reused", "cached", "downloaded")]
        self.packages = [item[0] for item in fixtures]
        self.archives = {item[0]["filename"]: item[1] for item in fixtures}
        self.payload_bytes = {item[0]["payloads"][0]["filename"]: item[2] for item in fixtures}
        self.source = {"architecture": "x86_64", "packages": self.packages, "links": {}}
        self.source_hash = hashlib.sha256(json.dumps(self.source, sort_keys=True).encode()).hexdigest()
        factory = mock.patch.object(
            PREPARE.urllib.request, "build_opener",
            side_effect=AssertionError("unexpected network request"),
        )
        self.build_opener = factory.start()
        self.addCleanup(factory.stop)

    def prepare(self):
        result = PREPARE.prepare(self.source, self.source_hash, self.output, self.cache)
        for package in self.packages:
            payload = package["payloads"][0]
            self.assertEqual(
                (self.output / payload["filename"]).read_bytes(),
                self.payload_bytes[payload["filename"]],
            )
        return result

    def reuse_payload(self, package):
        payload = package["payloads"][0]
        (self.output / payload["filename"]).write_bytes(self.payload_bytes[payload["filename"]])

    def cache_package(self, package):
        (self.cache / package["filename"]).write_bytes(self.archives[package["filename"]])

    def supply_downloads(self, packages):
        responses = {
            package["url"]: self.archives[package["filename"]]
            for package in packages
        }
        opener = mock.Mock()

        def response(url, timeout):
            self.assertEqual(timeout, 8)
            return io.BytesIO(responses[url])

        opener.open.side_effect = response
        self.build_opener.side_effect = None
        self.build_opener.return_value = opener
        return opener

    def test_reused_payloads_do_not_claim_package_verification(self):
        for package in self.packages:
            self.reuse_payload(package)
        with mock.patch.object(PREPARE, "package_file", wraps=PREPARE.package_file) as package_file:
            result = self.prepare()
        package_file.assert_not_called()
        self.build_opener.assert_not_called()
        self.assertEqual(list(self.cache.iterdir()), [])
        self.assertEqual(result["verified_package_bytes"], 0)
        self.assertEqual(result["downloaded_bytes"], 0)
        self.assertEqual([item["state"] for item in result["files"]], ["reused"] * 3)

    def test_cached_packages_are_verified_without_download(self):
        for package in self.packages:
            self.cache_package(package)
        with mock.patch.object(PREPARE, "verify_file", wraps=PREPARE.verify_file) as verify_file:
            result = self.prepare()
        for package in self.packages:
            verify_file.assert_any_call(self.cache / package["filename"], package)
        self.build_opener.assert_not_called()
        self.assertEqual(result["verified_package_bytes"], sum(p["bytes"] for p in self.packages))
        self.assertEqual(result["downloaded_bytes"], 0)

    def test_cached_preparation_without_python311_file_digest(self):
        for package in self.packages:
            self.cache_package(package)
        with mock.patch.dict(hashlib.__dict__):
            hashlib.__dict__.pop("file_digest", None)
            result = self.prepare()
            with self.assertRaises(FileNotFoundError):
                PREPARE.digest(self.cache / "missing")
        self.build_opener.assert_not_called()
        self.assertEqual(result["verified_package_bytes"], sum(p["bytes"] for p in self.packages))
        self.assertEqual(result["downloaded_bytes"], 0)

    def test_downloaded_packages_count_after_real_verification(self):
        opener = self.supply_downloads(self.packages)
        with mock.patch.object(PREPARE, "verify_file", wraps=PREPARE.verify_file) as verify_file:
            result = self.prepare()
        for package in self.packages:
            self.assertTrue(any(call.args[1] == package for call in verify_file.call_args_list))
            self.assertEqual(
                (self.cache / package["filename"]).read_bytes(),
                self.archives[package["filename"]],
            )
        self.assertEqual(opener.open.call_args_list, [
            mock.call(package["url"], timeout=8) for package in self.packages
        ])
        total = sum(package["bytes"] for package in self.packages)
        self.assertEqual(result["verified_package_bytes"], total)
        self.assertEqual(result["downloaded_bytes"], total)

    def test_mixed_sources_count_only_packages_actually_verified(self):
        reused, cached, downloaded = self.packages
        self.reuse_payload(reused)
        self.cache_package(cached)
        opener = self.supply_downloads([downloaded])
        with mock.patch.object(PREPARE, "package_file", wraps=PREPARE.package_file) as package_file:
            result = self.prepare()
        self.assertEqual(package_file.call_args_list, [
            mock.call(cached, self.cache), mock.call(downloaded, self.cache),
        ])
        opener.open.assert_called_once_with(downloaded["url"], timeout=8)
        self.assertEqual(result["verified_package_bytes"], cached["bytes"] + downloaded["bytes"])
        self.assertEqual(result["downloaded_bytes"], downloaded["bytes"])
        self.assertEqual([item["state"] for item in result["files"]], ["reused", "created", "created"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
