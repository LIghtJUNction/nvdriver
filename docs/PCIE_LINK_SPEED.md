# PCIe link speed

The generation is the signaling rate of each PCIe lane. The width is the number
of active lanes. For example, Gen4 ×8 means eight lanes running at 16 GT/s each.
The bandwidth below is per direction, after line encoding and before PCIe
packet overhead.

| Generation | Rate per lane | Theoretical bandwidth at ×8 |
| --- | ---: | ---: |
| Gen1 | 2.5 GT/s | 2.00 GB/s |
| Gen2 | 5 GT/s | 4.00 GB/s |
| Gen3 | 8 GT/s | 7.88 GB/s |
| Gen4 | 16 GT/s | 15.75 GB/s |
| Gen5 | 32 GT/s | 31.51 GB/s |

PCIe reports three values that can differ. **Maximum capability** describes the
hardware. **Target Link Speed** is the rate requested for training.
**Negotiated speed and width** describe the link that actually carries data.

Intel documents a Target Link Speed reset default of `1` (Gen1) for the
12th-generation CPU PCIe root port on the AD107 test machine. Other platforms
can start with different targets, and firmware can set a target during boot.
The module default `force_pcie_gen=0` leaves link speed to the platform
during bring-up. [Intel register reference](https://edc.intel.com/content/www/kr/ko/design/publications/12th-generation-core-processor-datasheet-volume-2-of-2/link-control-2-lctl2-offset-70_2/)

## Arch Linux AUR defaults

The [`nvdriver-git` package](https://aur.archlinux.org/packages/nvdriver-git)
sets `force_pcie_gen=5` in its modprobe profile. During GPU bring-up it
requests the highest speed that the GPU and upstream port both advertise,
up to Gen5. Existing custom modprobe settings can override the package
profile. To disable the upgrade, put the following in
`/etc/modprobe.d/99-nvdriver-pcie.conf`.

```conf
options nvidia_rs force_pcie_gen=0
```

If your boot image includes modprobe settings, rebuild it after changing
the override. The package also installs this guide under
`/usr/share/doc/nvdriver-git/PCIE_LINK_SPEED.md`.

## Requesting a faster link

- `force_pcie_gen=2` through `5` sets an upper limit for the requested upgrade.
  Use `5` to request the highest common speed through Gen5. Gen6 is outside
  this override's range.
- `force_pcie_gen_map=0000:01:00.0=4,0000:02:00.0=0` requests up to Gen4
  on the first GPU and disables the override on the second GPU. A matching
  entry takes precedence over the global setting.
- The driver checks the GPU and its immediate upstream PCIe port. It selects
  the highest shared generation within the request, leaves links already at
  that rate or faster alone, and skips topologies without a usable upstream
  port. On a PCIe switch, the GPU link and the switch uplink are separate.
- The upstream port initiates retraining. The driver checks the negotiated
  speed and verifies that the width has not shrunk. On failure it restores
  the previous target and checks recovery. An unrecovered link stops GPU
  bring-up. The kernel log records the result of a speed-change attempt.

For the RTX 4060 Laptop GPU in the AD107 milestone, the CPU root port
advertises Gen5 and the GPU advertises Gen4, with an eight-lane link. The
validation target is Gen4 ×8. During load, read the negotiated speed and width
from sysfs. Replace the example PCI address with the GPU address on your system.

```sh
cat /sys/bus/pci/devices/0000:01:00.0/current_link_speed
cat /sys/bus/pci/devices/0000:01:00.0/current_link_width
```

Use pinned host-to-device and device-to-host CUDA copies on the same machine
to measure bandwidth before and after the change. This speed change still
needs validation on the RTX 4060 Laptop GPU. Workloads with data already
resident in VRAM can see little change from a faster PCIe link.

The same selection rules let a Gen3 host choose Gen3 with a Gen4 GPU.
Electrical limits, risers, switches, and firmware policy can still affect
training and throughput. Use a lower per-GPU ceiling if a particular link
proves more stable at a lower rate. [Linux PCIe speed selection](https://code.googlesource.com/linux/torvalds/linux/%2B/b6b019a1d9b90ac51174f0ca15b1338b61506bf9/drivers/pci/pcie/bwctrl.c#92)
