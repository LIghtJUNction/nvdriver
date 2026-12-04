# AD107 on Arch Linux with R580 CUDA

`nvdriver-git` passed a reboot-to-CUDA test on a physical GeForce RTX 4060
Laptop GPU (AD107) with Arch Linux `7.3.6-arch1-1` and NVIDIA userspace
`580.196.07`. R620 compatibility remains in development. The Arch package
currently selects R580 and ships the `580.178.04` GSP firmware and boot
components used by the unified runtime.

## Driver changes

The GSP loader builds the Radix3 tables from the actual DMA addresses of the
table and image pages. It falls back to regular pages when the huge-page
allocation fails, and releases any partially allocated backing on failure.
This removed the `-ENOMEM` observed while staging the AD107 firmware image.
The Arch package supplies the matching boot components and configures the
driver to report the installed NVIDIA userspace version.

## Validation

The installed package was `nvdriver-git 0.1.3.ad107.r267.gad6e09f9e6-1`,
built from `ad6e09f`. After a reboot, `nvdriver.service` loaded the package
module and the system selected `libcuda.so.580.196.07`. The tests below ran
as a regular user with the system libraries.

| Check | Result |
| --- | --- |
| Boot and driver binding | `nvidia_rs` bound the AD107 GPU and `nvidia-persistenced` was active |
| NVML | `nvidia-smi` reported the RTX 4060 Laptop GPU and driver `580.196.07` |
| CUDA context and memory | Context creation, allocation, host-to-device and device-to-host copies, byte comparison, synchronization, and teardown passed |
| CUDA compute | PTX compilation, module load, kernel launch, synchronization, and result readback passed (`0x51a7cafe`) |
| Offline and isolated guest validation of the DMA fix | 39 checks passed, 2 optional checks skipped, and 1,007 Rust tests passed |

The CUDA results cover the workloads above on this GPU. Display acceleration,
suspend/resume, and application-level CUDA compatibility remain outside this
test run.

## Install on Arch Linux

On an x86_64 Arch system using the standard `linux` kernel, install matching
kernel headers and build the AUR package. With `yay`:

```sh
yay -S --needed linux-headers nvdriver-git
```

The [AUR recipe](https://aur.archlinux.org/packages/nvdriver-git) depends on
`nvidia-580xx-utils=580.196.07`. If you are migrating from R620 and have the
R620 OpenCL or multilib packages installed, build their matching R580 packages
and install the replacements together with `nvdriver-git` in one `pacman -U`
transaction. Use the R580 counterparts of the packages present on your system:
`opencl-nvidia-580xx`, `lib32-nvidia-580xx-utils`, and
`lib32-opencl-nvidia-580xx`. Install only the userspace packages from those
recipes alongside `nvdriver-git`.

If you have manual `nvidia_rs` overrides, check the module path and effective
options before rebooting:

```sh
modprobe --show-depends nvidia_rs
```

The packaged profile uses `runtime_engines=1 rm_api=580 gsp_abi=580
driver_version=580.196.07` and automatically requests the fastest shared PCIe
generation up to Gen5. [PCIe defaults and overrides](PCIE_LINK_SPEED.md) Rebuild the boot image if your setup embeds older
modprobe settings, then reboot once.

## Verify after reboot

Run the following from a checkout as a regular user. The CUDA kernel smoke
test uses the driver API and the installed PTX JIT library.

```sh
timeout -k 5 15 nvidia-smi --query-gpu=name,driver_version --format=csv,noheader
timeout -k 5 30 python3 -u tools/ioctl_capture/cuda_basic.py
timeout -k 5 30 env CUDA_CACHE_DISABLE=1 python3 -u tools/ioctl_capture/cuda_kernel_smoke.py
```

The memory test should print `roundtrip_match True`. The kernel should print
`GPU result: 0x51a7cafe`.
