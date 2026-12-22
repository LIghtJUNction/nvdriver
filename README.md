# Overview

This branch is dedicated to project status, adaptation progress, and documentation. For the actual driver source code, please switch to the `master` branch.

## Q&A

### What is the purpose of this repository?

```bash
yay -S nvdriver-git # tracks https://github.com/LIghtJUNction/nvdriver (master branch)
# or
paru -S nvdriver-git
```

This repository serves as the upstream source for the [`nvdriver-git` package on the AUR](https://aur.archlinux.org/packages/nvdriver-git). It provides frequent updates, stays synced with the upstream `nvdriver/nvdriver` codebase, and regularly contributes improvements back upstream.

If you are using Arch Linux with NVIDIA GPUs, feel free to test it out and submit pull requests anytime.

### What was rewritten?

* **Rewritten:** The kernel-space driver (written in Rust).
* **NOT Rewritten:**
  * The GSP firmware (cannot be rewritten and remains closed-source).
  * The user-space components (`nvidia-utils`, CUDA, Vulkan, etc.).

`nvdriver` acts as the bridge between them.

### Compatibility Status

* **Currently supported:** R580 series
* **In progress:** R620 series

## Versioning Strategy

* **Official (`open-gpu-kernel-modules`):** 1 release = 1 specific version. The kernel module, GSP firmware, and `nvidia-utils` must all match 100%.
* **Third-Party (`nvdriver`):** A rolling codebase enabling multi-version support by bridging different firmware and user-space generations.

```text
+------------------+      +-------------------------------+      +-----------------------------------+      +----------------------+

|  GPU Hardware    |      |  GSP Firmware (Multi-Version) |      |  nvdriver (Translation & Routing) |      |  User Space (Latest) |
+------------------+      +-------------------------------+      +-----------------------------------+      +----------------------+

|                  |      |  [580.xx] gsp_tu10x.bin       |      |                                   |      |                      |
|  Turing / Ampere | ---> |  (Legacy Signed: Older GPUs)  | ---> |  * Routes firmware by GPU arch    |      |  nvidia-utils        |
|  (RTX 20 / 30)   |      +-------------------------------+      |  * Bridges RPC / ABI differences  | ===> |  CUDA / Vulkan       |
|  Ada / Blackwell | ---> |  [620.xx] gsp_ga10x.bin       | ---> |  * Exposes unified latest IOCTLs  | IOCTL|  (Always Rolling)    |
|  (RTX 40 / 50)   |      |  (Latest Signed: Newer GPUs)  |      |                                   |      |                      |
+------------------+      +-------------------------------+      +-----------------------------------+      +----------------------+
```

NVIDIA’s official driver locks the firmware (the engine) and user space (the body) together 1:1—a 580 engine only runs with a 580 body, so once NVIDIA stops updating firmware for your older GPU, you are locked out of newer software. `nvdriver` breaks that lock by acting as a translator in the middle, making it possible to run an older 580 firmware with a newer user space like 620 within reasonable limits.

Keep two things in mind. First, it is not magic: if user space gets way too far ahead of an aging firmware, 100% of the newest features will not work, since an older firmware has its own limits. Second, GSP firmware is closed-source and requires NVIDIA’s signature just to boot on the GPU. It cannot be rewritten—and shouldn't be for security reasons—so `nvdriver` simply loads official, signed firmware blobs as-is and handles the translation on top.

Hope this helps clarify how things work. `nvdriver` is still actively evolving and has plenty of room for improvement—contributions are always welcome if you'd like to help build the bridge!

One final personal thought on why NVIDIA does things this way: locking one firmware version to one user-space version keeps maintenance pressure to a minimum. By contrast, a project like nvdriver faces a much messier reality. Supporting cross-version compatibility creates an explosive matrix of possible combinations, and every single one needs real hardware testing to verify. It is tedious, unglamorous adaptation work—which is exactly why community testing and help matter so much.
