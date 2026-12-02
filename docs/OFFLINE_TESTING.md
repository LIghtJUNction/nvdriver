# Offline RM and GSP property tests

Run the deterministic host tests from the repository root:

```sh
cargo test -p nv-rs-core --lib rmapi::fuzz_tests
```

The RM tests exercise the same `ControlNode::prepare` and `ControlNode::execute` entry
points used by the kernel adapter, with a modelled GV100 and inputs generated from a
fixed seed. They check bounded copy plans, defined status codes, and deterministic
results. The codec tests cover MMU entries, GSP RPC framing, RM control and allocation
headers, and CrashCat packet decoding.

Set `NV_RS_FUZZ_ITERS` to increase the number of generated cases. The suite runs
without a GPU or a loaded kernel module.
