#!/usr/bin/env python3
"""Exercise production RM open/remove functions with a host-only C fixture.

The C bodies are extracted unchanged from the supplied rmapi_node.c. Kernel
services and firmware callbacks are stubs; no device node or hardware is used.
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
    ("bool", "nv_rs_rmapi_node_start_idle"),
    ("void", "nv_rs_rmapi_owner_open_end"),
    ("int", "nv_rs_rmapi_owner_open_begin"),
    ("int", "nv_rs_rmapi_gpu_open_index"),
    ("int", "nv_rs_rmapi_gpu_open_file"),
    ("int", "nv_rs_rmapi_kernel_open_gpu"),
    ("void", "nv_rs_rmapi_kernel_close_gpu"),
    ("int", "nv_rs_rmapi_node_gpu_remove_dev"),
    ("void", "nv_rs_rmapi_node_retain_removed_gpu"),
    ("int", "nv_rs_rmapi_node_gpu_remove"),
    ("void", "nv_rs_rmapi_retry_removed_gpus"),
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
        pattern = rf"^(?:static\s+)?{result_type}\s+{name}\s*\("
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
typedef uint64_t u64;
#define NV_RS_RMAPI_MAX_GPUS 4
#define NV_RS_COMPAT_MAJOR 195
#define PCI_SLOT(devfn) (((devfn) >> 3) & 0x1f)
#define MKDEV(major, minor) (((major) << 8) | (minor))
#define container_of(pointer, type, member) ((type *)((char *)(pointer) - offsetof(type, member)))
#define READ_ONCE(value) (value)
#define WRITE_ONCE(value, new_value) ((value) = (new_value))
#define dev_err(...) ((void)0)
#define dev_warn(...) ((void)0)
#define spin_lock_irqsave(lock, flags) do { assert(nv_rs_rmapi_lock.held); (flags) = 0; } while (0)
#define spin_unlock_irqrestore(lock, flags) do { assert(nv_rs_rmapi_lock.held); (void)(flags); } while (0)
#define wait_event(queue, condition) do { assert(!(queue)); assert(condition); } while (0)

struct mutex { bool held; };
struct device { int refs; bool held, registered; void *driver; };
struct pci_bus { u32 domain; u8 number; };
struct pci_dev { struct device dev; struct pci_bus *bus; u8 devfn; bool disconnected; };
struct work_struct { int unused; };
struct delayed_work { struct work_struct work; };
struct miscdevice { int unused; };
struct inode { int major, minor; };
struct file { void *private_data; };
struct nv_rs_gpu_owner { int id; };
struct nv_rs_rmapi_file { u32 generation; int gpu; };
struct nv_rs_dmabuf_removal { bool active; };
typedef struct { int value; } atomic_t;
struct nv_rs_rmapi_gpu_node {
    struct miscdevice misc;
    bool live, reload_frozen, remove_pending;
    bool dyn_bar1_runtime_live, dyn_bar1_configured;
    u64 dyn_bar1_static_end;
    struct pci_dev *pdev;
    struct device *dev;
    struct nv_rs_gpu_owner *owner;
    atomic_t runtime_start_users;
    unsigned int external_users, generation;
    int (*read32)(void *, u64, u32 *);
    void (*release)(void *);
    void *cookie;
};
static struct nv_rs_rmapi_gpu_node nv_rs_rmapi_gpu_nodes[NV_RS_RMAPI_MAX_GPUS];
static struct mutex nv_rs_rmapi_lock;
static int state_storage;
static void *nv_rs_rmapi_state;
static int nv_rs_rmapi_owner_wq;
static struct delayed_work nv_rs_rmapi_remove_work;
static bool work_pending;
static unsigned long work_delay;
static int owner_remove_calls, rm_remove_result;
static void (*before_device_lock)(void);
static bool nv_rs_compat_gpu_registered;
static void *nv_rs_compat_class;
static struct pci_bus bus;
static struct pci_dev card;
static struct nv_rs_gpu_owner owner, replacement_owner;
static int minor_result, open_count, open_result, start_result, stop_result;
static int start_calls, stop_calls, open_calls, attach_reads, wakeups, cleanup_calls;
static int slot_generation, slot_deactivations, rm_remove_calls, queue_calls;
static int contexts_live, node_locks, commit_reservations, cases;
static bool runtime_enabled, fail_context;
static void (*before_node_lock)(int);
static void (*during_start)(void);
static int interleaved_remove_result;
static struct nv_rs_rmapi_gpu_node *node(void) { return &nv_rs_rmapi_gpu_nodes[0]; }

static int imajor(struct inode *inode) { return inode->major; }
static int iminor(struct inode *inode) { return inode->minor; }
static u32 pci_domain_nr(struct pci_bus *b) { return b->domain; }
static bool nv_rs_rmapi_driver_version_supported(void) { return true; }
static bool nv_rs_runtime_engines(void) { return runtime_enabled; }
static int atomic_read(const atomic_t *a) { return a->value; }
static void atomic_inc(atomic_t *a) { assert(a->value >= 0); a->value++; }
static bool atomic_dec_and_test(atomic_t *a) { assert(a->value > 0); return --a->value == 0; }
static bool schedule_delayed_work(struct delayed_work *work, unsigned long delay) {
    assert(work == &nv_rs_rmapi_remove_work);
    if (work_pending) return false;
    work_pending = true; work_delay = delay; queue_calls++;
    return true;
}
#define schedule_work(work) schedule_delayed_work((work), 0)
static unsigned long msecs_to_jiffies(unsigned long milliseconds) { return milliseconds; }
static struct pci_dev *pci_dev_get(struct pci_dev *pdev) { if (pdev) pdev->dev.refs++; return pdev; }
static void pci_dev_put(struct pci_dev *pdev) { assert(pdev && pdev->dev.refs > 0); pdev->dev.refs--; }
static bool device_is_registered(struct device *dev) { return dev->registered; }
static bool pci_dev_is_disconnected(struct pci_dev *pdev) { return pdev->disconnected; }
static void device_lock(struct device *dev) {
    assert(dev == &card.dev && !dev->held && !nv_rs_rmapi_lock.held);
    if (before_device_lock) { void (*hook)(void) = before_device_lock; before_device_lock = NULL; hook(); }
    dev->held = true;
}
static void device_unlock(struct device *dev) { assert(dev == &card.dev && dev->held && !nv_rs_rmapi_lock.held); dev->held = false; }
static void nv_rs_gpu_owner_remove(struct nv_rs_gpu_owner *value) {
    assert(value == &owner && card.dev.held && !nv_rs_rmapi_lock.held && !node()->owner);
    owner_remove_calls++;
}
static void wake_up_all(int *queue) {
    assert(queue == &nv_rs_rmapi_owner_wq && node()->runtime_start_users.value == 0);
    wakeups++;
}
static void mutex_lock(struct mutex *m) {
    assert(m == &nv_rs_rmapi_lock && !m->held);
    node_locks++;
    if (before_node_lock) before_node_lock(node_locks);
    assert(!m->held);
    m->held = true;
}
/* Model the single-threaded acquire at the same admission checkpoint. */
static void nv_rs_rmapi_lock_acquire(void) { mutex_lock(&nv_rs_rmapi_lock); }
static void mutex_unlock(struct mutex *m) { assert(m == &nv_rs_rmapi_lock && m->held); m->held = false; }
static int nv_rs_rmapi_gpu_minor(void *state, u32 domain, u8 bus_number, u8 slot) {
    assert(state == &state_storage && nv_rs_rmapi_lock.held);
    assert(domain == bus.domain && bus_number == bus.number && slot == PCI_SLOT(card.devfn));
    return minor_result;
}
static int nv_rs_rmapi_gpu_open_count(void *state, int minor) {
    assert(state == &state_storage && minor == 0 && nv_rs_rmapi_lock.held);
    return open_count;
}
static struct nv_rs_rmapi_file *nv_rs_rmapi_context(struct file *file, int gpu) {
    (void)file;
    if (fail_context) return NULL;
    struct nv_rs_rmapi_file *context = calloc(1, sizeof(*context));
    assert(context);
    context->gpu = gpu;
    contexts_live++;
    return context;
}
static void kfree(void *context) { assert(context && contexts_live); contexts_live--; free(context); }
static int nv_rs_gpu_owner_runtime_start(struct nv_rs_gpu_owner *value) {
    assert(value == &owner && !nv_rs_rmapi_lock.held && node()->runtime_start_users.value == 1);
    start_calls++;
    if (during_start) during_start();
    return start_result;
}
#define WARN_ON(condition) assert(!(condition))
static int external_clients;
static int nv_rs_rmapi_gpu_external_client(void *state, u32 minor, u32 incr) {
    assert(state == &state_storage && minor == 0 && nv_rs_rmapi_lock.held);
    assert(incr ? open_count > 0 && !external_clients : open_count == 0 && external_clients == 1);
    external_clients += incr ? 1 : -1;
    return 0;
}
static int nv_rs_rmapi_gpu_open(void *state, int minor) {
    assert(state == &state_storage && minor == 0 && nv_rs_rmapi_lock.held);
    assert(node()->live && !node()->reload_frozen && !node()->remove_pending);
    commit_reservations = node()->runtime_start_users.value;
    open_calls++;
    if (!open_result) open_count++;
    return open_result;
}
static void nv_rs_rmapi_gpu_release(void *state, int minor) {
    assert(state == &state_storage && minor == 0 && nv_rs_rmapi_lock.held && open_count > 0);
    open_count--;
}
static void nv_rs_rmapi_read_attach_registers(struct nv_rs_rmapi_gpu_node *n, int minor) {
    assert(n == node() && minor == 0 && nv_rs_rmapi_lock.held && !n->reload_frozen);
    attach_reads++;
}
static int nonseekable_open(struct inode *inode, struct file *file) {
    assert(inode && file && file->private_data);
    return 0;
}
static void nv_rs_dmabuf_revoke_pdev(struct pci_dev *pdev, struct nv_rs_dmabuf_removal *removal) {
    assert(pdev == &card && !nv_rs_rmapi_lock.held);
    removal->active = true;
}
static void nv_rs_dmabuf_flush_unpins(void) { assert(!nv_rs_rmapi_lock.held); }
static void nv_rs_dmabuf_drop_pdev_pins(struct pci_dev *pdev) { assert(pdev == &card && nv_rs_rmapi_lock.held); }
static void nv_rs_dmabuf_removal_done(struct nv_rs_dmabuf_removal *removal) { assert(removal->active); removal->active = false; }
static bool nv_rs_modeset_unregister_gpu(u32 gpu_id) {
    assert(gpu_id == 0x100 && !nv_rs_rmapi_lock.held);
    return true;
}
static bool nv_rs_modeset_retire_gpu(u32 gpu_id) {
    assert(gpu_id == 0x100 && !nv_rs_rmapi_lock.held);
    return true;
}
#define pr_err(...) ((void)0)
static void msleep(unsigned int ms) { (void)ms; assert(!"unexpected modeset wait"); }
static int nv_rs_gpu_owner_runtime_stop(struct nv_rs_gpu_owner *value) {
    assert(value == &owner && !nv_rs_rmapi_lock.held && node()->runtime_start_users.value == 0);
    stop_calls++;
    return stop_result;
}
static int nv_rs_rmapi_gpu_remove(void *state, u32 domain, u8 bus_number, u8 slot) {
    assert(state == &state_storage && nv_rs_rmapi_lock.held);
    assert(domain == 0 && bus_number == 1 && slot == 0 && open_count == 0);
    rm_remove_calls++;
    if (rm_remove_result) return rm_remove_result;
    minor_result = -1;
    return 0;
}
static struct device *get_device(struct device *dev) { assert(dev == &card.dev); dev->refs++; return dev; }
static void put_device(struct device *dev) { assert(dev == &card.dev && dev->refs > 0); dev->refs--; }
static u32 nv_rs_gpu_slot_deactivate(u32 minor) { assert(minor == 0); slot_deactivations++; return ++slot_generation; }
static void nv_rs_rmapi_revoke_gpu_userd(int minor, u32 generation) { assert(minor == 0 && generation == 42 && !nv_rs_rmapi_lock.held); }
static void nv_rs_rmapi_revoke_gpu_plat_io(int minor, u32 generation) { assert(minor == 0 && generation == 42 && !nv_rs_rmapi_lock.held); }
static void nv_rs_rmapi_revoke_gpu_dyn_bar1(int minor, unsigned int generation, u32 gpu_id) {
    assert(minor == 0 && generation == 42 && gpu_id == 0x100 && !nv_rs_rmapi_lock.held);
}
static void nv_rs_pgraph_rc_drain_gpu(u32 gpu_id, bool wait_inflight) {
    (void)wait_inflight;
    assert(gpu_id == 0x100 && !nv_rs_rmapi_lock.held);
}
static void nv_rs_rmapi_hbm_slot_reclaim(void *state, u32 gpu_id) {
    assert(state == &state_storage && gpu_id == 0x100 && nv_rs_rmapi_lock.held);
}
static void nv_rs_rmapi_allocs_unmap_dev(struct device *dev) { assert(dev == &card.dev && !nv_rs_rmapi_lock.held); }
static void nv_rs_uvm_unmap_gpu_dev(struct device *dev) { assert(dev == &card.dev && !nv_rs_rmapi_lock.held); }
static void device_destroy(void *class, unsigned dev) { (void)class; (void)dev; }
static void misc_deregister(struct miscdevice *misc) { assert(misc == &node()->misc && !nv_rs_rmapi_lock.held); }
static void release_cookie(void *cookie) {
    assert(cookie == &owner && !nv_rs_rmapi_lock.held && node()->runtime_start_users.value == 0);
    cleanup_calls++;
}
'''

TESTS = r'''
static void reset_case(const char *label) {
    assert(!nv_rs_rmapi_lock.held && !contexts_live);
    memset(nv_rs_rmapi_gpu_nodes, 0, sizeof(nv_rs_rmapi_gpu_nodes));
    memset(&card, 0, sizeof(card));
    bus.domain = 0; bus.number = 1; card.bus = &bus; card.devfn = 0;
    node()->live = true; node()->pdev = &card; node()->dev = &card.dev;
    node()->owner = &owner; node()->generation = 42;
    node()->release = release_cookie; node()->cookie = &owner;
    nv_rs_rmapi_state = &state_storage;
    minor_result = open_count = open_result = start_result = stop_result = 0;
    start_calls = stop_calls = open_calls = attach_reads = wakeups = cleanup_calls = 0;
    slot_generation = 42;
    slot_deactivations = rm_remove_calls = queue_calls = node_locks = commit_reservations = 0;
    runtime_enabled = true; fail_context = false;
    card.dev.registered = true;
    work_pending = false; work_delay = 0;
    owner_remove_calls = rm_remove_result = 0; before_device_lock = NULL;
    before_node_lock = NULL; during_start = NULL;
    interleaved_remove_result = 999;
    printf("case %d: %s\n", ++cases, label); fflush(stdout);
}
static int open_gpu(bool kernel, bool compat) {
    struct inode inode = { .major = compat ? NV_RS_COMPAT_MAJOR : 10, .minor = 0 };
    struct file file = { .private_data = &node()->misc };
    int rc = kernel ? nv_rs_rmapi_kernel_open_gpu(0x100, true) : nv_rs_rmapi_gpu_open_file(&inode, &file);
    if (!kernel) {
        if (!rc) {
            struct nv_rs_rmapi_file *context = file.private_data;
            assert(context->generation == 42 && context->gpu == 0);
            kfree(context);
        } else assert(file.private_data == &node()->misc);
    }
    assert(!nv_rs_rmapi_lock.held && !contexts_live && node()->runtime_start_users.value == 0);
    return rc;
}
static int remove_gpu(void) { return nv_rs_rmapi_node_gpu_remove_dev(0, 1, 0, &card); }
static void remove_before_commit(int ordinal) {
    if (ordinal != 2) return;
    before_node_lock = NULL;
    interleaved_remove_result = remove_gpu();
    assert(interleaved_remove_result == -EBUSY);
    assert(node()->runtime_start_users.value == 1);
    assert(node()->live && node()->owner == &owner && node()->generation == 42);
    assert(!cleanup_calls && !slot_deactivations && !rm_remove_calls);
    nv_rs_rmapi_node_retain_removed_gpu(&card);
}
static void change_generation(int ordinal) {
    if (ordinal != 2) return;
    before_node_lock = NULL;
    node()->generation++;
}
static void change_owner(int ordinal) {
    if (ordinal != 2) return;
    before_node_lock = NULL;
    node()->owner = &replacement_owner;
}
static void failed_start_removal(void) {
    assert(remove_gpu() == -EBUSY);
    nv_rs_rmapi_node_retain_removed_gpu(&card);
}
static void open_remove_interleavings(void) {
    for (int kind = 0; kind < 3; kind++) {
        bool kernel = kind == 0, compat = kind == 2;
        for (int runtime = 0; runtime < 2; runtime++) {
            reset_case("real PCI remove before open commit retains node; open drops its pin");
            runtime_enabled = runtime;
            before_node_lock = remove_before_commit;
            assert(open_gpu(kernel, compat) == -ENODEV);
            assert(interleaved_remove_result == -EBUSY && node()->remove_pending);
            assert(!open_calls && !attach_reads && !cleanup_calls);
            assert(start_calls == runtime && wakeups == 1 && queue_calls >= 1);
            assert(remove_gpu() == 0);
            assert(cleanup_calls == 1 && slot_deactivations == 1 && rm_remove_calls == 1);
            assert(!node()->live && !node()->owner);
        }
        reset_case("healthy open commits before releasing reservation; retained close can retire");
        assert(open_gpu(kernel, compat) == 0);
        assert(commit_reservations == 1 && open_count == 1 && open_calls == 1 && attach_reads == 1);
        assert(remove_gpu() == -EBUSY);
        nv_rs_rmapi_node_retain_removed_gpu(&card);
        assert(open_gpu(kernel, compat) == -ENODEV);
        assert(external_clients == (int)kernel);
        nv_rs_rmapi_kernel_close_gpu(0x100, kernel);
        assert(!external_clients);
        assert(open_count == 0 && node()->remove_pending);
        assert(remove_gpu() == 0 && cleanup_calls == 1);

        reset_case("generation change cannot commit old open to a replacement slot");
        before_node_lock = change_generation;
        assert(open_gpu(kernel, compat) == -ENODEV);
        assert(!open_calls && !attach_reads && wakeups == 1);

        reset_case("owner change cannot commit an old owner's open");
        before_node_lock = change_owner;
        assert(open_gpu(kernel, compat) == -ENODEV);
        assert(!open_calls && !attach_reads && wakeups == 1);

        reset_case("runtime failure keeps reservation through cleanup under RM mutex");
        start_result = -EIO; during_start = failed_start_removal;
        assert(open_gpu(kernel, compat) == -EIO);
        assert(node()->remove_pending && !open_calls && !cleanup_calls && wakeups == 1);
        assert(remove_gpu() == 0 && cleanup_calls == 1);

        reset_case("frozen or dead node refuses before any runtime call");
        node()->reload_frozen = true;
        assert(open_gpu(kernel, compat) == -EBUSY);
        node()->reload_frozen = false; node()->live = false;
        assert(open_gpu(kernel, compat) == -ENODEV);
        assert(!start_calls && !open_calls && !wakeups);

        reset_case("downstream open failure releases reservation once");
        open_result = -EIO;
        assert(open_gpu(kernel, compat) == -EIO);
        assert(open_calls == 1 && open_count == 0 && wakeups == 1);

        reset_case("ownerless software open still reserves the node until commit");
        node()->owner = NULL;
        assert(open_gpu(kernel, compat) == 0);
        assert(!start_calls && commit_reservations == 1 && open_count == 1);
        assert(external_clients == (int)kernel);
        nv_rs_rmapi_kernel_close_gpu(0x100, kernel);
        assert(!external_clients);
        assert(open_count == 0);
    }
    reset_case("diagnostic reservation remains paired across removal");
    int minor = nv_rs_rmapi_owner_open_begin(&owner);
    assert(minor == 0 && node()->runtime_start_users.value == 1);
    assert(remove_gpu() == -EBUSY);
    nv_rs_rmapi_node_retain_removed_gpu(&card);
    nv_rs_rmapi_owner_open_end(minor);
    assert(node()->runtime_start_users.value == 0 && queue_calls >= 1);
    assert(nv_rs_rmapi_owner_open_begin(&owner) == -EBUSY);
    assert(remove_gpu() == 0 && cleanup_calls == 1);
}

static void fire_work(void) {
    assert(work_pending);
    work_pending = false;
    nv_rs_rmapi_retry_removed_gpus(&nv_rs_rmapi_remove_work.work);
    assert(!nv_rs_rmapi_lock.held && !card.dev.held && card.dev.refs == 0);
}
static void forget_while_waiting_for_device_lock(void) {
    assert(!nv_rs_rmapi_lock.held && !card.dev.held);
    /* Another device-serialized remover already completed this generation. */
    node()->remove_pending = false;
    node()->live = false;
    node()->owner = NULL;
}
static void retained_retry_cases(void) {
    reset_case("transient runtime stop failures schedule one delayed retry and preserve backing");
    stop_result = -EAGAIN;
    nv_rs_rmapi_node_retain_removed_gpu(&card);
    assert(work_pending && work_delay == 0);
    for (int attempt = 0; attempt < 3; attempt++) {
        int queued = queue_calls;
        fire_work();
        assert(work_pending && work_delay > 0 && work_delay <= 1000);
        assert(queue_calls == queued + 1 && stop_calls == attempt + 1);
        assert(node()->live && node()->remove_pending && node()->owner == &owner);
        assert(!owner_remove_calls && !cleanup_calls && !slot_deactivations && !rm_remove_calls);
    }
    stop_result = 0;
    fire_work();
    assert(!work_pending && !node()->live && !node()->owner);
    assert(owner_remove_calls == 1 && cleanup_calls == 1 && slot_deactivations == 1);

    reset_case("RM firmware-retirement failure preserves backing and retries after delay");
    rm_remove_result = -EAGAIN;
    nv_rs_rmapi_node_retain_removed_gpu(&card);
    fire_work();
    assert(work_pending && work_delay > 0 && rm_remove_calls == 1);
    assert(node()->live && node()->owner == &owner && !cleanup_calls && !owner_remove_calls);
    rm_remove_result = 0;
    fire_work();
    assert(!work_pending && cleanup_calls == 1 && owner_remove_calls == 1 && rm_remove_calls == 2);

    reset_case("open fd prevents repeated retirement; its production close queues retry");
    open_count = 1;
    nv_rs_rmapi_node_retain_removed_gpu(&card);
    fire_work();
    assert(!work_pending && !stop_calls && !rm_remove_calls && !cleanup_calls);
    nv_rs_rmapi_kernel_close_gpu(0x100, false);
    assert(work_pending && work_delay == 0 && open_count == 0);
    fire_work();
    assert(!work_pending && cleanup_calls == 1 && owner_remove_calls == 1);

    reset_case("external reference release queues retirement only when the last one leaves");
    node()->external_users = 2;
    nv_rs_rmapi_node_retain_removed_gpu(&card);
    fire_work();
    assert(!work_pending && !stop_calls && !cleanup_calls);
    nv_rs_rmapi_external_put(&card);
    assert(!work_pending && node()->external_users == 1);
    nv_rs_rmapi_external_put(&card);
    assert(work_pending && node()->external_users == 0);
    fire_work();
    assert(cleanup_calls == 1 && owner_remove_calls == 1 && !work_pending);

    reset_case("startup reservation stops polling until production open_end queues retry");
    node()->runtime_start_users.value = 1;
    nv_rs_rmapi_node_retain_removed_gpu(&card);
    fire_work();
    assert(!work_pending && !stop_calls && !cleanup_calls);
    nv_rs_rmapi_owner_open_end(0);
    assert(work_pending && work_delay == 0);
    fire_work();
    assert(cleanup_calls == 1 && owner_remove_calls == 1 && !work_pending);

    reset_case("device not ready is retried with delay without touching firmware");
    card.dev.registered = false;
    nv_rs_rmapi_node_retain_removed_gpu(&card);
    fire_work();
    assert(work_pending && work_delay > 0 && !stop_calls && !cleanup_calls);
    card.disconnected = true;
    fire_work();
    assert(!work_pending && cleanup_calls == 1 && owner_remove_calls == 1);

    reset_case("a different bound driver is never retired by the retry worker");
    card.dev.driver = &replacement_owner;
    nv_rs_rmapi_node_retain_removed_gpu(&card);
    fire_work();
    assert(work_pending && work_delay > 0 && !stop_calls && !cleanup_calls);
    card.dev.driver = NULL;
    fire_work();
    assert(!work_pending && cleanup_calls == 1 && owner_remove_calls == 1);

    reset_case("owner snapshot is revalidated after acquiring the device lock");
    nv_rs_rmapi_node_retain_removed_gpu(&card);
    before_device_lock = forget_while_waiting_for_device_lock;
    fire_work();
    assert(!work_pending && !stop_calls && !rm_remove_calls && !owner_remove_calls && !cleanup_calls);
}

int main(void) {
    if (!getenv("NV_RS_HOST_ONLY_RETRY")) open_remove_interleavings();
    retained_retry_cases();
    printf("PASS: %d production C admission/retained-retry scenarios; OS and firmware callbacks are stubs.\n", cases);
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
        with tempfile.TemporaryDirectory(prefix="rmapi-open-admission-") as directory:
            source = Path(directory) / "admission.c"
            binary = Path(directory) / "admission-tests"
            source.write_text(harness)
            compiled = subprocess.run(
                [args.cc, "-std=c11", "-O0", "-Wall", "-Werror", "-Wno-unused-function", str(source), "-o", str(binary)],
                timeout=60, check=False,
            )
            if compiled.returncode:
                return compiled.returncode
            return subprocess.run([str(binary)], timeout=10, check=False).returncode
    except (OSError, subprocess.TimeoutExpired) as error:
        print(f"C admission tests could not run: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())


