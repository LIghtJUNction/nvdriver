#!/usr/bin/env python3
"""Test the production DmaBuf methods with a host-only Rust DMA fixture.

Usage: python3 tools/test_ga10x_dma_retirement.py [src/nvidia/kernel/ga10x_gsp.rs]
Requires rustc; no kernel, module, GPU, device node or external crate is used.
"""

from __future__ import annotations

import argparse
from pathlib import Path
import re
import subprocess
import sys
import tempfile


SOURCE = Path(__file__).resolve().parents[1] / "src/nvidia/kernel/ga10x_gsp.rs"
RAW_STRING = re.compile(r'r(\#*)"')
CHARACTER = re.compile(r"'(?:\\(?:u\{[0-9a-fA-F_]+\}|x[0-9a-fA-F]{2}|[^\r\n])|[^'\\\r\n])'")


def mask_rust(source: str) -> str:
    """Hide comments and literals while preserving indices and newlines."""
    masked = list(source)

    def hide(start: int, end: int) -> None:
        for index in range(start, end):
            if masked[index] not in "\r\n":
                masked[index] = " "

    index = 0
    while index < len(source):
        start = index
        if source.startswith("//", index):
            newline = source.find("\n", index + 2)
            index = len(source) if newline < 0 else newline
        elif source.startswith("/*", index):
            depth = 1
            index += 2
            while index < len(source) and depth:
                if source.startswith("/*", index):
                    depth += 1
                    index += 2
                elif source.startswith("*/", index):
                    depth -= 1
                    index += 2
                else:
                    index += 1
            if depth:
                raise ValueError(f"unterminated block comment at offset {start}")
        elif match := RAW_STRING.match(source, index):
            end_marker = '"' + match.group(1)
            end = source.find(end_marker, match.end())
            if end < 0:
                raise ValueError(f"unterminated raw string at offset {start}")
            index = end + len(end_marker)
        elif source[index] == '"':
            index += 1
            while index < len(source):
                if source[index] == "\\":
                    index += 2
                elif source[index] == '"':
                    index += 1
                    break
                else:
                    index += 1
            else:
                raise ValueError(f"unterminated string at offset {start}")
            if index > len(source):
                raise ValueError(f"unterminated escape at offset {start}")
        elif source[index] == "'" and (match := CHARACTER.match(source, index)):
            index = match.end()
        else:
            index += 1
            continue
        hide(start, index)
    return "".join(masked)


def matching_brace(masked: str, opening: int) -> int:
    if opening < 0 or masked[opening] != "{":
        raise ValueError("missing opening brace")
    depth = 0
    for index in range(opening, len(masked)):
        if masked[index] == "{":
            depth += 1
        elif masked[index] == "}":
            depth -= 1
            if depth == 0:
                return index + 1
    raise ValueError(f"unclosed brace at offset {opening}")


def with_attributes(masked: str, start: int) -> int:
    """Include consecutive outer attributes, using the same masked source."""
    while True:
        end = start - 1
        while end >= 0 and masked[end].isspace():
            end -= 1
        if end < 0 or masked[end] != "]":
            return start
        depth = 1
        opening = end - 1
        while opening >= 0 and depth:
            if masked[opening] == "]":
                depth += 1
            elif masked[opening] == "[":
                depth -= 1
            opening -= 1
        if depth or opening < 0 or masked[opening] != "#":
            return start
        start = opening


def unique_block(source: str, masked: str, pattern: str, label: str) -> tuple[int, int, int]:
    matches = list(re.finditer(pattern, masked, re.MULTILINE))
    if len(matches) != 1:
        raise ValueError(f"expected exactly one {label}, found {len(matches)}")
    match = matches[0]
    opening = masked.find("{", match.end())
    if opening < 0:
        raise ValueError(f"missing body for {label}")
    # These production definitions have no header expressions. Refuse a new
    # declaration shape rather than accidentally selecting a later body.
    if ";" in masked[match.end():opening]:
        raise ValueError(f"unexpected declaration shape for {label}")
    if masked[:match.start()].count("{") != masked[:match.start()].count("}"):
        raise ValueError(f"{label} is not a direct item of the selected scope")
    return with_attributes(masked, match.start()), opening, matching_brace(masked, opening)


def extract(source: str) -> tuple[str, list[str]]:
    masked = mask_rust(source)
    visibility = r"(?:pub(?:\([^\n)]*\))?\s+)?"
    start, _, end = unique_block(
        source, masked, rf"^[ \t]*{visibility}struct\s+DmaBuf\b", "DmaBuf struct"
    )
    definition = source[start:end]
    _, opening, end = unique_block(source, masked, r"^[ \t]*impl\s+DmaBuf\b\s*", "impl DmaBuf")
    body = source[opening + 1:end - 1]
    body_masked = masked[opening + 1:end - 1]
    methods = []
    for name in ("valid_dma_alignment", "alloc_into", "alloc_into_aligned", "try_free", "free"):
        start, _, end = unique_block(
            body, body_masked,
            rf"^[ \t]*{visibility}fn\s+{name}\s*\(",
            f"DmaBuf::{name}",
        )
        methods.append(body[start:end])
    return definition, methods


FIXTURE = r'''
use std::collections::BTreeMap;

const GSP_PAGE: u64 = 4096;
const EBUSY: i32 = -16;
const EINVAL: i32 = -22;
const MAP_ERROR: i32 = -71;
const UNMAP_ERROR: i32 = -72;
const RELEASE_ERROR: i32 = -73;

mod fw {
    pub fn align_up(value: u64, alignment: u64) -> u64 {
        (value + alignment - 1) & !(alignment - 1)
    }
}

#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub struct Backing {
    id: u64,
}

#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub struct DeviceMapping {
    id: u64,
    address: u64,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct DmaError(i32);

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum Call {
    Allocate(u64, u64),
    Map(u64),
    Unmap(u64),
    Release(u64),
}

#[derive(Default)]
pub struct LinuxDma {
    next_id: u64,
    // A present entry owns backing; true additionally owns its device mapping.
    owned: BTreeMap<u64, bool>,
    calls: Vec<Call>,
    fail_map: bool,
    fail_unmap: bool,
    fail_release: bool,
}

impl LinuxDma {
    fn allocate(&mut self, bytes: u64, alignment: u64) -> Result<Backing, DmaError> {
        self.calls.push(Call::Allocate(bytes, alignment));
        assert!(alignment.is_power_of_two() && alignment >= GSP_PAGE);
        assert!(bytes > 0 && bytes % alignment == 0);
        self.next_id += 1;
        assert!(self.owned.insert(self.next_id, false).is_none());
        Ok(Backing { id: self.next_id })
    }

    fn map(&mut self, backing: &Backing) -> Result<DeviceMapping, DmaError> {
        self.calls.push(Call::Map(backing.id));
        assert_eq!(self.owned.get(&backing.id), Some(&false), "map without unmapped backing");
        if std::mem::take(&mut self.fail_map) {
            return Err(DmaError(MAP_ERROR));
        }
        self.owned.insert(backing.id, true);
        Ok(DeviceMapping { id: backing.id, address: 0x8000_0000 + backing.id * GSP_PAGE })
    }

    fn unmap(&mut self, backing: &Backing, mapping: &DeviceMapping) -> Result<(), DmaError> {
        self.calls.push(Call::Unmap(backing.id));
        assert_eq!(mapping.id, backing.id, "wrong mapping identity");
        assert_eq!(mapping.address, 0x8000_0000 + backing.id * GSP_PAGE);
        assert_eq!(self.owned.get(&backing.id), Some(&true), "duplicate or invalid unmap");
        if std::mem::take(&mut self.fail_unmap) {
            return Err(DmaError(UNMAP_ERROR));
        }
        self.owned.insert(backing.id, false);
        Ok(())
    }

    fn release(&mut self, backing: &Backing) -> Result<(), DmaError> {
        self.calls.push(Call::Release(backing.id));
        assert_eq!(self.owned.get(&backing.id), Some(&false), "release while mapped or double release");
        if std::mem::take(&mut self.fail_release) {
            return Err(DmaError(RELEASE_ERROR));
        }
        self.owned.remove(&backing.id);
        Ok(())
    }
}
'''


TESTS = r'''
#[cfg(test)]
mod tests {
    use super::*;

    fn empty_buffer() -> DmaBuf {
        DmaBuf { backing: Backing::default(), mapping: DeviceMapping::default(), live: false, mapped: false }
    }

    fn allocated() -> (DmaBuf, LinuxDma) {
        let mut buffer = empty_buffer();
        let mut dma = LinuxDma::default();
        assert_eq!(buffer.alloc_into(&mut dma, 17), Ok(()));
        assert!(buffer.live && buffer.mapped);
        dma.calls.clear();
        (buffer, dma)
    }

    #[test]
    fn failed_unmap_preserves_mapping_and_never_releases() {
        let (mut buffer, mut dma) = allocated();
        let id = buffer.backing.id;
        dma.fail_unmap = true;
        assert_eq!(buffer.try_free(&mut dma), Err(UNMAP_ERROR));
        assert!(buffer.live && buffer.mapped);
        assert_eq!(dma.owned.get(&id), Some(&true));
        assert_eq!(dma.calls, [Call::Unmap(id)]);
        assert_eq!(buffer.try_free(&mut dma), Ok(()));
        assert_eq!(dma.calls, [Call::Unmap(id), Call::Unmap(id), Call::Release(id)]);
        assert!(!buffer.live && !buffer.mapped && dma.owned.is_empty());
    }

    #[test]
    fn failed_release_retries_only_release() {
        let (mut buffer, mut dma) = allocated();
        let id = buffer.backing.id;
        dma.fail_release = true;
        assert_eq!(buffer.try_free(&mut dma), Err(RELEASE_ERROR));
        assert!(buffer.live && !buffer.mapped);
        assert_eq!(dma.owned.get(&id), Some(&false));
        assert_eq!(dma.calls, [Call::Unmap(id), Call::Release(id)]);
        assert_eq!(buffer.try_free(&mut dma), Ok(()));
        assert_eq!(dma.calls, [Call::Unmap(id), Call::Release(id), Call::Release(id)]);
        assert!(!buffer.live && !buffer.mapped && dma.owned.is_empty());
    }

    #[test]
    fn failed_map_and_release_preserve_backing_for_retry() {
        let mut buffer = empty_buffer();
        let mut dma = LinuxDma { fail_map: true, fail_release: true, ..LinuxDma::default() };
        assert_eq!(buffer.alloc_into(&mut dma, 17), Err(MAP_ERROR));
        let id = buffer.backing.id;
        assert!(buffer.live && !buffer.mapped);
        assert_eq!(dma.owned.get(&id), Some(&false));
        assert_eq!(dma.calls, [Call::Allocate(GSP_PAGE, GSP_PAGE), Call::Map(id), Call::Release(id)]);
        let count = dma.calls.len();
        assert_eq!(buffer.alloc_into(&mut dma, GSP_PAGE * 2), Err(EBUSY));
        assert_eq!(buffer.backing.id, id);
        assert_eq!(dma.calls.len(), count);
        assert_eq!(buffer.try_free(&mut dma), Ok(()));
        assert_eq!(dma.calls.last(), Some(&Call::Release(id)));
        assert_eq!(dma.calls.len(), count + 1);
        assert!(!buffer.live && !buffer.mapped && dma.owned.is_empty());
    }

    #[test]
    fn misaligned_mapping_keeps_its_owner_if_cleanup_fails() {
        let mut dma = LinuxDma { fail_unmap: true, ..Default::default() };
        let mut buffer = empty_buffer();
        let large = 2 * GSP_PAGE;
        assert_eq!(buffer.alloc_into_aligned(&mut dma, large, large), Err(EINVAL));
        assert!(buffer.live && buffer.mapped);
        assert_eq!(dma.calls, [Call::Allocate(large, large), Call::Map(1), Call::Unmap(1)]);
        assert_eq!(buffer.try_free(&mut dma), Ok(()));
        assert!(dma.owned.is_empty());
    }

    #[test]
    fn allocation_cannot_overwrite_live_buffer() {
        let (mut buffer, mut dma) = allocated();
        let backing = buffer.backing;
        let mapping = buffer.mapping;
        assert_eq!(buffer.alloc_into(&mut dma, GSP_PAGE * 2), Err(EBUSY));
        assert_eq!(buffer.backing, backing);
        assert_eq!(buffer.mapping, mapping);
        assert!(buffer.live && buffer.mapped);
        assert!(dma.calls.is_empty());
        assert_eq!(buffer.try_free(&mut dma), Ok(()));
    }

    #[test]
    fn successful_and_repeated_free_release_exactly_once() {
        let (mut buffer, mut dma) = allocated();
        let id = buffer.backing.id;
        assert_eq!(buffer.try_free(&mut dma), Ok(()));
        buffer.free(&mut dma);
        buffer.free(&mut dma);
        assert_eq!(buffer.try_free(&mut dma), Ok(()));
        assert_eq!(dma.calls, [Call::Unmap(id), Call::Release(id)]);
        assert!(!buffer.live && !buffer.mapped && dma.owned.is_empty());
    }

    #[test]
    fn free_wrapper_keeps_failed_retirement_retryable() {
        let (mut buffer, mut dma) = allocated();
        let id = buffer.backing.id;
        dma.fail_unmap = true;
        buffer.free(&mut dma);
        assert!(buffer.live && buffer.mapped);
        assert_eq!(dma.calls, [Call::Unmap(id)]);
        buffer.free(&mut dma);
        assert_eq!(dma.calls, [Call::Unmap(id), Call::Unmap(id), Call::Release(id)]);
        assert!(!buffer.live && !buffer.mapped && dma.owned.is_empty());
    }
}
'''


def make_harness(source: str) -> str:
    definition, methods = extract(source)
    return (
        "// Generated from the production DmaBuf definition and method bodies.\n"
        + FIXTURE + "\n" + definition + "\nimpl DmaBuf {\n"
        + "\n\n".join(methods) + "\n}\n" + TESTS
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", nargs="?", type=Path, default=SOURCE)
    parser.add_argument("--rustc", default="rustc", help="Rust compiler executable")
    parser.add_argument("--emit-only", type=Path, metavar="FILE", help="write the standalone harness without running tests")
    args = parser.parse_args()
    try:
        harness = make_harness(args.source.read_text())
    except (OSError, UnicodeError, ValueError) as error:
        print(f"DmaBuf extraction failed: {error}", file=sys.stderr)
        return 2
    if args.emit_only is not None:
        args.emit_only.write_text(harness)
        print(f"Generated {args.emit_only}; Rust tests were not run.")
        return 0
    try:
        with tempfile.TemporaryDirectory(prefix="ga10x-dma-retirement-") as directory:
            source = Path(directory) / "retirement.rs"
            binary = Path(directory) / "retirement-tests"
            source.write_text(harness)
            compiled = subprocess.run(
                [args.rustc, "--edition=2024", "--test", "-D", "warnings", str(source), "-o", str(binary)],
                check=False, timeout=120,
            )
            if compiled.returncode:
                return compiled.returncode
            return subprocess.run([str(binary)], check=False, timeout=30).returncode
    except FileNotFoundError as error:
        print(f"Rust DMA tests could not run: {error}", file=sys.stderr)
        return 1
    except subprocess.TimeoutExpired as error:
        print(f"Rust DMA test command timed out: {error.cmd}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
