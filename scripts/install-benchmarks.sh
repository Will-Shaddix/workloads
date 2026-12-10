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

# FRESH BUILD (same reasoning as the ompi build above): the packer provisioner
# uploads this whole tree from the x86 host, so any local native-test build
# leaves x86-64 .o/.lo/.libs/install behind. Those either break the ARM link
# ("Relocations in generic ELF (EM: 62) ... wrong format") or, worse, ship a
# stale x86 binary that silently never runs on ARM. Hard-purge every compiled
# artifact + the install dir first; autogen.sh + configure regenerate for ARM.
find . \( -name '*.o' -o -name '*.lo' -o -name '*.a' -o -name '*.la' \) -delete 2>/dev/null || true
find . -depth -type d \( -name '.libs' -o -name '.deps' \) -exec rm -rf {} + 2>/dev/null || true
make distclean 2>/dev/null || true
rm -rf install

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

# This script has no set -e, so a failed OSU `make install` (e.g. a collective
# link error) sails on and ships an incomplete OSU (pt2pt only). That happened
# on July-24: the collective binaries failed to link ("undefined reference to
# roi_begin_") because collective/core did not compile annotate.c -- fixed in
# c/mpi/collective/core/Makefile.am. Fail loudly if the pt2pt AND collective
# benchmarks we run are not all installed.
OSU_BIN="$INSTALL_DIR/libexec/osu-micro-benchmarks/mpi"
# osu_put_latency: one-sided failed to link the same way (Oct-06) and, being the
# last OSU SUBDIR, went missing silently.
for _b in osu_latency osu_bw osu_allgather osu_ialltoall osu_put_latency; do
    # find (not a fixed path) so the check is agnostic to flat vs blocking/
    # non_blocking/ subdir layout under the install tree.
    if [ -z "$(find "$OSU_BIN" -type f -name "$_b" -perm -u+x 2>/dev/null | head -1)" ]; then
        echo "FATAL: OSU $_b did not install under $OSU_BIN -- aborting image build" >&2
        exit 1
    fi
done

cd ..

echo "building graph500"
cd graph500-graph500-3.0.0/src
# Build with the SYSTEM mpicc (like NPB and OSU), NOT the custom ompi. The
# custom ompi's mpicc bakes RUNPATH=/home/gem5/workloads/ompi/build-output/lib
# into the binary, which pins it to the custom libmpi at runtime. That forces
# the vader BASELINE onto the custom ompi's vader BTL -- never exercised (the
# custom ompi has only ever run cxlbuf) and it segfaults every rank at
# MPI_Init. A system-built binary has no RUNPATH, so LD_LIBRARY_PATH picks the
# stack per run: unset -> system vader (baseline), set to the custom lib ->
# custom cxlbuf (device readfile does this). Exactly how the NPB binary already
# serves both sides.
make MPICC="mpicc" -j$(nproc)
# This script has no set -e, so a failed make sails on and packer ships an
# image with NO graph500 binaries (this happened in the July-18 build: the
# stock Makefile lacked -fcommon and every target died at link). Fail the
# provision loudly instead of silently costing a full image cycle.
if [ ! -x graph500_reference_bfs ]; then
    echo "FATAL: graph500_reference_bfs did not build -- aborting image build" >&2
    exit 1
fi
# Guard the RUNPATH regression directly: a custom-ompi RUNPATH here means the
# vader baseline will crash again. Fail loudly if it reappears.
if readelf -d graph500_reference_bfs | grep -q "build-output/lib"; then
    echo "FATAL: graph500 has a custom-ompi RUNPATH (baseline vader will crash)" >&2
    exit 1
fi
cd ../..

echo "building hpcg"
cd hpcg
# ./configure <arch> just symlinks setup/Make.<arch>; safe to re-run. Build
# with the SYSTEM mpicxx (NOT the custom ompi) for the same RUNPATH reason as
# graph500 above -- so the vader baseline runs on system vader, and the device
# picks custom cxlbuf via LD_LIBRARY_PATH.
./configure Linux_MPI_gem5fs
make CXX="mpicxx" -j$(nproc)
if [ ! -x bin/xhpcg ]; then
    echo "FATAL: hpcg bin/xhpcg did not build -- aborting image build" >&2
    exit 1
fi
if readelf -d bin/xhpcg | grep -q "build-output/lib"; then
    echo "FATAL: xhpcg has a custom-ompi RUNPATH (baseline vader will crash)" >&2
    exit 1
fi
cd ..

# =====================================================================
# cMPI (SC'25: MPICH 4.2.3 + CXL shared memory, ported to AArch64) as a third
# MPI stack next to the system OpenMPI (vader baseline) and the custom ompi
# (cxlbuf). Source is uploaded from ~/Research/cMPI/mpich to workloads/cmpi and
# installed to cmpi/build-output, which is NOT put on PATH -- everything above
# keeps using the system mpicc. MPICH and OpenMPI are not ABI compatible, so
# OSU and NPB are rebuilt against cMPI in sibling trees (*-cmpi); MPICH's
# wrappers bake RUNPATH=cmpi/build-output/lib into those binaries, so they load
# cMPI with no LD_LIBRARY_PATH. Run them with cmpi/build-output/bin/mpiexec.
# At run time cMPI mmaps a devdax device: CXL_SHM_DAX_PATH (default
# /dev/dax0.0) and CXL_SHM_DAX_SIZE (default: the device's sysfs size).
# Gated by BUILD_CMPI (default 1). CWD here is /home/gem5/workloads.
# =====================================================================
BUILD_CMPI="${BUILD_CMPI:-1}"
CMPI_DIR=/home/gem5/workloads/cmpi
CMPI_PREFIX="$CMPI_DIR/build-output"
if [ "$BUILD_CMPI" = "1" ]; then
    echo "building cMPI (MPICH + CXL-SHM)"
    cd "$CMPI_DIR"
    # Same reasoning as the ompi purge above: never let host build artifacts
    # reach the ARM link. autogen.sh + configure regenerate everything.
    make distclean >/dev/null 2>&1 || true
    find . \( -name '*.o' -o -name '*.lo' -o -name '*.a' -o -name '*.la' \
            -o -name '*.so' -o -name '*.so.*' \) -delete
    find . -depth -type d \( -name '.libs' -o -name '.deps' \) -exec rm -rf {} +
    rm -rf build-output

    # Only the ch4:ofi netmod is built, so skip generating the UCX submodule.
    ./autogen.sh -without-ucx
    # --with-shared-memory=cxl routes all of MPICH's shm (init segment and
    # iqueue cells) through cxl_shm.c on the DAX device. The cMPI README's
    # MPICHLIB_CFLAGS (-march=native -mclflushopt) are x86-only; -march=native
    # here would also target the packer host CPU rather than the gem5 core.
    # MPICHLIB_CFLAGS=-O3 is NOT redundant with --enable-fast=O3: MPICH appends
    # the enable-fast -O level to CFLAGS only after the src/mpl and romio
    # subconfigures have run, so without it MPL (which holds cxl_shm.c: the
    # flush loops, NT load/store and locks the eager path calls per message)
    # is compiled with no -O at all, i.e. -O0.
    ./configure --prefix="$CMPI_PREFIX" \
        --with-device=ch4:ofi \
        --with-libfabric=embedded \
        --with-shared-memory=cxl \
        --enable-fast=O3,ndebug \
        MPICHLIB_CFLAGS="-O3"
    # A typo'd or ignored --with-shared-memory silently falls back to stock
    # mmap shm, which would still build and run -- just not as cMPI.
    if ! grep -q "define MPL_USE_CXL_SHM 1" src/mpl/include/mplconfig.h; then
        echo "FATAL: cMPI configured without CXL shm (MPL_USE_CXL_SHM unset) -- aborting image build" >&2
        exit 1
    fi
    if ! grep -Eq '^CFLAGS = .*-O3' src/mpl/Makefile; then
        echo "FATAL: cMPI's MPL is not built with -O3 (MPICHLIB_CFLAGS lost) -- aborting image build" >&2
        exit 1
    fi
    make -j"$(nproc)"
    make install
    for _f in bin/mpicc bin/mpicxx bin/mpif90 bin/mpiexec lib/libmpi.so; do
        if [ ! -e "$CMPI_PREFIX/$_f" ]; then
            echo "FATAL: cMPI $_f did not install under $CMPI_PREFIX -- aborting image build" >&2
            exit 1
        fi
    done
    # The run scripts set CXL_SHM_SKIP_INIT_OPEN_FLUSH=1; a cMPI tree without
    # the init-only skip would silently ignore it (64-rank takes take days).
    if ! grep -q "CXL_SHM_SKIP_INIT_OPEN_FLUSH" "$CMPI_PREFIX/lib/libmpi.so"; then
        echo "FATAL: cMPI lacks the init open-flush skip (stale ../../cMPI/mpich upload?) -- aborting image build" >&2
        exit 1
    fi
    cd ..

    echo "building OSU against cMPI"
    # Separate tree so make_host_copies.sh (which finds osu_latency anywhere
    # under osu-micro-benchmarks-8.0b2) can never pick up the cMPI build.
    rm -rf osu-micro-benchmarks-8.0b2-cmpi
    cp -a osu-micro-benchmarks-8.0b2 osu-micro-benchmarks-8.0b2-cmpi
    cd osu-micro-benchmarks-8.0b2-cmpi
    make distclean >/dev/null 2>&1 || true
    find . \( -name '*.o' -o -name '*.lo' -o -name '*.a' -o -name '*.la' \) -delete 2>/dev/null || true
    find . -depth -type d \( -name '.libs' -o -name '.deps' \) -exec rm -rf {} + 2>/dev/null || true
    rm -rf install
    # subdir-objects puts OSU's annotate.c objects in the shared workloads/
    # annotate/ dir; drop the OpenMPI-build copies so this build compiles its
    # own (annotate/lib, which NPB links, is untouched).
    rm -rf ../annotate/annotate.lo ../annotate/annotate.o ../annotate/.libs ../annotate/.deps
    CMPI_OSU_INSTALL="$(pwd)/install"
    ./autogen.sh
    ./configure CC="$CMPI_PREFIX/bin/mpicc" CXX="$CMPI_PREFIX/bin/mpicxx" --prefix="$CMPI_OSU_INSTALL"
    make -j"$(nproc)"
    make install
    CMPI_OSU_BIN="$CMPI_OSU_INSTALL/libexec/osu-micro-benchmarks/mpi"
    for _b in osu_latency osu_bw osu_put_latency osu_get_latency osu_allgather; do
        _p="$(find "$CMPI_OSU_BIN" -type f -name "$_b" -perm -u+x 2>/dev/null | head -1)"
        if [ -z "$_p" ]; then
            echo "FATAL: cMPI OSU $_b did not install under $CMPI_OSU_BIN -- aborting image build" >&2
            exit 1
        fi
        # Must resolve to cMPI's libmpi on its own (RUNPATH), never OpenMPI's.
        if ! ldd "$_p" | grep -q "$CMPI_PREFIX/lib/libmpi"; then
            echo "FATAL: cMPI OSU $_b does not load $CMPI_PREFIX/lib/libmpi -- aborting image build" >&2
            exit 1
        fi
    done
    cd ..

    echo "building NPB-MPI against cMPI"
    rm -rf NPB3.4-MPI-cmpi
    cp -a NPB3.4-MPI NPB3.4-MPI-cmpi
    cd NPB3.4-MPI-cmpi
    make clean >/dev/null 2>&1 || true
    rm -f bin/*.x
    mkdir -p bin
    # Same list as build_npb_gem5.sh. Command-line MPIFC/MPICC override
    # config/make.def and propagate to every benchmark's sub-make.
    for _b in BT CG DT EP FT IS LU MG SP; do
        make $_b CLASS=A PLATFORM=gem5 \
            MPIFC="$CMPI_PREFIX/bin/mpif90" MPICC="$CMPI_PREFIX/bin/mpicc"
    done
    for _b in bt cg dt ep ft is lu mg sp; do
        if [ ! -x "bin/$_b.A.x" ]; then
            echo "FATAL: cMPI NPB bin/$_b.A.x did not build -- aborting image build" >&2
            exit 1
        fi
        if ! ldd "bin/$_b.A.x" | grep -q "$CMPI_PREFIX/lib/libmpi"; then
            echo "FATAL: cMPI NPB $_b.A.x does not load $CMPI_PREFIX/lib/libmpi -- aborting image build" >&2
            exit 1
        fi
    done
    cd ..

    echo "building graph500 against cMPI"
    # Sibling tree like the OSU/NPB builds above; src/../../annotate still
    # resolves to workloads/annotate. The binary must carry the NBFS patch
    # (copied with the tree) and load cMPI's libmpi via MPICH's RUNPATH.
    rm -rf graph500-graph500-3.0.0-cmpi
    cp -a graph500-graph500-3.0.0 graph500-graph500-3.0.0-cmpi
    cd graph500-graph500-3.0.0-cmpi/src
    make clean >/dev/null 2>&1 || true
    make MPICC="$CMPI_PREFIX/bin/mpicc" -j"$(nproc)"
    if [ ! -x graph500_reference_bfs ]; then
        echo "FATAL: cMPI graph500_reference_bfs did not build -- aborting image build" >&2
        exit 1
    fi
    if ! ldd graph500_reference_bfs | grep -q "$CMPI_PREFIX/lib/libmpi"; then
        echo "FATAL: cMPI graph500 does not load $CMPI_PREFIX/lib/libmpi -- aborting image build" >&2
        exit 1
    fi
    cd ../..
    echo "cMPI: $CMPI_PREFIX + OSU/NPB/graph500 (-cmpi trees) built and verified"
else
    echo "BUILD_CMPI=0 -> skipping cMPI"
fi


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

# =====================================================================
# OSU single-OS artifact fix: bake per-host PRIVATE copies of the MPI stack +
# benchmark into /home/gem5/hosts/node<N>/ so MPI ranks never execute/map shared
# code/read-only pages across simulated hosts (the single-page-cache coherency-
# tax artifact). Gated by BUILD_OSU_ARTIFACT_FIX (default 1); the baked copies
# are INERT unless a run opts in via per_host.sh (run scripts' PER_HOST_COPIES=1),
# so this is safe to leave on and easy to switch off. Sources:
# workloads/osu_artifact_fix/. CWD here is /home/gem5/workloads.
# =====================================================================
BUILD_OSU_ARTIFACT_FIX="${BUILD_OSU_ARTIFACT_FIX:-1}"
OAF_DIR=/home/gem5/workloads/osu_artifact_fix
OAF_HOSTS="${OSU_ARTIFACT_FIX_NUM_HOSTS:-2}"   # osu_latency scope = 2 hosts
if [ "$BUILD_OSU_ARTIFACT_FIX" = "1" ]; then
    echo "building OSU artifact-fix per-host copies (NUM_HOSTS=$OAF_HOSTS)"
    # maps_dump verifier: SYSTEM mpicc (no custom RUNPATH), like NPB/OSU/graph500
    mpicc -O0 -o "$OAF_DIR/maps_dump" "$OAF_DIR/maps_dump.c" \
        || { echo "FATAL: maps_dump did not build -- aborting image build" >&2; exit 1; }
    chmod +x "$OAF_DIR"/*.sh
    mkdir -p /home/gem5/hosts
    cp -a "$OAF_DIR/per_host.sh" "$OAF_DIR/check_copies.sh" \
          "$OAF_DIR/check_maps.py" "$OAF_DIR/make_host_copies.sh" /home/gem5/hosts/
    NUM_HOSTS="$OAF_HOSTS" bash "$OAF_DIR/make_host_copies.sh" --force \
        || { echo "FATAL: make_host_copies.sh failed -- aborting image build" >&2; exit 1; }
    NUM_HOSTS="$OAF_HOSTS" bash "$OAF_DIR/check_copies.sh" \
        || { echo "FATAL: check_copies.sh reported independence/RPATH failures -- aborting" >&2; exit 1; }
    echo "OSU artifact-fix: /home/gem5/hosts populated and verified"
else
    echo "BUILD_OSU_ARTIFACT_FIX=0 -> skipping per-host copies"
fi
