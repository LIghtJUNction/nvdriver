#!/usr/bin/env python3
"""Exercise production PM restart admission with a host-only C fixture.

The C bodies are extracted unchanged from rmapi_node.c and pci_driver.c. Kernel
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
RMAPI_FUNCTIONS = (
    ("int", "nv_rs_rmapi_owner_open_begin"),
    ("void", "nv_rs_rmapi_owner_open_end"),
)
PCI_FUNCTIONS = (
    ("int", "nv_rs_pm_do_resume"),
    ("int", "nv_rs_pmops_runtime_resume"),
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


def extract(source: str, functions) -> list[str]:
    masked = mask_c(source)
    output = []
    for result_type, name in functions:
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
#include <string.h>
typedef uint32_t u32;
#define NV_RS_RMAPI_MAX_GPUS 4
#define NV_RS_PM_RESUME_RESTART_RUNTIME (1u << 1)
#define PCI_D0 0
#define READ_ONCE(value) (value)
#define dev_err(...) ((void)0)
#define container_of(pointer, type, member) ((type *)((char *)(pointer) - offsetof(type, member)))
typedef struct { int value; } atomic_t;
struct mutex { bool held; };
struct device { int unused; };
struct nv_rs_gpu_owner { int id; };
struct pci_dev { struct device dev; struct nv_rs_gpu_owner *owner; };
struct nv_rs_pci { int refs, pm_resuming; };
struct nv_rs_rmapi_gpu_node {
    bool live, reload_frozen, remove_pending;
    struct nv_rs_gpu_owner *owner;
    atomic_t runtime_start_users;
};
static struct nv_rs_rmapi_gpu_node nv_rs_rmapi_gpu_nodes[NV_RS_RMAPI_MAX_GPUS];
static struct mutex nv_rs_rmapi_lock;
static int nv_rs_rmapi_owner_wq, nv_rs_rmapi_remove_work;
static struct pci_dev card;
static struct nv_rs_gpu_owner owner;
static struct nv_rs_pci lease;
static int gpu_state, start_calls, start_error, pm_decision, finish_calls, notify_calls;
static int queue_calls, wakeups, cases, lease_gets;
static u32 pm_flags;
static bool engines, lease_available, freeze_during_start;
static struct nv_rs_rmapi_gpu_node *node(void) { return &nv_rs_rmapi_gpu_nodes[0]; }
static void mutex_lock(struct mutex *m) { assert(m == &nv_rs_rmapi_lock && !m->held); m->held = true; }
static void mutex_unlock(struct mutex *m) { assert(m == &nv_rs_rmapi_lock && m->held); m->held = false; }
static void atomic_inc(atomic_t *a) { a->value++; }
static bool atomic_dec_and_test(atomic_t *a) { assert(a->value > 0); return --a->value == 0; }
static void wake_up_all(int *q) { assert(q == &nv_rs_rmapi_owner_wq); wakeups++; }
static void schedule_delayed_work(int *w, unsigned long delay) {
    assert(w == &nv_rs_rmapi_remove_work && delay == 0); queue_calls++;
}
#define schedule_work(w) schedule_delayed_work((w), 0)
static struct pci_dev *to_pci_dev(struct device *d) { return container_of(d, struct pci_dev, dev); }
static struct nv_rs_gpu_owner *pci_get_drvdata(struct pci_dev *p) { assert(p == &card); return p->owner; }
static void *nv_rs_gpu_owner_state(struct nv_rs_gpu_owner *o) { assert(o == &owner); return &gpu_state; }
static int nv_rs_gpu_pm_resume_begin(void *gpu, u32 *flags, u32 *gpu_id) {
    assert(gpu == &gpu_state); *flags = pm_flags; *gpu_id = 0x100; return pm_decision;
}
static int nv_rs_gpu_pm_runtime_resume(void *gpu, u32 *flags) {
    assert(gpu == &gpu_state); *flags = pm_flags; return pm_decision;
}
static void nv_rs_gpu_pm_resume_finish(void *gpu) { assert(gpu == &gpu_state); finish_calls++; }
static void pci_set_power_state(struct pci_dev *p, int state) { assert(p == &card && state == PCI_D0); }
static void pci_restore_state(struct pci_dev *p) { assert(p == &card); }
static int pci_enable_device_mem(struct pci_dev *p) { assert(p == &card); return 0; }
static void pci_set_master(struct pci_dev *p) { assert(p == &card); }
static int nv_rs_gpu_pm_verify_alive(void *gpu) { assert(gpu == &gpu_state); return 0; }
static void nv_rs_rmapi_runtime_userd_ready(u32 gpu, bool verified) { assert(gpu == 0x100 && verified); }
static void nv_rs_modeset_notify_resume(u32 gpu) { assert(gpu == 0x100); notify_calls++; }
static bool nv_rs_runtime_engines(void) { return engines; }
static struct nv_rs_pci *nv_rs_gpu_owner_pci_get(struct nv_rs_gpu_owner *o) {
    assert(o == &owner && !nv_rs_rmapi_lock.held); lease_gets++;
    if (!lease_available) return NULL;
    lease.refs++; return &lease;
}
static void nv_rs_pci_pm_resume_enter(struct nv_rs_pci *p) { assert(p == &lease && p->refs > 0); p->pm_resuming++; }
static void nv_rs_pci_pm_resume_leave(struct nv_rs_pci *p) { assert(p == &lease && p->pm_resuming > 0); p->pm_resuming--; }
static void nv_rs_pci_put(struct nv_rs_pci *p) { assert(p == &lease && p->refs > 0); p->refs--; }
static int nv_rs_gpu_owner_runtime_start(struct nv_rs_gpu_owner *o) {
    assert(o == &owner && !nv_rs_rmapi_lock.held);
    assert(node()->runtime_start_users.value > 0 && lease.refs == 1 && lease.pm_resuming == 1);
    assert(!node()->reload_frozen);
    start_calls++;
    if (freeze_during_start) { node()->reload_frozen = true; node()->remove_pending = true; }
    return start_error;
}
'''

TESTS = r'''
static void reset_case(const char *name) {
    assert(!nv_rs_rmapi_lock.held && !lease.refs && !lease.pm_resuming);
    memset(nv_rs_rmapi_gpu_nodes, 0, sizeof(nv_rs_rmapi_gpu_nodes));
    node()->live = true; node()->owner = &owner; card.owner = &owner;
    start_calls = start_error = finish_calls = notify_calls = queue_calls = wakeups = lease_gets = 0;
    engines = lease_available = true; freeze_during_start = false;
    pm_flags = NV_RS_PM_RESUME_RESTART_RUNTIME; pm_decision = 1;
    printf("case %d: %s\n", ++cases, name); fflush(stdout);
}
static int resume_gpu(bool runtime) {
    int result = runtime ? nv_rs_pmops_runtime_resume(&card.dev) : nv_rs_pm_do_resume(&card.dev);
    assert(!nv_rs_rmapi_lock.held && !lease.refs && !lease.pm_resuming);
    return result;
}
int main(void) {
    for (int runtime = 0; runtime < 2; runtime++) {
        reset_case("frozen RM admission blocks PM engine restart");
        node()->reload_frozen = true;
        assert(resume_gpu(runtime) == -EIO);
        assert(!start_calls && !lease_gets && !node()->runtime_start_users.value);

        reset_case("healthy PM restart holds reservation and PM guard through runtime_start");
        assert(resume_gpu(runtime) == 0);
        assert(start_calls == 1 && lease_gets == 1 && wakeups == 1 && !node()->runtime_start_users.value);

        reset_case("runtime-start error unwinds the reservation and PM/PCI references");
        start_error = -EIO;
        assert(resume_gpu(runtime) == -EIO);
        assert(start_calls == 1 && wakeups == 1 && !node()->runtime_start_users.value);

        reset_case("missing PCI lease never starts runtime and drops the reservation");
        lease_available = false;
        assert(resume_gpu(runtime) == -EIO);
        assert(!start_calls && wakeups == 1 && !node()->runtime_start_users.value);

        reset_case("unpublished or different owner cannot bypass RM admission through PM");
        node()->live = false;
        assert(resume_gpu(runtime) == -EIO);
        assert(!start_calls && !lease_gets && !node()->runtime_start_users.value);

        reset_case("PM invoked under an outer open reservation preserves the caller's pin");
        int outer = nv_rs_rmapi_owner_open_begin(&owner);
        assert(outer == 0 && node()->runtime_start_users.value == 1);
        assert(resume_gpu(runtime) == 0);
        assert(start_calls == 1 && node()->runtime_start_users.value == 1 && !wakeups);
        nv_rs_rmapi_owner_open_end(outer);
        assert(node()->runtime_start_users.value == 0 && wakeups == 1);

        reset_case("retained removal during restart is requeued when PM drops its last pin");
        freeze_during_start = true;
        assert(resume_gpu(runtime) == 0);
        assert(node()->remove_pending && !node()->runtime_start_users.value && queue_calls == 1);

        reset_case("no restart requested preserves the existing PM-only path");
        pm_flags = 0;
        assert(resume_gpu(runtime) == 0 && !start_calls && !lease_gets && !wakeups);

        reset_case("disabled runtime engines do not acquire a startup reservation");
        engines = false;
        assert(resume_gpu(runtime) == 0 && !start_calls && !lease_gets && !wakeups);
    }
    printf("PASS: %d production C PM admission scenarios; PCI and engine callbacks are stubs.\n", cases);
    return 0;
}
'''


def make_harness(rmapi: str, pci: str) -> str:
    pci_functions = list(PCI_FUNCTIONS)
    # Allow the same regression to execute the unfixed callback bodies.
    if re.search(r"^static int nv_rs_pm_restart_runtime\(", pci, re.MULTILINE):
        pci_functions.insert(0, ("int", "nv_rs_pm_restart_runtime"))
    bodies = extract(rmapi, RMAPI_FUNCTIONS) + extract(pci, pci_functions)
    return "/* Unmodified production C function bodies follow host service stubs. */\n" + FIXTURE + "\n" + "\n\n".join(bodies) + "\n" + TESTS

def main() -> int:
    root = Path(__file__).resolve().parents[1]
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rmapi", type=Path, default=root / "kernel-open/nvidia/rmapi_node.c")
    parser.add_argument("--pci", type=Path, default=root / "kernel-open/nvidia/pci_driver.c")
    parser.add_argument("--cc", default="cc")
    args = parser.parse_args()
    try:
        harness = make_harness(args.rmapi.read_text(), args.pci.read_text())
        with tempfile.TemporaryDirectory(prefix="nv-pm-admission-") as directory:
            source = Path(directory) / "pm.c"
            binary = Path(directory) / "pm-test"
            source.write_text(harness)
            compile_result = subprocess.run([args.cc, "-std=c11", "-O0", "-Wall", "-Werror", str(source), "-o", str(binary)], timeout=60)
            if compile_result.returncode:
                return compile_result.returncode
            return subprocess.run([str(binary)], timeout=10).returncode
    except (OSError, UnicodeError, ValueError, subprocess.TimeoutExpired) as error:
        print(f"PM admission host test failed: {error}", file=sys.stderr)
        return 1

if __name__ == "__main__":
    sys.exit(main())


