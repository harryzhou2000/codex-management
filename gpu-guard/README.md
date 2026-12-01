# GPU user guard

This is a local, non-persistent guard. It loads a cgroup-v2 device eBPF
filter that prevents opens of selected NVIDIA GPU device nodes by every UID
except the sudo-group accounts and the NVIDIA persistence daemon:

- 1004 (harry)
- 1002 (qianwang)
- 1000 (lthpc)
- 131 (nvidia-persistenced)

The guard can target GPU 0, GPU 1, or both. It never changes the device nodes;
there is no chmod or chown. It denies gaomin (1008), ljc (1013), mrz (1020),
zyh (1018), host root, and any other unlisted UID.

The filter is checked when a device is opened, so it still applies after
nvidia-modprobe resets a device node to root:root 0666. It is attached to the
root cgroup and applies immediately to user sessions and service cgroups.

Nothing is installed under /usr/local or /etc, and there is no systemd unit.
After a reboot, run enable again.

## Build

    cd /home/harry/projects/management/gpu-guard
    ./build.sh

This builds gpu_guard_0.o, gpu_guard_1.o, and gpu_guard_both.o from the same
source.

## Enable

    sudo ./gpu-guard enable 0
    sudo ./gpu-guard enable 1
    sudo ./gpu-guard enable both

Only one guard is active at a time. Enabling another target replaces the
current one.

## Status

    sudo ./gpu-guard status

## Disable or reverse

    sudo ./gpu-guard disable
    sudo ./restore.sh

Both detach the filter and remove its pinned eBPF program. They do not change
the ownership or mode of /dev/nvidia0 or /dev/nvidia1.

## Verify

As Harry, the guarded GPU should still be listed:

    nvidia-smi -L

As another ordinary user, the guarded GPU should be absent:

    sudo -u ljc nvidia-smi -L
    sudo -u gaomin nvidia-smi -L

With GPU 1 guarded, resetting its mode as another user does not bypass the
filter:

    sudo -u ljc nvidia-modprobe -c 1
    sudo -u ljc nvidia-smi -L

## Limits

This blocks gaomin's host processes, but not gaomin's Docker containers.
gaomin is in the docker group and can run a container as an allowed UID such
as 1004. To close that gap, remove gaomin from the docker group, enforce by
cgroup instead of UID, or pass the GPU through to a VM with VFIO.

Host root can detach the eBPF program. The filter also does not revoke an
already-open target-GPU file descriptor.
