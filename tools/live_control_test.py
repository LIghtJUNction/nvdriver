#!/usr/bin/env python3
"""Test only the isolated Rust control node; never opens a GPU device."""
import ctypes
import errno
import hashlib
import json
import os
import pathlib
import struct

_LIBC = ctypes.CDLL(None, use_errno=True)
_LIBC.ioctl.argtypes = [ctypes.c_int, ctypes.c_ulong, ctypes.c_void_p]
_LIBC.ioctl.restype = ctypes.c_int
R = pathlib.Path(__file__).resolve().parent.parent
CHECK_VERSION_STR = 0xD2
VERSION_STRING_OFFSET = 8


def call(fd, number, buf):
    storage = (ctypes.c_char * len(buf)).from_buffer(buf) if buf else None
    ptr = ctypes.addressof(storage) if storage is not None else 0
    request = 0xC0004600 | (len(buf) << 16) | number
    ctypes.set_errno(0)
    if _LIBC.ioctl(fd, request, ptr) < 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))
    return buf


def check(checks, name, value):
    passed = bool(value)
    checks.append({'check': name, 'passed': passed})
    if not passed:
        raise RuntimeError(f"live control check failed: {name}")


def root(checks, fd):
    b = bytearray(48)
    call(fd, 0x2b, b)
    check(checks, 'root allocation NV_OK', struct.unpack_from('<I', b, 40)[0] == 0)
    return struct.unpack_from('<I', b, 8)[0]


def expect_errno(checks, name, fn, value):
    try:
        fn()
    except OSError as e:
        check(checks, name, e.errno == value)
    else:
        check(checks, name, False)


def _read_optional_text(path, default):
    try:
        return path.read_text(encoding='utf-8').strip()
    except OSError:
        return default


def _firmware_suffixes():
    # Compressed forms the kernel's firmware loader reads, as in nv_rs_firmware_installed
    # (kernel-open/nvidia/ga10x_adapter.c). Returns (supported, unknown): without a readable
    # kernel config, whether .zst/.xz load is unknown rather than assumed either way.
    release = os.uname().release
    config = ''
    try:
        import gzip
        config = gzip.open('/proc/config.gz', 'rt').read()
    except OSError:
        config = _read_optional_text(pathlib.Path(f'/boot/config-{release}'), '')
    if not config:
        return [''], ['.zst', '.xz']
    major, minor = (int(x) for x in release.split('.')[:2])
    suffixes = ['']
    if 'CONFIG_FW_LOADER_COMPRESS_ZSTD=y' in config:
        suffixes.append('.zst')
    if 'CONFIG_FW_LOADER_COMPRESS_XZ=y' in config or (
            'CONFIG_FW_LOADER_COMPRESS=y' in config and (major, minor) < (5, 19)):
        suffixes.append('.xz')
    return suffixes, []


def _gsp_firmware_installed(version):
    # Same directories and order as nv_rs_firmware_installed: firmware_class.path when set, then
    # /lib/firmware/updates/<release>, /lib/firmware/updates, /lib/firmware/<release>, /lib/firmware.
    # True or False when known; None when only images of unknown loader support are present.
    release = os.uname().release
    custom = _read_optional_text(pathlib.Path('/sys/module/firmware_class/parameters/path'), '').rstrip('\n/')
    roots = ([custom] if custom else []) + [f'/lib/firmware/updates/{release}', '/lib/firmware/updates',
                                            f'/lib/firmware/{release}', '/lib/firmware']
    names = [f'{ns}/{version}/gsp_{chip}.bin' for ns in ('nvidia', 'nvdriver') for chip in ('ga10x', 'tu10x')]
    supported, unknown = _firmware_suffixes()

    def present(suffixes):
        return any(os.path.isfile(f'{root}/{name}{suffix}') for name in names for root in roots for suffix in suffixes)

    if present(supported):
        return True
    return None if present(unknown) else False


def version_settings():
    p = pathlib.Path('/sys/module/nvidia_rs/parameters')
    dv = _read_optional_text(p / 'driver_version', '')
    if dv not in ('', '(null)', 'auto'):
        return dv.encode(), False
    # Explicit profiles have a fixed interface. The legacy client default
    # follows rm_api independently of the GSP wire protocol (gsp_abi).
    profile = _read_optional_text(p / 'ga10x_gsp_rm', '580')
    if profile not in ('', '580', 'auto') and _read_optional_text(
            p / 'ga10x_gsp', 'Y').lower() in ('y', '1', 'true'):
        source = _read_optional_text(R / 'src/nvidia/src/profile.rs', '')
        for line in reversed(source.splitlines()):
            if line.startswith('pub mod v') and line.endswith(';'):
                release = line[9:-1].replace('_', '.')
                if profile in (release, release.split('.')[0]):
                    return release.encode(), False
    abi = _read_optional_text(p / 'rm_api', '580')
    return (b'620.73.04' if abi == '620' else b'580.178.04'), dv == 'auto'


def expected_default_versions(version, auto):
    # The configured legacy version is visible before the first GPU boot.
    # Auto mode may then report the installed R580 fallback instead.
    if not auto or version != b'580.178.04':
        return (version,)
    p = pathlib.Path('/sys/module/nvidia_rs/parameters')
    if _read_optional_text(p / 'ga10x_gsp', 'Y').lower() not in ('y', '1', 'true'):
        return (version,)
    if (_gsp_firmware_installed('580.178.04') is not True
            and _gsp_firmware_installed('580.196.07') is not False):
        return (version, b'580.196.07')
    return (version,)


def is_strict_mode():
    p = pathlib.Path('/sys/module/nvidia_rs/parameters/strict_version_check')
    return _read_optional_text(p, '').lower() in ('y', '1', 'true')


def version_request(version=None):
    request = bytearray(72)
    if version is None:
        struct.pack_into('<I', request, 0, ord('2'))
    else:
        end = VERSION_STRING_OFFSET + len(version)
        request[VERSION_STRING_OFFSET:end] = version
    return request


def check_version(checks, name, fd, expected, *, query=False):
    request = version_request(None if query else expected)
    call(fd, CHECK_VERSION_STR, request)
    version = request[VERSION_STRING_OFFSET:].split(b'\0', 1)[0]
    check(checks, name, version == expected)


def main():
    checks = []
    exp_ver, auto_version = version_settings()
    fd = None
    other = None
    try:
        fd = os.open('/dev/nvidia-rsctl', os.O_RDWR)
        other = os.open('/dev/nvidia-rsctl', os.O_RDWR)
        candidates = expected_default_versions(exp_ver, auto_version)
        query = version_request()
        call(fd, CHECK_VERSION_STR, query)
        exp_ver = bytes(query[VERSION_STRING_OFFSET:]).split(b'\0', 1)[0]
        check(checks, 'version query', exp_ver in candidates)
        bad = version_request(b'bad')
        expect_errno(
            checks, 'mismatched version EINVAL',
            lambda: call(fd, CHECK_VERSION_STR, bad), errno.EINVAL,
        )
        corrected_version = bad[VERSION_STRING_OFFSET:].split(b'\0', 1)[0]
        check(checks, 'mismatch still copies correct version', corrected_version == exp_ver)
        r580 = exp_ver.startswith(b'580.')
        same_abi = b'580.196.07' if r580 else b'620.70.06'
        if same_abi == exp_ver:
            same_abi = b'580.178.04' if r580 else b'620.73.04'
        other_abi = b'620.73.04' if r580 else b'580.178.04'
        bad_abi = version_request(other_abi)
        expect_errno(
            checks, 'different UVM ABI EINVAL',
            lambda: call(fd, CHECK_VERSION_STR, bad_abi), errno.EINVAL,
        )
        if auto_version and not is_strict_mode():
            check_version(checks, 'permissive negotiate fd', fd, exp_ver)
            check_version(checks, 'permissive negotiate other', other, same_abi)
            check_version(checks, 'per-file version query fd', fd, exp_ver, query=True)
            check_version(checks, 'per-file version query other', other, same_abi, query=True)
        else:
            check_version(checks, 'configured driver version accepted', fd, exp_ver)
        h = root(checks, fd)
        g = root(checks, other)
        check(checks, 'per-file roots distinct', h != g)
        c = bytearray(struct.pack('<IIIIQII', h, h, 0xd02, 0, 0, 0, 0))
        call(other, 0x2a, c)
        check(checks, 'foreign client rejected', struct.unpack_from('<I', c, 28)[0] == 0x23)
        e = bytearray(struct.pack('<IIII', h, 0, 1234, 0))
        call(fd, 206, e)
        check(checks, 'event allocation', struct.unpack_from('<I', e, 12)[0] == 0)
        dup = bytearray(struct.pack('<IIII', h, 0, 1234, 0))
        call(fd, 206, dup)
        check(checks, 'duplicate event status', struct.unpack_from('<I', dup, 12)[0] == 0x1a)
        d = bytearray(48)
        struct.pack_into('<IIII', d, 0, h, h, 100, 0x80)
        call(fd, 0x2b, d)
        check(checks, 'unimplemented GPU allocation returns NOT_SUPPORTED', struct.unpack_from('<I', d, 40)[0] == 0x56)
        invalid = bytearray(struct.pack('<IIIIQII', h, h, 0xde000001, 0, 1, 1, 0))
        call(fd, 0x2a, invalid)
        check(checks, 'nested copy fault NV_INVALID_ADDRESS', struct.unpack_from('<I', invalid, 28)[0] == 0x1e)
        expect_errno(checks, 'malformed control wrapper EINVAL', lambda: call(fd, 0x2a, bytearray(31)), errno.EINVAL)
        expect_errno(checks, 'unknown request ENOTTY', lambda: call(fd, 0, bytearray()), errno.ENOTTY)
        f = bytearray(struct.pack('<IIII', h, 0xdeadbeef, h, 0))
        call(fd, 0x29, f)
        check(checks, 'root free ignores unused parent', struct.unpack_from('<I', f, 12)[0] == 0)
        free_event = bytearray(struct.pack('<IIII', h, 0, 1234, 0))
        call(fd, 207, free_event)
        check(checks, 'root free purges client events', struct.unpack_from('<I', free_event, 12)[0] == 0x28)
        for _ in range(100):
            handle = root(checks, fd)
            f = bytearray(struct.pack('<IIII', handle, 0, handle, 0))
            call(fd, 0x29, f)
            if struct.unpack_from('<I', f, 12)[0] != 0:
                raise RuntimeError('repeated client lifecycle free failed')
        check(checks, '100 repeated client lifecycles', True)
    finally:
        if other is not None:
            os.close(other)
        if fd is not None:
            os.close(fd)

    mod_path = R / 'kernel-open/nvidia_rs.ko'
    try:
        mod_sha = hashlib.sha256(mod_path.read_bytes()).hexdigest()
    except OSError:
        mod_sha = None
    report = {
        'scope': 'Live execution of isolated Rust control module, not GPU/CUDA behavior. No proprietary kernel implementation used by these ioctls.',
        'passed': bool(checks) and all(c['passed'] for c in checks),
        'checks': checks,
        'module_sha256': mod_sha,
        'loaded_module_version': _read_optional_text(pathlib.Path('/sys/module/nvidia_rs/version'), 'unknown'),
        'original_nvidia_version': _read_optional_text(pathlib.Path('/sys/module/nvidia/version'), 'unloaded'),
    }
    print(json.dumps(report, indent=2))
    return 0 if report['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
