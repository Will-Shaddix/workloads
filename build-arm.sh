#!/bin/bash

# Copyright (c) 2024 The Regents of the University of California.
# SPDX-License-Identifier: BSD 3-Clause

set -e

PACKER_VERSION="1.10.0"

# This part installs the packer binary on the host machine if not present.
if [ ! -f ./packer ]; then
    ARCH=$(uname -m)
    case "$ARCH" in
        aarch64) PACKER_ARCH="arm64" ;;
        x86_64)  PACKER_ARCH="amd64" ;;
        *) echo "Unsupported architecture: $ARCH"; exit 1 ;;
    esac
    wget https://releases.hashicorp.com/packer/${PACKER_VERSION}/packer_${PACKER_VERSION}_linux_${PACKER_ARCH}.zip
    unzip packer_${PACKER_VERSION}_linux_${PACKER_ARCH}.zip
    rm packer_${PACKER_VERSION}_linux_${PACKER_ARCH}.zip
fi

# Parse optional flags
REBUILD_MODULES=false
while [[ "$1" == --* ]]; do
    case "$1" in
        --rebuild-modules)
            REBUILD_MODULES=true
            shift
            ;;
        *)
            echo "Unknown option: $1"
            exit 1
            ;;
    esac
done

# Check if the Ubuntu version variable is provided
if [ -z "$1" ]; then
    echo "Usage: $0 [--rebuild-modules] <ubuntu_version> [image_name]"
    echo "Example: $0 22.04 or $0 --rebuild-modules 22.04 arm-ubuntu-hacxl-cmpi-v4"
    exit 1
fi

# Store the Ubuntu version from the command line argument
ubuntu_version="$1"

# Check if the specified Ubuntu version is valid
if [[ "$ubuntu_version" != "22.04" && "$ubuntu_version" != "24.04" ]]; then
    echo "Error: Invalid Ubuntu version '$ubuntu_version'. Must be '22.04' or '24.04'."
    exit 1
fi

DATE=$(date +%B-%d)

# Store the image name from the second command line argument or default to
# "arm-ubuntu-hacxl-cmpi-v4" (lands in disk-images/<image_name>-<version>)
image_name="${2:-arm-ubuntu-hacxl-cmpi-v4}"

# cMPI (MPICH + CXL-SHM) is uploaded from here by arm-ubuntu.pkr.hcl and built
# by install-benchmarks.sh. Fail now rather than ~20 minutes into the build.
if [ "${BUILD_CMPI:-1}" = "1" ]; then
    CMPI_SRC=../../cMPI/mpich
    for f in configure.ac modules/hwloc/configure.ac modules/json-c/configure.ac \
             modules/libfabric/configure.ac modules/yaksa/configure.ac; do
        if [ ! -f "$CMPI_SRC/$f" ]; then
            echo "Error: $CMPI_SRC/$f missing (cMPI not found, or run 'git submodule update --init' there)"
            exit 1
        fi
    done
    if grep -qE '^\s*#\s*include\s*<(immintrin|x86intrin)\.h>' "$CMPI_SRC/src/mpl/include/cxl_shm.h"; then
        echo "Error: $CMPI_SRC/src/mpl/include/cxl_shm.h still includes x86 intrinsics (not the AArch64 port)"
        exit 1
    fi
fi

# Optionally rebuild kernel modules from scratch
if [ "$REBUILD_MODULES" = true ]; then
    echo "Rebuilding kernel modules..."
    rm -rf ./modules/u2204/files
    pushd ./modules/u2204
    bash copy_modules.sh
    popd
fi

# make the flash0.img file
cd ./files
dd if=/dev/zero of=flash0.img bs=1M count=64
dd if=/usr/share/qemu-efi-aarch64/QEMU_EFI.fd of=flash0.img conv=notrunc
cd ..

# WARNING: ensure you've run copy_modules.sh in modules/u2204 (or pass --rebuild-modules) prior to this step
# Install the needed plugins
./packer init ./packer-scripts/arm-ubuntu.pkr.hcl

# Build the image with the specified Ubuntu version
PACKER_LOG=1 PACKER_LOG_PATH=packer.log ./packer build \
    -var "ubuntu_version=${ubuntu_version}" \
    -var "image_name=${image_name}" \
    ./packer-scripts/arm-ubuntu.pkr.hcl

# Record the image's md5 next to it (checkpoint manifests read it from there
# instead of hashing the whole image on every checkpoint).
output_dir="disk-images/${image_name}-${ubuntu_version//./}"
echo "Computing the md5 of ${output_dir}/disk-image..."
(cd "${output_dir}" && md5sum disk-image > disk-image.md5)
