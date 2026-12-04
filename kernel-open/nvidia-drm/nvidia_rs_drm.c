// SPDX-License-Identifier: MIT
/*
 * Standalone Linux DRM KMS/GEM/PRIME/Syncobj module for QuixiAI/nvdriver (nvidia_rs_drm.ko).
 *
 * Exposes mainline DRM GEM + PRIME dma-buf + Syncobj/Timeline + Atomic KMS (modeset=1)
 * and core DRM_IOCTL_NVIDIA_* ioctls matching stock 580.178.04 nvidia-drm-drv.c:1754-1837.
 * Binds to real NVIDIA PCI GPUs when present (falling back to a platform device on headless/VM).
 */
#include <linux/atomic.h>
#include <linux/capability.h>
#include <linux/dma-buf.h>
#include <linux/dma-fence.h>
#include <linux/dma-resv.h>
#include <linux/file.h>
#include <linux/list.h>
#include <linux/mm.h>
#include <linux/module.h>
#include <linux/mutex.h>
#include <linux/pci.h>
#include <linux/platform_device.h>
#include <linux/sched/mm.h>
#include <linux/sched/signal.h>
#include <linux/slab.h>
#include <linux/spinlock.h>
#include <linux/sync_file.h>
#include <linux/version.h>
#include <linux/workqueue.h>
#include <drm/drm_drv.h>
#include <drm/drm_file.h>
#include <drm/drm_gem.h>
#include <drm/drm_ioctl.h>
#include <drm/drm_mode_config.h>
#include <drm/drm_prime.h>

extern int nv_rs_drm_validate_gem_alloc_nvkms(u8 modeset_enabled, u16 pad0, u32 pad1,
                                              u64 memory_size, u64 page_size,
                                              u64 *out_aligned_size);
extern int nv_rs_drm_validate_gem_import_userspace(u64 address, u64 size, u64 page_size,
                                                   u64 *out_pages_count);
extern int nv_rs_drm_validate_semsurf_fence_ctx_create(u8 modeset_enabled, u32 pad,
                                                       u64 nvkms_params_ptr,
                                                       u64 nvkms_params_size);
extern int nv_rs_drm_validate_semsurf_fence_create(u8 modeset_enabled, u32 pad, u32 ctx_type);
extern int nv_rs_drm_validate_semsurf_fence_wait(u8 modeset_enabled, s32 fd, u64 pre_wait_value,
                                                 u64 post_wait_value, u32 ctx_type);
extern int nv_rs_drm_validate_semsurf_fence_attach(u8 modeset_enabled, u8 target_present,
                                                   u32 ctx_type);
extern int nv_rs_drm_validate_gem_import_nvkms(u8 modeset_enabled, u64 mem_size,
                                               u64 nvkms_params_ptr, u64 nvkms_params_size,
                                               u64 page_size, u64 *out_aligned_size);
extern int nv_rs_drm_validate_gem_export_nvkms(u8 modeset_enabled, u32 pad, u32 obj_type,
                                               u64 nvkms_params_ptr, u64 nvkms_params_size);
extern int nv_rs_drm_validate_gem_export_dmabuf(u8 modeset_enabled, u32 pad, u32 obj_type,
                                                u64 nvkms_params_ptr, u64 nvkms_params_size);
extern int nv_rs_drm_validate_prime_fence_ctx_create(u8 modeset_enabled, u32 index, u64 size,
                                                     u64 import_ptr, u64 import_size,
                                                     u64 event_ptr, u64 event_size);
extern int nv_rs_drm_validate_gem_prime_fence_attach(u8 modeset_enabled, u32 pad,
                                                     u8 target_present, u32 ctx_type);

static bool modeset = true;
module_param(modeset, bool, 0444);
MODULE_PARM_DESC(modeset, "Enable atomic kernel modesetting (default 1)");

static bool fbdev;
module_param(fbdev, bool, 0444);
MODULE_PARM_DESC(fbdev, "Enable DRM fbdev emulation (default 0)");

/* Exact DRM_IOCTL_NVIDIA_* command numbers & UAPI structs (580.178.04 nvidia-drm-ioctl.h). */
#define DRM_NVIDIA_GET_CRTC_CRC32                   0x00
#define DRM_NVIDIA_GEM_IMPORT_NVKMS_MEMORY          0x01
#define DRM_NVIDIA_GEM_IMPORT_USERSPACE_MEMORY      0x02
#define DRM_NVIDIA_GET_DEV_INFO                     0x03
#define DRM_NVIDIA_FENCE_SUPPORTED                  0x04
#define DRM_NVIDIA_PRIME_FENCE_CONTEXT_CREATE       0x05
#define DRM_NVIDIA_GEM_PRIME_FENCE_ATTACH           0x06
#define DRM_NVIDIA_GET_CLIENT_CAPABILITY            0x08
#define DRM_NVIDIA_GEM_EXPORT_NVKMS_MEMORY          0x09
#define DRM_NVIDIA_GEM_MAP_OFFSET                   0x0a
#define DRM_NVIDIA_GEM_ALLOC_NVKMS_MEMORY           0x0b
#define DRM_NVIDIA_GET_CRTC_CRC32_V2                0x0c
#define DRM_NVIDIA_GEM_EXPORT_DMABUF_MEMORY         0x0d
#define DRM_NVIDIA_GEM_IDENTIFY_OBJECT              0x0e
#define DRM_NVIDIA_DMABUF_SUPPORTED                 0x0f
#define DRM_NVIDIA_GET_DPY_ID_FOR_CONNECTOR_ID      0x10
#define DRM_NVIDIA_GET_CONNECTOR_ID_FOR_DPY_ID      0x11
#define DRM_NVIDIA_GRANT_PERMISSIONS                0x12
#define DRM_NVIDIA_REVOKE_PERMISSIONS               0x13
#define DRM_NVIDIA_SEMSURF_FENCE_CTX_CREATE         0x14
#define DRM_NVIDIA_SEMSURF_FENCE_CREATE             0x15
#define DRM_NVIDIA_SEMSURF_FENCE_WAIT               0x16
#define DRM_NVIDIA_SEMSURF_FENCE_ATTACH             0x17
#define DRM_NVIDIA_GET_DRM_FILE_UNIQUE_ID           0x18

#define NV_RS_DRM_MAX_GPUS                         32
#define NV_RS_DRM_MAX_GEM_ALLOC_BYTES              (4ULL * 1024ULL * 1024ULL * 1024ULL)

#define NV_RS_GEM_OBJECT_NVKMS_MEMORY              0u
#define NV_RS_GEM_OBJECT_DMABUF                    1u
#define NV_RS_GEM_OBJECT_USER_MEMORY               2u
#define NV_RS_GEM_OBJECT_SEMSURF                   3u
#define NV_RS_GEM_OBJECT_PRIME_FENCE_CTX           4u
#define NV_RS_GEM_OBJECT_UNKNOWN                   0x7fffffffu
#define NV_RS_DRM_PERMISSIONS_TYPE_MODESET         2u
#define NV_RS_DRM_PERMISSIONS_TYPE_SUB_OWNER       3u

enum nv_rs_gem_kind {
    NV_RS_GEM_KIND_NVKMS_MEMORY = 0,
    NV_RS_GEM_KIND_USER_MEMORY = 1,
    NV_RS_GEM_KIND_DMABUF = 2,
    NV_RS_GEM_KIND_SEMSURF = 3,
    NV_RS_GEM_KIND_PRIME_FENCE_CTX = 4,
};

struct nv_rs_drm_gem_object {
    struct drm_gem_object base;
    enum nv_rs_gem_kind kind;
    struct mutex pages_lock;
    /* USER_MEMORY (pinned) or NVKMS_MEMORY (drm_gem_get_pages) backing pages */
    struct page **pages;
    unsigned long pages_count;
    struct mm_struct *pinned_mm;
    /* DMABUF imported scatter-gather table */
    struct sg_table *sgt;
    /* Imported dma_buf backing reference for NVKMS/PRIME ctx */
    struct dma_buf *backing_dmabuf;
    /* NVKMS_MEMORY metadata */
    u8 block_linear;
    u8 compressible;
    u32 alloc_flags;
    /* SEMSURF 64-bit timeline fence context */
    spinlock_t sem_lock;
    u64 sem_context;
    u64 sem_index;
    u64 sem_value;
    u64 sem_timed_out_value;
    u32 sem_rm_client;
    u32 sem_rm_surface;
    u64 sem_surface_size;
    bool sem_closing;
    bool sem_has_timeout;
    struct list_head sem_fences;
    struct list_head sem_waits;
    /* PRIME_FENCE_CTX 32-bit threshold fence context */
    spinlock_t prime_lock;
    u64 prime_context;
    u32 prime_index;
    u32 prime_last_seqno;
    u64 prime_surface_size;
    u32 prime_h_client;
    u32 prime_h_channels[3];
    bool prime_closing;
    struct list_head prime_fences;
};

#define NV_RS_SEMSURF_DEFAULT_TIMEOUT_MS 5000u
#define NV_RS_SEMSURF_MAX_TIMEOUT_MS     60000u
#define NV_RS_SEMSURF_MAX_PENDING_FENCES 64u
#define NV_RS_SEMSURF_MAX_PENDING_WAITS  64u

struct nv_rs_semsurf_fence {
    struct dma_fence base;
    spinlock_t fence_lock;
    struct list_head link;
    struct list_head done_link;
    struct list_head global_link;
    struct delayed_work timeout_work;
    struct nv_rs_drm_gem_object *ctx;
    u64 wait_value;
    bool on_ctx_list;
};

struct nv_rs_semsurf_wait {
    struct dma_fence_cb cb;
    struct work_struct work;
    struct list_head link;
    struct list_head global_link;
    struct nv_rs_drm_gem_object *ctx;
    struct dma_fence *in_fence;
    u64 pre_wait_value;
    u64 post_wait_value;
    bool input_signaled;
    bool cb_armed;
};

struct nv_rs_prime_fence {
    struct dma_fence base;
    spinlock_t fence_lock;
    struct list_head link;
    struct list_head global_link;
    struct delayed_work timeout_work;
    struct nv_rs_drm_gem_object *ctx;
    bool on_ctx_list;
};

static struct workqueue_struct *nv_rs_drm_wq;
static DEFINE_SPINLOCK(nv_rs_drm_waits_lock);
static LIST_HEAD(nv_rs_drm_all_waits);
static LIST_HEAD(nv_rs_drm_all_fences);
static LIST_HEAD(nv_rs_drm_all_prime_fences);

static const char *nv_rs_semsurf_fence_driver_name(struct dma_fence *fence)
{
    (void)fence;
    return "nvidia-drm";
}

static const char *nv_rs_prime_fence_timeline_name(struct dma_fence *fence)
{
    (void)fence;
    return "nvidia.prime_fence";
}

static void nv_rs_prime_fence_release(struct dma_fence *fence)
{
    struct nv_rs_prime_fence *pf = container_of(fence, struct nv_rs_prime_fence, base);

    kfree_rcu(pf, base.rcu);
    module_put(THIS_MODULE);
}

static const struct dma_fence_ops nv_rs_prime_fence_ops = {
    .get_driver_name = nv_rs_semsurf_fence_driver_name,
    .get_timeline_name = nv_rs_prime_fence_timeline_name,
    .release = nv_rs_prime_fence_release,
};

/* Must be called with nv_rs_drm_waits_lock and ctx->prime_lock held. */
static void nv_rs_prime_force_signal_locked(struct nv_rs_drm_gem_object *ctx,
                                            struct list_head *done_fences)
{
    struct nv_rs_prime_fence *pf, *tmp;

    list_for_each_entry_safe(pf, tmp, &ctx->prime_fences, link) {
        list_del_init(&pf->link);
        list_move_tail(&pf->global_link, done_fences);
        pf->on_ctx_list = false;
        dma_fence_signal(&pf->base);
    }
}

static void nv_rs_prime_finish_fences(struct list_head *done_fences)
{
    struct nv_rs_prime_fence *pf, *tmp;

    list_for_each_entry_safe(pf, tmp, done_fences, global_link) {
        list_del_init(&pf->global_link);
        if (cancel_delayed_work_sync(&pf->timeout_work)) {
            drm_gem_object_put(&pf->ctx->base);
            dma_fence_put(&pf->base);
        }
        dma_fence_put(&pf->base);
    }
}

static void nv_rs_prime_fence_timeout_work(struct work_struct *work)
{
    struct nv_rs_prime_fence *pf =
        container_of(work, struct nv_rs_prime_fence, timeout_work.work);
    struct nv_rs_drm_gem_object *ctx = pf->ctx;
    unsigned long flags, gflags;
    bool was_on_list = false;

    spin_lock_irqsave(&nv_rs_drm_waits_lock, gflags);
    spin_lock_irqsave(&ctx->prime_lock, flags);
    if (pf->on_ctx_list) {
        list_del_init(&pf->link);
        list_del_init(&pf->global_link);
        pf->on_ctx_list = false;
        dma_fence_set_error(&pf->base, -ETIMEDOUT);
        dma_fence_signal(&pf->base);
        was_on_list = true;
    }
    spin_unlock_irqrestore(&ctx->prime_lock, flags);
    spin_unlock_irqrestore(&nv_rs_drm_waits_lock, gflags);

    if (was_on_list)
        dma_fence_put(&pf->base);
    /* Drop timer-owned refs (ctx + fence). */
    drm_gem_object_put(&ctx->base);
    dma_fence_put(&pf->base);
}

static int nv_rs_drm_resv_attach_fence(struct dma_resv *resv,
                                       struct dma_fence *fence,
                                       bool shared)
{
    int ret;

    dma_resv_lock(resv, NULL);
#if defined(NV_RS_HAVE_DMA_RESV_ADD_FENCE) || (!defined(NV_RS_KBUILD_PROBED) && LINUX_VERSION_CODE >= KERNEL_VERSION(5, 19, 0))
    ret = dma_resv_reserve_fences(resv, 1);
    if (!ret)
        dma_resv_add_fence(resv, fence,
                           shared ? DMA_RESV_USAGE_READ : DMA_RESV_USAGE_WRITE);
#else
    if (shared) {
#if defined(NV_RS_HAVE_DMA_RESV_RESERVE_FENCES)
        ret = dma_resv_reserve_fences(resv, 1);
#else
        ret = dma_resv_reserve_shared(resv, 1);
#endif
        if (!ret)
            dma_resv_add_shared_fence(resv, fence);
    } else {
        dma_resv_add_excl_fence(resv, fence);
        ret = 0;
    }
#endif
    dma_resv_unlock(resv);
    return ret;
}

static const char *nv_rs_semsurf_fence_timeline_name(struct dma_fence *fence)
{
    (void)fence;
    return "nvidia.semaphore_surface";
}

static void nv_rs_semsurf_fence_release(struct dma_fence *fence)
{
    struct nv_rs_semsurf_fence *sf = container_of(fence, struct nv_rs_semsurf_fence, base);

    kfree_rcu(sf, base.rcu);
    module_put(THIS_MODULE);
}

static const struct dma_fence_ops nv_rs_semsurf_fence_ops = {
#if !defined(NV_RS_HAVE_DMA_FENCE_INIT64) && (defined(NV_RS_KBUILD_PROBED) || LINUX_VERSION_CODE < KERNEL_VERSION(6, 17, 0))
    .use_64bit_seqno = true,
#endif
    .get_driver_name = nv_rs_semsurf_fence_driver_name,
    .get_timeline_name = nv_rs_semsurf_fence_timeline_name,
    .release = nv_rs_semsurf_fence_release,
};

static void nv_rs_semsurf_collect_signaled_locked(struct nv_rs_drm_gem_object *ctx,
                                                  struct list_head *done_fences)
{
    struct nv_rs_semsurf_fence *sf, *tmp;

    list_for_each_entry_safe(sf, tmp, &ctx->sem_fences, link) {
        if (sf->wait_value <= ctx->sem_value) {
            list_del_init(&sf->link);
            sf->on_ctx_list = false;
            list_add_tail(&sf->done_link, done_fences);
            dma_fence_signal(&sf->base);
        }
    }
}

static void nv_rs_semsurf_finish_fences(struct list_head *done_fences)
{
    struct nv_rs_semsurf_fence *sf, *tmp;

    list_for_each_entry_safe(sf, tmp, done_fences, done_link) {
        unsigned long gflags;

        spin_lock_irqsave(&nv_rs_drm_waits_lock, gflags);
        list_del_init(&sf->global_link);
        spin_unlock_irqrestore(&nv_rs_drm_waits_lock, gflags);
        list_del_init(&sf->done_link);
        if (cancel_delayed_work(&sf->timeout_work)) {
            drm_gem_object_put(&sf->ctx->base);
            dma_fence_put(&sf->base);
        }
        /* Release list-owned fence reference. */
        dma_fence_put(&sf->base);
    }
}

static void nv_rs_semsurf_drain_waits(struct nv_rs_drm_gem_object *ctx)
{
    LIST_HEAD(done_waits);
    LIST_HEAD(done_fences);
    struct nv_rs_semsurf_wait *w, *wtmp;
    unsigned long flags;
    bool progressed;

    spin_lock_irqsave(&ctx->sem_lock, flags);
    do {
        progressed = false;
        list_for_each_entry_safe(w, wtmp, &ctx->sem_waits, link) {
            if (w->input_signaled && ctx->sem_value >= w->pre_wait_value) {
                if (w->post_wait_value > ctx->sem_value)
                    ctx->sem_value = w->post_wait_value;
                list_move_tail(&w->link, &done_waits);
                progressed = true;
            }
        }
    } while (progressed);
    /* If close() ran while a wait callback was in flight, reap any disarmed waits now. */
    if (ctx->sem_closing) {
        list_for_each_entry_safe(w, wtmp, &ctx->sem_waits, link) {
            if (!w->cb_armed)
                list_move_tail(&w->link, &done_waits);
        }
    }
    nv_rs_semsurf_collect_signaled_locked(ctx, &done_fences);
    spin_unlock_irqrestore(&ctx->sem_lock, flags);

    nv_rs_semsurf_finish_fences(&done_fences);

    list_for_each_entry_safe(w, wtmp, &done_waits, link) {
        unsigned long gflags;

        spin_lock_irqsave(&nv_rs_drm_waits_lock, gflags);
        list_del_init(&w->global_link);
        spin_unlock_irqrestore(&nv_rs_drm_waits_lock, gflags);
        list_del_init(&w->link);
        drm_gem_object_put(&w->ctx->base);
        dma_fence_put(w->in_fence);
        kfree(w);
    }
}

static void nv_rs_semsurf_timeout_work(struct work_struct *work)
{
    struct nv_rs_semsurf_fence *sf =
        container_of(to_delayed_work(work), struct nv_rs_semsurf_fence, timeout_work);
    struct nv_rs_drm_gem_object *ctx = sf->ctx;
    LIST_HEAD(timed_out);
    struct nv_rs_semsurf_fence *cur, *tmp;
    unsigned long flags;

    /*
     * Preserve strict same-context sequence order on timeout: because
     * ctx->sem_fences is kept sorted by ascending wait_value, time out every
     * earlier-or-equal pending fence before signaling sf.
     */
    spin_lock_irqsave(&ctx->sem_lock, flags);
    if (sf->on_ctx_list) {
        if (!ctx->sem_has_timeout || sf->wait_value > ctx->sem_timed_out_value) {
            ctx->sem_timed_out_value = sf->wait_value;
            ctx->sem_has_timeout = true;
        }
        list_for_each_entry_safe(cur, tmp, &ctx->sem_fences, link) {
            if (cur->wait_value > sf->wait_value)
                break;
            list_del_init(&cur->link);
            cur->on_ctx_list = false;
            list_add_tail(&cur->done_link, &timed_out);
            dma_fence_set_error(&cur->base, -ETIMEDOUT);
            dma_fence_signal(&cur->base);
        }
    }
    spin_unlock_irqrestore(&ctx->sem_lock, flags);

    /* Release list-owned refs (and cancel timers for any other timed-out fences). */
    list_for_each_entry_safe(cur, tmp, &timed_out, done_link) {
        unsigned long gflags;

        spin_lock_irqsave(&nv_rs_drm_waits_lock, gflags);
        list_del_init(&cur->global_link);
        spin_unlock_irqrestore(&nv_rs_drm_waits_lock, gflags);
        list_del_init(&cur->done_link);
        if (cur != sf && cancel_delayed_work(&cur->timeout_work)) {
            drm_gem_object_put(&cur->ctx->base);
            dma_fence_put(&cur->base);
        }
        dma_fence_put(&cur->base);
    }
    /* Release this timer's own refs. */
    drm_gem_object_put(&ctx->base);
    dma_fence_put(&sf->base);
}

static void nv_rs_semsurf_wait_work(struct work_struct *work)
{
    struct nv_rs_semsurf_wait *w = container_of(work, struct nv_rs_semsurf_wait, work);
    struct nv_rs_drm_gem_object *ctx = w->ctx;
    unsigned long flags;

    /* Keep ctx alive across drain_waits even if close() runs concurrently. */
    drm_gem_object_get(&ctx->base);
    spin_lock_irqsave(&ctx->sem_lock, flags);
    w->cb_armed = false;
    w->input_signaled = true;
    spin_unlock_irqrestore(&ctx->sem_lock, flags);

    nv_rs_semsurf_drain_waits(ctx);
    drm_gem_object_put(&ctx->base);
}

static void nv_rs_semsurf_wait_cb(struct dma_fence *fence, struct dma_fence_cb *cb)
{
    struct nv_rs_semsurf_wait *w = container_of(cb, struct nv_rs_semsurf_wait, cb);

    (void)fence;
    queue_work(nv_rs_drm_wq, &w->work);
}

static struct dma_fence *nv_rs_semsurf_create_fence(struct nv_rs_drm_gem_object *ctx,
                                                    u64 wait_value,
                                                    u32 timeout_value_ms)
{
    struct nv_rs_semsurf_fence *sf;
    unsigned long flags, gflags;
    u32 timeout_ms = timeout_value_ms ? timeout_value_ms : NV_RS_SEMSURF_DEFAULT_TIMEOUT_MS;

    if (timeout_ms > NV_RS_SEMSURF_MAX_TIMEOUT_MS)
        timeout_ms = NV_RS_SEMSURF_MAX_TIMEOUT_MS;

    sf = kzalloc(sizeof(*sf), GFP_KERNEL);
    if (!sf)
        return ERR_PTR(-ENOMEM);
    if (!try_module_get(THIS_MODULE)) {
        kfree(sf);
        return ERR_PTR(-ENODEV);
    }
    spin_lock_init(&sf->fence_lock);
    INIT_LIST_HEAD(&sf->link);
    INIT_LIST_HEAD(&sf->done_link);
    INIT_LIST_HEAD(&sf->global_link);
    INIT_DELAYED_WORK(&sf->timeout_work, nv_rs_semsurf_timeout_work);
    sf->ctx = ctx;
    sf->wait_value = wait_value;
    sf->on_ctx_list = false;
#if defined(NV_RS_HAVE_DMA_FENCE_INIT64) || (!defined(NV_RS_KBUILD_PROBED) && LINUX_VERSION_CODE >= KERNEL_VERSION(6, 17, 0))
    dma_fence_init64(&sf->base, &nv_rs_semsurf_fence_ops, &sf->fence_lock,
                     ctx->sem_context, wait_value);
#else
    dma_fence_init(&sf->base, &nv_rs_semsurf_fence_ops, &sf->fence_lock,
                   ctx->sem_context, wait_value);
#endif

    spin_lock_irqsave(&nv_rs_drm_waits_lock, gflags);
    spin_lock_irqsave(&ctx->sem_lock, flags);
    if (ctx->sem_closing) {
        spin_unlock_irqrestore(&ctx->sem_lock, flags);
        spin_unlock_irqrestore(&nv_rs_drm_waits_lock, gflags);
        dma_fence_put(&sf->base);
        return ERR_PTR(-ECANCELED);
    }
    if (ctx->sem_value >= wait_value) {
        dma_fence_signal(&sf->base);
        spin_unlock_irqrestore(&ctx->sem_lock, flags);
        spin_unlock_irqrestore(&nv_rs_drm_waits_lock, gflags);
    } else if (ctx->sem_has_timeout && wait_value <= ctx->sem_timed_out_value) {
        dma_fence_set_error(&sf->base, -ETIMEDOUT);
        dma_fence_signal(&sf->base);
        spin_unlock_irqrestore(&ctx->sem_lock, flags);
        spin_unlock_irqrestore(&nv_rs_drm_waits_lock, gflags);
    } else {
        struct nv_rs_semsurf_fence *iter;
        struct list_head *insert_pos = &ctx->sem_fences;
        unsigned int pending = 0;

        /* Cap pending fences per context and keep sorted by ascending wait_value. */
        list_for_each_entry(iter, &ctx->sem_fences, link) {
            pending++;
            if (insert_pos == &ctx->sem_fences && iter->wait_value > wait_value)
                insert_pos = &iter->link;
        }
        if (pending >= NV_RS_SEMSURF_MAX_PENDING_FENCES) {
            spin_unlock_irqrestore(&ctx->sem_lock, flags);
            spin_unlock_irqrestore(&nv_rs_drm_waits_lock, gflags);
            dma_fence_put(&sf->base);
            return ERR_PTR(-ENOSPC);
        }
        /* List-owned ref + timer-owned refs (ctx + fence). */
        dma_fence_get(&sf->base);
        sf->on_ctx_list = true;
        list_add_tail(&sf->link, insert_pos);
        list_add_tail(&sf->global_link, &nv_rs_drm_all_fences);
        dma_fence_get(&sf->base);
        drm_gem_object_get(&ctx->base);
        /*
         * Queue timeout work while holding the publication locks so a
         * concurrent GEM_CLOSE or unload drain that removes sf cannot race
         * ahead of queue_delayed_work() and miss cancelling the timer.
         */
        queue_delayed_work(nv_rs_drm_wq, &sf->timeout_work, msecs_to_jiffies(timeout_ms));
        spin_unlock_irqrestore(&ctx->sem_lock, flags);
        spin_unlock_irqrestore(&nv_rs_drm_waits_lock, gflags);
    }
    return &sf->base;
}

static void nv_rs_semsurf_cancel_unpublished(struct nv_rs_drm_gem_object *ctx,
                                             struct dma_fence *fence)
{
    struct nv_rs_semsurf_fence *sf = container_of(fence, struct nv_rs_semsurf_fence, base);
    unsigned long flags, gflags;
    bool removed = false;

    spin_lock_irqsave(&nv_rs_drm_waits_lock, gflags);
    spin_lock_irqsave(&ctx->sem_lock, flags);
    if (sf->on_ctx_list) {
        list_del_init(&sf->link);
        list_del_init(&sf->global_link);
        sf->on_ctx_list = false;
        removed = true;
    }
    spin_unlock_irqrestore(&ctx->sem_lock, flags);
    spin_unlock_irqrestore(&nv_rs_drm_waits_lock, gflags);

    if (cancel_delayed_work_sync(&sf->timeout_work)) {
        drm_gem_object_put(&ctx->base);
        dma_fence_put(&sf->base);
    }
    if (removed)
        dma_fence_put(&sf->base);
}

static const struct drm_gem_object_funcs nv_rs_drm_gem_funcs;

static inline struct nv_rs_drm_gem_object *
to_nv_rs_gem(struct drm_gem_object *obj)
{
    return container_of(obj, struct nv_rs_drm_gem_object, base);
}

static u32 nv_rs_gem_object_type_u32(struct drm_gem_object *obj)
{
    if (!obj || obj->funcs != &nv_rs_drm_gem_funcs)
        return NV_RS_GEM_OBJECT_UNKNOWN;
    switch (to_nv_rs_gem(obj)->kind) {
    case NV_RS_GEM_KIND_NVKMS_MEMORY:
        return NV_RS_GEM_OBJECT_NVKMS_MEMORY;
    case NV_RS_GEM_KIND_USER_MEMORY:
        return NV_RS_GEM_OBJECT_USER_MEMORY;
    case NV_RS_GEM_KIND_DMABUF:
        return NV_RS_GEM_OBJECT_DMABUF;
    case NV_RS_GEM_KIND_SEMSURF:
        return NV_RS_GEM_OBJECT_SEMSURF;
    case NV_RS_GEM_KIND_PRIME_FENCE_CTX:
        return NV_RS_GEM_OBJECT_PRIME_FENCE_CTX;
    default:
        return NV_RS_GEM_OBJECT_UNKNOWN;
    }
}

static u32 nv_rs_gem_object_uapi_type_u32(struct drm_gem_object *obj)
{
    u32 t = nv_rs_gem_object_type_u32(obj);

    if (t == NV_RS_GEM_OBJECT_PRIME_FENCE_CTX)
        return NV_RS_GEM_OBJECT_UNKNOWN;
    return t;
}

static void nv_rs_drm_gem_free_object(struct drm_gem_object *obj)
{
    struct nv_rs_drm_gem_object *nv_gem = to_nv_rs_gem(obj);
    struct dma_buf *dmabuf_to_put = NULL;

    if (nv_gem->kind == NV_RS_GEM_KIND_USER_MEMORY && nv_gem->pages) {
        unpin_user_pages(nv_gem->pages, nv_gem->pages_count);
        kvfree(nv_gem->pages);
        nv_gem->pages = NULL;
        if (nv_gem->pinned_mm) {
            atomic64_sub(nv_gem->pages_count, &nv_gem->pinned_mm->pinned_vm);
            mmdrop(nv_gem->pinned_mm);
            nv_gem->pinned_mm = NULL;
        }
        nv_gem->pages_count = 0;
    } else if (nv_gem->kind == NV_RS_GEM_KIND_NVKMS_MEMORY) {
        if (nv_gem->pages) {
            drm_gem_put_pages(&nv_gem->base, nv_gem->pages, true, true);
            nv_gem->pages = NULL;
            nv_gem->pages_count = 0;
        }
        dmabuf_to_put = nv_gem->backing_dmabuf;
        nv_gem->backing_dmabuf = NULL;
    } else if (nv_gem->kind == NV_RS_GEM_KIND_DMABUF && nv_gem->sgt) {
        drm_prime_gem_destroy(&nv_gem->base, nv_gem->sgt);
        nv_gem->sgt = NULL;
    } else if (nv_gem->kind == NV_RS_GEM_KIND_SEMSURF) {
        LIST_HEAD(cancel_fences);
        struct nv_rs_semsurf_fence *sf, *tmp;
        unsigned long flags;

        spin_lock_irqsave(&nv_gem->sem_lock, flags);
        list_for_each_entry_safe(sf, tmp, &nv_gem->sem_fences, link) {
            list_del_init(&sf->link);
            sf->on_ctx_list = false;
            list_add_tail(&sf->done_link, &cancel_fences);
            dma_fence_set_error(&sf->base, -ECANCELED);
            dma_fence_signal(&sf->base);
        }
        spin_unlock_irqrestore(&nv_gem->sem_lock, flags);
        nv_rs_semsurf_finish_fences(&cancel_fences);
    } else if (nv_gem->kind == NV_RS_GEM_KIND_PRIME_FENCE_CTX) {
        LIST_HEAD(done_prime);
        unsigned long flags, gflags;

        spin_lock_irqsave(&nv_rs_drm_waits_lock, gflags);
        spin_lock_irqsave(&nv_gem->prime_lock, flags);
        nv_gem->prime_closing = true;
        nv_rs_prime_force_signal_locked(nv_gem, &done_prime);
        spin_unlock_irqrestore(&nv_gem->prime_lock, flags);
        spin_unlock_irqrestore(&nv_rs_drm_waits_lock, gflags);
        nv_rs_prime_finish_fences(&done_prime);
        dmabuf_to_put = nv_gem->backing_dmabuf;
        nv_gem->backing_dmabuf = NULL;
    }
    mutex_destroy(&nv_gem->pages_lock);
    drm_gem_object_release(&nv_gem->base);
    kfree(nv_gem);
    /* Drop backing dma_buf AFTER drm_gem_object_release() so shared base.resv stays valid. */
    if (dmabuf_to_put)
        dma_buf_put(dmabuf_to_put);
}

static struct sg_table *nv_rs_drm_gem_get_sg_table(struct drm_gem_object *obj)
{
    struct nv_rs_drm_gem_object *nv_gem = to_nv_rs_gem(obj);
    struct sg_table *sgt;

    if (nv_gem->kind == NV_RS_GEM_KIND_USER_MEMORY) {
        if (!nv_gem->pages || nv_gem->pages_count == 0)
            return ERR_PTR(-EINVAL);
        return drm_prime_pages_to_sg(obj->dev, nv_gem->pages, nv_gem->pages_count);
    }
    if (nv_gem->kind == NV_RS_GEM_KIND_NVKMS_MEMORY) {
        if (nv_gem->backing_dmabuf)
            return ERR_PTR(-ENOSYS);
        mutex_lock(&nv_gem->pages_lock);
        if (!nv_gem->pages) {
            struct page **pages = drm_gem_get_pages(obj);
            if (IS_ERR(pages)) {
                mutex_unlock(&nv_gem->pages_lock);
                return ERR_CAST(pages);
            }
            nv_gem->pages = pages;
            nv_gem->pages_count = obj->size >> PAGE_SHIFT;
        }
        sgt = drm_prime_pages_to_sg(obj->dev, nv_gem->pages, nv_gem->pages_count);
        mutex_unlock(&nv_gem->pages_lock);
        return sgt;
    }
    return ERR_PTR(-ENOSYS);
}

static const struct vm_operations_struct nv_rs_drm_gem_vm_ops = {
    .open = drm_gem_vm_open,
    .close = drm_gem_vm_close,
};

static inline void nv_rs_drm_vm_flags_set(struct vm_area_struct *vma, vm_flags_t flags)
{
#if defined(NV_RS_HAVE_VMA_FLAGS_SET_WORD)
    vma_flags_set_word(&vma->flags, flags);
#elif defined(NV_RS_HAVE_VM_FLAGS_SET) || LINUX_VERSION_CODE >= KERNEL_VERSION(6, 3, 0)
    vm_flags_set(vma, flags);
#elif defined(RHEL_RELEASE_CODE) && defined(RHEL_RELEASE_VERSION)
#if RHEL_RELEASE_CODE >= RHEL_RELEASE_VERSION(9, 3)
    vm_flags_set(vma, flags);
#else
    vma->vm_flags |= flags;
#endif
#else
    vma->vm_flags |= flags;
#endif
}

static inline void nv_rs_drm_vm_flags_clear(struct vm_area_struct *vma, vm_flags_t flags)
{
#if defined(NV_RS_HAVE_VMA_FLAGS_SET_WORD)
    vma_flags_clear_word(&vma->flags, flags);
#elif defined(NV_RS_HAVE_VM_FLAGS_SET) || LINUX_VERSION_CODE >= KERNEL_VERSION(6, 3, 0)
    vm_flags_clear(vma, flags);
#elif defined(RHEL_RELEASE_CODE) && defined(RHEL_RELEASE_VERSION)
#if RHEL_RELEASE_CODE >= RHEL_RELEASE_VERSION(9, 3)
    vm_flags_clear(vma, flags);
#else
    vma->vm_flags &= ~flags;
#endif
#else
    vma->vm_flags &= ~flags;
#endif
}

static int nv_rs_drm_mmap_dmabuf(struct drm_gem_object *obj,
                                 struct dma_buf *dmabuf,
                                 struct vm_area_struct *vma)
{
    const struct vm_operations_struct *old_ops = vma->vm_ops;
    void *old_priv = vma->vm_private_data;
    unsigned long old_pgoff = vma->vm_pgoff;
    int ret;

    /*
     * Clear the DRM GEM vm_ops / vm_private_data installed by
     * drm_gem_mmap_obj() before delegating to dma_buf_mmap(). Some exporters
     * (e.g. system_heap_mmap) leave vma->vm_ops untouched, which would
     * otherwise cause drm_gem_vm_close() to double-put obj on munmap after we
     * drop drm_gem_mmap_obj()'s mapping ref on success.
     */
    vma->vm_ops = NULL;
    vma->vm_private_data = NULL;
    vma->vm_pgoff -= drm_vma_node_start(&obj->vma_node);
    ret = dma_buf_mmap(dmabuf, vma, vma->vm_pgoff);
    if (ret == 0) {
        drm_gem_object_put(obj);
    } else {
        vma->vm_ops = old_ops;
        vma->vm_private_data = old_priv;
        vma->vm_pgoff = old_pgoff;
    }
    return ret;
}

static int nv_rs_drm_gem_mmap(struct drm_gem_object *obj, struct vm_area_struct *vma)
{
    struct nv_rs_drm_gem_object *nv_gem = to_nv_rs_gem(obj);
    unsigned long req_len = vma->vm_end - vma->vm_start;

    if (req_len == 0 || req_len > obj->size)
        return -EINVAL;

    if (nv_gem->kind == NV_RS_GEM_KIND_USER_MEMORY) {
        unsigned long npages = req_len >> PAGE_SHIFT;
        unsigned long pgoff = vma->vm_pgoff - drm_vma_node_start(&obj->vma_node);
        unsigned long i;

        if (!nv_gem->pages || pgoff > nv_gem->pages_count ||
            npages > nv_gem->pages_count - pgoff)
            return -EINVAL;
        vma->vm_ops = &nv_rs_drm_gem_vm_ops;
        nv_rs_drm_vm_flags_clear(vma, VM_PFNMAP);
        nv_rs_drm_vm_flags_set(vma, VM_MIXEDMAP | VM_DONTEXPAND | VM_DONTDUMP);
        for (i = 0; i < npages; i++) {
            int ret = vm_insert_page(vma, vma->vm_start + (i << PAGE_SHIFT),
                                     nv_gem->pages[pgoff + i]);
            if (ret)
                return ret;
        }
        return 0;
    }

    if (nv_gem->kind == NV_RS_GEM_KIND_NVKMS_MEMORY && nv_gem->backing_dmabuf)
        return nv_rs_drm_mmap_dmabuf(obj, nv_gem->backing_dmabuf, vma);

    if (nv_gem->kind == NV_RS_GEM_KIND_NVKMS_MEMORY) {
        unsigned long npages = req_len >> PAGE_SHIFT;
        unsigned long pgoff = vma->vm_pgoff - drm_vma_node_start(&obj->vma_node);
        unsigned long i;
        int ret = 0;

        mutex_lock(&nv_gem->pages_lock);
        if (!nv_gem->pages) {
            struct page **pages = drm_gem_get_pages(obj);
            if (IS_ERR(pages)) {
                mutex_unlock(&nv_gem->pages_lock);
                return PTR_ERR(pages);
            }
            nv_gem->pages = pages;
            nv_gem->pages_count = obj->size >> PAGE_SHIFT;
        }
        if (pgoff > nv_gem->pages_count || npages > nv_gem->pages_count - pgoff) {
            mutex_unlock(&nv_gem->pages_lock);
            return -EINVAL;
        }
        vma->vm_ops = &nv_rs_drm_gem_vm_ops;
        nv_rs_drm_vm_flags_clear(vma, VM_PFNMAP);
        nv_rs_drm_vm_flags_set(vma, VM_MIXEDMAP | VM_DONTEXPAND | VM_DONTDUMP);
        for (i = 0; i < npages; i++) {
            ret = vm_insert_page(vma, vma->vm_start + (i << PAGE_SHIFT),
                                 nv_gem->pages[pgoff + i]);
            if (ret)
                break;
        }
        mutex_unlock(&nv_gem->pages_lock);
        return ret;
    }

    if (nv_gem->kind == NV_RS_GEM_KIND_DMABUF) {
        if (!obj->import_attach || !obj->import_attach->dmabuf)
            return -EINVAL;
        return nv_rs_drm_mmap_dmabuf(obj, obj->import_attach->dmabuf, vma);
    }

    return -EOPNOTSUPP;
}

static void nv_rs_drm_gem_close_object(struct drm_gem_object *obj, struct drm_file *file_priv)
{
    struct nv_rs_drm_gem_object *nv_gem = to_nv_rs_gem(obj);
    LIST_HEAD(aborted_waits);
    LIST_HEAD(cancel_fences);
    struct nv_rs_semsurf_wait *w, *tmp;
    struct nv_rs_semsurf_fence *sf, *sftmp;
    unsigned long flags, gflags;

    (void)file_priv;
    if (nv_gem->kind == NV_RS_GEM_KIND_PRIME_FENCE_CTX) {
        LIST_HEAD(done_prime);

        spin_lock_irqsave(&nv_rs_drm_waits_lock, gflags);
        spin_lock_irqsave(&nv_gem->prime_lock, flags);
        nv_gem->prime_closing = true;
        nv_rs_prime_force_signal_locked(nv_gem, &done_prime);
        spin_unlock_irqrestore(&nv_gem->prime_lock, flags);
        spin_unlock_irqrestore(&nv_rs_drm_waits_lock, gflags);
        nv_rs_prime_finish_fences(&done_prime);
        return;
    }
    if (nv_gem->kind != NV_RS_GEM_KIND_SEMSURF)
        return;

    /* Detach pending waits and cancel pending fences when the client closes its context handle. */
    spin_lock_irqsave(&nv_rs_drm_waits_lock, gflags);
    spin_lock_irqsave(&nv_gem->sem_lock, flags);
    nv_gem->sem_closing = true;
    list_for_each_entry_safe(w, tmp, &nv_gem->sem_waits, link) {
        if (!w->cb_armed || dma_fence_remove_callback(w->in_fence, &w->cb)) {
            w->cb_armed = false;
            list_del_init(&w->link);
            list_move_tail(&w->global_link, &aborted_waits);
        }
    }
    list_for_each_entry_safe(sf, sftmp, &nv_gem->sem_fences, link) {
        list_del_init(&sf->link);
        list_del_init(&sf->global_link);
        sf->on_ctx_list = false;
        list_add_tail(&sf->done_link, &cancel_fences);
        dma_fence_set_error(&sf->base, -ECANCELED);
        dma_fence_signal(&sf->base);
    }
    spin_unlock_irqrestore(&nv_gem->sem_lock, flags);
    spin_unlock_irqrestore(&nv_rs_drm_waits_lock, gflags);

    nv_rs_semsurf_finish_fences(&cancel_fences);

    list_for_each_entry_safe(w, tmp, &aborted_waits, global_link) {
        list_del_init(&w->global_link);
        drm_gem_object_put(&w->ctx->base);
        dma_fence_put(w->in_fence);
        kfree(w);
    }
}

static const struct drm_gem_object_funcs nv_rs_drm_gem_funcs = {
    .free = nv_rs_drm_gem_free_object,
    .close = nv_rs_drm_gem_close_object,
    .get_sg_table = nv_rs_drm_gem_get_sg_table,
    .mmap = nv_rs_drm_gem_mmap,
    .vm_ops = &nv_rs_drm_gem_vm_ops,
};

static struct drm_gem_object *
nv_rs_drm_prime_import_sg_table(struct drm_device *dev,
                                struct dma_buf_attachment *attach,
                                struct sg_table *sgt)
{
    struct nv_rs_drm_gem_object *nv_gem;
    size_t size = attach->dmabuf->size;

    if (size == 0 || (size & (PAGE_SIZE - 1)) != 0)
        return ERR_PTR(-EINVAL);
    nv_gem = kzalloc(sizeof(*nv_gem), GFP_KERNEL);
    if (!nv_gem)
        return ERR_PTR(-ENOMEM);
    mutex_init(&nv_gem->pages_lock);
    nv_gem->kind = NV_RS_GEM_KIND_DMABUF;
    nv_gem->sgt = sgt;
    nv_gem->base.funcs = &nv_rs_drm_gem_funcs;
    drm_gem_private_object_init(dev, &nv_gem->base, size);
    return &nv_gem->base;
}

struct drm_nvidia_gem_import_nvkms_memory_params {
    u64 mem_size;
    u64 nvkms_params_ptr;
    u64 nvkms_params_size;
    u32 handle;
    u32 pad;
};

struct drm_nvidia_gem_import_userspace_memory_params {
    u64 size;
    u64 address;
    u32 handle;
};

struct drm_nvidia_prime_fence_context_create_params {
    u32 handle;
    u32 index;
    u64 size;
    u64 import_mem_nvkms_params_ptr;
    u64 import_mem_nvkms_params_size;
    u64 event_nvkms_params_ptr;
    u64 event_nvkms_params_size;
};

struct drm_nvidia_gem_prime_fence_attach_params {
    u32 handle;
    u32 fence_context_handle;
    u32 sem_thresh;
    u32 pad;
};

struct drm_nvidia_crtc_crc32 {
    u32 value;
    u8 supported;
    u8 pad0;
    u16 pad1;
};

struct drm_nvidia_crtc_crc32_v2_out {
    struct drm_nvidia_crtc_crc32 compositor_crc32;
    struct drm_nvidia_crtc_crc32 raster_generator_crc32;
    struct drm_nvidia_crtc_crc32 output_crc32;
};

struct drm_nvidia_get_crtc_crc32_params {
    u32 crtc_id;
    u32 crc32;
};

struct drm_nvidia_get_crtc_crc32_v2_params {
    u32 crtc_id;
    struct drm_nvidia_crtc_crc32_v2_out crc32;
};

struct drm_nvidia_gem_export_nvkms_memory_params {
    u32 handle;
    u32 pad;
    u64 nvkms_params_ptr;
    u64 nvkms_params_size;
};

struct drm_nvidia_gem_alloc_nvkms_memory_params {
    u32 handle;
    u8 block_linear;
    u8 compressible;
    u16 pad0;
    u64 memory_size;
    u32 flags;
    u32 pad1;
};

struct drm_nvidia_gem_export_dmabuf_memory_params {
    u32 handle;
    u32 pad;
    u64 nvkms_params_ptr;
    u64 nvkms_params_size;
};

struct drm_nvidia_gem_identify_object_params {
    u32 handle;
    u32 object_type;
};

struct drm_nvidia_get_dpy_id_for_connector_id_params {
    u32 connector_id;
    u32 dpy_id;
};

struct drm_nvidia_get_connector_id_for_dpy_id_params {
    u32 dpy_id;
    u32 connector_id;
};

struct drm_nvidia_grant_permissions_params {
    s32 fd;
    u32 dpy_id;
    u32 type;
};

struct drm_nvidia_revoke_permissions_params {
    u32 dpy_id;
    u32 type;
};

struct drm_nvidia_semsurf_fence_ctx_create_params {
    u64 index;
    u64 nvkms_params_ptr;
    u64 nvkms_params_size;
    u32 handle;
    u32 pad;
};

struct drm_nvidia_semsurf_fence_create_params {
    u32 fence_context_handle;
    u32 timeout_value_ms;
    u64 wait_value;
    s32 fd;
    u32 pad;
};

struct drm_nvidia_semsurf_fence_wait_params {
    u32 fence_context_handle;
    s32 fd;
    u64 pre_wait_value;
    u64 post_wait_value;
};

struct drm_nvidia_semsurf_fence_attach_params {
    u32 handle;
    u32 fence_context_handle;
    u32 timeout_value_ms;
    u32 shared;
    u64 wait_value;
};

struct drm_nvidia_gem_map_offset_params {
    u32 handle;
    u32 pad;
    u64 offset;
};

struct drm_nvidia_get_dev_info_params {
    u32 gpu_id;
    u32 mig_device;
    u32 primary_index;
    u32 supports_alloc;
    u32 generic_page_kind;
    u32 page_kind_generation;
    u32 sector_layout;
    u32 supports_sync_fd;
    u32 supports_semsurf;
};

struct drm_nvidia_get_client_capability_params {
    u64 capability;
    u64 value;
};

struct drm_nvidia_get_drm_file_unique_id_params {
    u64 id;
};

#define DRM_IOCTL_NVIDIA_GET_CRTC_CRC32 \
    DRM_IOWR(DRM_COMMAND_BASE + DRM_NVIDIA_GET_CRTC_CRC32, \
             struct drm_nvidia_get_crtc_crc32_params)
#define DRM_IOCTL_NVIDIA_GEM_IMPORT_NVKMS_MEMORY \
    DRM_IOWR(DRM_COMMAND_BASE + DRM_NVIDIA_GEM_IMPORT_NVKMS_MEMORY, \
             struct drm_nvidia_gem_import_nvkms_memory_params)
#define DRM_IOCTL_NVIDIA_GEM_IMPORT_USERSPACE_MEMORY \
    DRM_IOWR(DRM_COMMAND_BASE + DRM_NVIDIA_GEM_IMPORT_USERSPACE_MEMORY, \
             struct drm_nvidia_gem_import_userspace_memory_params)
#define DRM_IOCTL_NVIDIA_GET_DEV_INFO \
    DRM_IOWR(DRM_COMMAND_BASE + DRM_NVIDIA_GET_DEV_INFO, \
             struct drm_nvidia_get_dev_info_params)
#define DRM_IOCTL_NVIDIA_FENCE_SUPPORTED \
    DRM_IO(DRM_COMMAND_BASE + DRM_NVIDIA_FENCE_SUPPORTED)
#define DRM_IOCTL_NVIDIA_PRIME_FENCE_CONTEXT_CREATE \
    DRM_IOWR(DRM_COMMAND_BASE + DRM_NVIDIA_PRIME_FENCE_CONTEXT_CREATE, \
             struct drm_nvidia_prime_fence_context_create_params)
#define DRM_IOCTL_NVIDIA_GEM_PRIME_FENCE_ATTACH \
    DRM_IOW(DRM_COMMAND_BASE + DRM_NVIDIA_GEM_PRIME_FENCE_ATTACH, \
            struct drm_nvidia_gem_prime_fence_attach_params)
#define DRM_IOCTL_NVIDIA_GET_CLIENT_CAPABILITY \
    DRM_IOWR(DRM_COMMAND_BASE + DRM_NVIDIA_GET_CLIENT_CAPABILITY, \
             struct drm_nvidia_get_client_capability_params)
#define DRM_IOCTL_NVIDIA_GEM_EXPORT_NVKMS_MEMORY \
    DRM_IOWR(DRM_COMMAND_BASE + DRM_NVIDIA_GEM_EXPORT_NVKMS_MEMORY, \
             struct drm_nvidia_gem_export_nvkms_memory_params)
#define DRM_IOCTL_NVIDIA_GEM_MAP_OFFSET \
    DRM_IOWR(DRM_COMMAND_BASE + DRM_NVIDIA_GEM_MAP_OFFSET, \
             struct drm_nvidia_gem_map_offset_params)
#define DRM_IOCTL_NVIDIA_GEM_ALLOC_NVKMS_MEMORY \
    DRM_IOWR(DRM_COMMAND_BASE + DRM_NVIDIA_GEM_ALLOC_NVKMS_MEMORY, \
             struct drm_nvidia_gem_alloc_nvkms_memory_params)
#define DRM_IOCTL_NVIDIA_GET_CRTC_CRC32_V2 \
    DRM_IOWR(DRM_COMMAND_BASE + DRM_NVIDIA_GET_CRTC_CRC32_V2, \
             struct drm_nvidia_get_crtc_crc32_v2_params)
#define DRM_IOCTL_NVIDIA_GEM_EXPORT_DMABUF_MEMORY \
    DRM_IOWR(DRM_COMMAND_BASE + DRM_NVIDIA_GEM_EXPORT_DMABUF_MEMORY, \
             struct drm_nvidia_gem_export_dmabuf_memory_params)
#define DRM_IOCTL_NVIDIA_GEM_IDENTIFY_OBJECT \
    DRM_IOWR(DRM_COMMAND_BASE + DRM_NVIDIA_GEM_IDENTIFY_OBJECT, \
             struct drm_nvidia_gem_identify_object_params)
#define DRM_IOCTL_NVIDIA_DMABUF_SUPPORTED \
    DRM_IO(DRM_COMMAND_BASE + DRM_NVIDIA_DMABUF_SUPPORTED)
#define DRM_IOCTL_NVIDIA_GET_DPY_ID_FOR_CONNECTOR_ID \
    DRM_IOWR(DRM_COMMAND_BASE + DRM_NVIDIA_GET_DPY_ID_FOR_CONNECTOR_ID, \
             struct drm_nvidia_get_dpy_id_for_connector_id_params)
#define DRM_IOCTL_NVIDIA_GET_CONNECTOR_ID_FOR_DPY_ID \
    DRM_IOWR(DRM_COMMAND_BASE + DRM_NVIDIA_GET_CONNECTOR_ID_FOR_DPY_ID, \
             struct drm_nvidia_get_connector_id_for_dpy_id_params)
#define DRM_IOCTL_NVIDIA_GRANT_PERMISSIONS \
    DRM_IOWR(DRM_COMMAND_BASE + DRM_NVIDIA_GRANT_PERMISSIONS, \
             struct drm_nvidia_grant_permissions_params)
#define DRM_IOCTL_NVIDIA_REVOKE_PERMISSIONS \
    DRM_IOWR(DRM_COMMAND_BASE + DRM_NVIDIA_REVOKE_PERMISSIONS, \
             struct drm_nvidia_revoke_permissions_params)
#define DRM_IOCTL_NVIDIA_SEMSURF_FENCE_CTX_CREATE \
    DRM_IOWR(DRM_COMMAND_BASE + DRM_NVIDIA_SEMSURF_FENCE_CTX_CREATE, \
             struct drm_nvidia_semsurf_fence_ctx_create_params)
#define DRM_IOCTL_NVIDIA_SEMSURF_FENCE_CREATE \
    DRM_IOWR(DRM_COMMAND_BASE + DRM_NVIDIA_SEMSURF_FENCE_CREATE, \
             struct drm_nvidia_semsurf_fence_create_params)
#define DRM_IOCTL_NVIDIA_SEMSURF_FENCE_WAIT \
    DRM_IOW(DRM_COMMAND_BASE + DRM_NVIDIA_SEMSURF_FENCE_WAIT, \
            struct drm_nvidia_semsurf_fence_wait_params)
#define DRM_IOCTL_NVIDIA_SEMSURF_FENCE_ATTACH \
    DRM_IOW(DRM_COMMAND_BASE + DRM_NVIDIA_SEMSURF_FENCE_ATTACH, \
            struct drm_nvidia_semsurf_fence_attach_params)
#define DRM_IOCTL_NVIDIA_GET_DRM_FILE_UNIQUE_ID \
    DRM_IOWR(DRM_COMMAND_BASE + DRM_NVIDIA_GET_DRM_FILE_UNIQUE_ID, \
             struct drm_nvidia_get_drm_file_unique_id_params)

struct nv_rs_drm_slot {
    struct pci_dev *pci_dev;
    struct platform_device *pdev;
    struct drm_device *drm_dev;
    u32 gpu_id;
};

static atomic64_t nv_rs_drm_file_id_gen = ATOMIC64_INIT(1);
static struct nv_rs_drm_slot nv_rs_drm_slots[NV_RS_DRM_MAX_GPUS];
static unsigned int nv_rs_drm_slot_count;

static u32 nv_rs_drm_gpu_id_for_pci(const struct pci_dev *pdev)
{
    /* Match nv_rs_pci_gpu_id() in gpu_owner.c: (domain << 16) | (bus << 8) | slot. */
    return (((u32)pci_domain_nr(pdev->bus) & 0xffffu) << 16) |
           ((u32)pdev->bus->number << 8) |
           (u32)PCI_SLOT(pdev->devfn);
}

static bool nv_rs_drm_is_nvidia_gpu(const struct pci_dev *pdev)
{
    /* Match both VGA (0x0300) and headless/mining 3D controller (0x0302) GPUs,
     * skipping HDA audio (0x0403), USB-C (0x0c03), and non-GPU NVIDIA functions (#172). */
    u32 sub;

    if (!pdev || pdev->vendor != 0x10de || (pdev->class >> 16) != PCI_BASE_CLASS_DISPLAY)
        return false;
    sub = (pdev->class >> 8) & 0xff;
    return sub == 0x00 || sub == 0x02;
}

static int nv_rs_drm_get_dev_info(struct drm_device *dev, void *data,
                                  struct drm_file *file_priv)
{
    struct drm_nvidia_get_dev_info_params *params = data;
    struct nv_rs_drm_slot *slot = dev ? dev->dev_private : NULL;

    (void)file_priv;
    memset(params, 0, sizeof(*params));
    params->gpu_id = slot ? slot->gpu_id : 0;
    params->mig_device = 0;
    params->primary_index = dev && dev->primary ? (u32)dev->primary->index : 0;
    params->supports_alloc = modeset ? 1 : 0;
    params->supports_sync_fd = 1;
    /* Keep supports_semsurf = 0 until live RM semaphore-surface GPU completion mapping is wired. */
    params->supports_semsurf = 0;
    return 0;
}

static int nv_rs_drm_get_client_capability(struct drm_device *dev, void *data,
                                           struct drm_file *file_priv)
{
    struct drm_nvidia_get_client_capability_params *params = data;

    (void)dev;
    (void)file_priv;
    /* Advertise atomic + timeline syncobj capability support. */
    params->value = modeset ? 1 : 0;
    return 0;
}

static int nv_rs_drm_gem_map_offset(struct drm_device *dev, void *data,
                                    struct drm_file *file_priv)
{
    struct drm_nvidia_gem_map_offset_params *params = data;
    struct drm_gem_object *obj;
    int ret;

    (void)dev;
    obj = drm_gem_object_lookup(file_priv, params->handle);
    if (!obj)
        return -ENOENT;
    ret = drm_gem_create_mmap_offset(obj);
    if (!ret)
        params->offset = drm_vma_node_offset_addr(&obj->vma_node);
    drm_gem_object_put(obj);
    return ret;
}

static int nv_rs_drm_fence_supported(struct drm_device *dev, void *data,
                                     struct drm_file *file_priv)
{
    /* Hardware semaphore-threshold PRIME fence callbacks are not wired yet. */
    (void)dev;
    (void)data;
    (void)file_priv;
    return -EOPNOTSUPP;
}

static int nv_rs_drm_dmabuf_supported(struct drm_device *dev, void *data,
                                      struct drm_file *file_priv)
{
    /*
     * Generic PRIME DMA-BUF import (.gem_prime_import_sg_table) is enabled, but
     * NVIDIA's DMABUF_SUPPORTED probe specifically gates NVKMS DMA-BUF export
     * (DRM_IOCTL_NVIDIA_GEM_EXPORT_DMABUF_MEMORY); keep it -EOPNOTSUPP until
     * NVKMS DMA-BUF conversion is wired.
     */
    (void)dev;
    (void)data;
    (void)file_priv;
    return -EOPNOTSUPP;
}

static int nv_rs_drm_get_file_unique_id(struct drm_device *dev, void *data,
                                        struct drm_file *file_priv)
{
    struct drm_nvidia_get_drm_file_unique_id_params *params = data;
    void *cur = READ_ONCE(file_priv->driver_priv);

    (void)dev;
    if (!cur) {
        void *fresh = (void *)(uintptr_t)atomic64_inc_return(&nv_rs_drm_file_id_gen);
        void *prev = cmpxchg(&file_priv->driver_priv, NULL, fresh);

        cur = prev ? prev : fresh;
    }
    params->id = (u64)(uintptr_t)cur;
    return 0;
}

static int nv_rs_drm_gem_identify_object(struct drm_device *dev, void *data,
                                         struct drm_file *file_priv)
{
    struct drm_nvidia_gem_identify_object_params *params = data;
    struct drm_gem_object *obj;

    (void)dev;
    obj = drm_gem_object_lookup(file_priv, params->handle);
    if (!obj)
        return -ENOENT;
    params->object_type = nv_rs_gem_object_uapi_type_u32(obj);
    drm_gem_object_put(obj);
    return 0;
}

static int nv_rs_drm_get_crtc_crc32(struct drm_device *dev, void *data,
                                    struct drm_file *file_priv)
{
    struct drm_nvidia_get_crtc_crc32_params *params = data;

    (void)dev;
    (void)file_priv;
    params->crc32 = 0;
    return -ENOENT;
}

static int nv_rs_drm_get_crtc_crc32_v2(struct drm_device *dev, void *data,
                                       struct drm_file *file_priv)
{
    struct drm_nvidia_get_crtc_crc32_v2_params *params = data;

    (void)dev;
    (void)file_priv;
    memset(&params->crc32, 0, sizeof(params->crc32));
    return -ENOENT;
}

static int nv_rs_drm_get_dpy_id_for_connector_id(struct drm_device *dev, void *data,
                                                 struct drm_file *file_priv)
{
    struct drm_nvidia_get_dpy_id_for_connector_id_params *params = data;

    (void)dev;
    (void)file_priv;
    params->dpy_id = 0;
    return -ENOENT;
}

static int nv_rs_drm_get_connector_id_for_dpy_id(struct drm_device *dev, void *data,
                                                 struct drm_file *file_priv)
{
    struct drm_nvidia_get_connector_id_for_dpy_id_params *params = data;

    (void)dev;
    (void)file_priv;
    params->connector_id = 0;
    return -ENOENT;
}

static int nv_rs_drm_grant_permissions(struct drm_device *dev, void *data,
                                       struct drm_file *file_priv)
{
    struct drm_nvidia_grant_permissions_params *params = data;

    (void)dev;
    (void)file_priv;
    if (params->fd < 0 ||
        (params->type != NV_RS_DRM_PERMISSIONS_TYPE_MODESET &&
         params->type != NV_RS_DRM_PERMISSIONS_TYPE_SUB_OWNER))
        return -EINVAL;
    return -EOPNOTSUPP;
}

static int nv_rs_drm_revoke_permissions(struct drm_device *dev, void *data,
                                        struct drm_file *file_priv)
{
    struct drm_nvidia_revoke_permissions_params *params = data;

    (void)dev;
    (void)file_priv;
    if (params->type != NV_RS_DRM_PERMISSIONS_TYPE_MODESET &&
        params->type != NV_RS_DRM_PERMISSIONS_TYPE_SUB_OWNER)
        return -EINVAL;
    return -EOPNOTSUPP;
}

static int nv_rs_drm_gem_import_userspace_memory(struct drm_device *dev, void *data,
                                                 struct drm_file *file_priv)
{
    struct drm_nvidia_gem_import_userspace_memory_params *p = data;
    struct nv_rs_drm_gem_object *nv_gem;
    struct mm_struct *mm = current->mm;
    struct page **pages;
    u64 pages_count_u64 = 0;
    unsigned long pages_count;
    unsigned long lock_limit;
    s64 new_pinned;
    long pinned;
    int ret;

    if (!mm)
        return -EINVAL;
    ret = nv_rs_drm_validate_gem_import_userspace(p->address, p->size, PAGE_SIZE, &pages_count_u64);
    if (ret)
        return ret;

    pages_count = (unsigned long)pages_count_u64;
    lock_limit = rlimit(RLIMIT_MEMLOCK) >> PAGE_SHIFT;
    new_pinned = atomic64_add_return(pages_count, &mm->pinned_vm);
    if (new_pinned > (s64)lock_limit && !capable(CAP_IPC_LOCK)) {
        atomic64_sub(pages_count, &mm->pinned_vm);
        return -ENOMEM;
    }

    pages = kvcalloc(pages_count, sizeof(*pages), GFP_KERNEL);
    if (!pages) {
        atomic64_sub(pages_count, &mm->pinned_vm);
        return -ENOMEM;
    }

    pinned = pin_user_pages_fast((unsigned long)p->address, pages_count,
                                 FOLL_WRITE | FOLL_LONGTERM, pages);
    if (pinned != (long)pages_count) {
        if (pinned > 0)
            unpin_user_pages(pages, (unsigned long)pinned);
        kvfree(pages);
        atomic64_sub(pages_count, &mm->pinned_vm);
        return pinned < 0 ? (int)pinned : -EFAULT;
    }

    nv_gem = kzalloc(sizeof(*nv_gem), GFP_KERNEL);
    if (!nv_gem) {
        unpin_user_pages(pages, pages_count);
        kvfree(pages);
        atomic64_sub(pages_count, &mm->pinned_vm);
        return -ENOMEM;
    }
    mmgrab(mm);
    mutex_init(&nv_gem->pages_lock);
    nv_gem->kind = NV_RS_GEM_KIND_USER_MEMORY;
    nv_gem->pages = pages;
    nv_gem->pages_count = pages_count;
    nv_gem->pinned_mm = mm;
    nv_gem->base.funcs = &nv_rs_drm_gem_funcs;
    drm_gem_private_object_init(dev, &nv_gem->base, (size_t)p->size);

    ret = drm_gem_handle_create(file_priv, &nv_gem->base, &p->handle);
    drm_gem_object_put(&nv_gem->base);
    return ret;
}

static int nv_rs_drm_gem_alloc_nvkms_memory(struct drm_device *dev, void *data,
                                            struct drm_file *file_priv)
{
    struct drm_nvidia_gem_alloc_nvkms_memory_params *p = data;
    struct nv_rs_drm_gem_object *nv_gem;
    u64 aligned_size = 0;
    int ret;

    ret = nv_rs_drm_validate_gem_alloc_nvkms(modeset ? 1 : 0, p->pad0, p->pad1,
                                             p->memory_size, PAGE_SIZE, &aligned_size);
    if (ret)
        return ret;

    nv_gem = kzalloc(sizeof(*nv_gem), GFP_KERNEL);
    if (!nv_gem)
        return -ENOMEM;

    mutex_init(&nv_gem->pages_lock);
    nv_gem->kind = NV_RS_GEM_KIND_NVKMS_MEMORY;
    nv_gem->block_linear = p->block_linear;
    nv_gem->compressible = 0;
    nv_gem->alloc_flags = p->flags;
    nv_gem->base.funcs = &nv_rs_drm_gem_funcs;

    ret = drm_gem_object_init(dev, &nv_gem->base, (size_t)aligned_size);
    if (ret) {
        mutex_destroy(&nv_gem->pages_lock);
        kfree(nv_gem);
        return ret;
    }

    p->compressible = 0;
    ret = drm_gem_handle_create(file_priv, &nv_gem->base, &p->handle);
    drm_gem_object_put(&nv_gem->base);
    return ret;
}

struct nv_rs_kapi_import_semsurf_params {
    u32 h_client;
    u32 h_semsurf;
    u64 semsurf_size;
};

static int nv_rs_drm_semsurf_fence_ctx_create(struct drm_device *dev, void *data,
                                              struct drm_file *file_priv)
{
    struct drm_nvidia_semsurf_fence_ctx_create_params *p = data;
    struct nv_rs_kapi_import_semsurf_params imp;
    struct nv_rs_drm_gem_object *nv_gem;
    int ret;

    ret = nv_rs_drm_validate_semsurf_fence_ctx_create(modeset ? 1 : 0, p->pad,
                                                      p->nvkms_params_ptr,
                                                      p->nvkms_params_size);
    if (ret)
        return ret;
    if (p->nvkms_params_size != sizeof(imp))
        return -EINVAL;
    if (copy_from_user(&imp, (const void __user *)(uintptr_t)p->nvkms_params_ptr, sizeof(imp)))
        return -EFAULT;
    if (imp.h_client == 0 || imp.h_semsurf == 0 || imp.semsurf_size < 16u ||
        p->index >= imp.semsurf_size / 16u)
        return -EINVAL;

    nv_gem = kzalloc(sizeof(*nv_gem), GFP_KERNEL);
    if (!nv_gem)
        return -ENOMEM;

    mutex_init(&nv_gem->pages_lock);
    spin_lock_init(&nv_gem->sem_lock);
    INIT_LIST_HEAD(&nv_gem->sem_fences);
    INIT_LIST_HEAD(&nv_gem->sem_waits);
    nv_gem->kind = NV_RS_GEM_KIND_SEMSURF;
    nv_gem->sem_context = dma_fence_context_alloc(1);
    nv_gem->sem_index = p->index;
    nv_gem->sem_value = 0;
    nv_gem->sem_rm_client = imp.h_client;
    nv_gem->sem_rm_surface = imp.h_semsurf;
    nv_gem->sem_surface_size = imp.semsurf_size;
    nv_gem->base.funcs = &nv_rs_drm_gem_funcs;
    drm_gem_private_object_init(dev, &nv_gem->base, PAGE_SIZE);

    ret = drm_gem_handle_create(file_priv, &nv_gem->base, &p->handle);
    drm_gem_object_put(&nv_gem->base);
    return ret;
}

static int nv_rs_drm_semsurf_fence_create(struct drm_device *dev, void *data,
                                          struct drm_file *file_priv)
{
    struct drm_nvidia_semsurf_fence_create_params *p = data;
    struct drm_gem_object *ctx_obj;
    struct nv_rs_drm_gem_object *ctx;
    struct dma_fence *fence;
    struct sync_file *sync_file;
    int fd;
    int ret;

    (void)dev;
    ctx_obj = drm_gem_object_lookup(file_priv, p->fence_context_handle);
    ret = nv_rs_drm_validate_semsurf_fence_create(modeset ? 1 : 0, p->pad,
                                                  nv_rs_gem_object_type_u32(ctx_obj));
    if (ret) {
        if (ctx_obj)
            drm_gem_object_put(ctx_obj);
        return ret;
    }
    ctx = to_nv_rs_gem(ctx_obj);

    fence = nv_rs_semsurf_create_fence(ctx, p->wait_value, p->timeout_value_ms);
    if (IS_ERR(fence)) {
        drm_gem_object_put(ctx_obj);
        return PTR_ERR(fence);
    }

    fd = get_unused_fd_flags(O_CLOEXEC);
    if (fd < 0) {
        nv_rs_semsurf_cancel_unpublished(ctx, fence);
        dma_fence_put(fence);
        drm_gem_object_put(ctx_obj);
        return fd;
    }
    sync_file = sync_file_create(fence);
    if (!sync_file) {
        nv_rs_semsurf_cancel_unpublished(ctx, fence);
        dma_fence_put(fence);
        put_unused_fd(fd);
        drm_gem_object_put(ctx_obj);
        return -ENOMEM;
    }
    dma_fence_put(fence);
    drm_gem_object_put(ctx_obj);
    fd_install(fd, sync_file->file);
    p->fd = fd;
    return 0;
}

static int nv_rs_drm_semsurf_fence_wait(struct drm_device *dev, void *data,
                                        struct drm_file *file_priv)
{
    struct drm_nvidia_semsurf_fence_wait_params *p = data;
    struct drm_gem_object *ctx_obj;
    struct nv_rs_drm_gem_object *ctx;
    struct dma_fence *in_fence;
    struct nv_rs_semsurf_wait *w;
    unsigned long flags, gflags;
    int ret;

    (void)dev;
    ctx_obj = drm_gem_object_lookup(file_priv, p->fence_context_handle);
    ret = nv_rs_drm_validate_semsurf_fence_wait(modeset ? 1 : 0, p->fd,
                                                p->pre_wait_value, p->post_wait_value,
                                                nv_rs_gem_object_type_u32(ctx_obj));
    if (ret) {
        if (ctx_obj)
            drm_gem_object_put(ctx_obj);
        return ret;
    }
    ctx = to_nv_rs_gem(ctx_obj);

    in_fence = sync_file_get_fence(p->fd);
    if (!in_fence) {
        drm_gem_object_put(ctx_obj);
        return -EINVAL;
    }

    w = kzalloc(sizeof(*w), GFP_KERNEL);
    if (!w) {
        dma_fence_put(in_fence);
        drm_gem_object_put(ctx_obj);
        return -ENOMEM;
    }
    INIT_WORK(&w->work, nv_rs_semsurf_wait_work);
    INIT_LIST_HEAD(&w->cb.node);
    INIT_LIST_HEAD(&w->link);
    INIT_LIST_HEAD(&w->global_link);
    w->ctx = ctx;
    w->in_fence = in_fence;
    w->pre_wait_value = p->pre_wait_value;
    w->post_wait_value = p->post_wait_value;
    w->input_signaled = false;
    w->cb_armed = true;

    /*
     * Arm the callback and publish w atomically under nv_rs_drm_waits_lock +
     * ctx->sem_lock (lock order: waits_lock -> sem_lock -> in_fence->lock) so
     * close() cannot free w out from under WAIT. Never touch w after unlocking
     * on the armed path.
     */
    spin_lock_irqsave(&nv_rs_drm_waits_lock, gflags);
    spin_lock_irqsave(&ctx->sem_lock, flags);
    if (ctx->sem_closing) {
        spin_unlock_irqrestore(&ctx->sem_lock, flags);
        spin_unlock_irqrestore(&nv_rs_drm_waits_lock, gflags);
        kfree(w);
        dma_fence_put(in_fence);
        drm_gem_object_put(ctx_obj);
        return -ECANCELED;
    }
    {
        unsigned int pending = 0;
        struct nv_rs_semsurf_wait *iter;

        list_for_each_entry(iter, &ctx->sem_waits, link)
            pending++;
        if (pending >= NV_RS_SEMSURF_MAX_PENDING_WAITS) {
            spin_unlock_irqrestore(&ctx->sem_lock, flags);
            spin_unlock_irqrestore(&nv_rs_drm_waits_lock, gflags);
            kfree(w);
            dma_fence_put(in_fence);
            drm_gem_object_put(ctx_obj);
            return -ENOSPC;
        }
    }
    ret = dma_fence_add_callback(in_fence, &w->cb, nv_rs_semsurf_wait_cb);
    if (ret == 0) {
        w->cb_armed = true;
        list_add_tail(&w->link, &ctx->sem_waits);
        list_add_tail(&w->global_link, &nv_rs_drm_all_waits);
        spin_unlock_irqrestore(&ctx->sem_lock, flags);
        spin_unlock_irqrestore(&nv_rs_drm_waits_lock, gflags);
        return 0;
    }
    if (ret == -ENOENT) {
        w->cb_armed = false;
        w->input_signaled = true;
        list_add_tail(&w->link, &ctx->sem_waits);
        list_add_tail(&w->global_link, &nv_rs_drm_all_waits);
        drm_gem_object_get(&ctx->base);
        spin_unlock_irqrestore(&ctx->sem_lock, flags);
        spin_unlock_irqrestore(&nv_rs_drm_waits_lock, gflags);
        nv_rs_semsurf_drain_waits(ctx);
        drm_gem_object_put(&ctx->base);
        return 0;
    }
    spin_unlock_irqrestore(&ctx->sem_lock, flags);
    spin_unlock_irqrestore(&nv_rs_drm_waits_lock, gflags);
    kfree(w);
    dma_fence_put(in_fence);
    drm_gem_object_put(ctx_obj);
    return ret;
}

static int nv_rs_drm_semsurf_fence_attach(struct drm_device *dev, void *data,
                                          struct drm_file *file_priv)
{
    struct drm_nvidia_semsurf_fence_attach_params *p = data;
    struct drm_gem_object *target_obj;
    struct drm_gem_object *ctx_obj;
    struct nv_rs_drm_gem_object *ctx;
    struct dma_fence *fence;
    int ret;

    (void)dev;
    target_obj = drm_gem_object_lookup(file_priv, p->handle);
    ctx_obj = drm_gem_object_lookup(file_priv, p->fence_context_handle);
    ret = nv_rs_drm_validate_semsurf_fence_attach(modeset ? 1 : 0, target_obj != NULL,
                                                  nv_rs_gem_object_type_u32(ctx_obj));
    if (ret)
        goto out;
    ctx = to_nv_rs_gem(ctx_obj);

    fence = nv_rs_semsurf_create_fence(ctx, p->wait_value, p->timeout_value_ms);
    if (IS_ERR(fence)) {
        ret = PTR_ERR(fence);
        goto out;
    }

    ret = nv_rs_drm_resv_attach_fence(target_obj->resv, fence, p->shared != 0);
    if (ret)
        nv_rs_semsurf_cancel_unpublished(ctx, fence);
    dma_fence_put(fence);

out:
    if (ctx_obj)
        drm_gem_object_put(ctx_obj);
    if (target_obj)
        drm_gem_object_put(target_obj);
    return ret;
}

/* Exact 580.178.04 NvKmsKapiPriv* parameter layouts (verified against nvkms-kapi-private.h). */
struct nv_rs_kapi_import_memory_params {
    s32 mem_fd;
    u32 layout;
    u32 log2_gobs_x;
    u32 log2_gobs_y;
    u32 log2_gobs_z;
    u32 pitch_in_blocks;
    u8 generic_memory;
    u8 pad[3];
};

struct nv_rs_kapi_export_memory_params {
    s32 mem_fd;
};

struct nv_rs_kapi_alloc_channel_event_params {
    u32 h_client;
    u32 h_channels[3];
};

#define NV_RS_RM_CHRDEV_MAJOR 195u

static bool nv_rs_file_is_nv_rm_chrdev(struct file *filp)
{
    struct inode *inode;

    if (!filp)
        return false;
    inode = file_inode(filp);
    return inode && S_ISCHR(inode->i_mode) && imajor(inode) == NV_RS_RM_CHRDEV_MAJOR;
}

static int nv_rs_drm_resolve_import_fd(s32 mem_fd, u64 min_size,
                                       struct dma_buf **out_dmabuf)
{
    struct dma_buf *dmabuf;
    struct file *filp;

    *out_dmabuf = NULL;
    if (mem_fd < 0)
        return -EINVAL;

    dmabuf = dma_buf_get(mem_fd);
    if (!IS_ERR(dmabuf)) {
        if (dmabuf->size < min_size) {
            dma_buf_put(dmabuf);
            return -EINVAL;
        }
        *out_dmabuf = dmabuf;
        return 0;
    }

    filp = fget(mem_fd);
    if (!filp)
        return -EINVAL;
    if (nv_rs_file_is_nv_rm_chrdev(filp)) {
        /*
         * RM export-fd memory import requires cross-module
         * NV0000_CTRL_CMD_OS_UNIX_IMPORT_OBJECT_FROM_FD; fail honestly
         * instead of allocating unrelated shmem pages.
         */
        fput(filp);
        return -EOPNOTSUPP;
    }
    fput(filp);
    return -EINVAL;
}

static int nv_rs_drm_gem_import_nvkms_memory(struct drm_device *dev, void *data,
                                             struct drm_file *file_priv)
{
    struct drm_nvidia_gem_import_nvkms_memory_params *p = data;
    struct nv_rs_kapi_import_memory_params imp;
    struct nv_rs_drm_gem_object *nv_gem;
    struct dma_buf *dmabuf = NULL;
    u64 aligned_size = 0;
    int ret;

    ret = nv_rs_drm_validate_gem_import_nvkms(modeset ? 1 : 0, p->mem_size,
                                              p->nvkms_params_ptr, p->nvkms_params_size,
                                              PAGE_SIZE, &aligned_size);
    if (ret)
        return ret;
    if (p->nvkms_params_size != sizeof(imp))
        return -EINVAL;
    if (copy_from_user(&imp, (const void __user *)(uintptr_t)p->nvkms_params_ptr, sizeof(imp)))
        return -EFAULT;
    if (imp.layout > 1u)
        return -EINVAL;

    ret = nv_rs_drm_resolve_import_fd(imp.mem_fd, aligned_size, &dmabuf);
    if (ret)
        return ret;

    nv_gem = kzalloc(sizeof(*nv_gem), GFP_KERNEL);
    if (!nv_gem) {
        dma_buf_put(dmabuf);
        return -ENOMEM;
    }

    mutex_init(&nv_gem->pages_lock);
    nv_gem->kind = NV_RS_GEM_KIND_NVKMS_MEMORY;
    nv_gem->backing_dmabuf = dmabuf;
    nv_gem->block_linear = (imp.layout == 0u) ? 1u : 0u;
    nv_gem->base.funcs = &nv_rs_drm_gem_funcs;
    /* Share the imported dma_buf reservation object so attached fences are visible across importers. */
    nv_gem->base.resv = dmabuf->resv;
    drm_gem_private_object_init(dev, &nv_gem->base, (size_t)aligned_size);

    ret = drm_gem_handle_create(file_priv, &nv_gem->base, &p->handle);
    drm_gem_object_put(&nv_gem->base);
    return ret;
}

static int nv_rs_drm_gem_export_nvkms_memory(struct drm_device *dev, void *data,
                                             struct drm_file *file_priv)
{
    struct drm_nvidia_gem_export_nvkms_memory_params *p = data;
    struct nv_rs_kapi_export_memory_params exp;
    struct drm_gem_object *obj;
    struct file *target_file;
    int ret;

    (void)dev;
    obj = drm_gem_object_lookup(file_priv, p->handle);
    ret = nv_rs_drm_validate_gem_export_nvkms(modeset ? 1 : 0, p->pad,
                                              nv_rs_gem_object_type_u32(obj),
                                              p->nvkms_params_ptr, p->nvkms_params_size);
    if (ret)
        goto out;
    if (p->nvkms_params_size != sizeof(exp)) {
        ret = -EINVAL;
        goto out;
    }
    if (copy_from_user(&exp, (const void __user *)(uintptr_t)p->nvkms_params_ptr, sizeof(exp))) {
        ret = -EFAULT;
        goto out;
    }
    if (exp.mem_fd < 0) {
        ret = -EINVAL;
        goto out;
    }
    target_file = fget(exp.mem_fd);
    if (!target_file) {
        ret = -EINVAL;
        goto out;
    }
    if (!nv_rs_file_is_nv_rm_chrdev(target_file)) {
        fput(target_file);
        ret = -EINVAL;
        goto out;
    }
    fput(target_file);
    /*
     * Cross-module RM NV0000_CTRL_CMD_OS_UNIX_EXPORT_OBJECT_TO_FD is not wired
     * yet; return -EOPNOTSUPP rather than reporting a false-positive export.
     */
    ret = -EOPNOTSUPP;

out:
    if (obj)
        drm_gem_object_put(obj);
    return ret;
}

static int nv_rs_drm_gem_export_dmabuf_memory(struct drm_device *dev, void *data,
                                              struct drm_file *file_priv)
{
    struct drm_nvidia_gem_export_dmabuf_memory_params *p = data;
    struct nv_rs_kapi_export_memory_params exp;
    struct drm_gem_object *obj;
    struct file *target_file;
    int ret;

    (void)dev;
    obj = drm_gem_object_lookup(file_priv, p->handle);
    ret = nv_rs_drm_validate_gem_export_dmabuf(modeset ? 1 : 0, p->pad,
                                               nv_rs_gem_object_type_u32(obj),
                                               p->nvkms_params_ptr, p->nvkms_params_size);
    if (ret)
        goto out;
    if (!to_nv_rs_gem(obj)->sgt) {
        ret = -ENOMEM;
        goto out;
    }
    if (p->nvkms_params_size != sizeof(exp)) {
        ret = -EINVAL;
        goto out;
    }
    if (copy_from_user(&exp, (const void __user *)(uintptr_t)p->nvkms_params_ptr, sizeof(exp))) {
        ret = -EFAULT;
        goto out;
    }
    if (exp.mem_fd < 0) {
        ret = -EINVAL;
        goto out;
    }
    target_file = fget(exp.mem_fd);
    if (!target_file) {
        ret = -EINVAL;
        goto out;
    }
    if (!nv_rs_file_is_nv_rm_chrdev(target_file)) {
        fput(target_file);
        ret = -EINVAL;
        goto out;
    }
    fput(target_file);
    /*
     * Cross-module RM NV0000_CTRL_CMD_OS_UNIX_EXPORT_OBJECT_TO_FD is not wired
     * yet; return -EOPNOTSUPP rather than reporting a false-positive export.
     */
    ret = -EOPNOTSUPP;

out:
    if (obj)
        drm_gem_object_put(obj);
    return ret;
}

static int nv_rs_drm_prime_fence_context_create(struct drm_device *dev, void *data,
                                                struct drm_file *file_priv)
{
    struct drm_nvidia_prime_fence_context_create_params *p = data;
    struct nv_rs_kapi_import_memory_params imp;
    struct nv_rs_kapi_alloc_channel_event_params ev;
    struct nv_rs_drm_gem_object *nv_gem;
    struct dma_buf *dmabuf = NULL;
    int ret;

    ret = nv_rs_drm_validate_prime_fence_ctx_create(modeset ? 1 : 0, p->index, p->size,
                                                    p->import_mem_nvkms_params_ptr,
                                                    p->import_mem_nvkms_params_size,
                                                    p->event_nvkms_params_ptr,
                                                    p->event_nvkms_params_size);
    if (ret)
        return ret;
    if (p->import_mem_nvkms_params_size != sizeof(imp) ||
        p->event_nvkms_params_size != sizeof(ev))
        return -EINVAL;
    if (copy_from_user(&imp, (const void __user *)(uintptr_t)p->import_mem_nvkms_params_ptr,
                       sizeof(imp)) ||
        copy_from_user(&ev, (const void __user *)(uintptr_t)p->event_nvkms_params_ptr,
                       sizeof(ev)))
        return -EFAULT;
    if (imp.layout > 1u || ev.h_client == 0u)
        return -EINVAL;

    ret = nv_rs_drm_resolve_import_fd(imp.mem_fd, p->size, &dmabuf);
    if (ret)
        return ret;

    nv_gem = kzalloc(sizeof(*nv_gem), GFP_KERNEL);
    if (!nv_gem) {
        dma_buf_put(dmabuf);
        return -ENOMEM;
    }

    mutex_init(&nv_gem->pages_lock);
    spin_lock_init(&nv_gem->prime_lock);
    INIT_LIST_HEAD(&nv_gem->prime_fences);
    nv_gem->kind = NV_RS_GEM_KIND_PRIME_FENCE_CTX;
    nv_gem->backing_dmabuf = dmabuf;
    nv_gem->prime_context = dma_fence_context_alloc(1);
    nv_gem->prime_index = p->index;
    nv_gem->prime_last_seqno = 0;
    nv_gem->prime_surface_size = p->size;
    nv_gem->prime_h_client = ev.h_client;
    nv_gem->prime_h_channels[0] = ev.h_channels[0];
    nv_gem->prime_h_channels[1] = ev.h_channels[1];
    nv_gem->prime_h_channels[2] = ev.h_channels[2];
    nv_gem->base.funcs = &nv_rs_drm_gem_funcs;
    drm_gem_private_object_init(dev, &nv_gem->base, 0);

    ret = drm_gem_handle_create(file_priv, &nv_gem->base, &p->handle);
    drm_gem_object_put(&nv_gem->base);
    return ret;
}

static int nv_rs_drm_gem_prime_fence_attach(struct drm_device *dev, void *data,
                                            struct drm_file *file_priv)
{
    struct drm_nvidia_gem_prime_fence_attach_params *p = data;
    struct drm_gem_object *target_obj;
    struct drm_gem_object *ctx_obj;
    struct nv_rs_drm_gem_object *ctx;
    struct nv_rs_prime_fence *pf;
    struct nv_rs_prime_fence *iter;
    LIST_HEAD(wrapped_fences);
    unsigned long flags, gflags;
    unsigned int pending = 0;
    u32 prev_last_seqno;
    int ret;

    (void)dev;
    target_obj = drm_gem_object_lookup(file_priv, p->handle);
    ctx_obj = drm_gem_object_lookup(file_priv, p->fence_context_handle);
    ret = nv_rs_drm_validate_gem_prime_fence_attach(modeset ? 1 : 0, p->pad,
                                                    target_obj != NULL,
                                                    nv_rs_gem_object_type_u32(ctx_obj));
    if (ret)
        goto out;
    ctx = to_nv_rs_gem(ctx_obj);

    pf = kzalloc(sizeof(*pf), GFP_KERNEL);
    if (!pf) {
        ret = -ENOMEM;
        goto out;
    }

    spin_lock_irqsave(&nv_rs_drm_waits_lock, gflags);
    spin_lock_irqsave(&ctx->prime_lock, flags);
    if (ctx->prime_closing) {
        spin_unlock_irqrestore(&ctx->prime_lock, flags);
        spin_unlock_irqrestore(&nv_rs_drm_waits_lock, gflags);
        kfree(pf);
        ret = -ECANCELED;
        goto out;
    }
    prev_last_seqno = ctx->prime_last_seqno;
    /* Match stock nvidia-drm-fence.c:366: force-signal pending fences on seqno wraparound. */
    if (p->sem_thresh < ctx->prime_last_seqno)
        nv_rs_prime_force_signal_locked(ctx, &wrapped_fences);

    list_for_each_entry(iter, &ctx->prime_fences, link)
        pending++;
    if (pending >= NV_RS_SEMSURF_MAX_PENDING_FENCES) {
        spin_unlock_irqrestore(&ctx->prime_lock, flags);
        spin_unlock_irqrestore(&nv_rs_drm_waits_lock, gflags);
        nv_rs_prime_finish_fences(&wrapped_fences);
        kfree(pf);
        ret = -ENOSPC;
        goto out;
    }

    if (!try_module_get(THIS_MODULE)) {
        spin_unlock_irqrestore(&ctx->prime_lock, flags);
        spin_unlock_irqrestore(&nv_rs_drm_waits_lock, gflags);
        nv_rs_prime_finish_fences(&wrapped_fences);
        kfree(pf);
        ret = -ENODEV;
        goto out;
    }

    spin_lock_init(&pf->fence_lock);
    INIT_LIST_HEAD(&pf->link);
    INIT_LIST_HEAD(&pf->global_link);
    INIT_DELAYED_WORK(&pf->timeout_work, nv_rs_prime_fence_timeout_work);
    pf->ctx = ctx;
    pf->on_ctx_list = true;
    dma_fence_init(&pf->base, &nv_rs_prime_fence_ops, &pf->fence_lock,
                   ctx->prime_context, p->sem_thresh);
    /* List-owned ref + timer-owned refs (ctx + fence). */
    dma_fence_get(&pf->base);
    list_add_tail(&pf->link, &ctx->prime_fences);
    list_add_tail(&pf->global_link, &nv_rs_drm_all_prime_fences);
    ctx->prime_last_seqno = p->sem_thresh;
    dma_fence_get(&pf->base);
    drm_gem_object_get(&ctx->base);
    /*
     * Queue bounded timeout work while holding the publication locks so a
     * concurrent close/unload cannot miss cancelling the timer and so attached
     * PRIME fences never hang dma_resv waiters indefinitely.
     */
    queue_delayed_work(nv_rs_drm_wq, &pf->timeout_work,
                       msecs_to_jiffies(NV_RS_SEMSURF_DEFAULT_TIMEOUT_MS));
    spin_unlock_irqrestore(&ctx->prime_lock, flags);
    spin_unlock_irqrestore(&nv_rs_drm_waits_lock, gflags);

    nv_rs_prime_finish_fences(&wrapped_fences);

    /* Match stock nvidia-drm-fence.c:588: attach as shared/read fence to target dma_resv. */
    ret = nv_rs_drm_resv_attach_fence(target_obj->resv, &pf->base, true);
    if (ret) {
        bool removed = false;

        spin_lock_irqsave(&nv_rs_drm_waits_lock, gflags);
        spin_lock_irqsave(&ctx->prime_lock, flags);
        if (pf->on_ctx_list) {
            list_del_init(&pf->link);
            list_del_init(&pf->global_link);
            pf->on_ctx_list = false;
            removed = true;
            if (ctx->prime_last_seqno == p->sem_thresh) {
                if (list_empty(&ctx->prime_fences)) {
                    ctx->prime_last_seqno = prev_last_seqno;
                } else {
                    struct nv_rs_prime_fence *last =
                        list_last_entry(&ctx->prime_fences, struct nv_rs_prime_fence, link);
                    ctx->prime_last_seqno = (u32)last->base.seqno;
                }
            }
        }
        spin_unlock_irqrestore(&ctx->prime_lock, flags);
        spin_unlock_irqrestore(&nv_rs_drm_waits_lock, gflags);
        if (cancel_delayed_work_sync(&pf->timeout_work)) {
            drm_gem_object_put(&ctx->base);
            dma_fence_put(&pf->base);
        }
        if (removed)
            dma_fence_put(&pf->base);
    }
    dma_fence_put(&pf->base);

out:
    if (ctx_obj)
        drm_gem_object_put(ctx_obj);
    if (target_obj)
        drm_gem_object_put(target_obj);
    return ret;
}

static const struct drm_ioctl_desc nv_rs_drm_ioctls[] = {
    DRM_IOCTL_DEF_DRV(NVIDIA_GET_CRTC_CRC32, nv_rs_drm_get_crtc_crc32,
                      DRM_RENDER_ALLOW),
    DRM_IOCTL_DEF_DRV(NVIDIA_GEM_IMPORT_NVKMS_MEMORY, nv_rs_drm_gem_import_nvkms_memory,
                      DRM_RENDER_ALLOW),
    DRM_IOCTL_DEF_DRV(NVIDIA_GEM_IMPORT_USERSPACE_MEMORY, nv_rs_drm_gem_import_userspace_memory,
                      DRM_RENDER_ALLOW),
    DRM_IOCTL_DEF_DRV(NVIDIA_GET_DEV_INFO, nv_rs_drm_get_dev_info,
                      DRM_RENDER_ALLOW),
    DRM_IOCTL_DEF_DRV(NVIDIA_FENCE_SUPPORTED, nv_rs_drm_fence_supported,
                      DRM_RENDER_ALLOW),
    DRM_IOCTL_DEF_DRV(NVIDIA_PRIME_FENCE_CONTEXT_CREATE, nv_rs_drm_prime_fence_context_create,
                      DRM_RENDER_ALLOW),
    DRM_IOCTL_DEF_DRV(NVIDIA_GEM_PRIME_FENCE_ATTACH, nv_rs_drm_gem_prime_fence_attach,
                      DRM_RENDER_ALLOW),
    DRM_IOCTL_DEF_DRV(NVIDIA_GET_CLIENT_CAPABILITY, nv_rs_drm_get_client_capability,
                      DRM_RENDER_ALLOW),
    DRM_IOCTL_DEF_DRV(NVIDIA_GEM_EXPORT_NVKMS_MEMORY, nv_rs_drm_gem_export_nvkms_memory,
                      DRM_RENDER_ALLOW),
    DRM_IOCTL_DEF_DRV(NVIDIA_GEM_MAP_OFFSET, nv_rs_drm_gem_map_offset,
                      DRM_RENDER_ALLOW),
    DRM_IOCTL_DEF_DRV(NVIDIA_GEM_ALLOC_NVKMS_MEMORY, nv_rs_drm_gem_alloc_nvkms_memory,
                      DRM_RENDER_ALLOW),
    DRM_IOCTL_DEF_DRV(NVIDIA_GET_CRTC_CRC32_V2, nv_rs_drm_get_crtc_crc32_v2,
                      DRM_RENDER_ALLOW),
    DRM_IOCTL_DEF_DRV(NVIDIA_GEM_EXPORT_DMABUF_MEMORY, nv_rs_drm_gem_export_dmabuf_memory,
                      DRM_RENDER_ALLOW),
    DRM_IOCTL_DEF_DRV(NVIDIA_GEM_IDENTIFY_OBJECT, nv_rs_drm_gem_identify_object,
                      DRM_RENDER_ALLOW),
    DRM_IOCTL_DEF_DRV(NVIDIA_DMABUF_SUPPORTED, nv_rs_drm_dmabuf_supported,
                      DRM_RENDER_ALLOW),
    DRM_IOCTL_DEF_DRV(NVIDIA_GET_DPY_ID_FOR_CONNECTOR_ID, nv_rs_drm_get_dpy_id_for_connector_id,
                      DRM_RENDER_ALLOW),
    DRM_IOCTL_DEF_DRV(NVIDIA_GET_CONNECTOR_ID_FOR_DPY_ID, nv_rs_drm_get_connector_id_for_dpy_id,
                      DRM_RENDER_ALLOW),
    DRM_IOCTL_DEF_DRV(NVIDIA_GRANT_PERMISSIONS, nv_rs_drm_grant_permissions,
                      DRM_MASTER),
    DRM_IOCTL_DEF_DRV(NVIDIA_REVOKE_PERMISSIONS, nv_rs_drm_revoke_permissions,
                      DRM_MASTER),
    DRM_IOCTL_DEF_DRV(NVIDIA_SEMSURF_FENCE_CTX_CREATE, nv_rs_drm_semsurf_fence_ctx_create,
                      DRM_RENDER_ALLOW),
    DRM_IOCTL_DEF_DRV(NVIDIA_SEMSURF_FENCE_CREATE, nv_rs_drm_semsurf_fence_create,
                      DRM_RENDER_ALLOW),
    DRM_IOCTL_DEF_DRV(NVIDIA_SEMSURF_FENCE_WAIT, nv_rs_drm_semsurf_fence_wait,
                      DRM_RENDER_ALLOW),
    DRM_IOCTL_DEF_DRV(NVIDIA_SEMSURF_FENCE_ATTACH, nv_rs_drm_semsurf_fence_attach,
                      DRM_RENDER_ALLOW),
    DRM_IOCTL_DEF_DRV(NVIDIA_GET_DRM_FILE_UNIQUE_ID, nv_rs_drm_get_file_unique_id,
                      DRM_RENDER_ALLOW),
};

DEFINE_DRM_GEM_FOPS(nv_rs_drm_fops);

static struct drm_driver nv_rs_drm_driver = {
    .driver_features = DRIVER_GEM | DRIVER_RENDER | DRIVER_SYNCOBJ | DRIVER_SYNCOBJ_TIMELINE,
    .fops = &nv_rs_drm_fops,
    .ioctls = nv_rs_drm_ioctls,
    .num_ioctls = ARRAY_SIZE(nv_rs_drm_ioctls),
    .prime_handle_to_fd = drm_gem_prime_handle_to_fd,
    .prime_fd_to_handle = drm_gem_prime_fd_to_handle,
    .gem_prime_import_sg_table = nv_rs_drm_prime_import_sg_table,
    .name = "nvidia-drm",
    .desc = "nvdriver clean-room Rust DRM GEM/PRIME/Syncobj/KMS driver",
#if defined(NV_RS_HAVE_DRM_DRIVER_DATE) || (!defined(NV_RS_KBUILD_PROBED) && LINUX_VERSION_CODE < KERNEL_VERSION(6, 14, 0))
    .date = "20261201",
#endif
    .major = 1,
    .minor = 0,
    .patchlevel = 0,
};

static void nv_rs_drm_cleanup_slot(struct nv_rs_drm_slot *slot)
{
    if (slot->drm_dev) {
        drm_dev_unregister(slot->drm_dev);
        if (modeset)
            drm_mode_config_cleanup(slot->drm_dev);
        drm_dev_put(slot->drm_dev);
        slot->drm_dev = NULL;
    }
    if (slot->pdev) {
        platform_device_unregister(slot->pdev);
        slot->pdev = NULL;
    }
    if (slot->pci_dev) {
        pci_dev_put(slot->pci_dev);
        slot->pci_dev = NULL;
    }
    slot->gpu_id = 0;
}

static int nv_rs_drm_register_slot(struct nv_rs_drm_slot *slot, struct device *parent_dev)
{
    struct drm_device *ddev;
    int ret;

    ddev = drm_dev_alloc(&nv_rs_drm_driver, parent_dev);
    if (IS_ERR(ddev))
        return PTR_ERR(ddev);
    ddev->dev_private = slot;
    if (modeset)
        drm_mode_config_init(ddev);
    ret = drm_dev_register(ddev, 0);
    if (ret) {
        if (modeset)
            drm_mode_config_cleanup(ddev);
        drm_dev_put(ddev);
        return ret;
    }
    slot->drm_dev = ddev;
    return 0;
}

static int __init nv_rs_drm_init(void)
{
    struct pci_dev *pdev = NULL;
    unsigned int found_gpus = 0;
    int last_err = 0;
    int ret;

    if (modeset)
        nv_rs_drm_driver.driver_features |= DRIVER_MODESET | DRIVER_ATOMIC;

    nv_rs_drm_wq = alloc_workqueue("nv_rs_drm_sem", WQ_UNBOUND, 0);
    if (!nv_rs_drm_wq)
        return -ENOMEM;

    /* Register a DRM GEM/PRIME render node (/dev/dri/renderD*) for every real
     * NVIDIA VGA or 3D-controller (including headless/mining P10x & CMP cards, #172). */
    while ((pdev = pci_get_device(PCI_VENDOR_ID_NVIDIA, PCI_ANY_ID, pdev)) != NULL) {
        struct nv_rs_drm_slot *slot;

        if (!nv_rs_drm_is_nvidia_gpu(pdev))
            continue;
        found_gpus++;
        if (nv_rs_drm_slot_count >= NV_RS_DRM_MAX_GPUS) {
            pci_dev_put(pdev);
            break;
        }
        slot = &nv_rs_drm_slots[nv_rs_drm_slot_count];
        slot->pci_dev = pci_dev_get(pdev);
        slot->gpu_id = nv_rs_drm_gpu_id_for_pci(pdev);
        ret = nv_rs_drm_register_slot(slot, &pdev->dev);
        if (ret) {
            last_err = ret;
            dev_warn(&pdev->dev,
                     "nvidia_rs_drm: failed to register DRM render node for gpu_id=0x%x: %d\n",
                     slot->gpu_id, ret);
            pci_dev_put(slot->pci_dev);
            slot->pci_dev = NULL;
            slot->gpu_id = 0;
            continue;
        }
        nv_rs_drm_slot_count++;
        dev_info(&pdev->dev,
                 "nvidia_rs_drm: registered DRM GEM/PRIME/Syncobj/KMS render node (modeset=%u fbdev=%u gpu_id=0x%x)\n",
                 modeset ? 1u : 0u, fbdev ? 1u : 0u, slot->gpu_id);
    }

    if (nv_rs_drm_slot_count == 0) {
        struct nv_rs_drm_slot *slot = &nv_rs_drm_slots[0];

        if (found_gpus > 0) {
            destroy_workqueue(nv_rs_drm_wq);
            nv_rs_drm_wq = NULL;
            return last_err ? last_err : -ENODEV;
        }

        slot->pdev = platform_device_register_simple("nvidia-rs-drm", -1, NULL, 0);
        if (IS_ERR(slot->pdev)) {
            ret = PTR_ERR(slot->pdev);
            slot->pdev = NULL;
            destroy_workqueue(nv_rs_drm_wq);
            nv_rs_drm_wq = NULL;
            return ret;
        }
        slot->gpu_id = 0;
        ret = nv_rs_drm_register_slot(slot, &slot->pdev->dev);
        if (ret) {
            platform_device_unregister(slot->pdev);
            slot->pdev = NULL;
            destroy_workqueue(nv_rs_drm_wq);
            nv_rs_drm_wq = NULL;
            return ret;
        }
        nv_rs_drm_slot_count = 1;
        pr_info("nvidia_rs_drm: registered fallback platform DRM GEM/PRIME/Syncobj/KMS node (modeset=%u fbdev=%u)\n",
                modeset ? 1u : 0u, fbdev ? 1u : 0u);
    }
    return 0;
}

static void __exit nv_rs_drm_exit(void)
{
    unsigned int i;

    /*
     * Tear down all pending semsurf waits, fence timers, and the workqueue
     * BEFORE releasing DRM devices so every GEM context reference drops while
     * its drm_device is still alive.
     */
    {
        LIST_HEAD(aborted_waits);
        struct nv_rs_semsurf_wait *w, *tmp;
        unsigned long gflags;

        /* Step 1: Under nv_rs_drm_waits_lock, remove armed callbacks so no worker can run for them. */
        spin_lock_irqsave(&nv_rs_drm_waits_lock, gflags);
        list_for_each_entry_safe(w, tmp, &nv_rs_drm_all_waits, global_link) {
            if (dma_fence_remove_callback(w->in_fence, &w->cb)) {
                unsigned long flags;

                spin_lock_irqsave(&w->ctx->sem_lock, flags);
                w->cb_armed = false;
                list_del_init(&w->link);
                spin_unlock_irqrestore(&w->ctx->sem_lock, flags);
                list_move_tail(&w->global_link, &aborted_waits);
            }
        }
        spin_unlock_irqrestore(&nv_rs_drm_waits_lock, gflags);

        list_for_each_entry_safe(w, tmp, &aborted_waits, global_link) {
            list_del_init(&w->global_link);
            drm_gem_object_put(&w->ctx->base);
            dma_fence_put(w->in_fence);
            kfree(w);
        }

        /* Step 2: Flush all in-flight wait workers before draining remaining blocked waits. */
        if (nv_rs_drm_wq)
            flush_workqueue(nv_rs_drm_wq);

        spin_lock_irqsave(&nv_rs_drm_waits_lock, gflags);
        list_splice_init(&nv_rs_drm_all_waits, &aborted_waits);
        spin_unlock_irqrestore(&nv_rs_drm_waits_lock, gflags);

        list_for_each_entry_safe(w, tmp, &aborted_waits, global_link) {
            unsigned long flags;

            spin_lock_irqsave(&w->ctx->sem_lock, flags);
            list_del_init(&w->link);
            spin_unlock_irqrestore(&w->ctx->sem_lock, flags);
            list_del_init(&w->global_link);
            drm_gem_object_put(&w->ctx->base);
            dma_fence_put(w->in_fence);
            kfree(w);
        }
    }
    /* Step 3: Cancel and synchronously disarm all remaining semsurf fence timeout timers. */
    {
        LIST_HEAD(aborted_fences);
        struct nv_rs_semsurf_fence *sf, *sftmp;
        unsigned long gflags;

        spin_lock_irqsave(&nv_rs_drm_waits_lock, gflags);
        list_for_each_entry_safe(sf, sftmp, &nv_rs_drm_all_fences, global_link) {
            unsigned long flags;

            spin_lock_irqsave(&sf->ctx->sem_lock, flags);
            if (sf->on_ctx_list) {
                list_del_init(&sf->link);
                sf->on_ctx_list = false;
                dma_fence_set_error(&sf->base, -ECANCELED);
                dma_fence_signal(&sf->base);
                list_move_tail(&sf->global_link, &aborted_fences);
            } else {
                list_del_init(&sf->global_link);
            }
            spin_unlock_irqrestore(&sf->ctx->sem_lock, flags);
        }
        spin_unlock_irqrestore(&nv_rs_drm_waits_lock, gflags);

        list_for_each_entry_safe(sf, sftmp, &aborted_fences, global_link) {
            list_del_init(&sf->global_link);
            if (cancel_delayed_work_sync(&sf->timeout_work)) {
                drm_gem_object_put(&sf->ctx->base);
                dma_fence_put(&sf->base);
            }
            dma_fence_put(&sf->base);
        }
    }
    /* Step 4: Force-signal and release any remaining PRIME fences before RCU barrier / DRM teardown. */
    {
        LIST_HEAD(aborted_prime);
        struct nv_rs_prime_fence *pf, *pftmp;
        unsigned long gflags;

        spin_lock_irqsave(&nv_rs_drm_waits_lock, gflags);
        list_for_each_entry_safe(pf, pftmp, &nv_rs_drm_all_prime_fences, global_link) {
            unsigned long flags;

            spin_lock_irqsave(&pf->ctx->prime_lock, flags);
            if (pf->on_ctx_list) {
                list_del_init(&pf->link);
                pf->on_ctx_list = false;
                dma_fence_set_error(&pf->base, -ECANCELED);
                dma_fence_signal(&pf->base);
                list_move_tail(&pf->global_link, &aborted_prime);
            } else {
                list_del_init(&pf->global_link);
            }
            spin_unlock_irqrestore(&pf->ctx->prime_lock, flags);
        }
        spin_unlock_irqrestore(&nv_rs_drm_waits_lock, gflags);
        nv_rs_prime_finish_fences(&aborted_prime);
    }
    if (nv_rs_drm_wq) {
        destroy_workqueue(nv_rs_drm_wq);
        nv_rs_drm_wq = NULL;
    }
    rcu_barrier();

    for (i = 0; i < nv_rs_drm_slot_count; i++)
        nv_rs_drm_cleanup_slot(&nv_rs_drm_slots[i]);
    nv_rs_drm_slot_count = 0;
    pr_info("nvidia_rs_drm: unloaded\n");
}

module_init(nv_rs_drm_init);
module_exit(nv_rs_drm_exit);
MODULE_LICENSE("Dual MIT/GPL");
MODULE_DESCRIPTION("nvdriver DRM GEM/PRIME/Syncobj/KMS module");
#if defined(NV_RS_HAVE_MODULE_IMPORT_NS_STR) || LINUX_VERSION_CODE >= KERNEL_VERSION(6, 13, 0)
MODULE_IMPORT_NS("DMA_BUF");
#elif LINUX_VERSION_CODE >= KERNEL_VERSION(5, 16, 0) || defined(RHEL_RELEASE_CODE)
MODULE_IMPORT_NS(DMA_BUF);
#endif
