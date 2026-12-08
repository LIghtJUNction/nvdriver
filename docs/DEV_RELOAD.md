# Reload recovery

The development reload command replaces the module for one explicitly selected
PCI device. It saves the original display-module parameters, standard device
aliases and persistence-service state before teardown. Capability-node removal
also records ownership, permissions and directory identity. A later invocation
uses that original plan when an earlier attempt stopped partway through.
Python 3 is required by the reload supervisor, lifecycle coordination and atomic
creation of the installed binding helper's lock files.

## Check before reloading

Add `--check` to `nvdriverctl dev reload` with the same BDF, module and
userspace options planned for the reload. For a normal reload or a retry with
confirmed capability receipts, the check validates the candidate, current
holders, applicable pre-unbind health, service state and device-alias inspection.
It also checks current state against an existing recovery plan, including the
capability directory recorded by confirmed removal receipts. A pending cleanup
follows the read-only pending-state path described below and reports failure;
it skips validation of an unused replacement core and does not reconstruct
capability metadata. No check mode stops services or unloads modules.

An inspection error is a failed check. In particular, failure to read mount
state cannot be treated as evidence that an alias is unmounted.

## Resume an interrupted attempt

Run the same reload command with the original BDF and compatible module images.
The recovery plan is tied to the PCI address, current boot and running kernel.
Its contents are validated JSON data; shell commands are never read from it.

Saved display-module flags describe what recovery must restore. Reload also
checks which modules are loaded now. A display dependency absent from the
original plan blocks new teardown; it is not silently adopted into that plan or
removed on the operator's behalf. Modules already absent on a retry are not
removed again.

The supervisor first takes a shared lifecycle lock, then its recovery-journal
lock, and passes both descriptors to child commands. On cancellation, it returns
after the reload shell exits and closes only its own descriptors. A command
still running or blocked inside the kernel keeps the inherited locks until it
exits. Another reload, installation or uninstall refuses to proceed while that
worker still owns the lifecycle lock; cancellation does not unlock its work.

A fully verified rollback during the initial attempt clears the plan. A retry
keeps the original plan until the complete reload succeeds or an explicit unload
completes. This prevents a partially recovered state from becoming the new
baseline.

New journals use schema 2. The original module, alias and persistence snapshot
stays fixed; a separate capability record accumulates receipts for completed
removals. The first receipt for each minor remains authoritative across retries.
A replacement module's default permissions cannot overwrite the original
restrictions.

Before invoking capability cleanup, the state helper writes and synchronizes a
pending flag. It saves validated complete or partial receipts before clearing
that flag. An interrupted helper, abnormal exit or invalid receipt output leaves
cleanup marked as pending. Automatic capability recovery then refuses to infer
missing metadata or recreate nodes with default permissions. After a settled
uncertain receipt handoff, the invocation observing that failure still attempts
display-module, saved alias and persistence-service restoration independently
while live admission is open. This also applies to an admitted retry. A possibly
live cleanup child or frozen recovery admission prevents this rollback.

A later invocation can acquire the transaction lock only after all prior workers
have released it. If capability cleanup is still pending, it uses the saved plan
for restoration only: it checks read-only health, confirms that the original
core still binds the selected device and that admission is open, then attempts
display, alias and persistence restoration independently. It does not run the
GPU-opening pre-unbind probe or load a replacement core. A missing display image
does not prevent attempts to restore other resources. The command still reports
failure and retains the pending journal unchanged because capability metadata
remains uncertain. With `--check`, this path reports the unresolved state
without making changes. Frozen admission, a missing binding or a failed health
check prevents restoration.

The pending flag protects an interrupted state-helper transaction; it does not
make an external unlink and its receipt output a single atomic operation.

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

The helper takes the lifecycle and journal locks, validates the existing plan
against the current boot and kernel, and checks that its saved PCI device is
absent. It refuses an active transaction, a present device or an invalid plan.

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
the state helper while the old `nvidia-caps` major is still registered. It
removes only non-symlink character nodes at `nvidia-cap1`, `nvidia-cap2` and
`nvidia-cap4323` whose major and minor match that registration. The complete
canonical set is checked before any deletion. A foreign character node, a
symbolic link, a mounted matching node or an unregistered character node causes
refusal and remains in place. Unrelated directory entries are preserved.

The binding helper reports each completed removal with its minor, mode, owner,
group and directory identity, including when a later deletion fails. The state
helper durably saves those receipts. On a retry with saved receipts, it passes
`--expect-directory DEVICE:INODE` to cleanup. The binding helper compares that
identity after pinning its working directory and before deleting any node; a
missing or replaced directory causes refusal. Safe rollback passes only those
receipts to `--restore-caps RECEIPT...`. It restores missing selected nodes in
the same directory, retains the original ownership, and applies permissions no
broader than the saved mode or the driver's per-minor policy. It never replaces
an existing conflicting entry or creates an unselected node.

After loading the modules and settling device creation, reload separately runs
`bind_dev_nodes.sh --reconcile-caps --only-removed [RECEIPT...]` to create or
refresh only the recorded capability nodes for the current major. An empty
receipt set is a no-op, including when the capability directory is absent. A
node absent before reload is not created by recovery; external device managers
remain outside this guarantee. Saved receipts preserve original ownership and
access restrictions through a successful reload as well as rollback. A replaced
capability directory causes refusal before changes. Reconciliation rechecks each
selected live node before skipping or changing it and verifies the selected set
against the current registration. A nonempty receipt set without a registration
fails without changing paths: their names alone do not establish ownership. An
empty set remains a no-op.

Alias restoration and capability reconciliation are attempted independently;
either failure keeps the recovery plan. Capability handling also runs when there
are no saved standard aliases.

The default binding invocation checks the capability layout before changing
standard aliases. Full unbind verifies that mounted aliases can be restored,
then retires capability nodes before removing aliases. If capability cleanup
fails, the original aliases remain and confirmed removals are restored using
their receipts. If later alias cleanup fails, it attempts both the original
mounted aliases and confirmed capability receipts. Restoration errors remain
failures; missing or uncertain receipts do not authorize reconstruction with
default permissions. The deletion pass repeats ownership checks before cleanup.
An existing capability-directory symlink is accepted for read-only use when all
three nodes already have the expected device numbers. Neither binding nor
reconciliation repairs nodes through that directory link; a missing or
mismatched node causes refusal. Capability teardown and receipt restoration
require the original real directory.

Default provisioning shares the reload transaction locks. Full binding,
full unbind, `--reconcile-caps` without `--only-removed`, and installer
`--check-layout` preflight refuse while a reload worker holds either recovery
lock or either recovery journal remains. Full unbind keeps those locks through
device cleanup. The updated installed device-node service therefore cannot
create default-permission nodes or discard capability receipts by stopping
during recovery. The helper treats any journal as a reason to stop; malformed or
pending records do not authorize these operations. Selected aliases and explicit
receipt-based recovery remain available to the transaction that owns recovery.

`--check-recovery` checks only this coordination state. It does not inspect or
change device paths. Installation and uninstall run it before stopping services
or changing host files, including with `BIND_DEV_NODES=0`, stock-driver rollback
and core-absent cleanup. A refusal preserves the installed recovery tools.

Installation, uninstall and both reload supervisors also share
`/run/nvdriver-lifecycle/lock`. Installation builds, signs and extracts firmware
into the checkout as the original caller, then holds this lock from the first
recovery check through host changes, module verification and persistence
recovery. Uninstall holds it through its last configuration or firmware removal.
Opting out of device binding does not opt out of this exclusion. The lifecycle
lock is separate from the two node-helper locks, so a supervised script can run
the helper or the managed service without recursively acquiring its own lock.
These fences exclude the cooperating lifecycle commands; a failed installation
or uninstall can still leave partial changes that need repair. Checking can
create private coordination files under `/run`.

Before a fresh plan or another destructive retry, reload also checks the managed
`nvdriver-devnodes.service` deployment. A loaded service must use the supported
unit and the same binding helper as the checkout, with no pending start or stop.
An older installed helper cannot honor a new journal merely because the checkout
was updated. An explicitly masked, inactive service is another accepted state;
a service that is only disabled can still be started. An unknown deployment or
inspection failure stops reload before new teardown. Pending independent
recovery remains available. Reload reports the prerequisite and does not update
or mask the service itself.

`install.sh` puts its service file directly in
`/etc/systemd/system/nvdriver-devnodes.service`. `systemctl mask` cannot replace
that regular file with its `/dev/null` link. If an older unit must stay disabled
during recovery, first confirm it is already inactive, with no job or running
process. Do not stop an active legacy unit during pending recovery: its old
`ExecStop` helper could discard device state. Back up and move the inactive unit
out of the unit search directory, then mask it:

```sh
sudo systemctl show --all nvdriver-devnodes.service \
  --property=LoadState,ActiveState,SubState,MainPID,ControlPID,Job
# Continue only for a settled inactive unit with MainPID=0, ControlPID=0 and no job.
unit_backup=$(sudo mktemp -d /etc/systemd/nvdriver-devnodes-backup.XXXXXX)
printf 'Unit backup: %s\n' "$unit_backup"
sudo mv -- /etc/systemd/system/nvdriver-devnodes.service "$unit_backup/"
sudo systemctl mask nvdriver-devnodes.service
sudo systemctl daemon-reload
```

Keep the printed or saved `unit_backup` path. Once recovery is complete and all
workers and journals are gone, restore the unit without starting it:

```sh
sudo systemctl unmask nvdriver-devnodes.service
sudo mv -- "$unit_backup/nvdriver-devnodes.service" /etc/systemd/system/
sudo rmdir -- "$unit_backup"
sudo systemctl daemon-reload
```

Update the restored unit and installed helper to the current checkout before
the next destructive reload. This procedure preserves the unit's enablement
links and does not start a service that was originally inactive. The
[systemctl manual](https://www.freedesktop.org/software/systemd/man/252/systemctl.html)
describes masking and its restriction on locally installed unit files.

For the separate `nvidia-persistenced.service`, a settled `failed` state means
the service was not running and is saved as inactive. Reload does not start it
merely because it had failed. A state-query error or a transition such as
`activating` still prevents accepting a new snapshot.

Capability-node staging and metadata changes require a real directory owned by
root with no group or world write permission. A writable directory lets another
user replace staging paths before privileged commands resolve them; the helper
refuses that layout before those changes. Complete linked layouts can still be
inspected and accepted for read-only use.

When no recovery transaction or journal remains, explicit full binding and
`--reconcile-caps` without `--only-removed` provision the default capability
set. New nodes without receipts use the driver's access modes: `0400` for cap1
and cap4323, and `0444` for cap2. A saved cap2 mode of `0400` therefore stays
`0400` after a major change instead of widening to `0444`.
