#!/bin/bash

# Copyright (c) 2024 The Regents of the University of California.
# SPDX-License-Identifier: BSD 3-Clause

cd $HOME

cd workloads

cd ompi

# The packer file provisioner uploads this whole tree from the (x86) host,
# including its build artifacts. `make distclean` does not reliably remove all
# of them (e.g. mpiext/*/.libs/*.a), so the ARM link picks up stale x86-64
# objects and dies with "Relocations in generic ELF (EM: 62) ... wrong format",
# aborting before pml/ob1 and bml/r2 are built/installed. Hard-purge every
# compiled artifact first; autogen.pl + configure regenerate everything for ARM.
find . \( -name '*.o' -o -name '*.lo' -o -name '*.a' -o -name '*.la' \
        -o -name '*.so' -o -name '*.so.*' -o -name '*.Plo' -o -name '*.Po' \
        -o -name '*.Tpo' \) -delete
find . -depth -type d \( -name '.libs' -o -name '.deps' \) -exec rm -rf {} +
rm -rf build-output

make distclean
./autogen.pl
# CXLBUF_SW_DEBUG=1 compiles the cxlbuf BTL's software debug prints (per-message
# send/recv trace + pool/MPSC init info) into the image -- use for mechanism /
# debug images. Leave unset (default 0) for clean performance images. Genuine
# error prints and the BTL_DEBUG-gated send prints are unaffected by this toggle.
: "${CXLBUF_SW_DEBUG:=0}"
./configure --prefix=/home/gem5/workloads/ompi/build-output \
--enable-mca-no-build=btl-usnic,btl-openib \
CFLAGS="-O3 -DNDEBUG -DCXLBUF_SW_DEBUG=${CXLBUF_SW_DEBUG}" \
CXXFLAGS="-O3 -DNDEBUG -DCXLBUF_SW_DEBUG=${CXLBUF_SW_DEBUG}"

make -j $(nproc)
make install
cd ..


cd annotate/
make clean
make gem5fs
cd ..

cd mpi_bench
make gem5
cd ..

cd NPB3.4-OMP
./build_npb_gem5.sh
cd ..

cd NPB3.4-MPI
./build_npb_gem5.sh
cd ..

echo "building mmap_override"

cd mmap_override
make all
cd ..

# make osu benchmarks
cd osu-micro-benchmarks-8.0b2
# 1. Dynamically find the MPI compiler paths
MPICC_PATH=$(command -v mpicc)
MPICXX_PATH=$(command -v mpicxx)

# Check if MPI compilers were found
if [ -z "$MPICC_PATH" ] || [ -z "$MPICXX_PATH" ]; then
    echo "Error: mpicc or mpicxx not found in PATH."
    exit 1
fi

INSTALL_DIR="$(pwd)/install"
mkdir -p "$INSTALL_DIR"

./autogen.sh
./configure CC="$MPICC_PATH" CXX="$MPICXX_PATH" --prefix="$INSTALL_DIR"
make -j$(nproc)
make install

cd ..


# cd branson
# mkdir build
# cd build
# cmake ../src -DCMAKE_BUILD_TYPE=Release -DCMAKE_ANNOTATE_TYPE=gem5fs
# make
# cd ../..

# cd UME
# mkdir build
# cd build
# cmake .. -DUSE_CATCH2=off -DUSE_MPI=true -DCMAKE_ANNOTATE_TYPE=gem5fs
# make
# cd ..
# cd inputs
# ./remake_partitioned_files.sh
# tar -xJvf pipe_3d.tar.xz
# rm pipe_3d.tar.xz
# rm pipe_3d.tar.xz.part.000
# rm pipe_3d.tar.xz.part.001
# rm pipe_3d.tar.xz.part.002
# mkdir blake
# tar -xzvf ume1r.tar.gz -C blake
# cd ../..

# cd hpcg
# ./configure Linux_MPI_gem5fs
# make
# cd ..

# cd simple-vector-bench

# cd gups
# make gem5fs
# make gem5fs EXTENSION=sve
# cd ..

# cd permutating-gather
# make gem5fs
# make gem5fs EXTENSION=sve
# cd ..

# cd permutating-scatter
# make gem5fs
# make gem5fs EXTENSION=sve
# cd ..

# cd spatter
# make gem5fs
# make gem5fs EXTENSION=sve
# cd ..
# cd ..
# cd spatter-traces
# ./remake_partitioned_files.sh
# cd ..

# cd simple-vector-bench/stream
# make gem5fs
# make gem5fs EXTENSION=sve
# cd ..
# cd ..
