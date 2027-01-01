# Arch Linux packaging

Install the AUR package with `yay -S nvdriver-git`. It targets NVIDIA R580
userspace.

## GitHub release assets

A published upstream GitHub Release builds and uploads
`nvdriver-<tag>-arch-linux-x86_64.tar.zst` and its SHA-256 checksum. Create
the tag from a commit containing the packaging workflow and script. If another
workflow published the release using its GitHub token, run **Arch Linux release
assets** manually with that tag. Existing assets are preserved on reruns.

Check out the intended release before running this command. `v0.4.0` is an
example archive label: the script uses it in the output filename but builds
the current checkout without selecting or verifying that release.

The script uses the installed headers rather than the running kernel's version.
The installed kernel must have `CONFIG_DRM` enabled: the archive requires
`nvidia_rs_drm`, which Kbuild omits when DRM is disabled.
The builder runs the normal `make modules` audit, checks each module in the canonical
`dkms.conf` inventory against the selected kernel release, and writes a
compressed archive and SHA-256 checksum into the output directory. It refuses to
replace an existing archive. The archive records the exact Arch `linux` package
version and kernel ABI; consumers must match both.

The archive contains the four `nvidia_rs*` modules from `make modules`, the
`nvidia` and `nvidia_uvm` sysfs presence markers (opt-in: the package build
passes `NV_RS_BUILD_MARKER_SHIMS=1`; a plain `make modules` does not build
them because their names collide with the stock modules) and
`kernel-release.txt`, which records the exact Arch `linux` package version and
kernel ABI. Arch kernels are rolling releases. A prebuilt module package must
depend on the exact recorded kernel version. Use the source package to rebuild
against newer Arch kernels.

DKMS builds the four `nvidia_rs*` modules by default. Set
`NV_RS_BUILD_MARKER_SHIMS=1` in the DKMS build environment only on hosts
where nvdriver replaces the stock modules entirely.

The archive also stages `/usr/bin/nvdriverctl` and its development scripts
under `/usr/share/nvdriver`. Packages shipping the CLI should depend on `python`.

Arch packaging skips module BTF generation because the current pahole build
cannot encode the linked module DWARF. Kbuild and the project module audit
still run.

The workflow builds and inspects the modules without loading them. The archive
contains unsigned modules and no NVIDIA userspace or firmware. If the system
enforces module signatures, the modules need to be signed with a trusted key
before loading.

When replacing the stock kernel driver, the Arch packages install a mkinitcpio
drop-in. It checks each stock NVIDIA module listed in `MODULES` against the
kernel being built and skips missing entries. Existing modules and unrelated
entries are retained. With mkinitcpio `-c` or a preset that disables drop-ins,
remove stale NVIDIA names from the custom configuration. The standalone GitHub
release archive requires separate GPU binding and CUDA userspace setup.
