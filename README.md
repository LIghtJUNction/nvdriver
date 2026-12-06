# Overview
This branch is designed for human users.

## Q&A
What is the purpose of this department/division/section?
···bash
yay -S nvdriver-git # https://github.com/LIghtJUNction/nvdriver master
# parrot
···
This is the upstream repository for the nvdriver-git package in the AUR repository.
More frequent updates, consistent and upstream code synchronization, and regular updates.
Regularly sending code updates to higher authorities.

If you are using Arch Linux (with pacman) and the NVIDIA drivers, please feel free to submit a pull request at any time.

Can AI be applied?

Welcome. Now, we will review and summarize all previous communications.

What was rewritten?
The kernel-space driver.
What was NOT rewritten?
• The firmware (cannot be rewritten and remains closed-source).
• The user-space components.
nvdriver acts as the bridge between them.
Compatibility Status:
• Currently supported: R580 series
• In progress: R620 series


## Version

• Official (open-gpu-kernel-modules): 1 release = 1 specific version (the kernel module, GSP firmware, and NVIDIA utilities must all be exactly the same version).
• Third-Party (nvdriver): A rolling codebase enables multi-version support, bridging between different firmware and user-space generations.

···sh
                          
+------------------+      +-------------------------------+      +-----------------------------------+      +----------------------+
|  GPU Hardware    |      |  GSP Firmware (Multi-Version) |      |  nvdriver (Translation & Routing) |      |  User Space (Latest) |   ...
+------------------+      +-------------------------------+      +-----------------------------------+      +----------------------+  
|                  |      |  [580.xx] gsp_tu10x.bin       |      |                                   |      |                      |   620 
|  Turing / Ampere | ---> |  (Legacy Signed: Older GPUs)  | ---> |  * Routes firmware by GPU arch    |      |  nvidia-utils        |
|  (RTX 20 / 30)   |      +-------------------------------+      |  * Bridges RPC / ABI differences  | ===> |  CUDA / Vulkan       |   580 <- 
|  Ada / Blackwell | ---> |  [620.xx] gsp_ga10x.bin       | ---> |  * Exposes unified latest IOCTLs  | IOCTL|  (Always Rolling)    |
|  (RTX 40 / 50)   |      |  (Latest Signed: Newer GPUs)  |      |                                   |      |                      |
+------------------+      +-------------------------------+      +-----------------------------------+      +----------------------+
···

NVIDIA’s official driver locks the firmware (the engine) and user space (the body) together 1:1—a 580 engine only runs with a 580 body, so once NVIDIA stops updating firmware for your older GPU, you are locked out of newer software. nvdriver breaks that lock by acting as a translator in the middle, letting an older 580 firmware run with a newer 620 user space within reasonable limits.
Keep two things in mind. First, it is not magic: if user space gets way too far ahead of an aging firmware, 100% of the newest features will not work, since an older engine has real hardware limits. Second, GSP firmware is closed-source and requires NVIDIA’s signature just to boot on the GPU. It cannot be rewritten—and shouldn't be for security reasons—so nvdriver simply loads official, signed firmware blobs as-is and handles the translation on top.

Hope this helps clarify how things work. nvdriver is still actively evolving and has plenty of room for improvement—contributions are always welcome if you'd like to help build the bridge!

