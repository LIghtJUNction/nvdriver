#!/usr/bin/env python3
"""Compile the production reload/open C functions against an isolated fixture.

Usage: python3 tools/test_ga10x_prepare_handler.py [kernel-open/nvidia/rmapi_node.c]
The fixture schedules lock-window interleavings; it uses no kernel or GPU.
"""

from __future__ import annotations

import argparse
from pathlib import Path
import re
import subprocess
import sys
import tempfile


SOURCE = Path(__file__).resolve().parents[1] / "kernel-open/nvidia/rmapi_node.c"
FUNCTIONS = (
    ("bool", "nv_rs_ga10x_client_abi_supported"),
    ("bool", "nv_rs_rmapi_reload_supported"),
    ("ssize_t", "prepare_reload_store"),
    ("int", "nv_rs_rmapi_owner_open_begin"),
    ("void", "nv_rs_rmapi_owner_open_end"),
    ("int", "nv_rs_rmapi_gpu_open_index"),
    ("int", "nv_rs_rmapi_gpu_open_file"),
    ("int", "nv_rs_rmapi_kernel_open_gpu"),
    ("int", "nv_rs_rmapi_dmabuf_admit"),
    ("int", "nv_rs_rmapi_external_get"),
    ("void", "nv_rs_rmapi_external_put"),
)


def mask_c(source: str) -> str:
    """Mask comments/literals, keeping offsets and newlines for brace matching."""
    masked = list(source)
    index = 0
    while index < len(source):
        start = index
        if source.startswith("//", index):
            end = source.find("\n", index + 2)
            index = len(source) if end < 0 else end
        elif source.startswith("/*", index):
            end = source.find("*/", index + 2)
            if end < 0:
                raise ValueError(f"unterminated comment at {start}")
            index = end + 2
        elif source[index] in "\"'":
            quote = source[index]
            index += 1
            while index < len(source):
                if source[index] == "\\":
                    index += 2
                elif source[index] == quote:
                    index += 1
                    break
                else:
                    index += 1
            else:
                raise ValueError(f"unterminated literal at {start}")
            if index > len(source):
                raise ValueError(f"unterminated escape at {start}")
        else:
            index += 1
            continue
        for position in range(start, index):
            if masked[position] not in "\r\n":
                masked[position] = " "
    return "".join(masked)


def block_end(masked: str, opening: int, left: str, right: str) -> int:
    if opening < 0 or masked[opening] != left:
        raise ValueError(f"missing {left!r}")
    depth = 0
    for index in range(opening, len(masked)):
        if masked[index] == left:
            depth += 1
        elif masked[index] == right:
            depth -= 1
            if depth == 0:
                return index + 1
    raise ValueError(f"unclosed {left!r} at {opening}")


def extract(source: str) -> list[str]:
    masked = mask_c(source)
    output = []
    for result_type, name in FUNCTIONS:
        # Production definitions start at column zero. Counting braces over
        # preceding #if/#else arms would count both forms of one statement.
        pattern = rf"^(?:static[ \t]+)?{result_type}[ \t]+{name}[ \t]*\("
        definitions = []
        for match in re.finditer(pattern, masked, re.MULTILINE):
            end = block_end(masked, match.end() - 1, "(", ")")
            while end < len(masked) and masked[end].isspace():
                end += 1
            if end < len(masked) and masked[end] == ";":
                continue  # A declaration is not a second definition.
            if end >= len(masked) or masked[end] != "{":
                raise ValueError(f"unsupported definition header for {name}")
            definitions.append((match.start(), block_end(masked, end, "{", "}")))
        if len(definitions) != 1:
            raise ValueError(f"expected one definition of {name}, found {len(definitions)}")
        start, end = definitions[0]
        output.append(source[start:end])
    return output


FIXTURE = r'''
#include <assert.h>
#include <errno.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/types.h>

typedef uint8_t u8;
typedef uint16_t u16;
typedef uint32_t u32;

#define NV_RS_RMAPI_MAX_GPUS 4
#define NV_RS_COMPAT_MAJOR 195
#define PCI_SLOT(devfn) (((devfn) >> 3) & 0x1f)
#define container_of(pointer, type, member) ((type *)((char *)(pointer) - offsetof(type, member)))

struct mutex { bool held; };
struct device { bool held; };
struct device_attribute { int unused; };
struct pci_bus { u32 domain; u8 number; };
struct pci_dev { struct device dev; struct pci_bus *bus; u8 devfn; u16 device; };
struct miscdevice { int unused; };
struct inode { unsigned int major, minor; };
struct file { void *private_data; };
struct nv_rs_gpu_owner { int id; };
struct nv_rs_rmapi_file { u32 generation; int gpu; };
typedef struct { int value; } atomic_t;
struct nv_rs_rmapi_gpu_node {
    struct miscdevice misc;
    bool live;
    bool reload_frozen;
    bool remove_pending;
    struct pci_dev *pdev;
    struct nv_rs_gpu_owner *owner;
    atomic_t runtime_start_users;
    unsigned int external_users;
    u32 generation;
};

static struct nv_rs_rmapi_gpu_node nv_rs_rmapi_gpu_nodes[NV_RS_RMAPI_MAX_GPUS];
static struct mutex nv_rs_rmapi_lock;
static struct mutex nv_rs_rmapi_gpu_dev_lock;
static int state_storage;
static void *nv_rs_rmapi_state;
static int nv_rs_rmapi_owner_wq;
static int nv_rs_rmapi_remove_work;
static unsigned remove_retries;
#define READ_ONCE(x) (x)
#define WRITE_ONCE(x, value) ((x) = (value))
#define spin_lock_irqsave(lock, flags) do { \
    assert(!(lock)->held); \
    (lock)->held = true; (flags) = 0; \
} while (0)
#define spin_unlock_irqrestore(lock, flags) do { \
    assert((lock)->held && (flags) == 0); \
    (lock)->held = false; \
} while (0)
static void schedule_delayed_work(int *work, unsigned long delay)
{
    assert(work == &nv_rs_rmapi_remove_work && delay == 0);
    remove_retries++;
}
static struct pci_bus bus;
static struct pci_dev card, other_card;
static struct nv_rs_gpu_owner owner;
static unsigned int rm_api;
static const char *reported_version;
static bool ga10x_enabled, runtime_enabled, fail_context;
static int minor_result, open_count, open_result, start_result;
static int start_calls, open_calls, attach_reads, wakeups;
static int node_locks, node_trylocks, device_trylocks;
static int contexts_live, contexts_allocated, contexts_freed;
static int prepare_calls, firmware_requests;
static bool firmware_pending, firmware_done;
static int firmware_result;
static void (*before_node_lock)(int);
static void (*during_start)(void);
static int scheduled_prepare_result;
static bool dmabuf_busy, compat_node;
static unsigned int dmabuf_checks;
static unsigned int tests_run;
int nv_rs_rmapi_dmabuf_admit(struct pci_dev *pdev);

static ssize_t prepare_reload_store(struct device *, struct device_attribute *, const char *, size_t);

static struct nv_rs_rmapi_gpu_node *node(void) { return &nv_rs_rmapi_gpu_nodes[0]; }
static struct pci_dev *to_pci_dev(struct device *dev) { return container_of(dev, struct pci_dev, dev); }
static u32 pci_domain_nr(struct pci_bus *value) { return value->domain; }
static bool nv_rs_ga10x_gsp_enabled(void) { return ga10x_enabled; }
static const char *nv_rs_client_version(void) { return reported_version; }
static bool nv_rs_rmapi_driver_version_supported(void) { return true; }
static bool nv_rs_runtime_engines(void) { return runtime_enabled; }
static unsigned int imajor(struct inode *inode) { return inode->major; }
static unsigned int iminor(struct inode *inode) { return inode->minor; }

static bool nv_rs_dmabuf_pdev_busy(struct pci_dev *pdev)
{
    assert(pdev == &card && card.dev.held && nv_rs_rmapi_lock.held);
    assert(node()->reload_frozen);
    assert(nv_rs_rmapi_dmabuf_admit(pdev) == -EBUSY);
    dmabuf_checks++;
    return dmabuf_busy;
}

static bool sysfs_streq(const char *first, const char *second)
{
    size_t count = strlen(second);
    return !strcmp(first, second) ||
           (strlen(first) == count + 1 && first[count] == '\n' && !memcmp(first, second, count));
}

static bool device_trylock(struct device *dev)
{
    device_trylocks++;
    if (dev->held)
        return false;
    dev->held = true;
    return true;
}

static void device_unlock(struct device *dev)
{
    assert(dev->held);
    dev->held = false;
}

static bool mutex_trylock(struct mutex *lock)
{
    assert(lock == &nv_rs_rmapi_lock);
    node_trylocks++;
    if (lock->held)
        return false;
    lock->held = true;
    return true;
}

static void mutex_lock(struct mutex *lock)
{
    assert(lock == &nv_rs_rmapi_lock);
    assert(!lock->held);
    node_locks++;
    if (before_node_lock)
        before_node_lock(node_locks);
    assert(!lock->held);
    lock->held = true;
}

/* Model the single-threaded acquire at the same admission checkpoint. */
static void nv_rs_rmapi_lock_acquire(void) { mutex_lock(&nv_rs_rmapi_lock); }
static void mutex_unlock(struct mutex *lock)
{
    assert(lock == &nv_rs_rmapi_lock && lock->held);
    lock->held = false;
}

static int atomic_read(const atomic_t *value) { return value->value; }
static void atomic_inc(atomic_t *value) { assert(value->value >= 0); value->value++; }
static bool atomic_dec_and_test(atomic_t *value)
{
    assert(value->value > 0);
    return --value->value == 0;
}

static void wake_up_all(int *queue)
{
    assert(queue == &nv_rs_rmapi_owner_wq);
    assert(node()->runtime_start_users.value == 0);
    wakeups++;
}

static int nv_rs_rmapi_gpu_minor(void *state, u32 domain, u8 bus_number, u8 slot)
{
    assert(state == &state_storage && nv_rs_rmapi_lock.held);
    assert(domain == bus.domain && bus_number == bus.number && slot == PCI_SLOT(card.devfn));
    return minor_result;
}

static int nv_rs_rmapi_gpu_open_count(void *state, int minor)
{
    assert(state == &state_storage && minor == 0 && nv_rs_rmapi_lock.held);
    return open_count;
}

/* This is only a model of the Rust callback contract. The production C handler
 * must forward every retry, preserve the same node, and keep admission closed.
 * Real firmware/Rust shutdown state is tested separately. */
static int nv_rs_rmapi_gpu_prepare_reload(void *state, int minor)
{
    assert(state == &state_storage && minor == 0);
    assert(nv_rs_rmapi_lock.held && card.dev.held);
    assert(node()->reload_frozen && node()->live && node()->owner == &owner);
    assert(node()->runtime_start_users.value == 0 && open_count == 0 && node()->external_users == 0);
    prepare_calls++;
    if (firmware_done)
        return 0;
    if (!firmware_pending) {
        firmware_requests++;
        firmware_pending = true;
    }
    if (!firmware_result) {
        firmware_pending = false;
        firmware_done = true;
    }
    return firmware_result;
}

static struct nv_rs_rmapi_file *nv_rs_rmapi_context(struct file *file, int gpu)
{
    struct nv_rs_rmapi_file *context;
    (void)file;
    assert(gpu == 0);
    if (fail_context)
        return NULL;
    context = calloc(1, sizeof(*context));
    assert(context);
    context->gpu = gpu;
    contexts_live++;
    contexts_allocated++;
    return context;
}

static void kfree(void *pointer)
{
    assert(pointer && contexts_live > 0);
    contexts_live--;
    contexts_freed++;
    free(pointer);
}

static int nv_rs_gpu_owner_runtime_start(struct nv_rs_gpu_owner *value)
{
    assert(value == &owner && !nv_rs_rmapi_lock.held);
    assert(node()->runtime_start_users.value == 1);
    start_calls++;
    if (during_start)
        during_start();
    return start_result;
}

#define WARN_ON(condition) assert(!(condition))
static int nv_rs_rmapi_gpu_external_client(void *state, u32 minor, u32 incr)
{
    assert(state == &state_storage && minor == 0 && nv_rs_rmapi_lock.held);
    assert(incr == 1 && open_count > 0 && node()->runtime_start_users.value == 1);
    return 0;
}

static int nv_rs_rmapi_gpu_open(void *state, int minor)
{
    assert(state == &state_storage && minor == 0 && nv_rs_rmapi_lock.held);
    assert(node()->live && !node()->reload_frozen && !node()->remove_pending);
    assert(node()->runtime_start_users.value == 1);
    open_calls++;
    if (!open_result)
        open_count++;
    return open_result;
}

static void nv_rs_rmapi_read_attach_registers(struct nv_rs_rmapi_gpu_node *value, int minor)
{
    assert(value == node() && minor == 0 && nv_rs_rmapi_lock.held);
    assert(!value->reload_frozen && !value->remove_pending);
    assert(value->runtime_start_users.value == 1);
    attach_reads++;
}

static int nonseekable_open(struct inode *inode, struct file *file)
{
    assert(inode && file && file->private_data);
    return 0;
}
'''


TESTS = r'''
static void reset_case(const char *name)
{
    assert(contexts_live == 0);
    assert(!nv_rs_rmapi_lock.held && !card.dev.held);
    memset(nv_rs_rmapi_gpu_nodes, 0, sizeof(nv_rs_rmapi_gpu_nodes));
    memset(&card, 0, sizeof(card));
    memset(&other_card, 0, sizeof(other_card));
    bus.domain = 0;
    bus.number = 1;
    card.bus = &bus;
    card.devfn = 0;
    card.device = 0x28a0;
    node()->live = true;
    node()->pdev = &card;
    node()->owner = &owner;
    node()->generation = 42;
    nv_rs_rmapi_state = &state_storage;
    rm_api = 580;
    reported_version = "580.178.04";
    ga10x_enabled = runtime_enabled = true;
    fail_context = false;
    minor_result = open_count = open_result = start_result = 0;
    start_calls = open_calls = attach_reads = wakeups = 0;
    node_locks = node_trylocks = device_trylocks = 0;
    contexts_allocated = contexts_freed = 0;
    prepare_calls = firmware_requests = 0;
    firmware_pending = firmware_done = false;
    firmware_result = 0;
    before_node_lock = NULL;
    during_start = NULL;
    scheduled_prepare_result = 12345;
    dmabuf_busy = compat_node = false;
    dmabuf_checks = 0;
    tests_run++;
    printf("case %u: %s\n", tests_run, name);
    fflush(stdout);
}

static ssize_t prepare(const char *text)
{
    struct device_attribute attr = { 0 };
    return prepare_reload_store(&card.dev, &attr, text, strlen(text));
}

static void assert_unlocked(void)
{
    assert(!nv_rs_rmapi_lock.held && !card.dev.held && !nv_rs_rmapi_gpu_dev_lock.held);
    assert(contexts_live == 0);
}

static int open_gpu(bool kernel)
{
    struct inode inode = { 0 };
    struct file file = { .private_data = &node()->misc };
    int result;
    if (compat_node)
        inode.major = NV_RS_COMPAT_MAJOR;
    if (kernel)
        result = nv_rs_rmapi_kernel_open_gpu((bus.domain << 16) | ((u32)bus.number << 8) | PCI_SLOT(card.devfn), true);
    else {
        result = nv_rs_rmapi_gpu_open_file(&inode, &file);
        if (!result) {
            struct nv_rs_rmapi_file *context = file.private_data;
            assert(context->generation == 42 && context->gpu == 0);
            kfree(context);
        } else
            assert(file.private_data == &node()->misc);
    }
    assert(node()->runtime_start_users.value == 0);
    assert_unlocked();
    return result;
}

static void abi_and_supported(void)
{
    reset_case("actual client ABI and supported-device predicates");
    assert(nv_rs_ga10x_client_abi_supported());
    reported_version = "580.196.07";
    assert(nv_rs_ga10x_client_abi_supported());
    reported_version = "620.73.04";
    assert(!nv_rs_ga10x_client_abi_supported());
    reported_version = "580.178.04";
    rm_api = 620;
    assert(!nv_rs_ga10x_client_abi_supported());
    for (u16 family = 0x2600; family <= 0x2800; family += 0x100) {
        card.device = family | 0xa0;
        assert(nv_rs_rmapi_reload_supported(&card));
    }
    card.device = 0x2300;
    assert(!nv_rs_rmapi_reload_supported(&card));
    card.device = 0x28a0;
    ga10x_enabled = false;
    assert(!nv_rs_rmapi_reload_supported(&card));
    assert_unlocked();
}

static void invalid_prepare(void)
{
    reset_case("invalid input and unsupported GPU reject before locks");
    assert(prepare("0\n") == -EINVAL);
    assert(!device_trylocks && !node_trylocks && !prepare_calls);
    ga10x_enabled = false;
    assert(prepare("1") == -EOPNOTSUPP);
    assert(!device_trylocks && !node_trylocks && !prepare_calls);
    assert(!node()->reload_frozen);
    assert_unlocked();

    for (int invalid = 0; invalid != 6; invalid++) {
        reset_case("invalid state, minor, node, device or owner releases both locks");
        switch (invalid) {
        case 0: nv_rs_rmapi_state = NULL; break;
        case 1: minor_result = -1; break;
        case 2: minor_result = NV_RS_RMAPI_MAX_GPUS; break;
        case 3: node()->live = false; break;
        case 4: node()->pdev = &other_card; break;
        case 5: node()->owner = NULL; break;
        }
        assert(prepare("1\n") == -ENODEV);
        assert(!prepare_calls && !node()->reload_frozen);
        assert_unlocked();
    }
}

static void busy_and_contention(void)
{
    reset_case("open users block preparation without freezing");
    open_count = 1;
    assert(prepare("1") == -EBUSY);
    assert(!node()->reload_frozen && !prepare_calls);
    assert_unlocked();

    reset_case("in-progress runtime start blocks preparation");
    node()->runtime_start_users.value = 1;
    assert(prepare("1") == -EBUSY);
    assert(node()->runtime_start_users.value == 1);
    assert(!node()->reload_frozen && !prepare_calls);
    node()->runtime_start_users.value = 0;
    assert_unlocked();

    reset_case("peer-memory page tables block preparation without freezing");
    node()->external_users = 1;
    assert(prepare("1") == -EBUSY);
    assert(node()->external_users == 1 && !node()->reload_frozen && !prepare_calls);
    assert_unlocked();

    reset_case("published DMA-BUFs or queued unpins block preparation");
    assert(nv_rs_rmapi_dmabuf_admit(&card) == 0);
    assert(nv_rs_rmapi_dmabuf_admit(&other_card) == -ENODEV);
    dmabuf_busy = true;
    assert(prepare("1") == -EBUSY);
    assert(!prepare_calls && nv_rs_rmapi_dmabuf_admit(&card) == 0);
    dmabuf_busy = false;
    assert(prepare("1") == 1);
    assert(prepare_calls == 1 && nv_rs_rmapi_dmabuf_admit(&card) == -EBUSY);
    assert_unlocked();

    reset_case("device lock contention returns EBUSY without stealing lock");
    card.dev.held = true;
    assert(prepare("1") == -EBUSY);
    assert(card.dev.held && !nv_rs_rmapi_lock.held && !node_trylocks);
    assert(!prepare_calls && !node()->reload_frozen);
    card.dev.held = false;
    assert_unlocked();

    reset_case("node lock contention releases the acquired device lock");
    nv_rs_rmapi_lock.held = true;
    assert(prepare("1") == -EBUSY);
    assert(nv_rs_rmapi_lock.held && !card.dev.held);
    assert(!prepare_calls && !node()->reload_frozen);
    nv_rs_rmapi_lock.held = false;
    assert_unlocked();

    for (int frozen = 0; frozen <= 1; frozen++) {
        reset_case("busy DMA backing restores the prior admission freeze");
        node()->reload_frozen = frozen;
        dmabuf_busy = true;
        assert(prepare("1") == -EBUSY);
        assert(node()->reload_frozen == frozen && !prepare_calls);
        assert(dmabuf_checks == 1);
        dmabuf_busy = false;
        assert(prepare("1") == 1);
        assert(node()->reload_frozen && prepare_calls == 1);
        assert(dmabuf_checks == 2);
        assert_unlocked();
    }
}

static void prepare_retry(void)
{
    reset_case("timeout retains freeze; retries forward to same cached-backend model");
    firmware_result = -ETIMEDOUT;
    assert(prepare("1\n") == -ETIMEDOUT);
    assert(node()->reload_frozen && node()->live && node()->owner == &owner);
    assert(prepare_calls == 1 && firmware_requests == 1 && firmware_pending);
    assert_unlocked();
    firmware_result = 0;
    assert(prepare("1\n") == 2);
    assert(node()->reload_frozen && prepare_calls == 2 && firmware_requests == 1);
    assert(firmware_done && !firmware_pending);
    assert_unlocked();
    assert(prepare("1") == 1);
    assert(node()->reload_frozen && prepare_calls == 3 && firmware_requests == 1);
    assert_unlocked();

    reset_case("preparation errors propagate while admission remains frozen");
    firmware_result = -EIO;
    assert(prepare("1") == -EIO);
    assert(node()->reload_frozen && prepare_calls == 1);
    assert_unlocked();
}

static void external_references(void)
{
    reset_case("real external get blocks prepare; real put permits prepare");
    assert(nv_rs_rmapi_external_get(&card) == 0);
    assert(node()->external_users == 1);
    assert_unlocked();
    assert(prepare("1") == -EBUSY);
    assert(node()->external_users == 1 && !node()->reload_frozen && !prepare_calls);
    assert_unlocked();
    nv_rs_rmapi_external_put(&card);
    assert(node()->external_users == 0);
    assert_unlocked();
    assert(prepare("1") == 1);
    assert(node()->reload_frozen && prepare_calls == 1 && firmware_requests == 1);
    assert_unlocked();

    reset_case("real external get cannot add a reference after successful freeze");
    assert(prepare("1") == 1);
    assert(nv_rs_rmapi_external_get(&card) == -EBUSY);
    assert(node()->external_users == 0 && node()->reload_frozen);
    assert(prepare_calls == 1 && firmware_done);
    assert_unlocked();

    reset_case("real external get cannot add a reference after timeout freeze");
    firmware_result = -ETIMEDOUT;
    assert(prepare("1") == -ETIMEDOUT);
    assert(nv_rs_rmapi_external_get(&card) == -EBUSY);
    assert(node()->external_users == 0 && node()->reload_frozen);
    assert(prepare_calls == 1 && firmware_pending);
    assert_unlocked();
}

static void prepare_before_second_lock(int ordinal)
{
    if (ordinal != 2)
        return;
    before_node_lock = NULL;
    /* Startup keeps its reservation until the locked open/attach commit. */
    assert(!nv_rs_rmapi_lock.held && node()->runtime_start_users.value == 1);
    scheduled_prepare_result = (int)prepare("1");
    assert(scheduled_prepare_result == -EBUSY);
    assert(!node()->reload_frozen);
}

static void freeze_before_second_lock(int ordinal)
{
    if (ordinal != 2)
        return;
    before_node_lock = NULL;
    assert(!nv_rs_rmapi_lock.held && node()->runtime_start_users.value == 1);
    /* Fault injection, not a reachable prepare operation: retain coverage of
     * the final freeze check even though real prepare now respects the pin. */
    node()->reload_frozen = true;
}

static void try_prepare_during_start(void)
{
    assert(node()->runtime_start_users.value == 1);
    scheduled_prepare_result = (int)prepare("1");
    assert(scheduled_prepare_result == -EBUSY);
    assert(!node()->reload_frozen);
}

static void open_paths(void)
{
    for (int kernel = 0; kernel <= 1; kernel++) {
        reset_case(kernel ? "kernel open rejects freeze before first lock" : "file open rejects freeze before first lock");
        assert(prepare("1") == 1);
        assert(open_gpu(kernel) == -EBUSY);
        assert(!start_calls && !open_calls && !attach_reads);
        assert(prepare_calls == 1 && node()->reload_frozen);
        assert(contexts_allocated == contexts_freed);

        for (int engines = 0; engines <= 1; engines++) {
            reset_case(kernel ? "kernel open reservation rejects real prepare before commit" : "file open reservation rejects real prepare before commit");
            runtime_enabled = engines;
            firmware_result = -ETIMEDOUT;
            before_node_lock = prepare_before_second_lock;
            assert(open_gpu(kernel) == 0);
            assert(scheduled_prepare_result == -EBUSY);
            assert(node_locks == 2 && !prepare_calls && !firmware_requests);
            assert(start_calls == engines && open_calls == 1 && attach_reads == 1);
            assert(open_count == 1 && !node()->reload_frozen && wakeups == 1);
            assert(prepare("1") == -EBUSY);
            assert(!prepare_calls && !node()->reload_frozen);
            assert(contexts_allocated == contexts_freed);

            reset_case(kernel ? "kernel open rechecks injected freeze before commit" : "file open rechecks injected freeze before commit");
            runtime_enabled = engines;
            before_node_lock = freeze_before_second_lock;
            assert(open_gpu(kernel) == -EBUSY);
            assert(node_locks == 2 && !prepare_calls && !firmware_requests);
            assert(start_calls == engines && !open_calls && !attach_reads);
            assert(!open_count && node()->reload_frozen && wakeups == 1);
            assert(contexts_allocated == contexts_freed);
        }

        reset_case(kernel ? "kernel runtime-start error releases startup pin" : "file runtime-start error frees context and startup pin");
        start_result = -EIO;
        assert(open_gpu(kernel) == -EIO);
        assert(start_calls == 1 && wakeups == 1 && !open_calls);
        assert(!node()->reload_frozen);
        assert(contexts_allocated == contexts_freed);

        reset_case(kernel ? "kernel open startup pin rejects concurrent real prepare" : "file open startup pin rejects concurrent real prepare");
        during_start = try_prepare_during_start;
        assert(open_gpu(kernel) == 0);
        assert(scheduled_prepare_result == -EBUSY);
        assert(start_calls == 1 && open_calls == 1 && attach_reads == 1);
        assert(open_count == 1 && !prepare_calls && !node()->reload_frozen);

        reset_case(kernel ? "kernel open rejects dead node" : "file open rejects dead node");
        node()->live = false;
        assert(open_gpu(kernel) == -ENODEV);
        assert(!start_calls && !open_calls && !attach_reads);
        assert(contexts_allocated == contexts_freed);

        reset_case(kernel ? "kernel open returns downstream admission error" : "file open returns downstream admission error and frees context");
        open_result = -EIO;
        assert(open_gpu(kernel) == -EIO);
        assert(open_calls == 1 && open_count == 0 && !attach_reads);
        assert(contexts_allocated == contexts_freed);
    }
    reset_case("file context allocation failure performs no locking or startup");
    fail_context = true;
    assert(open_gpu(false) == -ENOMEM);
    assert(!node_locks && !start_calls && !open_calls);
    assert_unlocked();

    reset_case("kernel open rejects missing RM state");
    nv_rs_rmapi_state = NULL;
    assert(open_gpu(true) == -ENODEV);
    assert(!node_locks && !start_calls && !open_calls);
    assert_unlocked();

    reset_case("compat device open keeps its reservation until commit");
    compat_node = true;
    before_node_lock = prepare_before_second_lock;
    assert(open_gpu(false) == 0);
    assert(scheduled_prepare_result == -EBUSY);
    assert(start_calls == 1 && open_calls == 1 && attach_reads == 1);
    assert(open_count == 1 && !prepare_calls && !node()->reload_frozen);

    reset_case("compat device open rejects a frozen node");
    compat_node = true;
    assert(prepare("1") == 1);
    assert(open_gpu(false) == -EBUSY);
    assert(!start_calls && !open_calls && !attach_reads);
    assert(contexts_allocated == contexts_freed);
}

static void diagnostic_open_and_retained_remove(void)
{
    int minor;

    reset_case("diagnostic first open and teardown use the same admission gate");
    minor = nv_rs_rmapi_owner_open_begin(&owner);
    assert(minor >= 0);
    assert(prepare("1") == -EBUSY && !node()->reload_frozen);
    nv_rs_rmapi_owner_open_end(minor);
    assert(prepare("1") == 1 && node()->reload_frozen);
    assert(nv_rs_rmapi_owner_open_begin(&owner) == -EBUSY);
    assert_unlocked();

    reset_case("last BAR1 export queues a retained remove retry");
    assert(nv_rs_rmapi_external_get(&card) == 0);
    assert(nv_rs_rmapi_external_get(&card) == 0);
    node()->remove_pending = true;
    remove_retries = 0;
    nv_rs_rmapi_external_put(&card);
    assert(!remove_retries);
    nv_rs_rmapi_external_put(&card);
    assert(remove_retries == 1);
    assert_unlocked();
}

int main(void)
{
    diagnostic_open_and_retained_remove();
    abi_and_supported();
    invalid_prepare();
    busy_and_contention();
    prepare_retry();
    external_references();
    open_paths();
    printf("PASS: %u production C prepare/open scenarios; firmware callback is a model.\n", tests_run);
    return 0;
}
'''


def make_harness(source: str) -> str:
    return "/* Generated with unmodified production C function bodies. */\n" + FIXTURE + "\n\n" + "\n\n".join(extract(source)) + "\n\n" + TESTS


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", nargs="?", type=Path, default=SOURCE)
    parser.add_argument("--cc", default="cc", help="C compiler executable")
    parser.add_argument("--emit-only", type=Path, metavar="FILE", help="write the C harness without compiling or running it")
    args = parser.parse_args()
    try:
        harness = make_harness(args.source.read_text())
    except (OSError, UnicodeError, ValueError) as error:
        print(f"production C extraction failed: {error}", file=sys.stderr)
        return 2
    if args.emit_only is not None:
        args.emit_only.write_text(harness)
        print(f"Generated {args.emit_only}; C tests were not run.")
        return 0
    try:
        with tempfile.TemporaryDirectory(prefix="ga10x-prepare-handler-") as directory:
            source = Path(directory) / "prepare.c"
            binary = Path(directory) / "prepare-tests"
            source.write_text(harness)
            compiled = subprocess.run(
                [args.cc, "-std=c11", "-O0", "-Wall", "-Werror", str(source), "-o", str(binary)],
                timeout=60, check=False,
            )
            if compiled.returncode:
                return compiled.returncode
            return subprocess.run([str(binary)], timeout=10, check=False).returncode
    except (OSError, subprocess.TimeoutExpired) as error:
        print(f"C prepare tests could not run: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
