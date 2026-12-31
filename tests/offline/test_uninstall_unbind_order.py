"""Run the real uninstaller in private namespaces with no host devices/services.

The real lifecycle supervisor runs with an isolated lock and executable command
stubs, so shell re-entry cannot bypass the fixture. Only shell ordering is tested. The fake operations do not establish that a GPU
can actually be unbound or that kernel references are released.
"""
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
SOURCE = Path(os.environ.get('NV_UNINSTALL_SCRIPT', str(ROOT / 'uninstall.sh')))
CAPS_SOURCE = Path(os.environ.get(
    'NV_RELOAD_CAPS_HELPER', str(SOURCE.parent / 'tools/dev_reload_caps.py')))
CORE = 'nvidia_rs'
MODULES = ['nvidia_rs_drm', 'nvidia_rs_modeset', 'nvidia_rs_peermem',
           'nvidia_rs_modeset_bridge', 'nvidia_rs_uvm_bridge', CORE,
           'nvidia_rs_dma_retention']
HOOKS = r'''
refuse() {
    printf 'unexpected:%s\n' "$*" >> /work/events
    return 98
}
require_lock() {
    [[ ${NV_RS_LIFECYCLE_LOCK_FD:-} =~ ^[0-9]+$ ]] &&
        [[ /proc/self/fd/$NV_RS_LIFECYCLE_LOCK_FD -ef /work/run/nvdriver-lifecycle/lock ]] ||
        refuse 'operation without inherited lifecycle lock'
}
lsmod() {
    if [ "$FAIL_INITIAL_LSMOD" = 1 ] && [ ! -e /work/lsmod-seen ]; then
        touch /work/lsmod-seen
        return 1
    fi
    cat /work/modules
}
systemctl() {
    case "$*" in
        'show --property=LoadState --value nvdriver-devnodes.service') echo not-found ;;
        'show --property=ActiveState --value nvdriver-devnodes.service') echo inactive ;;
        'stop nvidia-persistenced'|'daemon-reload')
            require_lock || return
            printf 'service:systemctl %s\n' "$*" >> /work/events ;;
        *) refuse "systemctl $*" ;;
    esac
}
mountpoint() {
    case "$ALIAS_CASE" in
        legacy-*) printf '%s is not a mountpoint\n' "${@: -1}"; return 1 ;;
        custom-owned|custom-foreign|custom-same-rdev|custom-missing-source|custom-inspect-error)
            [ "${@: -1}" = /dev/nvidia0-backup ] || return 32 ;;
        none) return 32 ;;
        *) [ "${@: -1}" = /dev/nvidia0 ] || return 32 ;;
    esac
    case "$ALIAS_CASE" in
        inspect-error|custom-inspect-error) return 1 ;;
        inspect-error-before-rm)
            if [ -e /work/mount-inspected ]; then return 1; fi
            touch /work/mount-inspected
            return 32 ;;
        owned-inspect-error-after) [ ! -e /work/alias-detached ] || return 1 ;;
    esac
    # Successful unmount removes the top layer, unless a lower mount remains.
    [ "$ALIAS_CASE" = owned-stack ] || [ ! -e /work/alias-detached ] || return 32
}
findmnt() {
    case "$ALIAS_CASE" in
        legacy-conflict) printf '%s\n' "${@: -1}" ;;
        legacy-findmnt-error) return 1 ;;
        *) command /usr/bin/findmnt "$@" ;;
    esac
}
# Simulate a distinct character inode with the same GPU device number,
# without creating a real GPU node or requiring CAP_MKNOD.
stat() {
    if [ "$FUSER_SAME_RDEV" = 1 ] && [ "${@: -1}" = /dev/nvidia0-backup ] &&
        [[ "$*" == *%t:%T* ]]; then
        command /usr/bin/stat --format='%t:%T' -- /dev/nvidia-rs-rmapi-gpu0
    else
        command /usr/bin/stat "$@"
    fi
}
dkms() { [ "$*" = 'status -m nvdriver' ] || refuse "dkms $*"; }
sudo() {
    while [ "${1:-}" = -- ] || [ "${1:-}" = -n ]; do shift; done
    case "${1:-}" in
        python3)
            shift
            if [ "$#" -lt 3 ] || [ "$1" != /work/tools/dev_reload_caps.py ] ||
                [ "$2" != lifecycle ] || [ "$3" != uninstall ]; then
                refuse "python3 $*"
                return 98
            fi
            exec /usr/bin/python3 "$@" ;;
        bash)
            require_lock || return
            if [ "$#" -ne 3 ] || [ "$2" != /work/tools/bind_dev_nodes.sh ]; then
                refuse "$*"
                return 98
            fi
            case "$3" in
                --check-recovery)
                    printf 'helper:check-recovery\n' >> /work/events
                    if [ "$FAIL_RECOVERY" = 1 ]; then
                        echo 'fixture: reload recovery remains unresolved' >&2
                        return 9
                    fi ;;
                --unbind) printf 'helper:unbind\n' >> /work/events ;;
                *) refuse "$*" ;;
            esac ;;
        systemctl) shift; systemctl "$@" ;;
        fuser)
            require_lock || return
            [ "$2" = -s ] || { refuse "$*"; return 98; }
            if [ "$3" = /dev/null ]; then [ "$FUSER_MISSING" != 1 ]
            elif [ "$FUSER_STOCK_RM" = 1 ]; then
                for node in "${@:3}"; do
                    case "$node" in /dev/nvidiactl|'/dev/nvidia*') return 0 ;; esac
                done
                return 1
            elif [ -n "$FUSER_MATCH_NODE" ]; then
                for node in "${@:3}"; do
                    [ "$node" != "$FUSER_MATCH_NODE" ] || return 0
                done
                return 1
            elif [ "$FUSER_LATE" = 1 ]; then grep -qE '^(plat-)?unbind:' /work/events
            else [ "$FUSER_BUSY" = 1 ]; fi ;;
        tee)
            require_lock || return
            [ "$#" -eq 2 ] || { refuse "$*"; return 98; }
            local bdf; read -r bdf
            case "$2" in
                /sys/bus/pci/drivers/nvidia_rs/unbind)
                    printf 'unbind:%s\n' "$bdf" >> /work/events
                    [ "$FAIL_UNBIND" != 1 ] && [ "$FAIL_UNBIND" != "$bdf" ] ;;
                /sys/bus/pci/drivers/nvidia_rs/bind)
                    printf 'bind:%s\n' "$bdf" >> /work/events
                    [ "$FAIL_BIND" != 1 ] ;;
                /sys/bus/platform/drivers/nvidia_rs_gv11b/unbind)
                    printf 'plat-unbind:%s\n' "$bdf" >> /work/events
                    [ "$FAIL_UNBIND" != 1 ] && [ "$FAIL_UNBIND" != "$bdf" ] ;;
                /sys/bus/platform/drivers/nvidia_rs_gv11b/bind)
                    printf 'plat-bind:%s\n' "$bdf" >> /work/events
                    [ "$FAIL_BIND" != 1 ] ;;
                *) refuse "$*" ;;
            esac ;;
        rmmod)
            require_lock || return
            printf 'rmmod:%s\n' "$2" >> /work/events
            [ "$FAIL_RMMOD" != "$2" ] ;;
        umount)
            require_lock || return
            printf 'alias-umount:%s\n' "${@: -1}" >> /work/events
            [ "$ALIAS_CASE" != owned-busy ] || return 1
            touch /work/alias-detached ;;
        rm)
            require_lock || return
            case "$*" in
                "rm -f -- /dev/nvidia"[012]) command /usr/bin/rm "${@:2}" ;;
                *) refuse "$*" ;;
            esac ;;
        rmdir)
            require_lock || return
            [ "$*" = 'rmdir /etc/systemd/system/nvidia-cdi-refresh.service.d' ] ||
                refuse "$*" ;;
        udevadm)
            require_lock || return
            [ "$*" = 'udevadm control --reload-rules' ] || refuse "$*" ;;
        *) refuse "$*" ;;
    esac
}
'''

COMMAND_WRAPPER = r'''#!/bin/bash
set -euo pipefail
source /work/hooks.sh
command=${0##*/}
case "$command" in
    bash)
        if [ "$#" -eq 2 ] && [ "$1" = /work/uninstall.sh ] &&
            [ "$2" = --nv-rs-lifecycle-locked ]; then
            exec /bin/bash "$@"
        fi
        sudo bash "$@" ;;
    lsmod|systemctl|mountpoint|findmnt|stat|dkms|sudo) "$command" "$@" ;;
    fuser|tee|rmmod|umount|rm|rmdir|udevadm) sudo "$command" "$@" ;;
    *) refuse "$command $*" ;;
esac
'''

def sandbox_works():
    bwrap = shutil.which('bwrap')
    if not bwrap:
        return False
    # Hosts that block unprivileged user namespaces have bwrap but cannot use it.
    probe = subprocess.run([bwrap, '--unshare-all', '--ro-bind', '/usr', '/usr',
                            '--symlink', 'usr/bin', '/bin', '--symlink', 'usr/lib', '/lib',
                            '--symlink', 'usr/lib64', '/lib64', '/usr/bin/true'],
                           check=False, capture_output=True)
    return probe.returncode == 0

# An installed nvdriver lives under these paths; empty them so the script finds nothing to remove.
INSTALL_DIRS = [d for d in ('/usr/lib/modules', '/usr/local/sbin', '/usr/local/bin',
                          '/usr/local/share', '/usr/lib/firmware',
                          '/usr/local/lib/udev/rules.d')
                if os.path.isdir(d)]

# An installed nvdriver lives under these paths; empty them so the script finds nothing to remove.
_DEFAULT_INSTALL_DIRS = ('/usr/lib/modules', '/usr/local/sbin', '/usr/lib/firmware')
_PROTECTED_USR_DIRS = frozenset({'/usr', '/usr/bin', '/usr/sbin', '/usr/lib', '/usr/lib64'})


def _host_path(root, abs_path):
    rel = abs_path.lstrip('/')
    return os.path.join(os.fspath(root), rel) if rel else os.fspath(root)


# Confine symlink resolution to root so absolute targets stay inside test fixtures.
def _resolve_in_root(abs_path, root='/', _limit=40):
    resolved = []
    traversed_symlink = False
    remaining = [p for p in abs_path.split('/') if p and p != '.']
    symlinks_followed = 0

    while remaining:
        part = remaining.pop(0)
        if part == '..':
            if resolved:
                resolved.pop()
            continue
        resolved.append(part)
        cur = '/' + '/'.join(resolved)
        host_cur = _host_path(root, cur)
        if not os.path.islink(host_cur):
            continue
        traversed_symlink = True
        symlinks_followed += 1
        if symlinks_followed > _limit:
            return None, True
        target = os.readlink(host_cur)
        if target.startswith('/'):
            resolved = []
        else:
            resolved.pop()
        remaining = [p for p in target.split('/') if p and p != '.'] + remaining

    return '/' + '/'.join(resolved), traversed_symlink


def sandbox_empty_dir_args(paths=_DEFAULT_INSTALL_DIRS, root='/'):
    targets = []
    seen = set()

    def add_target(path):
        if path not in seen:
            seen.add(path)
            targets.append(path)

    for path in paths:
        resolved, traversed = _resolve_in_root(path, root)
        if not traversed:
            if (resolved is not None and resolved not in _PROTECTED_USR_DIRS
                    and os.path.isdir(_host_path(root, resolved))):
                add_target(resolved)
            continue
        # Merged-sbin (/usr/local/sbin -> bin): mask /usr/local instead of the symlink.
        if path == '/usr/local' or path.startswith('/usr/local/'):
            _, local_traversed = _resolve_in_root('/usr/local', root)
            if not local_traversed and os.path.isdir(_host_path(root, '/usr/local')):
                add_target('/usr/local')
                continue
        if (resolved is not None and resolved.startswith('/usr/')
                and resolved not in _PROTECTED_USR_DIRS
                and os.path.isdir(_host_path(root, resolved))):
            add_target(resolved)

    return [arg for d in targets for arg in ('--tmpfs', d)]


def sandbox_bind_usr_local_sbin_args(host_dir, root='/'):
    sbin_resolved, sbin_traversed = _resolve_in_root('/usr/local/sbin', root)
    if not sbin_traversed and os.path.isdir(_host_path(root, '/usr/local/sbin')):
        return ['--bind', str(host_dir), '/usr/local/sbin']

    local_resolved, local_traversed = _resolve_in_root('/usr/local', root)
    if not local_traversed and os.path.isdir(_host_path(root, '/usr/local')):
        return ['--tmpfs', '/usr/local', '--bind', str(host_dir), '/usr/local/sbin']

    # Ostree (/usr/local -> ../var/usrlocal): /var is not bound in bwrap, so target <local>/sbin.
    if local_resolved is not None and not local_resolved.startswith('/usr/') and local_resolved != '/':
        return ['--bind', str(host_dir), local_resolved.rstrip('/') + '/sbin']

    if (sbin_resolved is not None and sbin_resolved not in _PROTECTED_USR_DIRS
            and os.path.isdir(_host_path(root, sbin_resolved))):
        return ['--bind', str(host_dir), sbin_resolved]

    return ['--bind', str(host_dir), '/usr/local/sbin']


@unittest.skipUnless(sandbox_works(), 'requires bubblewrap and unprivileged user namespaces')
class UninstallUnbindOrder(unittest.TestCase):
    def exercise(self, modules=MODULES, devices=('0000:01:00.0', '0000:02:00.0'),
                 plat_devices=(),
                 unload='1', fail_unbind='0', fail_rmmod='', dangling=False,
                 fuser_busy='0', fail_bind='0', fuser_missing='0', fuser_late='0',
                 stop_persistenced=None, fail_initial_lsmod='0', compat_chardev=None,
                 fuser_stock_rm='0', stock_state='Live', stock_bound=True,
                 fail_recovery='0', expected_returncode=0, check_placeholders=False,
                 alias_case='none', fuser_match_node='', fuser_same_rdev=False,
                 missing_private_source=False, custom_registry_name='zero'):
        with tempfile.TemporaryDirectory() as td:
            work = Path(td)
            driver = work / 'sys/bus/pci/drivers/nvidia_rs'
            driver.mkdir(parents=True)
            (work / 'etc').mkdir()
            (work / 'run').mkdir()
            (work / 'bin').mkdir()
            (work / 'tools').mkdir()
            # Module initstate belongs to the earlier ownership preflight. The
            # independently controlled /proc/modules snapshot below exercises
            # stock_rm_live, including a stale Loading observation.
            if custom_registry_name is not None:
                rdev = os.stat('/dev/zero').st_rdev
                registry = work / f'sys/dev/char/{os.major(rdev)}:{os.minor(rdev)}'
                registry.mkdir(parents=True)
                (registry / 'uevent').write_text(f'DEVNAME={custom_registry_name}\n')
            for module in modules:
                # A stale module-list entry must not allow teardown when a
                # manual alias outlives its driver and cannot be retired safely.
                if module == CORE and alias_case != 'none':
                    continue
                module_dir = work / 'sys/module' / module
                module_dir.mkdir(parents=True)
                (module_dir / 'initstate').write_text('live\n')
            (work / 'proc-devices').write_text('Character devices:\nBlock devices:\n')
            (work / 'proc-modules').write_text(
                f'nvidia 4096 0 - {stock_state} 0x0\n' if 'nvidia' in modules else '')
            if 'nvidia' in modules and stock_bound:
                (work / 'sys/bus/pci/drivers/nvidia/0000:04:00.0').mkdir(parents=True)
            if compat_chardev is not None:
                params = work / 'sys/module/nvidia_rs/parameters'
                params.mkdir(parents=True, exist_ok=True)
                (params / 'compat_chardev_major').write_text(compat_chardev + '\n')
            for bdf in devices:
                (driver / bdf).mkdir()
            # Similar-looking names and a stale symlink must not be unbound.
            (driver / 'module').mkdir()
            (driver / 'unbind').touch()
            if dangling:
                (driver / '0000:03:00.0').symlink_to('/missing-device')
            if plat_devices:
                plat_driver = work / 'sys/bus/platform/drivers/nvidia_rs_gv11b'
                plat_driver.mkdir(parents=True)
                (plat_driver / 'unbind').touch()
                (plat_driver / 'bind').touch()
                mod_target = work / 'sys/module/nvidia_rs'
                mod_target.mkdir(parents=True, exist_ok=True)
                (plat_driver / 'module').symlink_to('/work/sys/module/nvidia_rs')
                for pdev in plat_devices:
                    plat_dev = work / 'sys/devices/platform' / pdev
                    plat_dev.mkdir(parents=True, exist_ok=True)
                    (plat_driver / pdev).symlink_to(f'/work/sys/devices/platform/{pdev}')
            (work / 'modules').write_text(''.join(f'{m} 4096 2\n' for m in modules))
            (work / 'hooks.sh').write_text(HOOKS)
            (work / 'events').touch()
            source = SOURCE.read_text()
            if alias_case in ('same-rdev', 'custom-same-rdev'):
                # Unprivileged namespaces cannot create a second character inode.
                # Use equal-rdev regular stand-ins for this inode-only case; the
                # other cases exercise the real character-device predicates.
                source = source.replace(' -c ', ' -f ')
            (work / 'uninstall.sh').write_text(source)
            companion = CAPS_SOURCE.read_text()
            companion = companion.replace('OWNER_UID = 0', 'OWNER_UID = ' + str(os.geteuid()))
            companion = companion.replace('SYSTEM_PATH = "/usr/sbin:/usr/bin:/sbin:/bin"',
                                          'SYSTEM_PATH = "/work/bin"')
            companion = companion.replace('LIFECYCLE_DIR = Path("/run/nvdriver-lifecycle")',
                                          'LIFECYCLE_DIR = Path("/work/run/nvdriver-lifecycle")')
            (work / 'tools/dev_reload_caps.py').write_text(companion)
            (work / 'tools/bind_dev_nodes.sh').write_text(
                '#!/bin/sh\n# Executable command stubs implement the helper boundary.\n')
            stub = work / 'command-wrapper'
            stub.write_text(COMMAND_WRAPPER)
            stub.chmod(0o700)
            for name in ('sudo', 'bash', 'lsmod', 'systemctl', 'mountpoint', 'findmnt', 'stat',
                         'dkms', 'fuser', 'tee', 'rmmod', 'umount', 'rm', 'rmdir', 'udevadm'):
                (work / 'bin' / name).symlink_to('/work/command-wrapper')
            for name in ('dirname', 'grep', 'cat', 'awk', 'touch', 'python3', 'cmp', 'readlink'):
                executable = Path('/usr/bin') / name
                if not executable.is_file():
                    self.skipTest('missing sandbox read utility: ' + name)
                (work / 'bin' / name).symlink_to(executable)
            entrypoint = '/work/uninstall.sh'
            if check_placeholders:
                (work / 'placeholder-case.sh').write_text(
                    'printf "keep me\n" > /dev/nvidia0\n'
                    ': > /dev/nvidia1\n'
                    '/usr/bin/ln -s nvidia0 /dev/nvidia2\n'
                    '/bin/bash /work/uninstall.sh || exit $?\n'
                    '[ "$(cat /dev/nvidia0)" = "keep me" ] || exit 90\n'
                    '[ ! -e /dev/nvidia1 ] || exit 91\n'
                    '[ -L /dev/nvidia2 ] || exit 92\n')
                entrypoint = '/work/placeholder-case.sh'
            command = [shutil.which('bwrap'), '--unshare-all', '--die-with-parent',
                       '--cap-drop', 'ALL', '--ro-bind', '/usr', '/usr',
                       *[a for d in INSTALL_DIRS for a in ('--tmpfs', d)],
                       '--symlink', 'usr/bin', '/bin', '--symlink', 'usr/sbin', '/sbin',
                       '--symlink', 'usr/lib', '/lib', '--symlink', 'usr/lib64', '/lib64',
                       '--dev', '/dev', '--proc', '/proc', '--tmpfs', '/tmp',
                       '--ro-bind', str(work / 'proc-modules'), '/proc/modules',
                       '--ro-bind', str(work / 'proc-devices'), '/proc/devices',
                       '--bind', str(work), '/work', '--ro-bind', str(work / 'sys'), '/sys',
                       '--ro-bind', str(work / 'etc'), '/etc', '--chdir', '/work',
                       '--clearenv', '--setenv', 'PATH', '/work/bin',
                       '--setenv', 'UNLOAD', unload,
                       '--setenv', 'FAIL_INITIAL_LSMOD', fail_initial_lsmod,
                       '--setenv', 'FAIL_RECOVERY', fail_recovery,
                       '--setenv', 'FAIL_UNBIND', fail_unbind,
                       '--setenv', 'FAIL_RMMOD', fail_rmmod,
                       '--setenv', 'FUSER_BUSY', fuser_busy,
                       '--setenv', 'FUSER_STOCK_RM', fuser_stock_rm,
                       '--setenv', 'FAIL_BIND', fail_bind,
                       '--setenv', 'FUSER_MISSING', fuser_missing,
                       '--setenv', 'FUSER_LATE', fuser_late,
                       '--setenv', 'ALIAS_CASE', alias_case,
                       '--setenv', 'FUSER_MATCH_NODE', fuser_match_node,
                       '--setenv', 'FUSER_SAME_RDEV', str(int(fuser_same_rdev))]
            if fuser_match_node:
                # Private fixture devices; never open a host GPU node.
                command += ['--dev-bind', '/dev/zero', '/dev/nvidia0-backup',
                            '--dev-bind', '/dev/null', '/dev/nvidiactl']
                if not missing_private_source:
                    command += ['--dev-bind', '/dev/null', '/dev/nvidia-rs-rmapi-gpu0']
            if alias_case != 'none':
                if alias_case not in ('missing-source', 'source-symlink', 'same-rdev',
                                      'custom-same-rdev', 'custom-missing-source'):
                    command += ['--dev-bind', '/dev/null', '/dev/nvidia-rs-rmapi-gpu0']
                if alias_case in ('owned', 'owned-busy', 'owned-stack', 'owned-inspect-error-after', 'foreign', 'missing-source', 'source-symlink'):
                    node = '/dev/zero' if alias_case == 'foreign' else '/dev/null'
                    command += ['--dev-bind', node, '/dev/nvidia0']
                if alias_case in ('custom-owned', 'custom-foreign', 'custom-missing-source', 'custom-inspect-error'):
                    node = '/dev/null' if alias_case == 'custom-owned' else '/dev/zero'
                    command += ['--dev-bind', node, '/dev/nvidia0-backup']
            if alias_case in ('inspect-error', 'inspect-error-before-rm',
                              'legacy-conflict', 'legacy-findmnt-error'):
                (work / 'inspect-case.sh').write_text(
                    ': > /dev/nvidia0\n'
                    '/bin/bash /work/uninstall.sh\n'
                    'rc=$?\n'
                    '[ -f /dev/nvidia0 ] || exit 90\n'
                    'exit "$rc"\n')
                entrypoint = '/work/inspect-case.sh'
            setup = {
                'same-rdev': 'touch /dev/nvidia0 /dev/nvidia-rs-rmapi-gpu0; '
                             '[ ! /dev/nvidia0 -ef /dev/nvidia-rs-rmapi-gpu0 ] || exit 90; '
                             '[ "$(stat -c %t:%T /dev/nvidia0)" = '
                             '"$(stat -c %t:%T /dev/nvidia-rs-rmapi-gpu0)" ] || exit 91; ',
                'custom-same-rdev': 'touch /dev/nvidia0-backup /dev/nvidia-rs-rmapi-gpu0; '
                                    '[ ! /dev/nvidia0-backup -ef /dev/nvidia-rs-rmapi-gpu0 ] || exit 90; '
                                    '[ "$(stat -c %t:%T /dev/nvidia0-backup)" = '
                                    '"$(stat -c %t:%T /dev/nvidia-rs-rmapi-gpu0)" ] || exit 91; ',
                'source-symlink': '/usr/bin/ln -s /dev/nvidia0 /dev/nvidia-rs-rmapi-gpu0; ',
                'target-symlink': '/usr/bin/ln -s /dev/nvidia-rs-rmapi-gpu0 /dev/nvidia0; ',
            }.get(alias_case, '')
            if fuser_same_rdev:
                setup += '[ ! /dev/nvidia0-backup -ef /dev/nvidia-rs-rmapi-gpu0 ] || exit 90; '
            command += ['/bin/bash', '-c', setup + 'exec /bin/bash ' + entrypoint]
            proc = subprocess.run(command, check=False, capture_output=True, text=True, timeout=15)
            events = (work / 'events').read_text().splitlines()
            self.assertEqual(proc.returncode, expected_returncode, proc.stderr)
            self.assertFalse([e for e in events if e.startswith('unexpected:')], events)
            self.assertEqual(events[0], 'helper:check-recovery', events)
            if stop_persistenced is not None:
                stops = events.count('service:systemctl stop nvidia-persistenced')
                self.assertEqual(stops, int(stop_persistenced), events)
            alias_unmounts = [e for e in events if e.startswith('alias-umount:')]
            self.assertEqual(alias_unmounts,
                             ['alias-umount:/dev/nvidia0'] if alias_case in ('owned', 'owned-busy', 'owned-stack', 'owned-inspect-error-after') else [], events)
            operations = [e for e in events if e.startswith(('unbind:', 'bind:', 'plat-unbind:', 'plat-bind:', 'rmmod:'))]
            if expected_returncode:
                self.assertEqual(operations, [], events)
                self.assertNotIn('== remove modules ==', proc.stdout)
                self.assertNotIn('== remove host configuration ==', proc.stdout)
                self.assertNotIn('nvdriver uninstalled', proc.stdout)
            return operations, proc.stderr

    def test_manual_cleanup_only_unmounts_the_owned_inode(self):
        for alias_case in ('owned', 'foreign', 'same-rdev', 'missing-source',
                           'source-symlink', 'target-symlink'):
            with self.subTest(alias_case=alias_case):
                unresolved = alias_case not in ('owned', 'target-symlink')
                _, stderr = self.exercise(modules=[], devices=(), alias_case=alias_case,
                                          expected_returncode=int(unresolved))
                if alias_case not in ('owned', 'target-symlink'):
                    self.assertIn('preserving unrelated or unverified mount', stderr)

    def test_unresolved_manual_alias_blocks_device_handoff(self):
        for alias_case in ('missing-source', 'foreign', 'same-rdev', 'owned-busy'):
            with self.subTest(alias_case=alias_case):
                _, stderr = self.exercise(modules=[CORE], alias_case=alias_case,
                                          fuser_busy='1', expected_returncode=1)
                self.assertIn('manual alias cleanup incomplete', stderr)
                self.assertNotIn('has open clients', stderr)
                if alias_case == 'owned-busy':
                    self.assertIn('fuser -v /dev/nvidia*', stderr)

    def test_remaining_lower_mount_blocks_device_handoff(self):
        _, stderr = self.exercise(modules=[CORE], alias_case='owned-stack',
                                  fuser_busy='1', expected_returncode=1)
        self.assertIn('still mounted after verified unmount', stderr)
        self.assertIn('manual alias cleanup incomplete', stderr)
        self.assertNotIn('has open clients', stderr)

    def test_legacy_mountpoint_accepts_confirmed_unmounted_placeholders(self):
        self.exercise(modules=[], devices=(), alias_case='legacy-unmounted', check_placeholders=True)

    def test_mount_inspection_error_blocks_teardown(self):
        for alias_case in ('inspect-error', 'inspect-error-before-rm', 'custom-inspect-error',
                           'owned-inspect-error-after', 'legacy-conflict', 'legacy-findmnt-error'):
            with self.subTest(alias_case=alias_case):
                _, stderr = self.exercise(modules=[CORE], alias_case=alias_case, expected_returncode=1)
                self.assertIn('cannot inspect mount state', stderr)
                self.assertIn('manual alias cleanup incomplete', stderr)

    def test_custom_owned_mount_blocks_teardown(self):
        _, stderr = self.exercise(modules=[CORE], alias_case='custom-owned', expected_returncode=1)
        self.assertIn('custom nvdriver mount', stderr)

    def test_custom_same_device_number_blocks_teardown(self):
        _, stderr = self.exercise(modules=[CORE], alias_case='custom-same-rdev', expected_returncode=1)
        self.assertIn('custom nvdriver mount', stderr)

    def test_custom_foreign_mount_is_preserved(self):
        ops, _ = self.exercise(modules=[CORE], devices=(), alias_case='custom-foreign')
        self.assertEqual(ops, ['rmmod:nvidia_rs'])

    def test_custom_mount_without_private_path_blocks_teardown(self):
        for name in ('nvidia-rs-rmapi-gpu0', None):
            with self.subTest(registration=name):
                _, stderr = self.exercise(modules=[CORE], alias_case='custom-missing-source',
                                          custom_registry_name=name, expected_returncode=1)
                self.assertIn('custom nvdriver mount', stderr)

    def test_cleanup_removes_only_empty_regular_placeholders(self):
        self.exercise(modules=[], devices=(), check_placeholders=True)

    def test_unresolved_recovery_stops_before_services_or_pci_changes(self):
        ops, stderr = self.exercise(fail_recovery='1', expected_returncode=1,
                                   stop_persistenced=False)
        self.assertEqual(ops, [])
        self.assertIn('reload recovery checks failed', stderr)

    def test_every_bound_gpu_is_unbound_before_core_removal(self):
        ops, _ = self.exercise()
        self.assertEqual(ops, [f'rmmod:{m}' for m in MODULES[:-2]] +
                         ['unbind:0000:01:00.0', 'unbind:0000:02:00.0', 'rmmod:nvidia_rs',
                          'rmmod:nvidia_rs_dma_retention'])

    def test_no_bound_gpu_still_removes_core(self):
        ops, _ = self.exercise(modules=[CORE], devices=())
        self.assertEqual(ops, ['rmmod:nvidia_rs'])

    def test_unload_opt_out_does_not_unbind_or_remove_modules(self):
        ops, _ = self.exercise(unload='0', stop_persistenced=False)
        self.assertEqual(ops, [])

    def test_absent_core_does_not_unbind_devices(self):
        ops, _ = self.exercise(modules=['nvidia_rs_drm', 'nvidia'])
        self.assertEqual(ops, ['rmmod:nvidia_rs_drm'])

    def test_stock_only_preserves_persistence_service(self):
        self.exercise(modules=['nvidia'], stop_persistenced=False)

    def test_coexistence_preserves_persistence_service(self):
        self.exercise(modules=[CORE, 'nvidia'], stop_persistenced=False)

    def test_coexistence_with_open_clients_leaves_gpus_bound(self):
        ops, stderr = self.exercise(modules=[CORE, 'nvidia'], fuser_busy='1',
                                    stop_persistenced=False)
        self.assertEqual(ops, [])
        self.assertIn('nvidia_rs has open clients', stderr)

    def test_stock_holder_does_not_block_private_nvdriver_unload(self):
        ops, stderr = self.exercise(modules=[CORE, 'nvidia'], devices=(),
                                    compat_chardev='N', fuser_stock_rm='1',
                                    stop_persistenced=False)
        self.assertEqual(ops, ['rmmod:nvidia_rs'])
        self.assertNotIn('nvidia_rs has open clients', stderr)

    def test_private_nvdriver_holder_still_blocks_mixed_driver_unload(self):
        ops, stderr = self.exercise(modules=[CORE, 'nvidia'], compat_chardev='N',
                                    fuser_busy='1', stop_persistenced=False)
        self.assertEqual(ops, [])
        self.assertIn('nvidia_rs has open clients', stderr)

    def test_mixed_driver_unload_keeps_broad_check_when_stock_ownership_is_unconfirmed(self):
        for state, bound in (('Loading', True), ('Live', False)):
            with self.subTest(state=state, bound=bound):
                ops, stderr = self.exercise(modules=[CORE, 'nvidia'], compat_chardev='N',
                                            fuser_stock_rm='1', stop_persistenced=False,
                                            stock_state=state, stock_bound=bound)
                self.assertEqual(ops, [])
                self.assertIn('nvidia_rs has open clients', stderr)

    def test_mixed_driver_unload_keeps_broad_check_when_compat_is_possible(self):
        for compat in ('Y', None):
            with self.subTest(compat=compat):
                ops, stderr = self.exercise(modules=[CORE, 'nvidia'], compat_chardev=compat,
                                            fuser_stock_rm='1', stop_persistenced=False)
                self.assertEqual(ops, [])
                self.assertIn('nvidia_rs has open clients', stderr)

    def test_nvdriver_only_stops_persistence_service(self):
        self.exercise(modules=[CORE, 'nvidia_uvm'], stop_persistenced=True)

    def test_initial_lsmod_failure_preserves_persistence_and_continues(self):
        ops, _ = self.exercise(modules=[CORE], devices=(), stop_persistenced=False,
                               fail_initial_lsmod='1')
        self.assertEqual(ops, ['rmmod:nvidia_rs'])

    def test_failed_unbind_still_attempts_remaining_devices_and_removal(self):
        ops, _ = self.exercise(modules=[CORE], fail_unbind='1')
        self.assertEqual(ops, ['unbind:0000:01:00.0', 'unbind:0000:02:00.0', 'rmmod:nvidia_rs'])

    def test_failed_removal_keeps_reference_count_diagnostic(self):
        ops, stderr = self.exercise(modules=[CORE], fail_rmmod=CORE)
        self.assertIn('rmmod:nvidia_rs', ops)
        self.assertIn('cat /sys/module/nvidia_rs/refcnt', stderr)

    def test_failed_removal_rebinds_the_unbound_gpus(self):
        ops, _ = self.exercise(modules=[CORE], fail_rmmod=CORE)
        self.assertEqual(ops, ['unbind:0000:01:00.0', 'unbind:0000:02:00.0', 'rmmod:nvidia_rs',
                               'bind:0000:01:00.0', 'bind:0000:02:00.0'])

    def test_partial_unbind_rebinds_only_the_gpus_it_unbound(self):
        ops, _ = self.exercise(modules=[CORE], fail_unbind='0000:02:00.0', fail_rmmod=CORE)
        self.assertEqual(ops, ['unbind:0000:01:00.0', 'unbind:0000:02:00.0', 'rmmod:nvidia_rs',
                               'bind:0000:01:00.0'])

    def test_failed_rebind_names_the_gpu_and_the_command(self):
        _, stderr = self.exercise(modules=[CORE], fail_rmmod=CORE, fail_bind='1')
        for bdf in ('0000:01:00.0', '0000:02:00.0'):
            self.assertIn(f'echo {bdf} | sudo tee /sys/bus/pci/drivers/nvidia_rs/bind', stderr)

    def test_noncanonical_numeric_alias_is_not_a_client(self):
        ops, stderr = self.exercise(modules=[CORE], devices=(),
                                    fuser_match_node='/dev/nvidia0-backup')
        self.assertEqual(ops, ['rmmod:nvidia_rs'])
        self.assertNotIn('has open clients', stderr)

    def test_custom_gpu_holder_blocks_unbind_even_with_stock_live(self):
        for modules, compat in (([CORE], None), ([CORE, 'nvidia'], 'N')):
            with self.subTest(modules=modules):
                ops, stderr = self.exercise(modules=modules, compat_chardev=compat,
                                            fuser_match_node='/dev/nvidia0-backup',
                                            fuser_same_rdev=True)
                self.assertEqual(ops, [])
                self.assertIn('has open clients', stderr)

    def test_custom_holder_without_private_path_blocks_unbind(self):
        for modules, compat in (([CORE], None), ([CORE, 'nvidia'], 'N')):
            for name in ('nvidia-rs-rmapi-gpu0', None):
                with self.subTest(modules=modules, registration=name):
                    ops, stderr = self.exercise(
                        modules=modules, compat_chardev=compat,
                        fuser_match_node='/dev/nvidia0-backup',
                        missing_private_source=True, custom_registry_name=name)
                    self.assertEqual(ops, [])
                    self.assertIn('has open clients', stderr)

    def test_canonical_control_alias_is_still_a_client(self):
        ops, stderr = self.exercise(modules=[CORE], devices=(),
                                    fuser_match_node='/dev/nvidiactl')
        self.assertEqual(ops, [])
        self.assertIn('has open clients', stderr)

    def test_open_clients_leave_gpus_bound_and_core_loaded(self):
        ops, stderr = self.exercise(modules=[CORE], fuser_busy='1')
        self.assertEqual(ops, [])
        self.assertIn('nvidia_rs has open clients', stderr)

    def test_missing_client_scanner_leaves_gpus_bound_and_core_loaded(self):
        ops, stderr = self.exercise(modules=[CORE], fuser_missing='1')
        self.assertEqual(ops, [])
        self.assertIn('fuser is missing or cannot see open files', stderr)

    def test_client_opening_after_the_check_is_named(self):
        ops, stderr = self.exercise(modules=[CORE], fuser_late='1')
        self.assertEqual(ops, ['unbind:0000:01:00.0', 'unbind:0000:02:00.0', 'rmmod:nvidia_rs'])
        self.assertIn('opened a GPU node during uninstall and has lost its GPU', stderr)

    def test_no_late_client_warning_without_one(self):
        _, stderr = self.exercise(modules=[CORE])
        self.assertNotIn('has lost its GPU', stderr)

    def test_dangling_device_entry_is_not_unbound(self):
        ops, _ = self.exercise(modules=[CORE], devices=('0000:01:00.0',), dangling=True)
        self.assertEqual(ops, ['unbind:0000:01:00.0', 'rmmod:nvidia_rs'])

    def test_platform_gpu_is_unbound_before_rmmod_and_rebound_on_failure(self):
        ops, _ = self.exercise(modules=[CORE], devices=(), plat_devices=('17000000.gpu',))
        self.assertEqual(ops, ['plat-unbind:17000000.gpu', 'rmmod:nvidia_rs'])

        ops, stderr = self.exercise(
            modules=[CORE], devices=(), plat_devices=('17000000.gpu',),
            fail_rmmod=CORE, fail_bind='1')
        self.assertEqual(ops, ['plat-unbind:17000000.gpu', 'rmmod:nvidia_rs',
                               'plat-bind:17000000.gpu'])
        self.assertIn(
            'echo 17000000.gpu | sudo tee /sys/bus/platform/drivers/nvidia_rs_gv11b/bind',
            stderr)

if __name__ == '__main__':
    unittest.main()
