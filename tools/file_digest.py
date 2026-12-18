"""Streaming file digests shared by the offline preparation and metadata tools."""

import hashlib


def sha256_file(path):
    """Hash a file with bounded memory on Python 3.9+; preserve read errors."""
    with path.open("rb") as stream:
        hashed = hashlib.sha256()
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            hashed.update(chunk)
        return hashed.hexdigest()
