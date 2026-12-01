#!/bin/sh
set -eu

cd "$(dirname "$0")"

if ! command -v clang >/dev/null 2>&1; then
    echo "clang is required to build the BPF objects" >&2
    exit 1
fi

for spec in 0 1 both; do
    case "$spec" in
        0) device=0 ;;
        1) device=1 ;;
        both) device=2 ;;
    esac
    clang -O2 -g -target bpf -DGUARD_DEVICE="$device" -c gpu_guard.c -o "gpu_guard_$spec.o"
    echo "built $(pwd)/gpu_guard_$spec.o"
done
