#!/usr/bin/env python3
"""Exercise the actual RM device and kernel open admission across RTD3 wake."""
from pathlib import Path
import os
import re
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]


def extract(source, signature):
    match = re.search(rf"(?m)^{re.escape(signature)}[^{{]*\n\{{[\s\S]*?\n\}}", source)
    if not match:
        raise AssertionError(f"missing function {signature}")
    return match.group()


FIXTURE = r"""
#include <assert.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <stdlib.h>
#include <errno.h>
typedef uint32_t u32;
typedef uint8_t u8;
struct nv_rs_pci { int refs; };
struct nv_rs_gpu_owner { struct nv_rs_pci *pci; };
struct nv_rs_pci_pm_hold { bool held; };
struct nv_rs_rmapi_file { unsigned generation; struct nv_rs_pci_pm_hold pm_hold; };
struct nv_rs_rmapi_gpu_node {
    bool live, remove_pending, reload_frozen;
    struct nv_rs_gpu_owner *owner;
    unsigned generation;
    int runtime_start_users;
};
struct inode { int unused; };
struct file { void *private_data; };
#define NV_RS_RMAPI_MAX_GPUS 1
static struct nv_rs_rmapi_gpu_node nv_rs_rmapi_gpu_nodes[NV_RS_RMAPI_MAX_GPUS];
static bool nv_rs_rmapi_lock;
static void *nv_rs_rmapi_state = &nv_rs_rmapi_lock;
static struct nv_rs_pci pci;
static struct nv_rs_gpu_owner gpu_owner;
static int hook, wake_error, start_error, opens, releases, power_gets, power_puts, starters, ends, refs, contexts;
#define lockdep_assert_held(p) assert(*(p))
#define atomic_inc(p) ++*(p)
#define WARN_ON(x) assert(!(x))
#define kfree(p) nv_rs_rmapi_context_put(p)
static bool nv_rs_rmapi_driver_version_supported(void) { return true; }
static bool nv_rs_runtime_engines(void) { return true; }
static void nv_rs_rmapi_lock_acquire(void) { assert(!nv_rs_rmapi_lock); nv_rs_rmapi_lock = true; }
static void mutex_unlock(bool *p) { assert(*p); *p = false; }
static void nv_rs_rmapi_node_unlock(void) { mutex_unlock(&nv_rs_rmapi_lock); }
static struct nv_rs_rmapi_file *nv_rs_rmapi_context(struct file *f, int gpu) {
    struct nv_rs_rmapi_file *context = calloc(1, sizeof(*context));
    (void)f; assert(gpu == 0);
    if (context) contexts++;
    return context;
}
static void nv_rs_rmapi_context_put(struct nv_rs_rmapi_file *context) {
    assert(context && contexts == 1); contexts--; free(context);
}
static void wake_hook(void) {
    struct nv_rs_rmapi_gpu_node *n = &nv_rs_rmapi_gpu_nodes[0];
    assert(!nv_rs_rmapi_lock && n->runtime_start_users == 1);
    if (hook == 1) n->remove_pending = true;
    if (hook == 2) n->reload_frozen = true;
    if (hook == 3) n->generation++;
}
static int nv_rs_rmapi_owner_pm_hold(struct nv_rs_gpu_owner *owner, struct nv_rs_pci_pm_hold *h) {
    assert(owner == &gpu_owner); wake_hook();
    if (wake_error) return wake_error;
    h->held = true; return 0;
}
static void nv_rs_pci_pm_hold_release(struct nv_rs_pci_pm_hold *h) {
    assert(!nv_rs_rmapi_lock);
    if (h->held) { h->held = false; releases++; }
}
static int nv_rs_gpu_owner_runtime_start(struct nv_rs_gpu_owner *owner) {
    assert(owner == &gpu_owner && !nv_rs_rmapi_lock);
    assert(nv_rs_rmapi_gpu_nodes[0].runtime_start_users == 1);
    starters++; return start_error;
}
static int nv_rs_rmapi_gpu_open(void *state, int gpu) {
    assert(state == nv_rs_rmapi_state && gpu == 0 && nv_rs_rmapi_lock);
    assert(nv_rs_rmapi_gpu_nodes[0].runtime_start_users == 1);
    opens++; return 0;
}
static void nv_rs_rmapi_read_attach_registers(struct nv_rs_rmapi_gpu_node *n, int gpu) {
    assert(n == &nv_rs_rmapi_gpu_nodes[gpu] && nv_rs_rmapi_lock);
}
static void nv_rs_rmapi_owner_open_end(int gpu) {
    assert(gpu == 0 && nv_rs_rmapi_lock && nv_rs_rmapi_gpu_nodes[0].runtime_start_users == 1);
    nv_rs_rmapi_gpu_nodes[0].runtime_start_users--; ends++;
}
static int nonseekable_open(struct inode *i, struct file *f) { (void)i; assert(f->private_data); return 0; }
static int nv_rs_rmapi_gpu_minor(void *state, u32 domain, u8 bus, u8 slot) {
    assert(nv_rs_rmapi_lock && state == nv_rs_rmapi_state);
    (void)domain; (void)bus; (void)slot; return 0;
}
static struct nv_rs_pci *nv_rs_gpu_owner_pci_get(struct nv_rs_gpu_owner *owner) {
    if (!owner) return NULL;
    assert(owner == &gpu_owner);
    refs++; return owner->pci;
}
static int nv_rs_pci_power_get(struct nv_rs_pci *p) {
    assert(p == &pci); wake_hook(); power_gets++; return wake_error;
}
static void nv_rs_pci_power_put_autosuspend(struct nv_rs_pci *p) {
    assert(p == &pci && !nv_rs_rmapi_lock); power_puts++;
}
static void nv_rs_pci_put(struct nv_rs_pci *p) { if (p) { assert(p == &pci && refs > 0); refs--; } }
static int nv_rs_rmapi_gpu_external_client(void *state, u32 gpu, int add) {
    assert(nv_rs_rmapi_lock && state == nv_rs_rmapi_state && gpu == 0 && add == 1);
    return 0;
}
static void reset(int what, int wake, int start, bool owned) {
    struct nv_rs_rmapi_gpu_node *n = &nv_rs_rmapi_gpu_nodes[0];
    assert(!nv_rs_rmapi_lock && refs == 0 && contexts == 0);
    gpu_owner.pci = &pci;
    *n = (struct nv_rs_rmapi_gpu_node){.live=true,.generation=10,.owner=owned?&gpu_owner:NULL};
    hook=what; wake_error=wake; start_error=start;
    opens=releases=power_gets=power_puts=starters=ends=0;
}
"""

CHECKS = r"""
int main(void) {
    struct inode inode = {0};
    struct file f = {0};
    for (int h = 0; h <= 3; ++h) {
        int expected = h == 2 ? -EBUSY : h ? -ENODEV : 0;
        reset(h, 0, 0, true); f.private_data=NULL;
        assert(nv_rs_rmapi_gpu_open_index(0, &inode, &f) == expected);
        assert(ends == 1 && starters == 1 && opens == !expected && !nv_rs_rmapi_lock);
        if (!expected) {
            struct nv_rs_rmapi_file *ctx=f.private_data;
            assert(ctx->generation == 10 && ctx->pm_hold.held && releases == 0);
            nv_rs_pci_pm_hold_release(&ctx->pm_hold); nv_rs_rmapi_context_put(ctx);
        }
        assert(releases == 1 && nv_rs_rmapi_gpu_nodes[0].runtime_start_users == 0);

        reset(h, 0, 0, true);
        assert(nv_rs_rmapi_kernel_open_gpu(0, true) == expected);
        assert(power_gets == 1 && power_puts == !!expected && refs == 0);
        assert(ends == 1 && starters == 1 && opens == !expected && !nv_rs_rmapi_lock);
    }
    reset(0, -EIO, 0, true);
    assert(nv_rs_rmapi_gpu_open_index(0, &inode, &f) == -EIO);
    assert(ends == 1 && starters == 0 && opens == 0 && releases == 0);
    reset(0, -EIO, 0, true);
    assert(nv_rs_rmapi_kernel_open_gpu(0, true) == -EIO);
    assert(power_gets == 1 && power_puts == 0 && starters == 0 && refs == 0 && ends == 1);
    reset(0, 0, -EIO, true);
    assert(nv_rs_rmapi_gpu_open_index(0, &inode, &f) == -EIO);
    assert(ends == 1 && starters == 1 && opens == 0 && releases == 1);
    reset(0, 0, -EIO, true);
    assert(nv_rs_rmapi_kernel_open_gpu(0, true) == -EIO);
    assert(power_gets == 1 && power_puts == 1 && starters == 1 && refs == 0 && ends == 1);
    reset(0, 0, 0, false);
    assert(nv_rs_rmapi_gpu_open_index(0, &inode, &f) == 0);
    nv_rs_rmapi_context_put(f.private_data);
    assert(ends == 1 && opens == 1 && starters == 0 && releases == 0);
    reset(0, 0, 0, false);
    assert(nv_rs_rmapi_kernel_open_gpu(0, true) == 0);
    assert(ends == 1 && opens == 1 && starters == 0 && power_gets == 0 && power_puts == 0);
    reset(0, 0, 0, true); nv_rs_rmapi_gpu_nodes[0].reload_frozen = true;
    assert(nv_rs_rmapi_gpu_open_index(0, &inode, &f) == -EBUSY);
    assert(nv_rs_rmapi_kernel_open_gpu(0, true) == -EBUSY);
    assert(ends == 0 && power_gets == 0 && starters == 0 && contexts == 0);
    return 0;
}
"""


class RmapiRtd3Admission(unittest.TestCase):
    def test_open_reservation_survives_wake_and_unwinds_power_ref(self):
        source = (ROOT / "kernel-open/nvidia/rmapi_node.c").read_text()
        parts = [
            FIXTURE,
            extract(source, "static bool nv_rs_rmapi_node_is_same("),
            extract(source, "static int nv_rs_rmapi_gpu_open_index("),
            extract(source, "int nv_rs_rmapi_kernel_open_gpu("),
            CHECKS,
        ]
        with tempfile.TemporaryDirectory() as d:
            c = Path(d) / "test.c"
            exe = Path(d) / "test"
            c.write_text("\n".join(parts))
            subprocess.run([os.environ.get("CC", "cc"), "-std=c11", "-Wall", "-Wextra", "-Werror", str(c), "-o", str(exe)], check=True)
            subprocess.run([str(exe)], check=True, timeout=5)


if __name__ == "__main__":
    unittest.main()
