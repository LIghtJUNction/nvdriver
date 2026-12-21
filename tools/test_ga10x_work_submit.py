#!/usr/bin/env python3
"""Test the production GA10x work-submit notifier and its control response.

Usage: python3 tools/test_ga10x_work_submit.py [--repo-root PATH]
Requires rustc; no kernel, module, GPU, device node or external crate is used.
The fixture extracts the real engine topology, token/PTIMER functions, mapped
notifier writes and control arm. Hardware, object storage and response helpers
are mocked. Only system-memory notifications are exercised.
"""

from __future__ import annotations

import argparse
from pathlib import Path
import re
import subprocess
import sys
import tempfile

from test_ga10x_dma_retirement import mask_rust, matching_brace, unique_block


ROOT = Path(__file__).resolve().parents[1]
VISIBILITY = r"(?:pub(?:\([^\n)]*\))?\s+)?(?:const\s+)?"


def function(source: str, name: str) -> str:
    masked = mask_rust(source)
    # Public firmware functions share names with trait methods.
    visibility = r"pub\s+(?:const\s+)?" if name in {"wr32", "wr64"} else VISIBILITY
    pattern = rf"^[ \t]*{visibility}fn\s+{re.escape(name)}\s*\("
    if name == "write_notifier_slot":
        # Array parameter/return types contain legal header semicolons. Consume
        # bracketed types while still refusing a declaration-ending semicolon.
        pattern += r"(?:[^\[\]{};]|\[[^\[\]{}]*\])*(?=\{)"
    start, _, end = unique_block(
        source, masked, pattern, name
    )
    return source[start:end]


def control_arm(source: str) -> str:
    masked = mask_rust(source)
    matches = list(re.finditer(r"^[ \t]*0xc36f_?0108\b", masked, re.MULTILINE))
    if len(matches) != 1:
        raise ValueError(f"expected exactly one work-submit control arm, found {len(matches)}")
    match = matches[0]
    opening = masked.find("{", match.end())
    header = masked[match.end():opening]
    if opening < 0 or "=>" not in header or ";" in header:
        raise ValueError("unexpected work-submit control arm shape")
    return source[match.start():matching_brace(masked, opening)]


FIXTURE = r'''
use std::cell::RefCell;
use std::collections::VecDeque;

const GPU_ID: u32 = 0x44;
const CLIENT: u32 = 0x11;
const CHANNEL: u32 = 0x22;
const GROUP: u32 = 0x33;
const CLASS: u32 = 0xc36f;
const COMMAND: u32 = 0xc36f_0108;
const ENGINE_GR0: u32 = 1;
const ST_OBJECT_NOT_FOUND: u32 = 0x57;
const ST_INVALID_STATE: u32 = 0x40;
const MAX_TSG: usize = 1;
const BASE: usize = 16;
const INITIAL: u8 = 0xa5;
const TIME_HIGH: u32 = 0x1234_5678;
const TIME_LOW: u32 = 0x9abc_def0;
const TOKEN: u32 = 0x0035_0abc;

#[derive(Clone, Debug, PartialEq, Eq)]
enum Event {
    Read(u32, u32),
    Write(u64, Vec<u8>, u32),
}

struct Io {
    notifier: [u8; 4096],
    reads: VecDeque<(u32, u32)>,
    events: Vec<Event>,
    write_count: usize,
    fail_write: Option<usize>,
}

#[derive(Clone, Copy)]
struct Registers(*const RefCell<Io>);

impl Registers {
    fn rd(self, offset: u32) -> u32 {
        // Each fixture owns this boxed Io for longer than its GPU and all calls.
        let mut io = unsafe { &*self.0 }.borrow_mut();
        let (expected_offset, value) = io.reads.pop_front().expect("unexpected PTIMER read");
        assert_eq!(offset, expected_offset);
        io.events.push(Event::Read(offset, value));
        value
    }
}

struct Memory {
    regs: Registers,
}

impl Memory {
    fn try_wr32(&self, _: u64, _: u32) -> Result<(), ()> {
        panic!("unexpected VRAM notifier write in system-memory fixture");
    }

    fn try_rd32(&self, _: u64) -> Result<u32, ()> {
        panic!("unexpected VRAM notifier read in system-memory fixture");
    }
}

#[derive(Clone, Copy)]
struct Chan {
    client: u32,
    handle: u32,
    host_retired: bool,
    alloc_pending: bool,
    err_mem: u32,
    tsg: u32,
    internal_tsg_slot: u32,
    chid: u32,
    err: u64,
    err_pa: u64,
    err_off: u64,
    err_size: u64,
    err_vram: bool,
    notif_index: u32,
    engine: u32,
}

struct Group {
    client: u32,
    handle: u32,
    engine: u32,
}

struct Objects {
    chan: Vec<Chan>,
    tsg: Vec<Group>,
}

impl Objects {
    fn active_channels(&self) -> &[Chan] {
        &self.chan
    }

    fn tsg(&self, client: u32, object: u32) -> Option<usize> {
        self.tsg.iter().position(|t| t.client == client && t.handle == object)
    }
}

#[derive(Clone, Copy)]
struct BootId(Option<nv_rs_core::gpu::chip_arch::ArchFamily>);

impl BootId {
    const fn arch_family(self) -> Option<nv_rs_core::gpu::chip_arch::ArchFamily> {
        self.0
    }
}

struct Ga10xGpu {
    boot_id: BootId,
    mem: Memory,
    objs: Objects,
    runlist: Vec<u8>,
    runlist_valid: Vec<bool>,
}

impl Ga10xGpu {
    fn engine_topology(&self) -> nv_rs_core::gpu::gsp_engine_topology::EngineTopology<'_> {
        use nv_rs_core::gpu::gsp_engine_topology::{EngineTopology, ExistingEngineMapping};
        EngineTopology::with_mapping(&self.runlist, &self.runlist_valid, &[], ExistingEngineMapping)
            .expect("fixture runlist dimensions must match")
    }

    fn boot_id(&self) -> BootId {
        self.boot_id
    }
}

struct Fixture {
    gpu: Ga10xGpu,
    // Stable allocation used only by this fixture; no globals or thread-local state.
    io: Box<RefCell<Io>>,
}

impl Fixture {
    fn new() -> Self {
        let io = Box::new(RefCell::new(Io {
            notifier: [INITIAL; 4096],
            reads: [(0x9410, TIME_HIGH), (0x9400, TIME_LOW), (0x9410, TIME_HIGH)].into(),
            events: Vec::new(),
            write_count: 0,
            fail_write: None,
        }));
        let pointer = &*io as *const RefCell<Io>;
        let gpu = Ga10xGpu {
            boot_id: BootId(None),
            mem: Memory { regs: Registers(pointer) },
            objs: Objects {
                chan: vec![Chan {
                    client: CLIENT, handle: CHANNEL, tsg: GROUP, internal_tsg_slot: 0,
                    host_retired: false, alloc_pending: false, err_mem: 1,
                    chid: 0xabc, err: pointer as usize as u64,
                    err_pa: 0, err_off: 0, err_size: 4096, err_vram: false, notif_index: 1, engine: 0,
                }],
                tsg: vec![Group { client: CLIENT, handle: GROUP, engine: 1 }],
            },
            runlist: vec![0, 0x35, 0x26],
            runlist_valid: vec![true; 3],
        };
        Self { gpu, io }
    }

    fn token(&mut self) -> Result<Option<u32>, u32> {
        objs::work_submit_token(&mut self.gpu, CLIENT, CHANNEL)
    }
}

unsafe fn nv_rs_pci_gpu_id(pci: *const RefCell<Io>) -> u32 {
    assert!(!pci.is_null());
    GPU_ID
}

unsafe fn nv_rs_rmapi_os_kernel_write(
    gpu_id: u32, handle: u64, offset: u64, source: *const u8, bytes: usize,
) -> u32 {
    assert_eq!(gpu_id, GPU_ID, "notifier writes must retain the GPU identity");
    assert_ne!(handle, 0, "absent notifier must not reach the bridge");
    assert!(matches!(bytes, 2 | 4 | 12 | 14), "unexpected notifier write width");
    let mut io = unsafe { &*(handle as usize as *const RefCell<Io>) }.borrow_mut();
    let data = unsafe { std::slice::from_raw_parts(source, bytes) }.to_vec();
    let result = if io.fail_write == Some(io.write_count) { 0x1f } else { 0 };
    io.write_count += 1;
    io.events.push(Event::Write(offset, data.clone(), result));
    if result == 0 {
        let start = usize::try_from(offset).unwrap();
        io.notifier[start..start + bytes].copy_from_slice(&data);
    }
    result
}

struct ClassMeta {
    class: u32,
}

fn is_gsp_channel_class(class: u32) -> bool {
    class == CLASS
}

fn wr(target: &mut [u8], offset: usize, value: u32) {
    target[offset..offset + 4].copy_from_slice(&value.to_le_bytes());
}

fn trace(_: &[u8], _: u32, _: u32, _: u32, _: u32) {}
'''


TESTS = r'''
#[cfg(test)]
mod tests {
    use super::*;

    // These expected bytes are independent of the extracted notification encoder.
    fn writes(token: u32, high: u32, low: u32) -> Vec<(u64, Vec<u8>)> {
        let mut prefix = low.to_le_bytes().to_vec();
        prefix.extend(high.to_le_bytes());
        prefix.extend(token.to_le_bytes());
        vec![(BASE as u64, prefix), ((BASE + 12) as u64, vec![0, 0, 0xff, 0xff])]
    }

    fn expected_reads() -> Vec<Event> {
        vec![
            Event::Read(0x9410, TIME_HIGH), Event::Read(0x9400, TIME_LOW),
            Event::Read(0x9410, TIME_HIGH),
        ]
    }

    fn expected_image(writes: &[(u64, Vec<u8>)], successful: usize) -> [u8; 4096] {
        let mut expected = [INITIAL; 4096];
        for (offset, bytes) in writes.iter().take(successful) {
            let offset = usize::try_from(*offset).unwrap();
            expected[offset..offset + bytes.len()].copy_from_slice(bytes);
        }
        expected
    }

    fn assert_io(fixture: &Fixture, failure: Option<usize>) {
        let expected_writes = writes(TOKEN, TIME_HIGH, TIME_LOW);
        let mut events = expected_reads();
        let count = failure.map_or(expected_writes.len(), |index| index + 1);
        for (index, (offset, bytes)) in expected_writes.iter().take(count).enumerate() {
            events.push(Event::Write(
                *offset, bytes.clone(), if failure == Some(index) { 0x1f } else { 0 },
            ));
        }
        let io = fixture.io.borrow();
        assert_eq!(io.events, events);
        assert_eq!(io.write_count, count);
        assert!(io.reads.is_empty());
        assert_eq!(io.notifier, expected_image(&expected_writes, failure.unwrap_or(expected_writes.len())));
        if failure.is_some() {
            assert_eq!(&io.notifier[BASE + 14..BASE + 16], &[INITIAL; 2]);
        }
    }

    fn assert_no_io(fixture: &Fixture) {
        let io = fixture.io.borrow();
        assert!(io.events.is_empty(), "fallback/absent notifier performed I/O");
        assert_eq!(io.write_count, 0);
        assert_eq!(io.notifier, [INITIAL; 4096]);
        assert_eq!(io.reads.len(), 3);
    }

    #[test]
    fn mapped_notifier_uses_exact_offsets_widths_order_and_timestamp_halves() {
        let mut fixture = Fixture::new();
        assert_eq!(fixture.token(), Ok(Some(TOKEN)));
        assert_io(&fixture, None);
    }

    #[test]
    fn configured_notifier_slot_preserves_exact_system_memory_writes() {
        let mut fixture = Fixture::new();
        fixture.gpu.objs.chan[0].notif_index = 3;
        assert_eq!(fixture.token(), Ok(Some(TOKEN)));
        let expected: Vec<_> = writes(TOKEN, TIME_HIGH, TIME_LOW)
            .into_iter().map(|(offset, data)| (offset + 32, data)).collect();
        let mut events = expected_reads();
        events.extend(expected.iter().map(|(offset, data)| Event::Write(*offset, data.clone(), 0)));
        let io = fixture.io.borrow();
        assert_eq!(io.events, events);
        assert_eq!(io.notifier, expected_image(&expected, expected.len()));
    }

    #[test]
    fn absent_notifier_returns_token_without_writes_or_ptimer_reads() {
        let mut fixture = Fixture::new();
        fixture.gpu.objs.chan[0].err = 0;
        assert_eq!(fixture.token(), Ok(Some(TOKEN)));
        assert_no_io(&fixture);
    }

    #[test]
    fn pending_channel_has_no_token_or_io() {
        let mut fixture = Fixture::new();
        fixture.gpu.objs.chan[0].alloc_pending = true;
        assert_eq!(fixture.token(), Ok(None));
        assert_no_io(&fixture);
    }

    #[test]
    fn retired_channel_is_rejected_before_io() {
        let mut fixture = Fixture::new();
        fixture.gpu.objs.chan[0].host_retired = true;
        assert_eq!(fixture.token(), Err(ST_OBJECT_NOT_FOUND));
        assert_no_io(&fixture);
    }

    #[test]
    fn missing_short_and_overflowing_notifiers_are_not_touched() {
        for (mem, size, off) in [(0, 4096, 0), (1, 31, 0), (1, 4096, u64::MAX - 31)] {
            let mut fixture = Fixture::new();
            let ch = &mut fixture.gpu.objs.chan[0];
            ch.err_mem = mem;
            ch.err_size = size;
            ch.err_off = off;
            assert_eq!(fixture.token(), Ok(Some(TOKEN)));
            assert_no_io(&fixture);
        }
    }

    #[test]
    fn unaligned_status_is_written_last_in_a_separate_halfword() {
        for delta in 1..=3 {
            let mut fixture = Fixture::new();
            fixture.gpu.objs.chan[0].err_off = delta;
            assert_eq!(fixture.token(), Ok(Some(TOKEN)));
            let mut prefix = writes(TOKEN, TIME_HIGH, TIME_LOW)[0].1.clone();
            prefix.extend([0, 0]);
            let start = BASE as u64 + delta;
            let mut expected = expected_reads();
            expected.push(Event::Write(start, prefix, 0));
            expected.push(Event::Write(start + 14, vec![0xff, 0xff], 0));
            assert_eq!(fixture.io.borrow().events, expected);
        }
    }

    #[test]
    fn each_bridge_failure_propagates_the_error_and_never_completes_status() {
        for index in 0..2 {
            let mut fixture = Fixture::new();
            fixture.io.borrow_mut().fail_write = Some(index);
            assert_eq!(fixture.token(), Err(0x1f), "write {index}");
            assert_io(&fixture, Some(index));
        }
    }

    #[test]
    fn real_control_arm_publishes_token_only_on_success_and_forwards_errors() {
        for failure in [None, Some(0), Some(1)] {
            let mut fixture = Fixture::new();
            fixture.io.borrow_mut().fail_write = failure;
            let mut top = [0x3c; 64];
            let mut params = [0x9d; 16];
            assert_eq!(control(
                &mut fixture.gpu, CLIENT, CHANNEL, CLASS, COMMAND, &mut top, &mut params,
            ), Some(0));
            let mut expected_top = [0x3c; 64];
            let status: u32 = if failure.is_some() { 0x1f } else { 0 };
            expected_top[28..32].copy_from_slice(&status.to_le_bytes());
            let mut expected_params = [0x9d; 16];
            if failure.is_none() {
                expected_params[..4].copy_from_slice(&TOKEN.to_le_bytes());
            }
            assert_eq!(top, expected_top, "failure {failure:?}");
            assert_eq!(params, expected_params, "failure {failure:?}");
            assert_io(&fixture, failure);
        }
    }

    #[test]
    fn real_control_arm_handles_absent_notifier_without_io() {
        let mut fixture = Fixture::new();
        fixture.gpu.objs.chan[0].err = 0;
        let mut top = [0x3c; 64];
        let mut params = [0x9d; 4];
        assert_eq!(control(
            &mut fixture.gpu, CLIENT, CHANNEL, CLASS, COMMAND, &mut top, &mut params,
        ), Some(0));
        assert_eq!(u32::from_le_bytes(params), TOKEN);
        let mut expected_top = [0x3c; 64];
        expected_top[28..32].fill(0);
        assert_eq!(top, expected_top);
        assert_no_io(&fixture);
    }

    #[test]
    fn token_preserves_observed_runlist_byte_and_masks_chid_to_twelve_bits() {
        for (runlist, runlist_bits) in [(0, 0), (0x7f, 0x007f_0000), (0x80, 0x0080_0000), (0xff, 0x00ff_0000)] {
            for (chid, chid_bits) in [(0, 0), (0xfff, 0xfff), (0x1000, 0), (0x1234_5abc, 0xabc), (u32::MAX, 0xfff)] {
                let mut fixture = Fixture::new();
                fixture.gpu.objs.chan[0].err = 0;
                fixture.gpu.objs.chan[0].chid = chid;
                fixture.gpu.runlist[1] = runlist;
                let expected = runlist_bits | chid_bits;
                assert_eq!(fixture.token(), Ok(Some(expected)));
                assert_no_io(&fixture);
            }
        }
    }

    #[test]
    fn gb20x_adds_the_doorbell_bit_and_preserves_token_field_widths() {
        let mut fixture = Fixture::new();
        fixture.gpu.boot_id = BootId(Some(nv_rs_core::gpu::chip_arch::ArchFamily::Blackwell2));
        fixture.gpu.runlist[1] = 0xb5;
        fixture.gpu.objs.chan[0].chid = 0x1abc;
        let token = 0x40b5_0abc;
        assert_eq!(fixture.token(), Ok(Some(token)));
        let expected = writes(token, TIME_HIGH, TIME_LOW);
        assert_eq!(fixture.io.borrow().notifier, expected_image(&expected, expected.len()));
    }

    #[test]
    fn grouped_and_standalone_channels_select_their_runlist() {
        for (group, internal_slot) in [(GROUP, 0), (0, 1), (0, 0)] {
            for (engine, token) in [(0, TOKEN), (2, 0x0026_0abc)] {
                let mut fixture = Fixture::new();
                let channel = &mut fixture.gpu.objs.chan[0];
                channel.err = 0;
                channel.tsg = group;
                channel.internal_tsg_slot = internal_slot;
                if group != 0 || internal_slot != 0 {
                    fixture.gpu.objs.tsg[0].engine = engine;
                } else {
                    channel.engine = engine;
                }
                assert_eq!(fixture.token(), Ok(Some(token)),
                           "group={group}, internal_slot={internal_slot}, engine={engine}");
                assert_no_io(&fixture);
            }
        }
    }

    #[test]
    fn missing_channel_group_or_runlist_preserves_none_fallback_and_buffers() {
        for case in 0..7 {
            let mut fixture = Fixture::new();
            match case {
                0 => fixture.gpu.objs.chan.clear(),
                1 => fixture.gpu.objs.chan[0].client += 1,
                2 => fixture.gpu.objs.tsg.clear(),
                3 => fixture.gpu.objs.tsg[0].client += 1,
                4 => fixture.gpu.runlist_valid[1] = false,
                5 => fixture.gpu.objs.tsg[0].engine = fixture.gpu.runlist.len() as u32,
                6 => fixture.gpu.objs.tsg[0].engine = u32::MAX,
                _ => unreachable!(),
            }
            assert_eq!(fixture.token(), Ok(None), "case {case}");
            let mut top = [0x3c; 64];
            let mut params = [0x9d; 4];
            assert_eq!(control(
                &mut fixture.gpu, CLIENT, CHANNEL, CLASS, COMMAND, &mut top, &mut params,
            ), None, "case {case}");
            assert_eq!(top, [0x3c; 64]);
            assert_eq!(params, [0x9d; 4]);
            assert_no_io(&fixture);
        }
    }

    #[test]
    fn real_control_guards_reject_other_command_class_and_short_params() {
        for (command, class, length) in [(COMMAND ^ 1, CLASS, 4), (COMMAND, 0, 4), (COMMAND, CLASS, 3)] {
            let mut fixture = Fixture::new();
            let mut top = [0x3c; 64];
            let mut params = vec![0x9d; length];
            assert_eq!(control(
                &mut fixture.gpu, CLIENT, CHANNEL, class, command, &mut top, &mut params,
            ), None);
            assert_eq!(top, [0x3c; 64]);
            assert_eq!(params, vec![0x9d; length]);
            assert_no_io(&fixture);
        }
    }

    #[test]
    fn ptimer_rollover_retries_and_notifier_uses_the_stable_pair() {
        let mut fixture = Fixture::new();
        let reads = [
            (0x9410, 7), (0x9400, 0xffff_fff0), (0x9410, 8),
            (0x9410, 8), (0x9400, 0x1122_3344), (0x9410, 8),
        ];
        fixture.io.borrow_mut().reads = reads.into();
        assert_eq!(fixture.token(), Ok(Some(TOKEN)));
        let expected_writes = writes(TOKEN, 8, 0x1122_3344);
        let mut events: Vec<Event> = reads.into_iter().map(|(o, v)| Event::Read(o, v)).collect();
        events.extend(expected_writes.iter().map(|(o, v)| Event::Write(*o, v.clone(), 0)));
        let io = fixture.io.borrow();
        assert_eq!(io.events, events);
        assert!(io.reads.is_empty());
        assert_eq!(io.notifier, expected_image(&expected_writes, expected_writes.len()));
    }
}
'''


def make_harness(objects: str, route: str, topology: str, gsp: str) -> str:
    _, opening, end = unique_block(objects, mask_rust(objects), r"^[ \t]*impl\s+Objects\b", "impl Objects")
    objects_impl = objects[opening + 1:end - 1]
    engine_lookup = "\n".join(function(objects_impl, name) for name in ("channel_slot", "chan", "live_chan", "chan_tsg", "channel_engine"))
    # Use the actual topology with its mapping and doorbell policy, without
    # pulling in that module's independent test suite.
    topology, sep, _ = topology.partition("#[cfg(test)]\nmod tests")
    if not sep:
        raise ValueError("unexpected engine topology test boundary")
    fw_helpers = "\n".join(function(gsp, name) for name in ("wr32", "wr64", "notifier_prefix_tail"))
    return (
        "// Generated from production work-submit, PTIMER, notification and control sources.\n"
        + FIXTURE
        + "\nimpl Objects {\n" + engine_lookup + "\n}\n"
        + """
mod nv_rs_core {
    pub mod gpu {
        pub mod chip_arch {
            pub(crate) use crate::BootId;
            #[derive(Clone, Copy, PartialEq, Eq)] pub enum ArchFamily { Blackwell2 }
        }
        pub mod class_list_gmc {
            #[allow(dead_code)]
            pub trait Engines {
                fn in_fifo(&self, engine_type: u32) -> bool;
                fn in_caps(&self, engine_type: u32) -> bool;
            }
        }
        pub mod ga10x_gsp {
"""
        + function(gsp, "nv2080_to_rm_engine_type")
        + "\n}\n#[allow(dead_code)] pub mod gsp_engine_topology {\n" + topology + "\n}}}\n"
        + """
mod fw {
    pub const NV_NOTIFICATION_BYTES: usize = 16;
    pub enum Error { Truncated }
    type Result<T> = core::result::Result<T, Error>;
    pub fn write_vram_notification_ordered(
        _: impl FnMut(u64) -> core::result::Result<u32, ()>,
        _: impl FnMut(u64, u32) -> core::result::Result<(), ()>,
        _: u64, _: &[u8; NV_NOTIFICATION_BYTES],
    ) -> core::result::Result<(), ()> {
        panic!("system memory notifier must not route to VRAM");
    }
"""
        + fw_helpers + "\n}\n"
        + "mod objs { use super::*;\n" + function(objects, "ptimer") + "\n"
        + function(objects, "write_notifier_slot") + "\n"
        + function(objects, "work_submit_token") + "\n}\n"
        + "fn control(g: &mut Ga10xGpu, client: u32, object: u32, class: u32, cmd: u32, "
        + "top: &mut [u8], params: &mut [u8]) -> Option<i32> {\n"
        + "let m = ClassMeta { class };\nmatch cmd {\n" + control_arm(route)
        + "\n_ => {}\n}\nNone\n}\n" + TESTS
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo-root", type=Path, default=ROOT)
    parser.add_argument("--rustc", default="rustc", help="Rust compiler executable")
    parser.add_argument("--emit-only", type=Path, metavar="FILE", help="write the standalone harness without running tests")
    args = parser.parse_args()
    try:
        harness = make_harness(
            (args.repo_root / "src/nvidia/kernel/ga10x_objects.rs").read_text(),
            (args.repo_root / "src/nvidia/kernel/gsp_route.rs").read_text(),
            (args.repo_root / "src/nvidia/src/gpu/gsp_engine_topology.rs").read_text(),
            (args.repo_root / "src/nvidia/src/gpu/ga10x_gsp.rs").read_text(),
        )
        if args.emit_only is not None:
            args.emit_only.write_text(harness)
            print(f"Generated {args.emit_only}; Rust tests were not run.")
            return 0
    except (OSError, UnicodeError, ValueError) as error:
        print(f"Work-submit extraction failed: {error}", file=sys.stderr)
        return 2
    try:
        with tempfile.TemporaryDirectory(prefix="ga10x-work-submit-") as directory:
            source = Path(directory) / "work_submit.rs"
            binary = Path(directory) / "work-submit-tests"
            source.write_text(harness)
            compiled = subprocess.run(
                [args.rustc, "--edition=2024", "--test", "-D", "warnings", str(source), "-o", str(binary)],
                check=False, timeout=120,
            )
            if compiled.returncode:
                return compiled.returncode
            return subprocess.run([str(binary)], check=False, timeout=30).returncode
    except OSError as error:
        print(f"Rust work-submit tests could not run: {error}", file=sys.stderr)
        return 1
    except subprocess.TimeoutExpired as error:
        print(f"Rust work-submit test command timed out: {error.cmd}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
