#!/bin/bash

# Copyright (c) 2024 The Regents of the University of California.
# SPDX-License-Identifier: BSD 3-Clause

set -e

echo "Installing user packages..."

# Put your package installation commands here
# add the official Toolchain PPA that ships newer GCC for Jammy (22.04)
add-apt-repository -y ppa:ubuntu-toolchain-r/test    # installs a signed apt source

sudo apt-get -y update

sudo apt-get -y -o Dpkg::Options::="--force-confnew" upgrade

apt-get install -y --no-install-recommends software-properties-common ca-certificates build-essential



# install GCC 13 and C++
apt-get install -y gcc-13 g++-13

# Make gcc/g++ masters point to 13
update-alternatives --install /usr/bin/gcc gcc /usr/bin/gcc-13 130
update-alternatives --install /usr/bin/g++ g++ /usr/bin/g++-13 130
update-alternatives --set gcc /usr/bin/gcc-13
update-alternatives --set g++ /usr/bin/g++-13

# Wire up cc, c++, cpp as their own masters (can't be slaves of gcc)
# These will follow whatever /usr/bin/gcc and /usr/bin/g++ point to.
update-alternatives --install /usr/bin/cc  cc  /usr/bin/gcc   130
update-alternatives --set cc /usr/bin/gcc

update-alternatives --install /usr/bin/c++ c++ /usr/bin/g++   130
update-alternatives --set c++ /usr/bin/g++

update-alternatives --install /usr/bin/cpp cpp /usr/bin/cpp-13 130
update-alternatives --set cpp /usr/bin/cpp-13

# Install desired packages
sudo apt-get -y -o Dpkg::Options::="--force-confnew" install python3-pip gfortran cmake libpfm4 libpfm4-dev ndctl daxctl e2fsprogs xfsprogs util-linux numactl flex bison openmpi-bin libopenmpi-dev patchelf
# autotools for the ompi (autogen.pl) and cMPI/MPICH (autogen.sh) source builds
# in install-benchmarks.sh -- previously only present as transitive deps.
sudo apt-get -y -o Dpkg::Options::="--force-confnew" install autoconf automake libtool
# openmpi-bin libopenmpi-dev
# WILLADDED
# sudo apt-get -y -o Dpkg::Options::="--force-confnew" ubuntu-dbgsym-keyring

# sudo apt-get -y update 
# sudo apt-get -y -o Dpkg::Options::="--force-confnew" libopenmpi3-dbgsym openmpi-bin-dbgsym

# # 1. Define Version and Directories
# OMPI_VERSION="4.1.2"
# OMPI_URL="https://download.open-mpi.org/release/open-mpi/v4.1/openmpi-${OMPI_VERSION}.tar.gz"
# INSTALL_DIR="/opt/openmpi-${OMPI_VERSION}"

# # 2. Download and Extract
# wget $OMPI_URL
# tar -xvf openmpi-${OMPI_VERSION}.tar.gz
# cd openmpi-${OMPI_VERSION}

# # 3. Configure with Research-Specific Flags
# # -O0: Disables optimization so code lines map 1-to-1 with instructions
# # -g: Embeds debug symbols
# # --enable-debug: Adds internal OpenMPI sanity checks and symbols
# ./configure --prefix=$INSTALL_DIR \
#             --enable-debug \
#             CFLAGS="-g -O3" \
#             CXXFLAGS="-g -O3" \
#             FCFLAGS="-g -O3" \
#             --disable-man-pages \
#             --with-libevent=internal \
#             --with-hwloc=internal

# # 4. Build and Install
# # Using -j$(nproc) to speed up compilation on all available cores
# make -j$(nproc)
# make install

# # 5. Cleanup
# cd ..
# rm -rf openmpi-${OMPI_VERSION} openmpi-${OMPI_VERSION}.tar.gz

# echo "" >> /home/gem5/.bashrc
# LINE='export PATH="/opt/openmpi-4.1.2/bin:$PATH"'
# FILE='/home/gem5/.bashrc'
# grep -qxF "$LINE" "$FILE" || echo "$LINE" >> "$FILE"

# LINE_LIB='export LD_LIBRARY_PATH="/opt/openmpi-4.1.2/lib:$LD_LIBRARY_PATH"'
# grep -qxF "$LINE_LIB" "$FILE" || echo "$LINE_LIB" >> "$FILE"

# chown gem5:gem5 /home/gem5/.bashrc
# DEDDALLIW

echo "Done installing user packages."
