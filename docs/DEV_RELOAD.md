# Reload recovery

The development reload command replaces the module for one explicitly selected
PCI device. It saves the original display-module parameters, standard device
aliases and persistence-service state before teardown. Capability-node removal
also records ownership, permissions and directory identity. A later invocation
uses that original plan when an earlier attempt stopped partway through.

## Check before reloading

Add `--check` to `nvdriverctl dev reload` with the same BDF, module and userspace
options planned for the reload. The check validates the candidate, current
holders, applicable pre-unbind health, service state and device-alias inspection.
When a recovery plan exists, it also checks current state against that plan,
including the capability directory recorded by any saved removal receipts.
It does not stop services or unload modules.

An inspection error is a failed check. In particular, failure to read mount
state cannot be treated as evidence that an alias is unmounted.

## Resume an interrupted attempt

Run the same reload command with the original BDF and compatible module images.
The recovery plan is tied to the PCI address, current boot and running kernel.
Its contents are validated JSON data; shell commands are never read from it.

The supervisor holds a transaction lock across child commands. Cancellation
waits for commands that inherited the lock to exit. A command blocked inside
the kernel can therefore delay cancellation. A second reload cannot proceed
while the first command still owns that lock.

A fully verified rollback during the initial attempt clears the plan. A retry
keeps the original plan until the complete reload succeeds or an explicit
unload completes. This prevents a partially recovered state from becoming the
new baseline.

New journals use schema 2. The original module, alias and persistence snapshot
stays fixed; a separate capability record accumulates receipts for completed
removals. The first receipt for each minor remains authoritative across retries.
A replacement module's default permissions cannot overwrite the original
restrictions.

Before invoking capability cleanup, the state helper writes and synchronizes a
pending flag. It saves validated complete or partial receipts before clearing
that flag. An interrupted helper, abnormal exit or invalid receipt output leaves
cleanup marked as pending. Automatic recovery then refuses to infer missing
metadata or recreate nodes with default permissions. This protects an interrupted
state-helper transaction; it does not make an external unlink and its receipt
output a single atomic operation.

A schema 1 journal remains readable, but automatic capability recovery refuses
it because it contains no saved ownership or permissions. Keep that journal and
inspect the recorded state before attempting manual recovery. If its PCI device
is gone, the explicit abandonment procedure below remains available.

## Recover when the saved PCI device is gone

If the device recorded in the plan has disappeared from sysfs, the normal BDF
check cannot resume it. From the repository root, use:

```sh
sudo python3 tools/dev_reload_state.py abandon-missing
```

The helper takes the transaction lock, validates the existing plan against the
current boot and kernel, and checks that its saved PCI device is absent. It
refuses an active transaction, a present device or an invalid plan.

This command removes the recovery record. Existing module, service and device
state remains as it is. Use the normal reload path when the saved device is
still present.

## Select individual standard device aliases

The binding helper supports an explicit list:

```sh
sudo bash tools/bind_dev_nodes.sh --bind --only nvidia0 nvidia-uvm
sudo bash tools/bind_dev_nodes.sh --unbind --only nvidia0 nvidia-uvm
```

An alias is `nvidiactl`, `nvidia-uvm`, `nvidia-modeset`, or `nvidiaN` with a
canonical nonnegative decimal index of at most ten digits. Empty selections,
duplicates and paths are rejected before device operations.

A selected operation preserves unselected aliases and the capability-node
directory. Mount checks do not follow the final symbolic link. A successful
selected bind verifies every requested destination, including native major-195
character nodes. Missing backing nodes or incomplete restoration produce a
failure. Recovery restores each saved alias independently, so one missing source
does not prevent restoring other available aliases. Any failure keeps the
recovery plan and produces a nonzero result.

## Preserve capability-node access

Before module teardown, reload runs `bind_dev_nodes.sh --unbind-caps` through
the state helper while the old `nvidia-caps` major is still registered. It removes
only non-symlink character nodes at `nvidia-cap1`, `nvidia-cap2` and
`nvidia-cap4323` whose major and minor match that registration. The complete
canonical set is checked before any deletion. A foreign character node, a
symbolic link, a mounted matching node or an unregistered character node causes
refusal and remains in place. Unrelated directory entries are preserved.

The binding helper reports each completed removal with its minor, mode, owner,
group and directory identity, including when a later deletion fails. The state
helper durably saves those receipts. Safe rollback passes only those receipts
to `--restore-caps RECEIPT...`. It restores missing selected nodes in the same
directory, retains the original ownership, and applies permissions no broader
than the saved mode or the driver's per-minor policy. It never replaces an
existing conflicting entry or creates an unselected node.

After loading the modules and settling device creation, reload separately runs
`bind_dev_nodes.sh --reconcile-caps [RECEIPT...]` to create or refresh the three
capability nodes for the current major. Saved receipts preserve original
ownership and access restrictions through a successful reload as well as
rollback. A replaced capability directory causes refusal before default nodes
can be created. Reconciliation rechecks each live node before skipping or
changing it and verifies the final set against the current registration.
Without a registration, it leaves existing paths alone because their names do
not establish ownership.

Alias restoration and capability reconciliation are attempted independently;
either failure keeps the recovery plan. Capability handling also runs when
there are no saved standard aliases.

The default binding invocation checks the capability layout before changing
standard aliases. An existing capability-directory symlink is accepted for
read-only use when all three nodes already have the expected device numbers.
Neither binding nor reconciliation repairs nodes through that directory link;
a missing or mismatched node causes refusal. Capability teardown and receipt
restoration require the original real directory.

New capability nodes without receipts use the driver's access modes: `0400`
for cap1 and cap4323, and `0444` for cap2. A saved cap2 mode of `0400` therefore
stays `0400` after a major change instead of widening to `0444`.
