#!/bin/bash
# Build cxl_mpsc.ko against the kernel tree inside the ms-u2204 Docker image
# and stage it into ../files/<guest-krel>/extra/gem5/ (the tree packer bakes
# into the guest image; install-driver.sh moves it to /lib/modules in-guest).
#
# Run this on whichever machine holds the Docker image whose kernel tree
# matches the DEPLOYED guest kernel (../files/vmlinux). The module only
# modprobes if its vermagic equals the running kernel release -- this script
# refuses to stage a mismatch.
#
#   ./build_ko.sh
#       Normal build. Fails with instructions if the image's kernel release
#       does not match the guest vmlinux release.
#
#   ./build_ko.sh --force-vermagic
#       Build against the (mismatched) tree but stamp the GUEST release into
#       the module's vermagic so modprobe accepts it. Viable here because the
#       kernel config has CONFIG_MODVERSIONS off (only the vermagic string is
#       compared) and the driver only uses APIs stable across 5.15.x. Prefer
#       a matching tree when one exists.
#
# For immediate testing WITHOUT a packer image rebuild, guestmount the disk
# image (same flow as the BTL .so, README.md "Updating the BTL in the image")
# and copy the staged .ko to /lib/modules/<krel>/extra/gem5/, then run
# `depmod -a <krel>` in the guest (or chroot).
set -euo pipefail
cd "$(dirname "$0")"

IMAGE=${IMAGE:-ms-u2204-kernel-modules-source-image}
FORCE=0
[[ "${1:-}" == "--force-vermagic" ]] && FORCE=1

# (|| true: grep -m1 SIGPIPEs strings, which pipefail would turn fatal)
GUEST_REL=$(strings -a ../files/vmlinux \
    | grep -m1 -oP 'Linux version \K[0-9.]+' || true)
if [[ -z "$GUEST_REL" ]]; then
    echo "ERROR: could not read a kernel release from ../files/vmlinux"
    exit 1
fi
TREE_REL=$(docker run --rm "$IMAGE" \
    make -sC /workspace/linux-5.15.0 ARCH=arm64 kernelrelease)
echo "guest vmlinux release: $GUEST_REL"
echo "docker kernel tree:    $TREE_REL"

HACK=""
if [[ "$TREE_REL" != "$GUEST_REL" ]]; then
    if [[ $FORCE -eq 1 ]]; then
        echo "WARNING: forcing vermagic $TREE_REL -> $GUEST_REL (MODVERSIONS is off)"
        HACK="sed -i 's/UTS_RELEASE \\\".*\\\"/UTS_RELEASE \\\"$GUEST_REL\\\"/' \
              /workspace/linux-5.15.0/include/generated/utsrelease.h &&"
    else
        echo "ERROR: image kernel tree ($TREE_REL) != guest kernel ($GUEST_REL)."
        echo "The built module would not modprobe. Either run this on the"
        echo "machine whose docker image has the $GUEST_REL tree, or rerun"
        echo "with --force-vermagic."
        exit 1
    fi
fi

# Output goes through a world-writable tmpdir: the repo may sit on a
# root-squashed NFS mount the container's root cannot write to.
OUT_TMP=$(mktemp -d)
chmod 777 "$OUT_TMP"
trap 'rm -rf "$OUT_TMP"' EXIT

# The driver sizes its per-node pool table with MAX_NUMNODES, which comes
# from the tree's CONFIG_NODES_SHIFT. It must match the GUEST kernel (the
# Dockerfile builds files/vmlinux with NODES_SHIFT=6), or pools on nodes past
# the tree's limit are skipped: a module built against a NODES_SHIFT=4 tree
# drops nodes 16+ and 64-rank HACXL runs hang in MPI init.
NODES_SHIFT=${NODES_SHIFT:-6}

docker run --rm -v "$PWD":/mnt/src:ro -v "$OUT_TMP":/mnt/out "$IMAGE" bash -c "
    set -e
    cd /workspace/linux-5.15.0
    ./scripts/config --set-val CONFIG_NODES_SHIFT $NODES_SHIFT
    make -s ARCH=arm64 CROSS_COMPILE=aarch64-linux-gnu- olddefconfig
    grep -q '^CONFIG_NODES_SHIFT=$NODES_SHIFT\$' .config
    make -s ARCH=arm64 CROSS_COMPILE=aarch64-linux-gnu- modules_prepare
    cp -r /mnt/src /workspace/b && cd /workspace/b && rm -f *.ko *.o
    $HACK
    make -sC /workspace/linux-5.15.0 ARCH=arm64 \
        CROSS_COMPILE=aarch64-linux-gnu- M=\$PWD modules
    cp cxl_mpsc.ko /mnt/out/ && chmod 666 /mnt/out/cxl_mpsc.ko
"
cp "$OUT_TMP/cxl_mpsc.ko" .

MOD_REL=$(modinfo cxl_mpsc.ko | awk '/^vermagic/{print $2}')
if [[ "$MOD_REL" != "$GUEST_REL" ]]; then
    echo "ERROR: built vermagic $MOD_REL != guest $GUEST_REL; NOT staging."
    exit 1
fi

STAGE_DIR="../files/$GUEST_REL/extra/gem5"
mkdir -p "$STAGE_DIR"
cp cxl_mpsc.ko "$STAGE_DIR/"
echo "STAGED: $STAGE_DIR/cxl_mpsc.ko (vermagic $MOD_REL)"
echo "Next: rebuild the guest image (packer) OR guestmount the disk image and"
echo "copy it to /lib/modules/$GUEST_REL/extra/gem5/ + depmod -a $GUEST_REL."
