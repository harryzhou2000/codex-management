#!/bin/sh
set -eu

if [ "$(id -u)" -ne 0 ]; then
    echo "run this restore command as root" >&2
    exit 1
fi

SRC=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)

"$SRC/gpu-guard" disable

echo "gpu-guard disabled; device-node permissions were not changed"
