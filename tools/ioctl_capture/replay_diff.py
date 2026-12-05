#!/usr/bin/env python3
"""Normalise, summarise and diff NVIDIA ioctl captures made by nv_ioctl_capture.so.

  replay_diff.py golden RAW.jsonl [RAW2.jsonl ...] -o captures/golden/stock-620.73.04.json
      Reduce raw captures of the stock driver to a handle-free, committed golden transcript.
  replay_diff.py controls GOLDEN.json
      Print a deterministic control/size/status/count table from a golden transcript.
  replay_diff.py diff GOLDEN.json WORKLOAD CANDIDATE.jsonl [--baseline captures/baseline-ours.json] [--update-baseline]
      Compare a candidate capture (nvidia_rs) with the golden transcript, per workload step.
      Exit 1 on a divergence that is not in the baseline (regression gate).
  replay_diff.py update-baselines GOLDEN.json CAPTURE_DIR BASELINE_DIR
      Compare all three replay workloads before publishing their new baselines.

RM_CONTROL steps align by command, params size and any supported input selector. RM_ALLOC
steps align by class and params size. Other ioctls align by node kind and request number.
Opaque handles, addresses and pids are never compared.
"""
import argparse
import difflib
import json
import os
from pathlib import Path
import re
import shutil
import struct
import sys
import tempfile
from collections import Counter

NODE = {
    "nvidiactl": "ctl", "nvidia-rs-rmapi-ctl": "ctl",
    "nvidia-uvm": "uvm", "nvidia-rs-uvm": "uvm",
    "nvidia-uvm-tools": "uvmtools",
}
GPU_NODE_RE = re.compile(r"^(?:nvidia|nvidia-rs-rmapi-gpu)\d+$")
# NV2080_CTRL_GPU_GET_INFOROM_OBJECT_VERSION_PARAMS: objectType[3], major, minor.
INFOROM_OBJECT_VERSION = 0x2080014B
REPLAY_WORKLOADS = ("nvidia-smi-L", "nvidia-smi", "cuda-basic")


def node_kind(dev):
    base = dev.rsplit("/", 1)[-1]
    if base in NODE:
        return NODE[base]
    if GPU_NODE_RE.match(base):
        return "gpu"
    return base


def u32(b, off):
    return struct.unpack_from("<I", b, off)[0] if len(b) >= off + 4 else None


def step_of(rec):
    top = bytes.fromhex(rec["out"])
    nr = int(rec["nr"], 16)
    kind = node_kind(rec["dev"])
    if rec["rc"] < 0:
        return {"kind": "ioctl", "node": kind, "nr": nr, "status": f"errno{rec['errno']}"}
    if kind in ("ctl", "gpu") and int(rec["request"], 16) >> 8 & 0xFF == 0x46:
        if nr == 0x2A:
            step = {"kind": "control", "cmd": u32(top, 8), "size": u32(top, 24), "status": u32(top, 28)}
            if step["cmd"] == INFOROM_OBJECT_VERSION and step["size"] == 5:
                param_input = bytes.fromhex(rec.get("pin", ""))
                if len(param_input) == 5:
                    step["inforom_object"] = param_input[:3].hex()
            return step
        if nr == 0x2B:
            sz_off, st_off = (32, 40) if len(top) >= 48 else (24, 28)
            return {"kind": "alloc", "class": u32(top, 12), "size": u32(top, sz_off), "status": u32(top, st_off)}
        if nr == 0x29:
            return {"kind": "free", "status": u32(top, 12)}
    step = {"kind": "ioctl", "node": kind, "nr": nr, "status": "ok"}
    if kind == "uvm" and "rm_status" in rec:
        step["rm_status"] = rec["rm_status"]
    return step


def key(step, use_inforom_object=False):
    k = [step["kind"]]
    for f in ("node", "nr", "cmd", "class", "size"):
        if f in step:
            k.append(f"{f}={step[f]:#x}" if isinstance(step[f], int) and f in ("cmd", "class") else f"{f}={step[f]}")
    if use_inforom_object and "inforom_object" in step:
        k.append(f"inforom_object={step['inforom_object']}")
    return " ".join(k)


def load_raw(path):
    with open(path) as f:
        return [step_of(json.loads(line)) for line in f if line.strip()]


def cmd_golden(a):
    workloads = {}
    for p in a.raw:
        name = p.rsplit("/", 1)[-1].removesuffix(".jsonl")
        workloads[name] = load_raw(p)
    with open(a.output, "w") as fh:
        json.dump({"driver": a.driver, "workloads": workloads}, fh, indent=0)
    print(a.output, {k: len(v) for k, v in workloads.items()})


def control_table(golden):
    counts = Counter()
    for workload, steps in golden["workloads"].items():
        for step in steps:
            if step["kind"] != "control":
                continue
            fields = (step.get("cmd"), step.get("size"), step.get("status"))
            if any(type(field) is not int or field < 0 for field in fields):
                raise ValueError(f"{workload}: incomplete RM control record")
            counts[fields] += 1
    rows = ["# cmd\tparams_size\tstatus\tcount"]
    rows.extend(
        f"{cmd:#x}\t{size}\t{status:#x}\t{count}"
        for (cmd, size, status), count in sorted(counts.items())
    )
    return "\n".join(rows) + "\n"


def cmd_controls(a):
    try:
        with open(a.golden) as fh:
            table = control_table(json.load(fh))
    except (OSError, ValueError, KeyError, TypeError) as exc:
        print(f"error: {a.golden}: {exc}", file=sys.stderr)
        return 1
    sys.stdout.write(table)
    return 0


def sig(step, use_inforom_object):
    signature = key(step, use_inforom_object) + f" status={step['status']}"
    if "rm_status" in step:
        signature += f" rm_status={step['rm_status']}"
    return signature


def validate_golden(data):
    """Require a complete replay golden that the existing comparator can read."""
    if not isinstance(data, dict):
        raise ValueError("Golden must be a JSON object.")
    if not isinstance(data.get("driver"), str):
        raise ValueError("Golden has no string driver metadata.")
    workloads = data.get("workloads")
    if not isinstance(workloads, dict):
        raise ValueError("Golden workloads must be a JSON object.")
    for name in REPLAY_WORKLOADS:
        steps = workloads.get(name)
        if not isinstance(steps, list) or not steps:
            raise ValueError(f"Golden workload {name!r} must be a nonempty list.")
        for index, step in enumerate(steps):
            if not isinstance(step, dict):
                raise ValueError(f"Golden workload {name!r} step {index} must be an object.")
            context = f"Golden workload {name!r} step {index}"
            fields = {
                "control": ("cmd", "size", "status"),
                "alloc": ("class", "size", "status"),
                "free": ("status",),
                "ioctl": ("node", "nr", "status"),
            }
            kind = step.get("kind")
            if not isinstance(kind, str) or kind not in fields:
                raise ValueError(f"{context} has an unknown kind: {kind!r}.")
            for field in fields[kind]:
                if field not in step:
                    raise ValueError(f"{context} is missing {field!r}.")
            numeric = ("nr", "cmd", "class", "size", "rm_status")
            if kind != "ioctl":
                numeric += ("status",)
            for field in numeric:
                if field in step and (type(step[field]) is not int or step[field] < 0):
                    raise ValueError(f"{context} field {field!r} must be a nonnegative integer.")
            if "node" in step and (not isinstance(step["node"], str) or not step["node"].strip()):
                raise ValueError(f"{context} field 'node' must be a nonempty string.")
            if kind == "ioctl":
                status = step["status"]
                if not isinstance(status, str) or (status != "ok" and re.fullmatch(r"errno[0-9]+", status) is None):
                    raise ValueError(f"{context} ioctl status must be 'ok' or 'errno' followed by a nonnegative integer.")
            if "inforom_object" in step and not isinstance(step["inforom_object"], str):
                raise ValueError(f"{context} field 'inforom_object' must be a string.")
            try:
                sig(step, True)
            except (KeyError, TypeError, ValueError) as error:
                raise ValueError(f"Golden workload {name!r} step {index} cannot be compared: {error}") from error
    return data


def diff_workload(name, gold, cand):
    # Older goldens and header-only captures lack the selector. Fall back for
    # this workload so an unrecorded selector does not turn a match into a diff.
    use_inforom_object = all(
        "inforom_object" in s
        for steps in (gold, cand)
        for s in steps
        if s.get("cmd") == INFOROM_OBJECT_VERSION and s.get("size") == 5
    )
    gk = [key(s, use_inforom_object) for s in gold]
    ck = [key(s, use_inforom_object) for s in cand]
    sm = difflib.SequenceMatcher(None, gk, ck, autojunk=False)
    issues = []
    for op, g0, g1, c0, c1 in sm.get_opcodes():
        if op == "equal":
            for gs, cs, label in zip(gold[g0:g1], cand[c0:c1], gk[g0:g1]):
                if gs["status"] != cs["status"]:
                    issues.append(f"{name}: {label}: stock status={gs['status']} ours status={cs['status']}")
                if "rm_status" in gs and gs["rm_status"] != cs.get("rm_status"):
                    issues.append(f"{name}: {label}: stock UVM rm_status={gs['rm_status']} "
                                  f"ours rm_status={cs.get('rm_status', 'unrecorded')}")
        else:
            for gs in gold[g0:g1]:
                issues.append(f"{name}: missing in ours: {sig(gs, use_inforom_object)}")
            for cs in cand[c0:c1]:
                issues.append(f"{name}: extra in ours: {sig(cs, use_inforom_object)}")
    return issues


def cmd_diff(a):
    if a.update_baseline and not a.baseline:
        print("error: --update-baseline requires --baseline", file=sys.stderr)
        return 2
    with open(a.golden) as fh:
        golden = json.load(fh)["workloads"]
    name = a.workload
    if name not in golden:
        print(f"error: workload {name!r} not found in golden (available: {sorted(golden)})", file=sys.stderr)
        return 1
    cand = load_raw(a.candidate)
    issues = diff_workload(name, golden[name], cand)
    if a.baseline and not a.update_baseline:
        with open(a.baseline) as fh:
            baseline = Counter(json.load(fh))
    else:
        baseline = Counter()
    observed = Counter(issues)
    new = observed - baseline
    fixed = baseline - observed
    print(f"{name}: stock {len(golden[name])} steps, ours {len(cand)}, divergences {len(issues)} "
          f"(new {sum(new.values())}, fixed {sum(fixed.values())})")
    for i in list(new.elements())[: a.limit]:
        print("  NEW", i)
    if a.update_baseline:
        with open(a.baseline, "w") as fh:
            json.dump(sorted(issues), fh, indent=0)
        print("baseline written", a.baseline)
        return 0
    return 1 if new else 0


def publish_baselines(directory, prepared):
    """Publish a fully compared set; roll back caught I/O errors.

    Each rename is atomic, but the set is not crash-atomic across process or
    host interruption. Keep recovery copies if an attempted rollback fails.
    """
    directory = Path(directory)
    stage = Path(tempfile.mkdtemp(prefix=".replay-baselines-", dir=directory.parent))
    existed = directory.exists()
    backups = set()
    published = []
    preserve = False
    try:
        (stage / "new").mkdir()
        (stage / "old").mkdir()
        for name in REPLAY_WORKLOADS:
            filename = name + ".json"
            (stage / "new" / filename).write_text(json.dumps(prepared[name], indent=0), encoding="utf-8")
            target = directory / filename
            if target.exists() or target.is_symlink():
                shutil.copy2(target, stage / "old" / filename, follow_symlinks=False)
                backups.add(name)
        directory.mkdir(exist_ok=True)
        try:
            for name in REPLAY_WORKLOADS:
                filename = name + ".json"
                os.replace(stage / "new" / filename, directory / filename)
                published.append(name)
        except OSError as error:
            failures = []
            for name in reversed(published):
                target = directory / (name + ".json")
                try:
                    if name in backups:
                        os.replace(stage / "old" / target.name, target)
                    else:
                        target.unlink()
                except OSError as rollback_error:
                    failures.append(f"{target}: {rollback_error}")
            if not existed:
                try:
                    directory.rmdir()
                except OSError as rollback_error:
                    failures.append(f"{directory}: {rollback_error}")
            if failures:
                preserve = True
                raise OSError(f"{error}; rollback failed: {'; '.join(failures)}; recovery copies retained in {stage}") from error
            raise
    finally:
        if not preserve:
            shutil.rmtree(stage)


def cmd_update_baselines(a):
    try:
        with open(a.golden, encoding="utf-8") as stream:
            golden = validate_golden(json.load(stream))["workloads"]
        prepared = {}
        for name in REPLAY_WORKLOADS:
            candidate = load_raw(Path(a.capture_dir) / (name + ".jsonl"))
            if not candidate:
                raise ValueError(f"{name}: capture has no ioctl steps")
            issues = diff_workload(name, golden[name], candidate)
            prepared[name] = sorted(issues)
            print(f"{name}: stock {len(golden[name])} steps, ours {len(candidate)}, divergences {len(issues)}")
        # No baseline path is created or overwritten until every parser and
        # comparison above succeeds.
        publish_baselines(a.baseline_dir, prepared)
    except (OSError, UnicodeError, ValueError, KeyError, TypeError, AttributeError) as error:
        print(f"error: cannot update replay baselines: {error}", file=sys.stderr)
        return 1
    for name in REPLAY_WORKLOADS:
        print("baseline written", Path(a.baseline_dir) / (name + ".json"))
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    g = sub.add_parser("golden")
    g.add_argument("raw", nargs="+")
    g.add_argument("-o", "--output", required=True)
    g.add_argument("--driver", default="stock 620.73.04 (open modules, kernel 7.3.6, RTX 4060 Laptop)")
    g.set_defaults(fn=cmd_golden)
    c = sub.add_parser("controls")
    c.add_argument("golden")
    c.set_defaults(fn=cmd_controls)
    d = sub.add_parser("diff")
    d.add_argument("golden")
    d.add_argument("workload")
    d.add_argument("candidate")
    d.add_argument("--baseline")
    d.add_argument("--update-baseline", action="store_true")
    d.add_argument("--limit", type=int, default=40)
    d.set_defaults(fn=cmd_diff)
    u = sub.add_parser("update-baselines", help="compare all replay workloads before publishing baselines")
    u.add_argument("golden")
    u.add_argument("capture_dir")
    u.add_argument("baseline_dir")
    u.set_defaults(fn=cmd_update_baselines)
    a = ap.parse_args(argv)
    return a.fn(a) or 0


if __name__ == "__main__":
    sys.exit(main())
