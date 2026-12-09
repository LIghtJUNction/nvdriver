// LD_PRELOAD shim: records every ioctl a userspace process sends to /dev/nvidia* as JSON lines.
// It only reads the caller's memory (before and after the real ioctl); it changes nothing.
//
//   gcc -shared -fPIC -O1 -pthread -o nv_ioctl_capture.so nv_ioctl_capture.c -ldl
//   NV_CAPTURE_OUT=/path/capture.jsonl LD_PRELOAD=./nv_ioctl_capture.so <workload>
//
// Per record: seq, tid, dev, request, nr, rc, errno, "in" (top-level struct before), "out" (after),
// and for RM_CONTROL (0x2a) / RM_ALLOC (0x2b) the nested parameter buffer "pin"/"pout".
// Nested pointers inside a parameter buffer are not followed. Known UVM requests
// record their ABI-sized block and rm_status. NV_CAPTURE_UVM_ABI=580 selects the
// 580 layouts for the two CUDA teardown calls that differ from the 620 default.
#define _GNU_SOURCE
#include <dlfcn.h>
#include <errno.h>
#include <pthread.h>
#include <stdarg.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/syscall.h>
#include <sys/uio.h>
#include <time.h>
#include <unistd.h>

static FILE *out;
static pthread_mutex_t lock = PTHREAD_MUTEX_INITIALIZER;
static pthread_once_t resolve_once = PTHREAD_ONCE_INIT;
static pthread_once_t capture_once = PTHREAD_ONCE_INIT;
static unsigned long seq;
static int (*real_ioctl)(int, unsigned long, ...);
static int uvm_580;

enum { RM_TOP_MAX = 1024, UVM_TOP_MAX = 0x2430 };
enum { RM_ALLOC_EVENT_PARAMS = 24 }; /* NV0005_ALLOC_PARAMETERS */

struct uvm_layout {
    unsigned long request;
    size_t size;
    size_t status;
};

/* 620.73.04 uvm_ioctl.h / uvm_linux_ioctl.h, limited to the CUDA replay. */
static const struct uvm_layout uvm_layouts[] = {
    {0x30000001, 16, 8},   /* UVM_INITIALIZE */
    {0x19, 32, 28},        /* UVM_REGISTER_GPU_VASPACE */
    {0x1a, 20, 16},        /* UVM_UNREGISTER_GPU_VASPACE */
    {0x1b, 56, 48},        /* UVM_REGISTER_CHANNEL */
    {0x1c, 12, 8},         /* UVM_UNREGISTER_CHANNEL */
    {0x21, 9264, 9260},    /* UVM_MAP_EXTERNAL_ALLOCATION */
    {0x22, 16, 8},         /* UVM_FREE */
    {0x25, 40, 36},        /* UVM_REGISTER_GPU */
    {0x27, 8, 4},          /* UVM_PAGEABLE_MEM_ACCESS */
    {0x41, 40, 32},        /* UVM_MAP_DYNAMIC_PARALLELISM_REGION */
    {0x44, 9248, 9240},    /* UVM_ALLOC_SEMAPHORE_POOL */
    {0x46, 24, 20},        /* UVM_PAGEABLE_MEM_ACCESS_ON_GPU */
    {0x48, 24, 16},        /* UVM_VALIDATE_VA_RANGE */
    {0x49, 24, 16},        /* UVM_CREATE_EXTERNAL_RANGE */
    {0x4b, 8, 4},          /* UVM_MM_INITIALIZE */
};

static struct uvm_layout uvm_layout_for(unsigned long request)
{
    /* R580 UVM_CREATE_RANGE_GROUP and UVM_DESTROY_RANGE_GROUP. */
    if (uvm_580 && (request == 0x17 || request == 0x18))
        return (struct uvm_layout){request, 16, 8};
    if (uvm_580 && request == 0x1c)
        return (struct uvm_layout){request, 28, 24};
    if (uvm_580 && request == 0x22)
        return (struct uvm_layout){request, 24, 16};
    for (size_t i = 0; i < sizeof uvm_layouts / sizeof *uvm_layouts; i++) {
        if (uvm_layouts[i].request == request)
            return uvm_layouts[i];
    }
    return (struct uvm_layout){0};
}

static void resolve_ioctl(void)
{
    real_ioctl = dlsym(RTLD_NEXT, "ioctl");
}

static void open_capture(void)
{
    const char *path = getenv("NV_CAPTURE_OUT");
    const char *abi = getenv("NV_CAPTURE_UVM_ABI");
    uvm_580 = abi && strcmp(abi, "580") == 0;
    out = fopen(path ? path : "/dev/stderr", "a");
    if (out)
        setvbuf(out, NULL, _IOFBF, 1 << 16);
}

static size_t safe_read(const void *p, void *dst, size_t n) {
    size_t done = 0;
    if (!p) return 0;
    while (done < n) {
        size_t step = 4096 - (((uintptr_t)p + done) & 4095);
        if (step > n - done) step = n - done;
        struct iovec l = {(char *)dst + done, step}, r = {(char *)p + done, step};
        if (process_vm_readv(getpid(), &l, 1, &r, 1, 0) != (ssize_t)step) break;
        done += step;
    }
    return done;
}

static void hex(const unsigned char *b, size_t n) {
    for (size_t i = 0; i < n; i++) fprintf(out, "%02x", b[i]);
}

static void json_str(const char *s) {
    for (const unsigned char *p = (const unsigned char *)s; *p; p++) {
        if (*p == '"' || *p == '\\') {
            fputc('\\', out);
            fputc(*p, out);
        } else if (*p < 0x20) {
            fprintf(out, "\\u%04x", *p);
        } else {
            fputc(*p, out);
        }
    }
}

int ioctl(int fd, unsigned long req, ...) {
    int saved_errno = errno;
    va_list ap;
    va_start(ap, req);
    void *arg = va_arg(ap, void *);
    va_end(ap);

    pthread_once(&resolve_once, resolve_ioctl);
    if (!real_ioctl) {
        errno = ENOSYS;
        return -1;
    }

    char link[64], dev[128];
    int nv = 0;
    if (fd >= 0) {
        snprintf(link, sizeof link, "/proc/self/fd/%d", fd);
        ssize_t dn = readlink(link, dev, sizeof dev - 1);
        if (dn > 0) {
            dev[dn] = 0;
            nv = strncmp(dev, "/dev/nvidia", 11) == 0;
            if (!nv && getenv("NV_CAPTURE_DRM") && strncmp(dev, "/dev/dri/", 9) == 0)
                nv = 1;
        }
    }
    if (!nv) {
        errno = saved_errno;
        return real_ioctl(fd, req, arg);
    }

    pthread_once(&capture_once, open_capture);
    unsigned type = (req >> 8) & 0xff, nr = req & 0xff;
    size_t size = (req >> 16) & 0x3fff;
    int is_rm = type == 'F';
    int is_drm = type == 'd';
    int is_nvkms = type == 'm';
    int is_uvm = strcmp(dev, "/dev/nvidia-uvm") == 0 ||
                 strcmp(dev, "/dev/nvidia-rs-uvm") == 0;
    struct uvm_layout uvm = is_uvm ? uvm_layout_for(req) : (struct uvm_layout){0};
    size_t cap = is_uvm ? uvm.size : (is_rm || is_drm || is_nvkms ? size : 512);
    if (!is_uvm && cap > RM_TOP_MAX)
        cap = RM_TOP_MAX;

    static __thread unsigned char top_in[UVM_TOP_MAX], top_out[UVM_TOP_MAX], pin[1 << 16], pout[1 << 16];
    size_t top_in_n = 0, plen = 0;
    uint64_t pptr = 0;
    if (out) {
        top_in_n = safe_read(arg, top_in, cap);
        if (is_rm && (nr == 0x2a || nr == 0x2b)) {
            uint32_t l = 0;
            if (nr == 0x2a && top_in_n >= 28) {
                memcpy(&pptr, top_in + 16, 8);
                memcpy(&l, top_in + 24, 4);
            } else if (nr == 0x2b && size >= 48 && top_in_n >= 36) {
                memcpy(&pptr, top_in + 16, 8);
                memcpy(&l, top_in + 32, 4);
            } else if (nr == 0x2b && size < 48 && top_in_n >= 28) {
                memcpy(&pptr, top_in + 16, 8);
                memcpy(&l, top_in + 24, 4);
            }
            if (nr == 0x2b && !l && pptr && top_in_n >= 16) {
                uint32_t class;
                memcpy(&class, top_in + 12, sizeof class);
                /* A zero paramsSize lets RM choose the class's fixed layout. */
                if (class == 0x05 || class == 0x79)
                    l = RM_ALLOC_EVENT_PARAMS;
            }
            if (pptr != 0) {
                plen = l > sizeof pin ? sizeof pin : l;
            }
        } else if (is_nvkms && nr == 0 && top_in_n >= 16) {
            uint32_t l = 0;
            memcpy(&l, top_in + 4, 4);
            memcpy(&pptr, top_in + 8, 8);
            if (pptr != 0)
                plen = l > sizeof pin ? sizeof pin : l;
        } else if (is_drm && (nr == 0x41 || nr == 0x49 || nr == 0x4d || nr == 0x54) && top_in_n >= 24) {
            uint64_t l = 0;
            memcpy(&pptr, top_in + 8, 8);
            memcpy(&l, top_in + 16, 8);
            if (pptr != 0)
                plen = l > sizeof pin ? sizeof pin : (size_t)l;
        }
    }
    size_t pin_n = plen ? safe_read((void *)(uintptr_t)pptr, pin, plen) : 0;

    errno = saved_errno;
    struct timespec ts0 = {0, 0}, ts1 = {0, 0};
    clock_gettime(CLOCK_MONOTONIC, &ts0);
    int rc = real_ioctl(fd, req, arg);
    int err = errno;
    clock_gettime(CLOCK_MONOTONIC, &ts1);
    long long dur_ns = (long long)(ts1.tv_sec - ts0.tv_sec) * 1000000000LL + (long long)(ts1.tv_nsec - ts0.tv_nsec);
    if (dur_ns < 0) dur_ns = 0;

    if (out) {
        size_t top_out_n = safe_read(arg, top_out, cap);
        size_t pout_n = plen ? safe_read((void *)(uintptr_t)pptr, pout, plen) : 0;
        pthread_mutex_lock(&lock);
        fprintf(out, "{\"seq\":%lu,\"tid\":%ld,\"dur_ns\":%lld,\"dev\":\"",
                seq++, (long)syscall(SYS_gettid), dur_ns);
        json_str(dev);
        fprintf(out, "\",\"request\":\"0x%lx\",\"nr\":\"0x%x\",\"rc\":%d,\"errno\":%d,\"in\":\"",
                req, nr, rc, rc < 0 ? err : 0);
        hex(top_in, top_in_n);
        fprintf(out, "\",\"out\":\"");
        hex(top_out, top_out_n);
        fprintf(out, "\"");
        if (uvm.size && rc == 0 && top_out_n >= uvm.status + sizeof(uint32_t)) {
            uint32_t status;
            memcpy(&status, top_out + uvm.status, sizeof status);
            fprintf(out, ",\"rm_status\":%u", status);
        }
        if (plen) {
            fprintf(out, ",\"pin\":\"");
            hex(pin, pin_n);
            fprintf(out, "\",\"pout\":\"");
            hex(pout, pout_n);
            fprintf(out, "\"");
        }
        fprintf(out, "}\n");
        fflush(out);
        pthread_mutex_unlock(&lock);
    }
    errno = err;
    return rc;
}
