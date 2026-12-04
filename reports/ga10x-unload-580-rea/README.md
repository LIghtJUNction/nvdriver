# NVIDIA 580.178.04 GSP unload evidence

This packet supports the unified Ada runtime's shutdown checks. It contains static
observations from the exact NVIDIA 580.178.04 closed kernel object, obtained with
REA MCP, and the matching official FWSEC source. It does not establish the cause
of the earlier `cuCtxCreate_v2` timeout or demonstrate successful Ada shutdown.

## Artifact and method

The analyzed object was `kernel/nvidia/nv-kernel.o_binary` from NVIDIA's
[580.178.04 no-compat32 runfile](https://download.nvidia.com/XFree86/Linux-x86_64/580.178.04/NVIDIA-Linux-x86_64-580.178.04-no-compat32.run).
The archive was decompressed in the sandbox without executing its installer.

| Artifact | SHA-256 |
| --- | --- |
| NVIDIA runfile | `1833c8c5c53481dfab46df442c3de26ec5d4c35084e03d94ad93746d29899750` |
| Closed kernel object | `5269a23ffba19a17fe16f076463e7ad4151254659441d1711bee6c6221ff6f4b` |
| Original FINDINGS.json | `e3bf86dab5b98f64826a29348319bf9b201946d6dc9dac483ff3cf91f67addad` |

REA 7.0.0 was invoked through its real MCP stdio interface. The retained
`*.rea.json` files are unchanged canonical Evidence objects. The session receipts
record completion, errors and analyzed-artifact identity. Separate
`*.relocations.objdump.txt` files are supplemental GNU objdump output; they are
not represented as REA MCP output. Symbol-to-source mappings are analytical
correspondences, while the closed symbol names, addresses and bytes remain
the primary static evidence. See [FINDINGS.json](FINDINGS.json) and
[PACKET-MANIFEST.json](PACKET-MANIFEST.json).

Original receipts contain absolute sandbox paths. Resolve preserved files by
their relative paths in the packet manifest. Driver binaries, REA packages and
duplicate response envelopes were omitted from the repository. No driver,
firmware or installer was executed to collect this evidence.

## Contract used by the local prepare gate

| Boundary | Static observation | Evidence |
| --- | --- | --- |
| RPC | Unload RPC `0x2f` has an eight-byte payload, with valid fields at offsets 0, 1 and 4. Normal stock destruction supplies zeros for these fields. | [RPC](mcp-shutdown/call-006-inspect_with_objdump.rea.json), [normal caller](mcp-boundaries/call-001-inspect_with_objdump.rea.json) |
| Suspend | The processor-suspended predicate checks mailbox 0 for `0x80000000`. | [Predicate](mcp-shutdown/call-003-inspect_with_objdump.rea.json) |
| FWSEC-SB | After successful HS execution, require `(rd32(0x118128) & 1) == 1`, `(rd32(0x118234) & 0xff) == 0xff`, and `(rd32(0x1454) & 0xffff) == 0`. | [Closed FWSEC](mcp-fwsec/call-001-inspect_with_objdump.rea.json), [exact contract](FWSEC-SB-CONTRACT.json), [official source](open580-index/kernel_gsp_frts_tu102.c) |
| BooterUnload | The path checks HS completion and zero mailbox status. The WPR2 predicate reads `0x1fa828 >> 4`; completed normal unloading must leave WPR2 disabled. | [BooterUnload](mcp-shutdown/call-005-inspect_with_objdump.rea.json), [HS boundary](mcp-boundaries/call-002-inspect_with_objdump.rea.json), [WPR2 predicate](mcp-boundaries/call-003-inspect_with_objdump.rea.json) |

FWSEC-SB must not be confused with the FRTS branch for command `0x15`.
The latter checks other fields and does not define SB success. There is also no
evidence that an all-zero normal unload payload caused the earlier CUDA hang.
The documented fast-unload flag is a separate host caller distinction described
in [FINDINGS.json](FINDINGS.json).

## Local policy and limits

The original ordinary unload path continues selected cleanup operations after
some errors. The project's `prepare_reload` path intentionally applies a stricter
policy: a timeout preserves the request and owner for retry; a firmware rejection
prevents further teardown; DMA retirement requires confirmed stop. This policy
is an added lifecycle requirement, not a claim that the original driver stopped
on every error. The original flow is visible in
[unload](mcp-shutdown/call-001-inspect_with_objdump.rea.json) and
[teardown](mcp-shutdown/call-004-inspect_with_objdump.rea.json).

Static evidence and failure-injection tests cannot prove that a physical GPU
has stopped issuing DMA. Current hardware acceptance, retry behavior on Ada and
CUDA context creation are tracked separately in
[the unified-runtime handoff](../ada-cuda-unified-handoff-2026-12-02.md).
