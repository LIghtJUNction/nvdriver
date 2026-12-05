#!/usr/bin/env python3
"""Compile production gsprm_load and path selection against firmware-I/O fault injection.

The method and release/path declarations are extracted unchanged from the supplied
production Rust source. Only Linux firmware I/O, DMA booter construction, the
version-store lock and gsprm_copy's hardware-dependent work are fixture boundaries.
No kernel, firmware installation, GPU or Cargo dependency is required.
"""

from __future__ import annotations

import argparse
from pathlib import Path
import re
import subprocess
import sys
import tempfile


def extract_item(source: str, pattern: str) -> str:
    matches = list(re.finditer(pattern, source, re.MULTILINE))
    if len(matches) != 1:
        raise ValueError(f"expected one declaration for {pattern!r}, found {len(matches)}")
    start = matches[0].start()
    opening = source.find("{", matches[0].end())
    if opening < 0:
        raise ValueError("missing body")
    depth = 0
    index = opening
    while index < len(source):
        if source.startswith("//", index):
            end = source.find("\n", index + 2)
            index = len(source) if end < 0 else end
        elif source.startswith("/*", index):
            nested = 1
            index += 2
            while index < len(source) and nested:
                if source.startswith("/*", index):
                    nested += 1
                    index += 2
                elif source.startswith("*/", index):
                    nested -= 1
                    index += 2
                else:
                    index += 1
            if nested:
                raise ValueError("unclosed comment")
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
                raise ValueError("unclosed string")
        else:
            if source[index] == "{":
                depth += 1
            elif source[index] == "}":
                depth -= 1
                if depth == 0:
                    return source[start:index + 1]
            index += 1
    raise ValueError("unclosed declaration")


FIXTURE = r'''
#![allow(dead_code)]
use core::{ffi::c_void, ptr};
use std::{cell::RefCell, collections::{HashSet, VecDeque}, ffi::CStr};
use nv_rs_core::gpu::{gsp_boot::GspFirmwareChipFamily as Family, gsp_image::GspFwRelease as Release};

const EIO: i32 = -5;
const EOPNOTSUPP: i32 = -95;

mod nv_rs_core {
    pub mod rmapi {
        pub mod client {
            pub fn is_auto_driver_version() -> bool {
                crate::STATE.with(|state| {
                    let state = state.borrow();
                    assert!(state.version_locked);
                    state.auto
                })
            }
        }
    }
    pub mod gpu {
        pub mod gsp_boot {
            #[derive(Clone, Copy, Debug, PartialEq, Eq)]
            pub enum GspFirmwareChipFamily {
                Null, Tu10x, Tu11x, Ga100, Ga10x, Ad10x,
                Gh100, Gb10x, Gb20x, Gb10y, Gb20y,
            }
        }
        pub mod gsp_image {
            use super::gsp_boot::GspFirmwareChipFamily;
            #[derive(Clone, Copy, Debug, PartialEq, Eq)]
            @RELEASE_ENUM@
            @PATH_FUNCTION@
        }
    }
}

mod rmapi_node {
    pub struct VersionLockGuard;
    impl VersionLockGuard {
        pub fn acquire() -> Self {
            crate::STATE.with(|state| {
                let mut state = state.borrow_mut();
                assert!(!state.version_locked);
                state.version_locked = true;
            });
            Self
        }
    }
    impl Drop for VersionLockGuard {
        fn drop(&mut self) {
            crate::STATE.with(|state| {
                let mut state = state.borrow_mut();
                assert!(state.version_locked);
                state.version_locked = false;
            });
        }
    }
}

#[derive(Clone, Debug, PartialEq, Eq)]
enum Event {
    Request(String),
    Release(usize),
    FreeBooter(u8),
    BuildBooter(u8, Release),
    Copy(Release, Vec<u8>),
}

#[derive(Clone, Copy)]
struct Reply {
    rc: i32,
    data: Option<&'static [u8]>,
    handle: usize,
}

fn found(id: usize) -> Reply {
    Reply { rc: 0, data: Some(b"selected-firmware"), handle: id }
}

fn failed(rc: i32, handle: usize) -> Reply {
    Reply { rc, data: None, handle }
}

struct State {
    auto: bool,
    version_locked: bool,
    replies: VecDeque<Reply>,
    live_handles: HashSet<usize>,
    events: Vec<Event>,
    copy_result: Result<(), i32>,
    booter_failure: Option<(u8, i32)>,
}

impl Default for State {
    fn default() -> Self {
        Self {
            auto: true, version_locked: false, replies: VecDeque::new(),
            live_handles: HashSet::new(), events: Vec::new(),
            copy_result: Ok(()), booter_failure: None,
        }
    }
}

thread_local! {
    static STATE: RefCell<State> = RefCell::new(State::default());
}

unsafe fn nv_rs_firmware_request(
    pci: *mut c_void, name: *const u8,
    data: *mut *const u8, size: *mut usize, handle: *mut *mut c_void,
) -> i32 {
    assert_eq!(pci as usize, 7);
    let name = unsafe { CStr::from_ptr(name.cast()) }.to_str().unwrap().to_owned();
    STATE.with(|cell| {
        let mut state = cell.borrow_mut();
        assert!(!state.version_locked, "request_firmware must run outside the version lock");
        state.events.push(Event::Request(name));
        let reply = state.replies.pop_front().expect("unexpected extra firmware request");
        if reply.handle != 0 {
            assert!(state.live_handles.insert(reply.handle));
        }
        unsafe {
            *data = reply.data.map_or(ptr::null(), |blob| blob.as_ptr());
            *size = reply.data.map_or(0, |blob| blob.len());
            *handle = reply.handle as *mut c_void;
        }
        reply.rc
    })
}

unsafe fn nv_rs_firmware_release(handle: *mut c_void) {
    let id = handle as usize;
    STATE.with(|cell| {
        let mut state = cell.borrow_mut();
        assert!(id != 0 && state.live_handles.remove(&id), "null, unknown or double release: {id}");
        state.events.push(Event::Release(id));
    });
}

struct Dma;
struct Buffer { which: u8, live: bool }
struct Hs { buf: Buffer, patched: bool }

impl Buffer {
    fn free(&mut self, _dma: &mut Dma) {
        assert!(self.live, "double booter free");
        self.live = false;
        STATE.with(|cell| cell.borrow_mut().events.push(Event::FreeBooter(self.which)));
    }
}

struct Ga10xGsp {
    pci: *mut c_void,
    release: Release,
    fw_family: Family,
    dma: Dma,
    booter_load: Hs,
    booter_unload: Hs,
}

impl Ga10xGsp {
    fn new(release: Release, family: Family) -> Self {
        Self {
            pci: 7usize as *mut c_void, release, fw_family: family, dma: Dma,
            booter_load: Hs { buf: Buffer { which: 0, live: true }, patched: true },
            booter_unload: Hs { buf: Buffer { which: 1, live: true }, patched: true },
        }
    }

    fn error(&self, _what: &[u8], _a: u64, _b: u64, _c: u64, _d: u64) {}

    fn booter_build(&mut self, which: u8) -> Result<(), i32> {
        assert!(!self.booter_load.patched && !self.booter_unload.patched);
        let result = STATE.with(|cell| {
            let mut state = cell.borrow_mut();
            assert_eq!(state.live_handles.len(), 1, "selected firmware must remain live while building booters");
            state.events.push(Event::BuildBooter(which, self.release));
            match state.booter_failure {
                Some((failed, error)) if failed == which => Err(error),
                _ => Ok(()),
            }
        });
        if result.is_ok() {
            match which {
                0 => self.booter_load.buf.live = true,
                1 => self.booter_unload.buf.live = true,
                _ => panic!("unexpected booter"),
            }
        }
        result
    }

    fn gsprm_copy(&mut self, file: &[u8]) -> Result<(), i32> {
        STATE.with(|cell| {
            let mut state = cell.borrow_mut();
            assert_eq!(state.live_handles.len(), 1, "copy must run before releasing selected firmware");
            state.events.push(Event::Copy(self.release, file.to_vec()));
            state.copy_result
        })
    }

    @LOAD_METHOD@
}

fn reset(auto: bool, replies: Vec<Reply>) {
    STATE.with(|cell| {
        let mut state = cell.borrow_mut();
        assert!(state.live_handles.is_empty() && !state.version_locked);
        *state = State { auto, replies: replies.into(), ..State::default() };
    });
}

fn events() -> Vec<Event> {
    STATE.with(|cell| {
        let state = cell.borrow();
        assert!(state.live_handles.is_empty(), "firmware handle leak");
        assert!(!state.version_locked, "version lock leaked");
        state.events.clone()
    })
}

fn request_paths() -> Vec<String> {
    events().into_iter().filter_map(|event| {
        if let Event::Request(path) = event { Some(path) } else { None }
    }).collect()
}

const P178: &str = "nvidia/580.178.04/gsp_ga10x.bin";
const P196: &str = "nvidia/580.196.07/gsp_ga10x.bin";

#[test]
fn primary_success_uses_one_request_and_existing_booters() {
    for (release, path) in [(Release::V580_178_04, P178), (Release::V580_196_07, P196)] {
        for auto in [false, true] {
            reset(auto, vec![found(1)]);
            let mut gpu = Ga10xGsp::new(release, Family::Ga10x);
            assert_eq!(gpu.gsprm_load(), Ok(()));
            assert_eq!(events(), vec![Event::Request(path.into()), Event::Copy(release, b"selected-firmware".to_vec()), Event::Release(1)]);
            assert_eq!(gpu.release, release);
            assert!(gpu.booter_load.patched && gpu.booter_unload.patched);
        }
    }
}

#[test]
fn auto_missing_firmware_selects_other_r580_with_matching_booters() {
    for (first, other, first_path, other_path) in [
        (Release::V580_178_04, Release::V580_196_07, P178, P196),
        (Release::V580_196_07, Release::V580_178_04, P196, P178),
    ] {
        reset(true, vec![failed(-2, 1), found(2)]);
        let mut gpu = Ga10xGsp::new(first, Family::Ga10x);
        assert_eq!(gpu.gsprm_load(), Ok(()));
        assert_eq!(gpu.release, other);
        assert_eq!(events(), vec![
            Event::Request(first_path.into()), Event::Release(1),
            Event::Request(other_path.into()),
            Event::FreeBooter(0), Event::FreeBooter(1),
            Event::BuildBooter(0, other), Event::BuildBooter(1, other),
            Event::Copy(other, b"selected-firmware".to_vec()), Event::Release(2),
        ]);
    }
}

#[test]
fn explicitly_requested_release_never_falls_back() {
    for (release, path) in [(Release::V580_178_04, P178), (Release::V580_196_07, P196)] {
        reset(false, vec![failed(-2, 1), found(2)]);
        let mut gpu = Ga10xGsp::new(release, Family::Ga10x);
        assert_eq!(gpu.gsprm_load(), Err(-2));
        assert_eq!(events(), vec![Event::Request(path.into()), Event::Release(1)]);
        assert_eq!(gpu.release, release);
    }
}

#[test]
fn only_enoent_permits_auto_fallback() {
    for release in [Release::V580_178_04, Release::V580_196_07] {
        for error in [-13, -5, -12, -110, -22] {
            reset(true, vec![failed(error, 1), found(2)]);
            let mut gpu = Ga10xGsp::new(release, Family::Ga10x);
            assert_eq!(gpu.gsprm_load(), Err(error));
            assert_eq!(request_paths().len(), 1);
            assert_eq!(events().last(), Some(&Event::Release(1)));
            assert_eq!(gpu.release, release);
        }
    }
}

#[test]
fn second_request_error_is_preserved_and_both_handles_are_released() {
    for error in [-2, -13, -5, -12] {
        reset(true, vec![failed(-2, 1), failed(error, 2)]);
        let mut gpu = Ga10xGsp::new(Release::V580_178_04, Family::Ga10x);
        assert_eq!(gpu.gsprm_load(), Err(error));
        assert_eq!(events(), vec![Event::Request(P178.into()), Event::Release(1), Event::Request(P196.into()), Event::Release(2)]);
        assert_eq!(gpu.release, Release::V580_178_04);
    }
}

#[test]
fn missing_data_or_handle_is_eio_without_fallback() {
    for reply in [
        Reply { rc: 0, data: None, handle: 1 },
        Reply { rc: 0, data: Some(b"payload"), handle: 0 },
        Reply { rc: 0, data: None, handle: 0 },
    ] {
        reset(true, vec![reply, found(2)]);
        let mut gpu = Ga10xGsp::new(Release::V580_196_07, Family::Ga10x);
        assert_eq!(gpu.gsprm_load(), Err(-5));
        assert_eq!(request_paths(), vec![P196]);
        assert!(events().iter().all(|event| !matches!(event, Event::Copy(..) | Event::BuildBooter(..))));
    }
}

#[test]
fn invalid_second_success_returns_eio_instead_of_first_enoent() {
    reset(true, vec![failed(-2, 0), Reply { rc: 0, data: None, handle: 2 }]);
    let mut gpu = Ga10xGsp::new(Release::V580_178_04, Family::Ga10x);
    assert_eq!(gpu.gsprm_load(), Err(-5));
    assert_eq!(events(), vec![Event::Request(P178.into()), Event::Request(P196.into()), Event::Release(2)]);
}

#[test]
fn copy_errors_do_not_trigger_a_new_firmware_request() {
    for fallback in [false, true] {
        reset(true, if fallback { vec![failed(-2, 0), found(2)] } else { vec![found(1)] });
        STATE.with(|cell| cell.borrow_mut().copy_result = Err(-22));
        let mut gpu = Ga10xGsp::new(Release::V580_178_04, Family::Ga10x);
        assert_eq!(gpu.gsprm_load(), Err(-22));
        assert_eq!(request_paths().len(), if fallback { 2 } else { 1 });
        assert_eq!(events().last(), Some(&Event::Release(if fallback { 2 } else { 1 })));
    }
}

#[test]
fn failed_booter_rebuild_releases_selected_firmware() {
    for which in [0, 1] {
        reset(true, vec![failed(-2, 0), found(2)]);
        STATE.with(|cell| cell.borrow_mut().booter_failure = Some((which, -12)));
        let mut gpu = Ga10xGsp::new(Release::V580_178_04, Family::Ga10x);
        assert_eq!(gpu.gsprm_load(), Err(-12));
        let seen = events();
        assert!(!seen.iter().any(|event| matches!(event, Event::Copy(..))));
        assert_eq!(seen.last(), Some(&Event::Release(2)));
        let built: Vec<_> = seen.iter().filter_map(|event| {
            if let Event::BuildBooter(index, release) = event { Some((*index, *release)) } else { None }
        }).collect();
        assert_eq!(built, if which == 0 { vec![(0, Release::V580_196_07)] } else { vec![(0, Release::V580_196_07), (1, Release::V580_196_07)] });
    }
}

#[test]
fn non_ga10x_families_keep_their_firmware_paths_and_no_dma_rebuild() {
    for (family, file) in [(Family::Tu10x, "gsp_tu10x.bin"), (Family::Tu11x, "gsp_tu10x.bin"), (Family::Ga100, "gsp_tu10x.bin"), (Family::Ad10x, "gsp_ga10x.bin")] {
        reset(true, vec![failed(-2, 0), found(2)]);
        let mut gpu = Ga10xGsp::new(Release::V580_178_04, family);
        assert_eq!(gpu.gsprm_load(), Ok(()));
        assert_eq!(gpu.release, Release::V580_196_07);
        assert_eq!(request_paths(), vec![format!("nvidia/580.178.04/{file}"), format!("nvidia/580.196.07/{file}")]);
        assert!(!events().iter().any(|event| matches!(event, Event::FreeBooter(..) | Event::BuildBooter(..))));
    }
}

#[test]
fn r620_releases_never_cross_into_r580_fallback() {
    for (release, version) in [(Release::V620_70_06, "620.70.06"), (Release::V620_73_04, "620.73.04")] {
        reset(true, vec![failed(-2, 0), found(2)]);
        let mut gpu = Ga10xGsp::new(release, Family::Ga10x);
        assert_eq!(gpu.gsprm_load(), Err(-2));
        assert_eq!(request_paths(), vec![format!("nvidia/{version}/gsp_ga10x.bin")]);
    }
}

#[test]
fn unsupported_family_does_not_request_firmware() {
    reset(true, vec![]);
    let mut gpu = Ga10xGsp::new(Release::V580_178_04, Family::Null);
    assert_eq!(gpu.gsprm_load(), Err(-95));
    assert!(events().is_empty());
}
'''


def make_harness(source: str, image: str) -> str:
    method = extract_item(source, r"^[ \t]*fn gsprm_load\(")
    release = extract_item(image, r"^pub enum GspFwRelease\b")
    path = extract_item(image, r"^pub const fn firmware_filename_cstr_for_release\(")
    return FIXTURE.replace("@RELEASE_ENUM@", release).replace("@PATH_FUNCTION@", path).replace("@LOAD_METHOD@", method)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path, help="src/nvidia/kernel/ga10x_gsp.rs")
    parser.add_argument("image", type=Path, help="src/nvidia/src/gpu/gsp_image.rs")
    parser.add_argument("--rustc", default="rustc")
    parser.add_argument("--emit-only", type=Path)
    args = parser.parse_args()
    try:
        harness = make_harness(args.source.read_text(), args.image.read_text())
        if args.emit_only:
            args.emit_only.write_text(harness)
            print(f"Generated {args.emit_only}; Rust tests were not run.")
            return 0
        with tempfile.TemporaryDirectory(prefix="ga10x-firmware-request-") as directory:
            source = Path(directory) / "firmware_request.rs"
            binary = Path(directory) / "firmware-request-tests"
            source.write_text(harness)
            compiled = subprocess.run([args.rustc, "--edition=2021", "--test", "-Dwarnings", str(source), "-o", str(binary)], timeout=60, check=False)
            if compiled.returncode:
                return compiled.returncode
            return subprocess.run([str(binary), "--test-threads=1"], timeout=10, check=False).returncode
    except (OSError, ValueError, UnicodeError, subprocess.TimeoutExpired) as error:
        print(f"production Rust firmware-request tests could not run: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
