#!/usr/bin/env python3
"""Run production runtime-owner and GA10x retirement functions with injected failures.

Usage: python3 test_nvdriver_failed_first_open.py GPU_OWNER_C GA10X_RS [--c-only]
Only OS/thread/firmware boundaries are mocked. Function bodies and slot definitions
are extracted from the input production files; selection/retirement is not copied.
"""

from __future__ import annotations

import argparse
from pathlib import Path
import re
import subprocess
import tempfile


def mask(source: str) -> str:
    output = list(source)
    i = 0
    while i < len(source):
        start = i
        if source.startswith('//', i):
            end = source.find('\n', i + 2)
            i = len(source) if end < 0 else end
        elif source.startswith('/*', i):
            end = source.find('*/', i + 2)
            if end < 0:
                raise ValueError('unterminated comment')
            i = end + 2
        elif source.startswith("&'static", i):
            i += len("&'static")
            continue
        elif source[i] in "\"'":
            quote = source[i]
            i += 1
            while i < len(source):
                if source[i] == '\\':
                    i += 2
                elif source[i] == quote:
                    i += 1
                    break
                else:
                    i += 1
            else:
                raise ValueError('unterminated literal')
        else:
            i += 1
            continue
        for at in range(start, min(i, len(source))):
            if output[at] not in '\r\n':
                output[at] = ' '
    return ''.join(output)


def block_end(masked: str, start: int, left: str, right: str) -> int:
    if start < 0 or masked[start] != left:
        raise ValueError(f'missing {left}')
    depth = 0
    for i in range(start, len(masked)):
        if masked[i] == left:
            depth += 1
        elif masked[i] == right:
            depth -= 1
            if not depth:
                return i + 1
    raise ValueError(f'unclosed {left}')


def c_function(source: str, result: str, name: str) -> str:
    masked = mask(source)
    definitions = []
    for match in re.finditer(rf'^(?:static\s+)?{result}[ \t]+{name}[ \t]*\(', masked, re.M):
        end = block_end(masked, match.end() - 1, '(', ')')
        while end < len(masked) and masked[end].isspace():
            end += 1
        if masked[end] == ';':
            continue
        definitions.append((match.start(), block_end(masked, end, '{', '}')))
    if len(definitions) != 1:
        raise ValueError(f'{name}: expected one definition, found {len(definitions)}')
    start, end = definitions[0]
    return source[start:end]


def rust_function(source: str, name: str) -> str:
    masked = mask(source)
    found = list(re.finditer(rf'\bfn\s+{name}\s*\(', masked))
    if len(found) != 1:
        raise ValueError(f'{name}: expected one definition, found {len(found)}')
    match = found[0]
    start = source.rfind('\n', 0, match.start()) + 1
    end = block_end(masked, match.end() - 1, '(', ')')
    opening = masked.find('{', end)
    return source[start:block_end(masked, opening, '{', '}')]


def definition(source: str, prefix: str, block: bool = False) -> str:
    masked = mask(source)
    found = list(re.finditer(rf'^{re.escape(prefix)}\b', masked, re.M))
    if len(found) != 1:
        raise ValueError(f'{prefix}: expected one definition, found {len(found)}')
    start = found[0].start()
    if block:
        end = block_end(masked, masked.find('{', start), '{', '}')
        if masked[end:end+1] == ';':
            end += 1
    else:
        stack = []
        matching = {')': '(', ']': '[', '}': '{'}
        for at in range(start, len(masked)):
            token = masked[at]
            if token in '([{':
                stack.append(token)
            elif token in matching:
                if not stack or stack.pop() != matching[token]:
                    raise ValueError(f'unbalanced definition: {prefix}')
            elif token == ';' and not stack:
                end = at + 1
                break
        else:
            raise ValueError(f'unterminated definition: {prefix}')
    return source[start:end]


C_FIXTURE = r'''
#include <assert.h>
#include <errno.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>

typedef uint32_t u32;
typedef int spinlock_t;
#define atomic_set(counter, n) ((counter)->value = (n))
#define completion_done(completion) ((completion)->done != 0)
#define nv_rs_pci_is_suspended(pci) false
#define nv_rs_pci_is_pm_resume_caller(pci) false
#define nv_rs_pci_is_pm_resuming_current(pci) false
#define nv_rs_pci_pm_resume_set_rt_task(pci, task) assert(false)
#define nv_rs_gpu_pm_is_runtime_suspended(gpu) false
#define nv_rs_gpu_pm_is_suspended(gpu) false
#define dev_err dev_warn
#define complete_all complete
#define reinit_completion init_completion
#define wake_up_all wake_up
#define nv_rs_gpu_pm_has_resume_failed(gpu) false
typedef struct { int value; } atomic_t;
typedef struct { int value; } wait_queue_head_t;
struct mutex { bool held; };
struct completion { unsigned done; };
struct delayed_work { int unused; };
struct miscdevice { int unused; };
struct device { int unused; };
struct inode { int unused; };
struct file { void *private_data; };
struct nv_rs_gpu_key { int unused; };
enum nv_rs_gpu_open_mode { NV_RS_GPU_OPEN_STANDALONE, NV_RS_GPU_OPEN_RMAPI, NV_RS_GPU_OPEN_INVENTORY };
struct nv_rs_pci { u32 gpu_id; struct device dev; };
struct task_struct { int refs; int (*fn)(void *); void *data; };
@@OWNER_STRUCT@@

#define NV_RS_MAX_RUNTIME_OWNERS 32
#define container_of(pointer, type, member) ((type *)((char *)(pointer) - offsetof(type, member)))
#define READ_ONCE(value) (value)
#define WRITE_ONCE(target, value) do { (target) = (value); observe_write(&(target)); } while (0)
#define smp_store_release(target, value) (*(target) = (value))
#define smp_load_acquire(target) (*(target))
#define smp_mb__after_atomic() ((void)0)
#define IS_ERR(pointer) ((uintptr_t)(pointer) >= (uintptr_t)-4095)
#define PTR_ERR(pointer) ((int)(intptr_t)(pointer))
#define msecs_to_jiffies(value) ((unsigned long)(value))
#define time_after_eq(a, b) ((a) >= (b))
#define time_before(a, b) ((a) < (b))
#define dev_warn(device, ...) do { (void)(device); warnings++; } while (0)

static struct nv_rs_gpu_owner owner;
static struct nv_rs_pci pci;
static struct task_struct task_storage[8];
static struct mutex runtime_owner_lock;
static struct nv_rs_gpu_owner *nv_rs_runtime_owners[NV_RS_MAX_RUNTIME_OWNERS];
static struct task_struct *nv_rs_runtime_tasks[NV_RS_MAX_RUNTIME_OWNERS];
static bool runtime_engines = true;
static bool pending_next, mock_pending, check_query_window, check_task_clear;
static int first_open_result, create_error, power_error, retry_result;
static int first_opens, creates, joins, gets, task_puts, pci_refs, power_refs;
static int queries, retries, previous_retry_error, admissions, warnings;
static unsigned long jiffies;
static int open_gpu(struct inode *, struct file *);
bool nv_rs_gpu_owner_runtime_active(struct nv_rs_gpu_owner *);

static void mutex_lock(struct mutex *lock) { assert(!lock->held); lock->held = true; }
static bool mutex_trylock(struct mutex *lock) { if (lock->held) return false; lock->held = true; return true; }
static void mutex_unlock(struct mutex *lock) { assert(lock->held); lock->held = false; }
static void atomic_inc(atomic_t *value) { value->value++; }
static void atomic_dec(atomic_t *value) { assert(value->value > 0); value->value--; }
static int atomic_read(atomic_t *value) { return value->value; }
static void init_completion(struct completion *done) { done->done = 0; }
static void complete(struct completion *done) { done->done++; }
static void wait_for_completion(struct completion *done) { assert(done->done); done->done--; }
static bool try_wait_for_completion(struct completion *done) { if (!done->done) return false; done->done--; return true; }
static unsigned long wait_for_completion_timeout(struct completion *done, unsigned long timeout)
{
    if (try_wait_for_completion(done)) return 1;
    jiffies += timeout;
    return 0;
}
static void init_waitqueue_head(wait_queue_head_t *queue) { queue->value = 0; }
static void wake_up(wait_queue_head_t *queue) { queue->value++; }
static void msleep(unsigned int amount) { jiffies += amount; }
static struct device *nv_rs_pci_device(struct nv_rs_pci *card) { return &card->dev; }
u32 nv_rs_pci_gpu_id(struct nv_rs_pci *card) { return card->gpu_id; }
static struct nv_rs_pci *nv_rs_gpu_owner_pci_get(struct nv_rs_gpu_owner *value)
{
    if (!value->pci) return NULL;
    pci_refs++;
    return value->pci;
}
static int nv_rs_pci_power_get(struct nv_rs_pci *card)
{
    assert(card == &pci && !owner.runtime_lock.held);
    if (power_error) return power_error;
    power_refs++;
    return 0;
}
static void nv_rs_pci_power_put(struct nv_rs_pci *card)
{
    assert(card == &pci && !owner.runtime_lock.held && power_refs > 0);
    power_refs--;
}
static void nv_rs_pci_put(struct nv_rs_pci *card) { assert(card == &pci && pci_refs > 0); pci_refs--; }
static int nv_rs_rmapi_owner_open_begin(struct nv_rs_gpu_owner *value) { assert(value == &owner); admissions++; return 0; }
static void nv_rs_rmapi_owner_open_end(int minor) { assert(minor == 0 && admissions > 0); admissions--; }
static void nv_rs_open_trace(const char *where) { (void)where; }
static int nv_rs_gpu_first_open(const struct nv_rs_gpu_key *key, bool inventory)
{
    assert(key == &owner.key && !inventory);
    first_opens++;
    mock_pending = pending_next;
    return first_open_result;
}
static struct task_struct *kthread_create(int (*fn)(void *), void *data, const char *format, int slot)
{
    struct task_struct *task;
    (void)format;
    assert(slot >= 0 && slot < NV_RS_MAX_RUNTIME_OWNERS && creates < 8);
    creates++;
    if (create_error) return (void *)(intptr_t)create_error;
    task = &task_storage[creates - 1];
    *task = (struct task_struct){ .refs = 1, .fn = fn, .data = data };
    return task;
}
static void get_task_struct(struct task_struct *task) { assert(task->refs > 0); task->refs++; gets++; }
static void put_task_struct(struct task_struct *task) { assert(task->refs > 0); task->refs--; task_puts++; }
static int wake_up_process(struct task_struct *task)
{
    int result = task->fn(task->data);
    assert(result == first_open_result && task->refs > 0);
    task->refs--; /* The mock scheduler releases its exited worker reference. */
    return 1;
}
static int kthread_stop(struct task_struct *task) { assert(task->refs > 0); joins++; return 0; }
static int diagnostic_open(void)
{
    struct file file = { .private_data = &owner.open_device };
    return open_gpu(NULL, &file);
}
bool nv_rs_ga10x_runtime_stop_pending(u32 gpu_id)
{
    assert(gpu_id == pci.gpu_id && owner.runtime_lock.held);
    queries++;
    if (check_query_window) {
        int count = first_opens;
        assert(owner.runtime_task != NULL);
        assert(diagnostic_open() == -EBUSY && first_opens == count);
    }
    return mock_pending;
}
int nv_rs_ga10x_retry_runtime_stop(u32 gpu_id, int previous_error)
{
    assert(gpu_id == pci.gpu_id && owner.runtime_lock.held && !owner.runtime_task);
    retries++;
    previous_retry_error = previous_error;
    if (!retry_result) mock_pending = false;
    return retry_result;
}
static void observe_write(void *target)
{
    if (target == &owner.runtime_task && !owner.runtime_task && check_task_clear) {
        int count = first_opens;
        assert(owner.runtime_stopping && nv_rs_gpu_owner_runtime_active(&owner));
        assert(diagnostic_open() == -EBUSY && first_opens == count);
    }
}

@@C_FUNCTIONS@@

static void reset(void)
{
    memset(&owner, 0, sizeof(owner));
    memset(&pci, 0, sizeof(pci));
    memset(task_storage, 0, sizeof(task_storage));
    memset(nv_rs_runtime_owners, 0, sizeof(nv_rs_runtime_owners));
    memset(nv_rs_runtime_tasks, 0, sizeof(nv_rs_runtime_tasks));
    runtime_owner_lock.held = false;
    pci.gpu_id = 7;
    owner.pci = &pci;
    owner.open_mode = NV_RS_GPU_OPEN_RMAPI;
    runtime_engines = true;
    first_open_result = -ENOENT;
    create_error = power_error = retry_result = 0;
    first_opens = creates = joins = gets = task_puts = pci_refs = power_refs = 0;
    queries = retries = previous_retry_error = admissions = warnings = 0;
    pending_next = mock_pending = check_query_window = check_task_clear = false;
    jiffies = 0;
}
static void assert_balanced(void)
{
    assert(!owner.runtime_lock.held && !runtime_owner_lock.held);
    assert(!owner.runtime_starting.value && !pci_refs && !power_refs && !admissions);
    for (int i = 0; i < NV_RS_MAX_RUNTIME_OWNERS; i++) {
        assert(!nv_rs_runtime_owners[i] && !nv_rs_runtime_tasks[i]);
    }
}
static void clean_boot_failure_can_retry(void)
{
    reset();
    assert(nv_rs_gpu_owner_runtime_start(&owner) == -ENOENT);
    assert(!owner.runtime_task && !owner.runtime_stop_error && !owner.runtime_stopping);
    assert(!nv_rs_gpu_owner_runtime_active(&owner));
    first_open_result = -ENOMEM;
    assert(nv_rs_gpu_owner_runtime_start(&owner) == -ENOMEM);
    assert(first_opens == 2 && creates == 2 && joins == 2 && gets == task_puts);
    assert(nv_rs_gpu_owner_runtime_stop(&owner) == 0 && retries == 0);
    assert(diagnostic_open() == -ENOMEM && first_opens == 3);
    assert_balanced();
}
static void success_without_park_is_boot_failure(void)
{
    reset();
    first_open_result = 0;
    assert(nv_rs_gpu_owner_runtime_start(&owner) == -EIO);
    assert(!owner.runtime_stop_error && !owner.runtime_stopping && !owner.runtime_started);
    assert(!nv_rs_gpu_owner_runtime_active(&owner));
    assert_balanced();
}
static void stale_error_also_blocks_reclaim(void)
{
    reset();
    owner.runtime_stop_error = -EIO;
    assert(nv_rs_gpu_owner_runtime_start(&owner) == -EBUSY);
    assert(!creates && !first_opens && owner.runtime_stop_error == -EIO);
    assert_balanced();
}
static void create_and_power_failures_balance_refs(void)
{
    reset();
    create_error = -ENOMEM;
    assert(nv_rs_gpu_owner_runtime_start(&owner) == -ENOMEM);
    assert(creates == 1 && !first_opens && !gets && !queries);
    assert_balanced();
    reset();
    power_error = -EAGAIN;
    assert(nv_rs_gpu_owner_runtime_start(&owner) == -EAGAIN);
    assert(!creates && !queries);
    assert_balanced();
}
static void bounded_worker_timeout_stays_owned(void)
{
    reset();
    task_storage[0].refs = 1;
    owner.runtime_task = &task_storage[0];
    owner.runtime_started = true;
    assert(!nv_rs_gpu_owner_runtime_stop_bounded(&owner, 5));
    assert(owner.runtime_task && owner.runtime_stopping && !owner.runtime_started);
    assert(nv_rs_gpu_owner_runtime_active(&owner) && !joins && !retries);
    assert(nv_rs_gpu_owner_runtime_start(&owner) == -EBUSY);
    complete(&owner.runtime_stopped);
    owner.runtime_stop_error = -EIO;
    assert(nv_rs_gpu_owner_runtime_start(&owner) == -EBUSY);
    assert(!owner.runtime_task && owner.runtime_stopping && owner.runtime_stop_error == -EIO);
    assert(joins == 1 && task_puts == 1 && !creates);
    assert_balanced();
}
static void completed_clean_worker_can_reclaim(void)
{
    reset();
    task_storage[0].refs = 1;
    owner.runtime_task = &task_storage[0];
    owner.runtime_stopping = true;
    complete(&owner.runtime_stopped);
    mutex_lock(&owner.runtime_lock);
    assert(nv_rs_gpu_owner_runtime_reclaim_locked(&owner));
    mutex_unlock(&owner.runtime_lock);
    assert(!owner.runtime_task && !owner.runtime_stopping && joins == 1 && task_puts == 1);
    assert_balanced();
}
static void bounded_lock_wait_is_finite(void)
{
    reset();
    owner.runtime_lock.held = true;
    assert(!nv_rs_gpu_owner_runtime_stop_bounded(&owner, 5));
    assert(jiffies >= 5 && owner.runtime_lock.held && !retries && !joins);
    owner.runtime_lock.held = false;
    assert_balanced();
}
#ifndef NV_RS_PCI_TEST_EDU
static void retained_boot_failure_requires_retirement(void)
{
    reset();
    first_open_result = -EIO;
    pending_next = check_query_window = check_task_clear = true;
    assert(nv_rs_gpu_owner_runtime_start(&owner) == -EIO);
    check_task_clear = check_query_window = false;
    assert(queries == 1 && owner.runtime_stop_error == -EIO);
    assert(owner.runtime_stopping && !owner.runtime_task && !owner.runtime_started);
    assert(nv_rs_gpu_owner_runtime_active(&owner));
    assert(nv_rs_gpu_owner_runtime_start(&owner) == -EBUSY);
    assert(diagnostic_open() == -EBUSY && first_opens == 1 && creates == 1);
    assert(!nv_rs_gpu_owner_runtime_stop_bounded(&owner, 100));
    assert(!retries && owner.runtime_stopping && owner.runtime_stop_error == -EIO);
    retry_result = -EAGAIN;
    assert(nv_rs_gpu_owner_runtime_stop(&owner) == -EAGAIN);
    assert(retries == 1 && previous_retry_error == -EIO && owner.runtime_stopping);
    retry_result = 0;
    assert(nv_rs_gpu_owner_runtime_stop(&owner) == 0);
    assert(retries == 2 && previous_retry_error == -EAGAIN);
    assert(!owner.runtime_stopping && !owner.runtime_stop_error && !mock_pending);
    pending_next = false;
    first_open_result = -ENOENT;
    assert(nv_rs_gpu_owner_runtime_start(&owner) == -ENOENT && creates == 2);
    assert(!owner.runtime_stop_error && !nv_rs_gpu_owner_runtime_active(&owner));
    assert_balanced();
}
#endif
int main(void)
{
    clean_boot_failure_can_retry();
    success_without_park_is_boot_failure();
#ifndef NV_RS_PCI_TEST_EDU
    retained_boot_failure_requires_retirement();
#endif
    stale_error_also_blocks_reclaim();
    create_and_power_failures_balance_refs();
    bounded_worker_timeout_stays_owned();
    completed_clean_worker_can_reclaim();
    bounded_lock_wait_is_finite();
#ifndef NV_RS_PCI_TEST_EDU
    puts("production C runtime: 8 scenarios passed");
#else
    puts("production C runtime EDU: 7 scenarios passed");
#endif
    return 0;
}
'''


RUST_FIXTURE = r'''
use core::ffi::c_void;
use core::ptr;
use core::sync::atomic::{AtomicBool, AtomicI32, AtomicPtr, AtomicU32, AtomicU64, AtomicUsize, Ordering};
use std::sync::Mutex;
const EBUSY: i32 = -16;
const EIO: i32 = -5;
unsafe fn nv_rs_acpi_invalidate_gpu(_: u32) { assert!(LOCKED.load(Ordering::SeqCst)); }
mod rmapi_node {
    pub unsafe fn on_ga10x_dma_quiesced(_: u32) {
        assert!(super::LOCKED.load(super::Ordering::SeqCst));
    }
}
mod uvm_interface_ffi {
    pub fn notify_backing_retirement() {
        assert!(super::LOCKED.load(super::Ordering::SeqCst));
    }
}
static LOCKED: AtomicBool = AtomicBool::new(false);
static TEARDOWN_ERROR: AtomicI32 = AtomicI32::new(0);
static RUSD_UNLINK_ERROR: AtomicI32 = AtomicI32::new(0);
static RUSD_UNLINK_CALLS: AtomicU32 = AtomicU32::new(0);
static EVENTS: Mutex<Vec<(&str, u32)>> = Mutex::new(Vec::new());
static ROUTES: Mutex<Vec<u32>> = Mutex::new(Vec::new());
struct Ga10xGpu {
    gpu_id: u32,
    pci: *mut c_void,
    gmc_dsn: u64,
    gmc_rearm_on_clean_stop: bool,
    rusd_linked: bool,
    rusd_may_be_linked: bool,
    rusd_unlink_attempted: bool,
}
impl Ga10xGpu {
    @@RUSD_UNLINK@@

    // The RUSD helper is production code; the firmware stop remains an injected boundary.
    fn teardown(&mut self) -> Result<(), i32> {
        assert!(LOCKED.load(Ordering::SeqCst));
        self.rusd_unlink();
        EVENTS.lock().unwrap().push(("teardown", self.gpu_id));
        match TEARDOWN_ERROR.load(Ordering::SeqCst) { 0 => Ok(()), error => Err(error) }
    }
    fn internal_control(&mut self, command: u32, _params: &mut [u8]) -> Result<(), i32> {
        assert!(LOCKED.load(Ordering::SeqCst));
        assert_eq!(command, nv_rs_core::rmapi::rusd::cmd_init_user_shared_data());
        RUSD_UNLINK_CALLS.fetch_add(1, Ordering::SeqCst);
        match RUSD_UNLINK_ERROR.load(Ordering::SeqCst) { 0 => Ok(()), error => Err(error) }
    }
}
mod nv_rs_core {
    pub mod rmapi {
        pub mod rusd {
            // Byte encoding has its own core tests. This boundary checks the unlink's intent.
            pub fn init_params(link: bool, dma: u64) -> [u8; 0] {
                assert!(!link);
                assert_eq!(dma, 0);
                []
            }
            pub fn cmd_init_user_shared_data() -> u32 { 0x2080_0afe }
        }
    }
}
impl Drop for Ga10xGpu {
    fn drop(&mut self) {
        assert!(LOCKED.load(Ordering::SeqCst));
        EVENTS.lock().unwrap().push(("drop", self.gpu_id));
    }
}
struct Heap<T> { _value: Box<T> }
impl<T> Heap<T> {
    unsafe fn from_raw(value: *mut T) -> Option<Self> {
        if value.is_null() { None } else { Some(Self { _value: unsafe { Box::from_raw(value) } }) }
    }
}
unsafe fn nv_rs_rmapi_node_lock() {
    assert!(!LOCKED.swap(true, Ordering::SeqCst));
    EVENTS.lock().unwrap().push(("lock", 0));
}
unsafe fn nv_rs_rmapi_node_unlock() {
    assert!(LOCKED.swap(false, Ordering::SeqCst));
    EVENTS.lock().unwrap().push(("unlock", 0));
}
unsafe fn nv_rs_uvm_vid_area_ending(gpu_id: u32) {
    assert!(LOCKED.load(Ordering::SeqCst));
    assert!(nv_rs_ga10x_runtime_stop_pending(gpu_id));
    EVENTS.lock().unwrap().push(("uvm_end", gpu_id));
}
mod gsp_route {
    pub fn unpublish_fast_semsurf_gpu(gpu_id: u32) {
        assert!(super::LOCKED.load(super::Ordering::SeqCst));
        assert!(super::nv_rs_ga10x_runtime_stop_pending(gpu_id));
        super::EVENTS.lock().unwrap().push(("unpublish", gpu_id));
    }
    pub fn forget_gpu(gpu_id: u32, gpu_nice: Option<()>) {
        assert!(gpu_nice.is_none() && super::LOCKED.load(super::Ordering::SeqCst));
        assert!(!super::nv_rs_ga10x_runtime_stop_pending(gpu_id));
        super::EVENTS.lock().unwrap().push(("forget", gpu_id));
        super::ROUTES.lock().unwrap().retain(|id| *id != gpu_id);
    }
}
mod ga10x_gsp {
    pub fn retry_ga100_hbm_baseline_restore(_: *mut core::ffi::c_void, _: u32) -> bool {
        panic!("fixture has no pending HBM restore")
    }
    pub fn note(pci: *mut core::ffi::c_void, _what: &'static [u8], gpu: u64, b: u64, c: u64, d: u64) {
        assert!(super::LOCKED.load(super::Ordering::SeqCst));
        assert_eq!(pci, super::fake_pci(gpu as u32));
        assert_eq!((b, c, d), (0, 0, 0));
        super::EVENTS.lock().unwrap().push(("rearm", gpu as u32));
    }
}
@@RUST_DEFINITIONS@@
@@RUST_FUNCTIONS@@

fn reset() {
    assert!(!LOCKED.swap(true, Ordering::SeqCst));
    for slot in SLOTS.iter() {
        drop(unsafe { Heap::from_raw(slot.gpu.swap(ptr::null_mut(), Ordering::SeqCst)) });
        slot.rusd_session.store(0, Ordering::SeqCst);
        slot.gpu_id.store(0, Ordering::SeqCst);
        slot.state.store(FREE, Ordering::SeqCst);
    }
    for (id, dsn) in GMC_TRIED_ID.iter().zip(GMC_TRIED_DSN.iter()) {
        id.store(0, Ordering::SeqCst);
        dsn.store(0, Ordering::SeqCst);
    }
    LOCKED.store(false, Ordering::SeqCst);
    TEARDOWN_ERROR.store(0, Ordering::SeqCst);
    RUSD_UNLINK_ERROR.store(0, Ordering::SeqCst);
    RUSD_UNLINK_CALLS.store(0, Ordering::SeqCst);
    EVENTS.lock().unwrap().clear();
    ROUTES.lock().unwrap().clear();
}
fn fake_pci(gpu_id: u32) -> *mut c_void {
    // An opaque identity for the logging boundary; never dereferenced.
    (gpu_id as usize + 1) as *mut c_void
}
fn install(index: usize, gpu_id: u32, state: u32) {
    install_gmc(index, gpu_id, state, 0, false);
}
fn install_gmc(index: usize, gpu_id: u32, state: u32, dsn: u64, rearm_on_clean_stop: bool) {
    assert!(SLOTS[index].gpu.load(Ordering::SeqCst).is_null());
    SLOTS[index].gpu_id.store(gpu_id, Ordering::Relaxed);
    SLOTS[index].gpu.store(Box::into_raw(Box::new(Ga10xGpu {
        gpu_id,
        pci: fake_pci(gpu_id),
        gmc_dsn: dsn,
        gmc_rearm_on_clean_stop: rearm_on_clean_stop,
        rusd_linked: false,
        rusd_may_be_linked: false,
        rusd_unlink_attempted: false,
    })), Ordering::Relaxed);
    SLOTS[index].state.store(state, Ordering::Release);
    ROUTES.lock().unwrap().push(gpu_id);
}
#[test]
fn prepare_reload_keeps_the_owner_until_retirement() {
    reset();
    install(0, 7, ACTIVE);
    let pointer = SLOTS[0].gpu.load(Ordering::Acquire);
    TEARDOWN_ERROR.store(-16, Ordering::SeqCst);
    unsafe { nv_rs_rmapi_node_lock() };
    assert_eq!(prepare_reload(7), Err(-16));
    unsafe { nv_rs_rmapi_node_unlock() };
    assert!(nv_rs_ga10x_runtime_stop_pending(7));
    assert_eq!(SLOTS[0].gpu.load(Ordering::Acquire), pointer);
    TEARDOWN_ERROR.store(0, Ordering::SeqCst);
    assert_eq!(nv_rs_ga10x_retry_runtime_stop(7, -16), 0);
    assert!(!nv_rs_ga10x_runtime_stop_pending(7));
}
#[test]
fn query_matches_only_ending_for_target_gpu() {
    reset();
    assert!(!nv_rs_ga10x_runtime_stop_pending(7));
    install(0, 7, BOOTING);
    assert!(!nv_rs_ga10x_runtime_stop_pending(7));
    SLOTS[0].rusd_session.store(42, Ordering::Release);
    SLOTS[0].state.store(ACTIVE, Ordering::Release);
    assert_eq!(rusd_session(7), 42);
    assert!(!nv_rs_ga10x_runtime_stop_pending(7));
    SLOTS[0].state.store(ENDING, Ordering::Release);
    assert_eq!(rusd_session(7), 0);
    assert!(nv_rs_ga10x_runtime_stop_pending(7));
    assert!(!nv_rs_ga10x_runtime_stop_pending(8));
    SLOTS[0].state.store(FREE, Ordering::Release);
    assert!(!nv_rs_ga10x_runtime_stop_pending(7));
    assert!(EVENTS.lock().unwrap().is_empty());
}
#[test]
fn no_pending_preserves_non_ga10x_error_without_teardown() {
    reset();
    install(0, 8, ENDING);
    assert_eq!(nv_rs_ga10x_retry_runtime_stop(7, -5), -5);
    assert_eq!(*EVENTS.lock().unwrap(), vec![("lock", 0), ("unlock", 0)]);
    assert_eq!(*ROUTES.lock().unwrap(), vec![8]);
    assert!(nv_rs_ga10x_runtime_stop_pending(8));
}
#[test]
fn failed_retry_preserves_owner_and_route_then_success_forgets_under_lock() {
    reset();
    install(0, 7, ENDING);
    let pointer = SLOTS[0].gpu.load(Ordering::Acquire);
    TEARDOWN_ERROR.store(-16, Ordering::SeqCst);
    assert_eq!(nv_rs_ga10x_retry_runtime_stop(7, -5), -16);
    assert_eq!(SLOTS[0].gpu.load(Ordering::Acquire), pointer);
    assert!(nv_rs_ga10x_runtime_stop_pending(7));
    assert_eq!(*ROUTES.lock().unwrap(), vec![7]);
    assert_eq!(*EVENTS.lock().unwrap(), vec![("lock", 0), ("uvm_end", 7), ("unpublish", 7), ("teardown", 7), ("unlock", 0)]);
    EVENTS.lock().unwrap().clear();
    TEARDOWN_ERROR.store(0, Ordering::SeqCst);
    assert_eq!(nv_rs_ga10x_retry_runtime_stop(7, -16), 0);
    assert!(SLOTS[0].gpu.load(Ordering::Acquire).is_null());
    assert_eq!(SLOTS[0].state.load(Ordering::Acquire), FREE);
    assert!(ROUTES.lock().unwrap().is_empty());
    assert_eq!(*EVENTS.lock().unwrap(), vec![("lock", 0), ("uvm_end", 7), ("unpublish", 7), ("teardown", 7), ("drop", 7), ("forget", 7), ("unlock", 0)]);
    assert!(!LOCKED.load(Ordering::SeqCst));
}
#[test]
fn successful_retry_leaves_other_gpu_owner_and_routes_intact() {
    reset();
    install(0, 7, ENDING);
    install(1, 8, ENDING);
    let other = SLOTS[1].gpu.load(Ordering::Acquire);
    assert_eq!(nv_rs_ga10x_retry_runtime_stop(7, -5), 0);
    assert!(!nv_rs_ga10x_runtime_stop_pending(7));
    assert!(nv_rs_ga10x_runtime_stop_pending(8));
    assert_eq!(SLOTS[1].gpu.load(Ordering::Acquire), other);
    assert_eq!(*ROUTES.lock().unwrap(), vec![8]);
}
#[test]
fn active_and_booting_slots_are_not_retired_by_retry() {
    reset();
    install(0, 7, ACTIVE);
    assert_eq!(nv_rs_ga10x_retry_runtime_stop(7, -5), -5);
    SLOTS[0].state.store(BOOTING, Ordering::Release);
    assert_eq!(nv_rs_ga10x_retry_runtime_stop(7, -5), -5);
    assert_eq!(*EVENTS.lock().unwrap(), vec![("lock", 0), ("unlock", 0), ("lock", 0), ("unlock", 0)]);
    assert_eq!(*ROUTES.lock().unwrap(), vec![7]);
}
#[test]
fn empty_ending_slot_still_forgets_route_after_end() {
    reset();
    assert!(!gmc_tried_before(7, 0x42));
    SLOTS[0].gpu_id.store(7, Ordering::Relaxed);
    SLOTS[0].state.store(ENDING, Ordering::Release);
    ROUTES.lock().unwrap().push(7);
    assert_eq!(nv_rs_ga10x_retry_runtime_stop(7, -5), 0);
    assert_eq!(SLOTS[0].state.load(Ordering::Acquire), FREE);
    assert!(ROUTES.lock().unwrap().is_empty());
    assert_eq!(*EVENTS.lock().unwrap(), vec![("lock", 0), ("uvm_end", 7), ("unpublish", 7), ("forget", 7), ("unlock", 0)]);
    assert!(gmc_tried_before(7, 0x42));
}
#[test]
fn failed_start_owner_retirement_never_rearms_the_gmc_attempt() {
    reset();
    let dsn = 0x1234_5678_90ab_cdef;
    assert!(!gmc_tried_before(7, dsn));
    install_gmc(0, 7, ENDING, dsn, false);
    let pointer = SLOTS[0].gpu.load(Ordering::Acquire);

    TEARDOWN_ERROR.store(-16, Ordering::SeqCst);
    assert_eq!(nv_rs_ga10x_retry_runtime_stop(7, -5), -16);
    assert_eq!(SLOTS[0].gpu.load(Ordering::Acquire), pointer);
    assert!(nv_rs_ga10x_runtime_stop_pending(7));
    assert!(gmc_tried_before(7, dsn));
    assert_eq!(*ROUTES.lock().unwrap(), vec![7]);

    TEARDOWN_ERROR.store(0, Ordering::SeqCst);
    assert_eq!(nv_rs_ga10x_retry_runtime_stop(7, -16), 0);
    assert!(SLOTS[0].gpu.load(Ordering::Acquire).is_null());
    assert_eq!(SLOTS[0].state.load(Ordering::Acquire), FREE);
    assert!(ROUTES.lock().unwrap().is_empty());
    assert!(gmc_tried_before(7, dsn), "retiring failed boot ownership must not grant another boot");
    assert!(!EVENTS.lock().unwrap().iter().any(|(name, _)| *name == "rearm"));
}
#[test]
fn successful_gmc_owner_rearms_only_after_teardown_and_preserves_other_gpu() {
    reset();
    let dsn = 0x2345_6789_abcd_ef01;
    let other_dsn = 0x3456_789a_bcde_f012;
    assert!(!gmc_tried_before(7, dsn));
    assert!(!gmc_tried_before(8, other_dsn));
    install_gmc(0, 7, ACTIVE, dsn, true);
    install_gmc(1, 8, ENDING, other_dsn, false);
    let pointer = SLOTS[0].gpu.load(Ordering::Acquire);
    let other = SLOTS[1].gpu.load(Ordering::Acquire);

    TEARDOWN_ERROR.store(-16, Ordering::SeqCst);
    unsafe { nv_rs_rmapi_node_lock() };
    assert_eq!(end(7, false), Err(-16));
    unsafe { nv_rs_rmapi_node_unlock() };
    assert_eq!(SLOTS[0].gpu.load(Ordering::Acquire), pointer);
    assert!(nv_rs_ga10x_runtime_stop_pending(7));
    assert!(gmc_tried_before(7, dsn));
    assert!(gmc_tried_before(8, other_dsn));
    assert_eq!(*EVENTS.lock().unwrap(), vec![("lock", 0), ("uvm_end", 7), ("unpublish", 7), ("teardown", 7), ("unlock", 0)]);

    EVENTS.lock().unwrap().clear();
    TEARDOWN_ERROR.store(0, Ordering::SeqCst);
    assert_eq!(nv_rs_ga10x_retry_runtime_stop(7, -16), 0);
    assert_eq!(*EVENTS.lock().unwrap(), vec![
        ("lock", 0), ("uvm_end", 7), ("unpublish", 7), ("teardown", 7), ("rearm", 7), ("drop", 7), ("forget", 7), ("unlock", 0)
    ]);
    assert!(SLOTS[0].gpu.load(Ordering::Acquire).is_null());
    assert_eq!(SLOTS[0].state.load(Ordering::Acquire), FREE);
    assert!(!gmc_tried_before(7, dsn), "a confirmed stop of a successful boot permits a new attempt");
    assert!(gmc_tried_before(8, other_dsn));
    assert_eq!(SLOTS[1].gpu.load(Ordering::Acquire), other);
    assert!(nv_rs_ga10x_runtime_stop_pending(8));
    assert_eq!(*ROUTES.lock().unwrap(), vec![8]);
}
#[test]
fn clean_stop_uses_captured_identity_without_rearming_a_replacement_card() {
    reset();
    let original_dsn = 0x1234_5678;
    let replacement_dsn = 0x8765_4321;
    assert!(!gmc_tried_before(7, original_dsn));
    install_gmc(0, 7, ENDING, original_dsn, true);
    assert!(!gmc_tried_before(7, replacement_dsn));

    assert_eq!(nv_rs_ga10x_retry_runtime_stop(7, -5), 0);
    assert!(SLOTS[0].gpu.load(Ordering::Acquire).is_null());
    assert_eq!(SLOTS[0].state.load(Ordering::Acquire), FREE);
    assert!(gmc_tried_before(7, replacement_dsn));
    let entry = gmc_entry(7).expect("replacement card still owns its attempt");
    assert_eq!(GMC_TRIED_ID[entry].load(Ordering::Acquire), 8);
    assert_eq!(GMC_TRIED_DSN[entry].load(Ordering::Acquire), replacement_dsn);
}
#[test]
fn equal_folded_serials_keep_distinct_full_device_identities() {
    reset();
    let original_dsn = 1u64;
    let replacement_dsn = 1u64 << 32;
    let fold = |dsn: u64| (dsn ^ (dsn >> 32)) & 0xffff_ffff;
    assert_eq!(fold(original_dsn), fold(replacement_dsn));
    assert_ne!(original_dsn, replacement_dsn);

    assert!(!gmc_tried_before(7, original_dsn));
    assert!(gmc_tried_before(7, original_dsn));
    assert!(!gmc_tried_before(7, replacement_dsn),
        "a different whole DSN at the same address is a different card");
    assert!(gmc_tried_before(7, replacement_dsn));
    let entry = gmc_entry(7).unwrap();
    assert_eq!(GMC_TRIED_DSN[entry].load(Ordering::Acquire), replacement_dsn);

    gmc_rearm(7, original_dsn);
    assert_eq!(gmc_entry(7), Some(entry),
        "retiring the old card must not rearm its replacement with the same folded DSN");
    assert!(gmc_tried_before(7, replacement_dsn));
    gmc_rearm(7, replacement_dsn);
    assert_eq!(gmc_entry(7), None);
    assert!(!gmc_tried_before(7, replacement_dsn));
}
#[test]
fn uncertain_rusd_link_keeps_owner_and_unlink_is_not_repeated_on_retry() {
    reset();
    install(0, 7, ENDING);
    let pointer = SLOTS[0].gpu.load(Ordering::Acquire);
    unsafe { (*pointer).rusd_may_be_linked = true; }
    RUSD_UNLINK_ERROR.store(-5, Ordering::SeqCst);
    TEARDOWN_ERROR.store(-16, Ordering::SeqCst);

    assert_eq!(nv_rs_ga10x_retry_runtime_stop(7, -5), -16);
    assert_eq!(SLOTS[0].gpu.load(Ordering::Acquire), pointer);
    assert!(unsafe { (*pointer).rusd_may_be_linked });
    assert!(!unsafe { (*pointer).rusd_linked });
    assert!(unsafe { (*pointer).rusd_unlink_attempted });
    assert_eq!(RUSD_UNLINK_CALLS.load(Ordering::SeqCst), 1);
    assert_eq!(*ROUTES.lock().unwrap(), vec![7]);

    assert_eq!(nv_rs_ga10x_retry_runtime_stop(7, -16), -16);
    assert_eq!(SLOTS[0].gpu.load(Ordering::Acquire), pointer);
    assert_eq!(RUSD_UNLINK_CALLS.load(Ordering::SeqCst), 1,
        "a pending firmware stop must not receive another unlink control");
    TEARDOWN_ERROR.store(0, Ordering::SeqCst);
    assert_eq!(nv_rs_ga10x_retry_runtime_stop(7, -16), 0);
    assert!(SLOTS[0].gpu.load(Ordering::Acquire).is_null());
    assert_eq!(RUSD_UNLINK_CALLS.load(Ordering::SeqCst), 1);
    assert!(ROUTES.lock().unwrap().is_empty());
}
#[test]
fn confirmed_rusd_unlink_does_not_replace_the_firmware_stop_gate() {
    reset();
    install(0, 7, ENDING);
    let pointer = SLOTS[0].gpu.load(Ordering::Acquire);
    unsafe {
        (*pointer).rusd_linked = true;
        (*pointer).rusd_may_be_linked = true;
    }
    TEARDOWN_ERROR.store(-16, Ordering::SeqCst);

    assert_eq!(nv_rs_ga10x_retry_runtime_stop(7, -5), -16);
    assert_eq!(SLOTS[0].gpu.load(Ordering::Acquire), pointer);
    assert!(!unsafe { (*pointer).rusd_linked });
    assert!(!unsafe { (*pointer).rusd_may_be_linked });
    assert!(nv_rs_ga10x_runtime_stop_pending(7));
    assert_eq!(RUSD_UNLINK_CALLS.load(Ordering::SeqCst), 1);
    assert_eq!(*ROUTES.lock().unwrap(), vec![7]);

    TEARDOWN_ERROR.store(0, Ordering::SeqCst);
    assert_eq!(nv_rs_ga10x_retry_runtime_stop(7, -16), 0);
    assert!(SLOTS[0].gpu.load(Ordering::Acquire).is_null());
    assert_eq!(RUSD_UNLINK_CALLS.load(Ordering::SeqCst), 1);
    assert!(ROUTES.lock().unwrap().is_empty());
}
'''


def generate_rust(rust_source: str) -> str:
    rust_definitions = [definition(rust_source, f'const {name}') for name in (
        'FREE', 'BOOTING', 'ACTIVE', 'ENDING', 'QUARANTINED', 'BOOTING_SUSPEND_LOST', 'GMC_TRIED_ENTRIES',
    )]
    rust_definitions += [definition(rust_source, 'pub(crate) const MAX_GPUS'),
                         definition(rust_source, 'struct Slot', True),
                         'impl Slot {\n' + '\n'.join(
                             rust_function(rust_source, method)
                             for method in ('same_device', 'finish_teardown', 'try_pending_hbm')
                         ) + '\n}',
                         definition(rust_source, 'const EMPTY', True),
                         definition(rust_source, 'static SLOTS'),
                         definition(rust_source, 'static GMC_TRIED_ID'),
                         definition(rust_source, 'static GMC_TRIED_DSN')]
    rust_names = ('rusd_session', 'gmc_entry', 'gmc_tried_before', 'gmc_rearm', 'prepare_reload', 'end', 'end_with_restore',
                  'nv_rs_ga10x_runtime_stop_pending', 'nv_rs_ga10x_retry_runtime_stop')
    rust_code = RUST_FIXTURE.replace('@@RUSD_UNLINK@@', rust_function(rust_source, 'rusd_unlink'))
    rust_code = rust_code.replace('@@RUST_DEFINITIONS@@', '\n'.join(rust_definitions))
    return rust_code.replace('@@RUST_FUNCTIONS@@', '\n\n'.join(
        rust_function(rust_source, name) for name in rust_names))


def generate(c_source: str, rust_source: str) -> tuple[str, str]:
    c_names = (
        ('int', 'runtime_kthread_fn'),
        ('bool', 'nv_rs_gpu_owner_runtime_reclaim_locked'),
        ('int', 'nv_rs_gpu_owner_runtime_start'),
        ('bool', 'nv_rs_gpu_owner_runtime_active'),
        ('int', 'nv_rs_gpu_owner_runtime_stop_impl'),
        ('int', 'nv_rs_gpu_owner_runtime_stop'),
        ('bool', 'nv_rs_gpu_owner_runtime_stop_bounded'),
        ('bool', 'nv_rs_gpu_owner_trylock_diagnostic_open'),
        ('void', 'nv_rs_gpu_owner_unlock_diagnostic_open'),
        ('bool', 'nv_rs_runtime_stop_pending'),
        ('int', 'open_gpu_locked'),
        ('int', 'open_gpu'),
    )
    c_code = C_FIXTURE.replace('@@OWNER_STRUCT@@', definition(c_source, 'struct nv_rs_gpu_owner', True))
    c_code = c_code.replace('@@C_FUNCTIONS@@', '\n\n'.join(c_function(c_source, *entry) for entry in c_names))
    return c_code, generate_rust(rust_source)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('gpu_owner', type=Path)
    parser.add_argument('ga10x', type=Path)
    parser.add_argument('--cc', default='cc')
    parser.add_argument('--rustc', default='rustc')
    parser.add_argument('--c-only', action='store_true')
    parser.add_argument('--emit-rust', type=Path)
    args = parser.parse_args()
    c_code, rust_code = generate(args.gpu_owner.read_text(), args.ga10x.read_text())
    if args.emit_rust:
        args.emit_rust.write_text(rust_code)
    with tempfile.TemporaryDirectory(prefix='nvdriver-first-open-') as folder:
        root = Path(folder)
        c_path, rust_path = root / 'runtime.c', root / 'runtime.rs'
        c_path.write_text(c_code)
        rust_path.write_text(rust_code)
        for suffix, extra in (('', []), ('-edu', ['-DNV_RS_PCI_TEST_EDU'])):
            exe = root / f'runtime{suffix}'
            subprocess.run([args.cc, '-std=c11', '-O0', '-Wall', '-Werror', *extra, str(c_path), '-o', str(exe)], check=True)
            subprocess.run([str(exe)], check=True)
        if not args.c_only:
            exe = root / 'runtime-rust'
            subprocess.run([args.rustc, '--edition=2021', '--test', '-Dwarnings', str(rust_path), '-o', str(exe)], check=True)
            subprocess.run([str(exe), '--test-threads=1'], check=True)


if __name__ == '__main__':
    main()
