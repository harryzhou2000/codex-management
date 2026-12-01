/*
 * Deny opens of selected NVIDIA GPU device nodes to everyone except the
 * sudo-group accounts and the NVIDIA persistence daemon.
 *
 * GUARD_DEVICE selects the guard target at compile time:
 *   0 = /dev/nvidia0 (character 195:0)
 *   1 = /dev/nvidia1 (character 195:1)
 *   2 = both /dev/nvidia0 and /dev/nvidia1
 *
 * The check is on the device major/minor, so resetting a node's mode with
 * nvidia-modprobe does not bypass it. The program never changes the node.
 */

typedef unsigned int __u32;
typedef unsigned long long __u64;

#define SEC(name) __attribute__((section(name), used))

static long (*bpf_get_current_uid_gid)(void) =
    (void *)15; /* BPF_FUNC_get_current_uid_gid */

struct bpf_cgroup_dev_ctx {
    __u32 access_type;
    __u32 major;
    __u32 minor;
};

#ifndef GUARD_DEVICE
#define GUARD_DEVICE 1
#endif

#if GUARD_DEVICE == 0
#define GUARD_MINOR_0 1
#define GUARD_MINOR_1 0
#elif GUARD_DEVICE == 1
#define GUARD_MINOR_0 0
#define GUARD_MINOR_1 1
#elif GUARD_DEVICE == 2
#define GUARD_MINOR_0 1
#define GUARD_MINOR_1 1
#else
#error "GUARD_DEVICE must be 0, 1, or 2"
#endif

#define NVIDIA_MAJOR 195
#define HARRY_UID 1004
#define QIANWANG_UID 1002
#define LTHPC_UID 1000
#define PERSISTENCED_UID 131

SEC("cgroup/dev")
int gpu_guard(struct bpf_cgroup_dev_ctx *ctx)
{
    __u32 uid = (__u32)bpf_get_current_uid_gid();
    int guarded = 0;

    if (ctx->major == NVIDIA_MAJOR) {
        if (ctx->minor == 0 && GUARD_MINOR_0)
            guarded = 1;
        if (ctx->minor == 1 && GUARD_MINOR_1)
            guarded = 1;
    }

    if (guarded &&
        uid != HARRY_UID && uid != QIANWANG_UID &&
        uid != LTHPC_UID && uid != PERSISTENCED_UID)
        return 0;

    return 1;
}

char _license[] SEC("license") = "GPL";
