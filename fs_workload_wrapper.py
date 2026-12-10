from .checkpoint_manifest import (
    MANIFEST_NAME,
    SNIPPET_NAME,
    artifact_path,
    read_manifest,
    write_manifest,
)
from .workload_insights import process_snippet

import argparse
from enum import Enum
import os
import re
import shutil

from pathlib import Path
from typing import Optional, Union


class WorkloadVariant(Enum):
    REF = "ref"
    HOV = "hov"


# Optional upstream SIFT disk-image defaults (used if a caller queries
# FSWorkloadWrapper.get_disk_image_path()).
DISK_IMAGES = {
    WorkloadVariant.REF: "workloads/disk-images/arm-sift-ref-2204/disk-image",
    WorkloadVariant.HOV: "workloads/disk-images/arm-sift-hov-2204/disk-image",
}

from m5 import options as m5_options
from m5.simulate import checkpoint
from m5.stats import reset as reset_stats
from m5.stats import dump as m5_dump_stats
from m5.util import inform, warn

from gem5.components.boards.abstract_board import AbstractBoard

from gem5.components.processors.switchable_processor import (
    SwitchableProcessor as SwitchableProcessor,
)
from gem5.simulate.exit_event import ExitEvent
from gem5.simulate.exit_event_generators import SimStep


_mpirun_command_template = (
    "mpirun -np {num_processes} "
    "-mca coll basic,self,libnbc -mca btl self,vader "
    "--mca btl_vader_backing_directory /mnt/pmem/ompi-shm "
    "--noprefix {workload_cmd}"
)

# vader transport-tuning flags (see MPIOSUWrapper._VADER_TUNE_MCA for what each
# mode does). Shared by the OSU, NPB and graph500 vader wrappers.
_VADER_TUNE_MCA = {
    "default": "",
    "no-fbox": "--mca btl_vader_fbox_max 0 ",
    "no-rndv": "--mca btl_vader_single_copy_mechanism none ",
    "emulated": "--mca btl_vader_single_copy_mechanism emulated ",
}


def _vader_mpirun_command(num_processes: int, workload_cmd: str,
                          vader_tune: str, pmix_prefix: str) -> str:
    """vader launch line matching the OSU vader and cxlbuf (HACXL) runs: one
    rank per core (--bind-to core), ob1, point-to-point collectives, and the
    vader segment on the pool (/mnt/pmem). The NPB/graph500 wrappers use it
    when given a vader_tune; without one they keep _mpirun_command_template,
    which binds nothing explicitly (OpenMPI then binds >2 ranks to the socket,
    so ranks may move between simulated hosts)."""
    if vader_tune not in _VADER_TUNE_MCA:
        raise ValueError(f"vader_tune must be one of {list(_VADER_TUNE_MCA)}, "
                         f"got {vader_tune!r}")
    return (
        pmix_prefix +
        f"mpirun -np {num_processes} --allow-run-as-root --noprefix "
        "--bind-to core "
        "--mca btl self,vader "
        "--mca pml ob1 "
        "--mca coll basic,self,libnbc "
        "--mca coll_hcoll_enable 0 "
        "--mca btl_vader_backing_directory /mnt/pmem/ompi-shm "
        + _VADER_TUNE_MCA[vader_tune] +
        "--mca shmem mmap "
        f"{workload_cmd}"
    )

# MPI stacks the baseline (non-device) MPI wrappers can launch with. "vader" is
# the system OpenMPI over the vader BTL; "cmpi" is cMPI (MPICH 4.2.3 + CXL
# shared memory), built into the image under _CMPI_PREFIX with OSU/NPB rebuilt
# against it in *-cmpi sibling trees (MPICH and OpenMPI are not ABI
# compatible). See docs/cmpi_image_setup.md. HACXL is the separate
# *HardwareBuffer* wrappers.
_MPI_CHOICES = ("vader", "cmpi")
_CMPI_PREFIX = "/home/gem5/workloads/cmpi/build-output"
# cMPI mmaps the pool as a devdax char device (CXL_SHM_DAX_PATH); needs a
# --pool-as-devdax boot, like the HACXL devdax runs.
_CMPI_DAX_PATH = "/dev/dax0.0"
# MPICH collectives cMPI must not use on the non-coherent pool (see
# _cmpi_mpiexec_command).
_CMPI_PT2PT_COLLS = "".join(
    f"-genv MPIR_CVAR_{c}_POSIX_INTRA_ALGORITHM mpir "
    for c in ("BCAST", "REDUCE", "ALLREDUCE", "BARRIER", "IBCAST", "IREDUCE"))


def _cmpi_mpiexec_command(num_processes: int, workload_cmd: str,
                          cell_size: int = 0,
                          dax_size: Optional[str] = None) -> str:
    """cMPI launch line. Uses cMPI's own hydra mpiexec (never the system
    OpenMPI mpirun), binds to cores like the vader runs, and forwards the
    environment to all ranks (hydra's default).

    cell_size sets MPIR_CVAR_CH4_SHM_POSIX_IQUEUE_CELL_SIZE (0 = cMPI's 16 KB
    default; the cMPI paper sweeps 32/64/128 KB). dax_size sets
    CXL_SHM_DAX_SIZE; it bounds the region cMPI's MPI_Finalize zeroes and
    flushes, which only matters if the sim runs past roi_end. None = the whole
    device, using the size the pool setup read into $CMPI_DAX_BYTES (the
    image's cxl_shm.c only checks /sys/bus/dax, so on this kernel it would
    otherwise map its 32 GB default). FI_PROVIDER/FI_TCP_IFACE match cMPI's
    run configs: the ch4:ofi netmod still initializes, and the guest only has
    loopback.

    CXL_SHM_SKIP_INIT_OPEN_FLUSH=1 skips cxl_shm_open_obj's whole-segment
    flush for MPI_Init's segments only (cmpi-v4 image on; older images ignore
    it). Those opens happen in the cache-less atomic take, where the flush
    cannot change memory, but cost N-1 ranks x 2 opens x the N^2 cell slab
    (4.3 GB at 64 ranks). cxl_shm.c re-enables the flush when MPI_Init returns.

    _CMPI_PT2PT_COLLS forces MPICH's point-to-point collectives (MPIR). MPICH
    groups ranks into nodes by hostname, and under our single OS every rank
    shares one, so after 5 node-level Bcast/Reduce/Allreduce/Barrier calls it
    switches to its posix release_gather collectives. Those poll flags in cMPI's
    CXL segment with plain atomics and no flushes, so on the non-coherent pool a
    rank spins on a stale cached flag forever (IS and graph500 hung). A real
    one-rank-per-host cMPI run never shares those flags across hosts. vader and
    HACXL use OpenMPI's pt2pt collectives (coll basic) too. Read at MPI_Init, so
    checkpoints taken without it keep release_gather.
    """
    cell_arg = (
        f"-genv MPIR_CVAR_CH4_SHM_POSIX_IQUEUE_CELL_SIZE {cell_size} "
        if cell_size else ""
    )
    size_env = f"CXL_SHM_DAX_SIZE={dax_size or '${CMPI_DAX_BYTES}'} "
    return (
        f"CXL_SHM_DAX_PATH={_CMPI_DAX_PATH} {size_env}"
        "CXL_SHM_SKIP_INIT_OPEN_FLUSH=1 "
        "FI_PROVIDER=tcp FI_TCP_IFACE=lo "
        f"{_CMPI_PREFIX}/bin/mpiexec -n {num_processes} -bind-to core "
        f"{_CMPI_PT2PT_COLLS}{cell_arg}{workload_cmd}"
    )


def _add_mpi_args(parser: argparse.ArgumentParser) -> None:
    """--mpi / --cmpi-* arguments shared by the wrappers that can run cMPI."""
    parser.add_argument("--mpi", type=str, default="vader",
                        choices=_MPI_CHOICES)
    parser.add_argument("--cmpi-cell-size", type=int, default=0)
    parser.add_argument("--cmpi-dax-size", type=str, default=None)


def get_outdir():
    return Path(m5_options.outdir)


def copy_file(file_name: str, src_dir: Union[Path, str], dst_dir: Union[Path, str]):
    src_path = Path(src_dir) / file_name
    dst_path = Path(dst_dir) / file_name
    if src_path.exists():
        dst_path.write_text(src_path.read_text())


def take_checkpoint(checkpoint_path: Path):
    checkpoint(str(checkpoint_path))


def dump_stats():
    outdir = get_outdir()
    stats_file = outdir / "stats.txt"

    try:
        old_size = os.path.getsize(stats_file)
    except OSError:
        old_size = 0

    m5_dump_stats()

    new_data = None
    with open(f"{outdir}/stats.txt", "rb") as stats_file:
        stats_file.seek(old_size)
        new_data = stats_file.read()

    if new_data:
        dump_name_pattern = re.compile(r"^stats_dump_(\d+)\.txt$")
        all_dumps = [
            f for f in outdir.iterdir() if dump_name_pattern.fullmatch(f.name)
        ]
        if all_dumps:
            dump_version = (
                max([int(f.stem.split("_")[-1]) for f in all_dumps]) + 1
            )
        else:
            dump_version = 0
        with open(
            outdir / f"stats_dump_{dump_version}.txt", "wb"
        ) as dump_file:
            dump_file.write(new_data)


def try_convert_bool(bool_like):
    def convert_str_bool(bool_like):
        assert bool_like.lower() in ["true", "false"]
        return True if bool_like.lower() == "true" else False

    def is_int_like(int_like):
        try:
            ret = int(int_like)
            return True
        except:
            return False

    def convert_int_bool(bool_like):
        assert bool_like >= 0
        return bool_like > 0

    if isinstance(bool_like, str):
        if is_int_like(bool_like):
            return convert_int_bool(bool_like)
        else:
            return convert_str_bool(bool_like)
    elif isinstance(bool_like, int):
        return convert_int_bool(bool_like)
    elif isinstance(bool_like, bool):
        return bool_like
    else:
        raise ValueError(
            "bool_like argument should be a "
            "string/positive integer/boolean."
        )


class ExitEventHandlerWrapper:
    def __init__(
        self,
        sample_stats: bool,
        sample_period: str,
        num_regions_to_skip: int,
        take_checkpoint: bool,
        restore_checkpoint: bool,
        checkpoint_path: Union[Path, None],
        switch_and_checkpoint: bool = False,
    ):
        # `switch_and_checkpoint` is an opt-in mode: restore from a pre-ROI
        # (boot) checkpoint, fast-forward to the ROI under the starting core,
        # then switch to the detailed core, take a checkpoint, and CONTINUE.
        # In that mode take+restore are both legal, and even though we restore
        # we must still react to the ROI (so reacted_yet starts False and the
        # regions-to-skip are honoured).
        if take_checkpoint and restore_checkpoint and not switch_and_checkpoint:
            raise ValueError(
                "Both `take_checkpoint` and `restore_checkpoint` "
                "can not be True at the same time."
            )
        self._switch_and_checkpoint = switch_and_checkpoint
        self._sample_stats = sample_stats
        self._sample_period = sample_period
        self._num_regions_to_skip = (
            num_regions_to_skip
            if (not restore_checkpoint or switch_and_checkpoint)
            else 0
        )
        self._num_regions_skipped = 0
        self._reacted_yet = restore_checkpoint and not switch_and_checkpoint
        self._take_checkpoint = take_checkpoint
        self._checkpoint_path = Path(checkpoint_path) if checkpoint_path else None
        # Optional callback(checkpoint_path, board) invoked after taking a
        # checkpoint; set by FSWorkloadWrapper when write_checkpoint_manifest=True.
        self._on_checkpoint = None

    def get_state(self) -> dict:
        """Handler state recorded in a checkpoint manifest so that restoring
        it can continue from the same state."""
        return {
            "reacted_yet": self._reacted_yet,
            "num_regions_skipped": self._num_regions_skipped,
        }

    def set_state(self, state: dict) -> None:
        """Restore handler state recorded by get_state() at checkpoint time."""
        if "reacted_yet" in state:
            self._reacted_yet = state["reacted_yet"]
        if "num_regions_skipped" in state:
            self._num_regions_skipped = state["num_regions_skipped"]

    def _after_checkpoint(self, board: AbstractBoard) -> None:
        """Copy sidecar files into the checkpoint directory and invoke the
        optional checkpoint-manifest callback if enabled."""
        inform(
            "Copying process_info.txt from m5.outdir "
            "to checkpoint path if it exists."
        )
        copy_file("process_info.txt", get_outdir(), self._checkpoint_path)
        # WILLADDED
        # Core MPI Library
        copy_file("libmpi.so.40.30.2", get_outdir(), self._checkpoint_path)
        # Open Run-Time Environment
        copy_file("libopen-rte.so.40.30.2", get_outdir(), self._checkpoint_path)
        # Open Portability Abstraction Layer
        copy_file("libopen-pal.so.40.30.2", get_outdir(), self._checkpoint_path)
        # DEDDALLIW
        if self._on_checkpoint is not None:
            self._on_checkpoint(self._checkpoint_path, board)

    def _validate_options(self, board: AbstractBoard):
        if self._take_checkpoint:
            if self._checkpoint_path is None:
                raise ValueError("Checkpoint base path is not provided.")
            if (
                isinstance(board.get_processor(), SwitchableProcessor)
                and not self._switch_and_checkpoint
            ):
                raise ValueError(
                    "Checkpointing is not supported with SwitchableProcessor."
                )
        if self._sample_period != "none":
            if not self._sample_stats:
                raise ValueError(
                    "Sample period is set, but sample_stats is disabled."
                )

    def get_exit_event_handler(self, board: AbstractBoard):
        self._validate_options(board)
        return self._get_exit_event_handler(board)

    def _get_exit_event_handler(self, board: AbstractBoard):
        def handle_exit():
            num_exits_received = 0
            while True:
                inform("Received an exit.")
                num_exits_received += 1
                if num_exits_received == 1:
                    inform("It's from gem5_init.sh.")
                    inform("Continuing simulation past gem5_init.sh.")
                elif num_exits_received == 2:
                    inform("It's from after_boot.sh.")
                    inform("Continuing simulation past after_boot.sh.")
                else:
                    warn("Received an unexpected exit.")
                    yield SimStep.STOP
                yield SimStep.REMAINING_TIME

        def handle_max_tick():
            while not self._reacted_yet:
                inform("Received a `max_tick` before reacting to the ROI.")
                yield SimStep.REMAINING_TIME
            not_done = True
            while not_done:
                inform("Received a max_tick.")
                if self._sample_stats:
                    dump_stats()
                    inform("Dumped sim stats.")
                    yield self._sample_period
                else:
                    dump_stats()
                    not_done = False
                    yield SimStep.STOP
            raise RuntimeError("Did not expect a max_tick.")

        def handle_work_begin(board):
            processor = board.get_processor()
            can_switch = isinstance(processor, SwitchableProcessor)
            # assert can_switch != self._take_checkpoint
            while self._num_regions_skipped < self._num_regions_to_skip:
                inform("Received a work_begin.")
                inform(
                    f"Have skipped {self._num_regions_skipped} regions so far."
                )
                yield SimStep.REMAINING_TIME
            inform(
                "Received a work_begin after having "
                f"skipped {self._num_regions_skipped} regions.\n"
                f"Needed to skip: {self._num_regions_to_skip}."
            )
            reset_stats()
            inform("Reset sim stats.")
            if self._take_checkpoint:
                self._reacted_yet = True
                take_checkpoint(self._checkpoint_path)
                inform(f"Took a checkpoint in {self._checkpoint_path}.")
                self._after_checkpoint(board)
                inform(
                    "Set `_reacted_yet` to True although "
                    "it's probably not going to be used."
                )
                yield SimStep.STOP
            if can_switch:
                processor.switch()
                inform("Switched to the next processor.")
            self._reacted_yet = True
            yield (
                SimStep.REMAINING_TIME
                if not self._sample_stats
                else self._sample_period
            )
            raise RuntimeError("Did not expect a work_begin.")

        def handle_work_end():
            while self._num_regions_skipped < self._num_regions_to_skip:
                inform("Received a work_end.")
                inform(
                    f"Have skipped {self._num_regions_skipped} regions so far."
                )
                self._num_regions_skipped += 1
                yield SimStep.REMAINING_TIME
            inform(
                "Received a work_end after having "
                f"skipped {self._num_regions_skipped} regions.\n"
                f"Needed to skip: {self._num_regions_to_skip}."
            )
            dump_stats()
            inform("Dumped sim stats.")
            yield SimStep.STOP
            raise RuntimeError("Did not expect a work_end.")

        return {
            ExitEvent.EXIT: handle_exit(),
            ExitEvent.MAX_TICK: handle_max_tick(),
            ExitEvent.WORKBEGIN: handle_work_begin(board),
            ExitEvent.WORKEND: handle_work_end(),
        }


class MPIExitEventHandlerWrapper(ExitEventHandlerWrapper):
    def __init__(
        self,
        num_processes: int,
        sample_stats: bool,
        sample_period: str,
        num_regions_to_skip: int,
        take_checkpoint: bool,
        restore_checkpoint: bool,
        checkpoint_base_path: Optional[Union[str, Path]],
        switch_and_checkpoint: bool = False,
        continue_after_work_end: bool = False,
    ):
        super().__init__(
            sample_stats,
            sample_period,
            num_regions_to_skip,
            take_checkpoint,
            restore_checkpoint,
            checkpoint_base_path,
            switch_and_checkpoint,
        )
        self._mss_flag = 0
        self._num_processes = num_processes
        # TEMPORARY (OSU): when True, do NOT stop the sim at the final work_end
        # (roi_end). See handle_work_end. Only the OSU wrappers set this.
        self._continue_after_work_end = continue_after_work_end

    def get_state(self) -> dict:
        state = super().get_state()
        state["mss_flag"] = self._mss_flag
        return state

    def set_state(self, state: dict) -> None:
        super().set_state(state)
        if "mss_flag" in state:
            self._mss_flag = state["mss_flag"]

    def _get_exit_event_handler(self, board: AbstractBoard):
        def handle_exit():
            num_exits_received = 0
            while True:
                inform("Received an exit.")
                num_exits_received += 1
                if num_exits_received == 1:
                    inform("It's from gem5_init.sh.")
                    inform("Continuing simulation past gem5_init.sh.")
                elif num_exits_received == 2:
                    inform("It's from after_boot.sh.")
                    inform("Continuing simulation past after_boot.sh.")
                else:
                    warn("Received an unexpected exit.")
                    yield SimStep.STOP
                yield SimStep.REMAINING_TIME

        def handle_max_tick():
            while not self._reacted_yet:
                inform("Received a `max_tick` before reacting to the ROI.")
                yield SimStep.REMAINING_TIME
            not_done = True
            while not_done:
                inform("Received a max_tick.")
                if self._sample_stats:
                    dump_stats()
                    inform("Dumped sim stats.")
                    yield self._sample_period
                else:
                    dump_stats()
                    not_done = False
                    yield SimStep.STOP
            raise RuntimeError("Did not expect a max_tick.")

        def handle_work_begin(board):
            processor = board.get_processor()
            can_switch = isinstance(processor, SwitchableProcessor)
            # assert can_switch != self._take_checkpoint
            assert processor.get_num_cores() >= self._num_processes

            num_work_begin_received = 0
            while self._num_regions_skipped < self._num_regions_to_skip:
                inform("Received a work_begin.")
                num_work_begin_received += 1
                inform(
                    f"Received {num_work_begin_received} work_begins so far."
                )
                inform(
                    f"Have skipped {self._num_regions_skipped} regions so far."
                )
                if num_work_begin_received % self._num_processes == 0:
                    self._mss_flag += 1
                    board.setMSSFlag(self._mss_flag)
                yield SimStep.REMAINING_TIME

            inform("Entered the desired region.")
            inform("Resetting the count of received work_begins.")
            num_work_begin_received = 0
            while not self._reacted_yet:
                inform("Received a work_begin.")
                num_work_begin_received += 1
                inform(
                    f"Received {num_work_begin_received} work_begins so far."
                )
                if num_work_begin_received == self._num_processes:
                    reset_stats()
                    inform("Reset sim stats.")
                    if self._switch_and_checkpoint:
                        # Opt-in mode: warm up under the starting (Timing) core,
                        # then switch to the detailed (O3) core, take a
                        # checkpoint, and CONTINUE running (do NOT end the sim).
                        if can_switch:
                            processor.switch()
                            inform("Switched to the detailed processor.")
                        self._reacted_yet = True
                        if self._take_checkpoint:
                            take_checkpoint(self._checkpoint_path)
                            inform(
                                f"Took a checkpoint in {self._checkpoint_path}."
                            )
                            self._after_checkpoint(board)
                        self._mss_flag += 1
                        board.setMSSFlag(self._mss_flag)
                        yield (
                            SimStep.REMAINING_TIME
                            if not self._sample_stats
                            else self._sample_period
                        )
                    elif self._take_checkpoint:
                        self._mss_flag += 1
                        board.setMSSFlag(self._mss_flag)
                        self._reacted_yet = True
                        take_checkpoint(self._checkpoint_path)
                        inform(
                            f"Took a checkpoint in {self._checkpoint_path}."
                        )
                        self._after_checkpoint(board)
                        inform(
                            "Set `_reacted_yet` to True although "
                            "it's probably not going to be used."
                        )
                        yield SimStep.STOP
                    else:
                        if can_switch:
                            processor.switch()
                            inform("Switched to the next processor.")
                        self._reacted_yet = True
                        self._mss_flag += 1
                        board.setMSSFlag(self._mss_flag)
                        yield (
                            SimStep.REMAINING_TIME
                            if not self._sample_stats
                            else self._sample_period
                        )
                else:
                    yield SimStep.REMAINING_TIME
            while True:
                inform("Received an extra work_begin. Ignoring.")
                yield SimStep.REMAINING_TIME

        def handle_work_end(board):
            processor = board.get_processor()
            assert processor.get_num_cores() >= self._num_processes
            num_work_end_received = 0

            while self._num_regions_skipped < self._num_regions_to_skip:
                inform("Received a work_end.")
                num_work_end_received += 1
                inform(f"Received {num_work_end_received} work_ends so far.")
                inform(
                    f"Have skipped {self._num_regions_skipped} regions so far."
                )
                if num_work_end_received % self._num_processes == 0:
                    inform(
                        "This work_end marks the end of the this current region."
                    )
                    self._num_regions_skipped += 1
                    self._mss_flag += 1
                    board.setMSSFlag(self._mss_flag)
                yield SimStep.REMAINING_TIME

            inform("Inside the desired region.")
            inform("Resetting the count of received work_ends.")
            num_work_end_received = 0
            not_dumped_yet = True
            while not_dumped_yet:
                inform("Received a work_end.")
                num_work_end_received += 1
                inform(f"Received {num_work_end_received} work_ends so far.")
                if num_work_end_received == self._num_processes:
                    dump_stats()
                    inform("Dumped sim stats.")
                    not_dumped_yet = False
                    self._mss_flag += 1
                    board.setMSSFlag(self._mss_flag)
                    if self._continue_after_work_end:
                        # TEMPORARY (OSU) BYPASS: do NOT stop at roi_end. OSU's
                        # C printf output to board.terminal is block-buffered
                        # and only flushes when the process exits (after
                        # roi_end -> omb_mpi_finalize -> return). Stopping here
                        # loses the entire results table. Keep running so the
                        # program exits and flushes; the OSU table then appears
                        # in board.terminal and you can kill the run. Stats are
                        # already dumped above, so the metric is captured.
                        # PROPER FIX (next image rebuild): fflush(stdout) right
                        # before roi_end_() in mpi_exec_main.c, or move roi_end_
                        # after the output is flushed.
                        inform("OSU bypass: not stopping at work_end; letting "
                               "the process exit so its output flushes.")
                        yield SimStep.REMAINING_TIME
                    else:
                        yield SimStep.STOP
                else:
                    yield (
                        SimStep.REMAINING_TIME
                        if not self._sample_stats
                        else self._sample_period
                    )
            raise RuntimeError(
                "Did not expect a work_end. "
                f"Have already received {num_work_end_received} "
                "after entering the desired region."
            )

        return {
            ExitEvent.EXIT: handle_exit(),
            ExitEvent.MAX_TICK: handle_max_tick(),
            ExitEvent.WORKBEGIN: handle_work_begin(board),
            ExitEvent.WORKEND: handle_work_end(board),
        }


class FSWorkloadWrapper:
    @staticmethod
    def parse_args(args):
        raise NotImplementedError

    def __init__(
        self,
        cwd: str,
        binary_name: str,
        num_processes: int = 1,
        num_regions_to_skip: int = 0,
    ):
        self._cwd = cwd
        self._binary_name = binary_name
        self._num_processes = num_processes
        self._num_regions_to_skip = num_regions_to_skip
        self._exit_handler = None

    def get_mss_flag(self):
        return 1

    def generate_cmdline(self):
        return (
            "#! /bin/bash\n\n"
            "# WILLADDED\n"
            'PASS="12345"\n'
            'NEW_HOSTNAME="gem5-node"\n'
            "echo $PASS | sudo -S hostname $NEW_HOSTNAME\n"
            "# 1. Map the hostname to avoid sudo/MPI resolution hangs\n"
            'echo "127.0.0.1 localhost $NEW_HOSTNAME" | echo $PASS | sudo -S tee /etc/hosts > /dev/null\n'
            "# 2. Force the loopback interface up\n"
            "echo $PASS | sudo -S ip link set lo up\n"
            "# 3. Check if any other interfaces exist (eth0, etc.)\n"
            "ip link show\n"
            + self._generate_pool_setup()
            + "# DEDDALLIW\n"
            "# Disabling ASLR.\n"
            'echo "12345" | sudo -S sysctl -w kernel.randomize_va_space=0\n\n'
            'echo "12345" | sudo -S cat /sys/devices/system/node/node*/distance\n'
            'echo "12345" | sudo -S numactl --hardware\n'
            'which mpicc\n'
            'which mpirun\n'
            'filefrag -v /mnt/pmem/ompi-shm'
            "# Waiting for 10 minutes to make sure all services have started.\n"
            "# This will reduce interference with the workload.\n"
            'echo "Waiting for 120 seconds for services to start."\n'
            "sleep 120\n"
            'echo "Wait is over."\n\n'
            "# Changing directory to the right cwd.\n"
            "# WILLADDED\n"
            # "cd workloads/annotate\n"
            # "make native\n"
            # "cd ../..\n"
            # f"cd {self._cwd}\n\n"
            # "make native\n"
            # "ls\n\n"
            # "cd ../../\n"
            "# DEDDALLIW\n"
            f"cd {self._cwd}\n\n"
            "# Dumping the object file to a text file.\n"
            'echo "[guest] Dumping the object file to process_info.txt..."\n'
            'echo "objdump" >> process_info.txt\n'
            f"objdump -S {self._binary_name} >> process_info.txt\n\n"
            "# Creating the directory for mmap_done.\n"
            f"mkdir -p {self._cwd}/mmap_done\n"
            "# Writing 0 to the mmap_done.txt file to indicate that mmap is not done yet.\n"
            f"echo 0 > {self._cwd}/mmap_done/mmap_done.txt\n\n"
            "# Exporting MMAP_DONE_PATH.\n"
            f"export MMAP_DONE_PATH={self._cwd}/mmap_done/mmap_done.txt\n"
            "# Exporting PID_DUMP_PATH.\n"
            f"export PID_DUMP_PATH={self._cwd}/pids\n\n"
            "# Running the command to launch workload.\n"
            f"{self._generate_cmdline()} &\n"
            "WL_PID=$!\n\n"
            f"# Storing process mmap to host.\n"
            "# Waiting for the PID_DUMP_PATH to be created.\n"
            "while true; do\n"
            "\tif [[ -d $PID_DUMP_PATH ]]; then\n"
            "\t\tnum_files=$(find $PID_DUMP_PATH -maxdepth 1 -name 'pid_*' | wc -l)\n"
            f"\t\tif [[ $num_files -eq {self._num_processes} ]]; then\n"
            "\t\t\tbreak\n"
            "\t\tfi\n"
            "\tfi\n"
            "\tsleep 0.0625\n"
            "done\n\n"
            "# Detecting all pids of the workload.\n"
            "RANK_PIDS=()\n"
            "for file in $PID_DUMP_PATH/pid_*; do\n"
            "\tpid=${file##*/pid_}\n"
            "\tRANK_PIDS+=($pid)\n"
            "done\n\n"
            "# Writing of the mmap of each pid to a text file on guest.\n"
            "for pid in ${RANK_PIDS[@]}; do\n"
            '\techo "PID: $pid" >> process_info.txt\n'
            '\techo "12345" | sudo -S cat /proc/$pid/maps >> process_info.txt\n'
            "done\n"
            "gem5-bridge --addr=0x10010000 writefile process_info.txt\n\n"
            "# Writing 1 to the mmap_done.txt file to indicate that mmap is done.\n"
            "echo 1 > $MMAP_DONE_PATH\n"
            "# Waiting for the workload to finish (wait on its PID so that\n"
            "# its exit code is returned; a bare `wait` always returns 0).\n"
            'echo "End of script"\n'
            "wait $WL_PID\n"
            "ret=$?\n"
            'echo "Workload finished with exit code $ret"\n'
            "if [ $ret -ne 0 ]; then\n"
            '\techo "Workload failed! Checking dmesg..."\n'
            '\techo "12345" | sudo -S dmesg | tail -n 50\n'
            "fi\n"
        )

    def _generate_pool_setup(self):
        """Guest commands that prepare the memory pool: an fsdax namespace
        mounted at /mnt/pmem, holding vader's backing directory."""
        return (
            "# Build fsdax device\n"
            "echo 12345 | sudo -S sh -c 'mount -o remount,rw /'\n"
            "echo 12345 | sudo -S sh -c 'ndctl create-namespace -f -e namespace0.0 -m fsdax || true'\n"
            "# Verify DAX flag (reading usually doesn't require root)\n"
            "echo 12345 | sudo -S sh -c 'ls -l /sys/block/pmem0/queue/dax || true'\n"
            "echo 12345 | sudo -S sh -c 'cat /sys/block/pmem0/queue/dax || true'\n"
            "echo 12345 | sudo -S sh -c 'mkfs.ext4 -F /dev/pmem0 || true'\n"
            "echo 12345 | sudo -S sh -c 'mkdir -p /mnt/pmem || true'\n"
            "echo 12345 | sudo -S sh -c 'mount -o dax /dev/pmem0 /mnt/pmem || true'\n"
            "echo 12345 | sudo -S sh -c 'mkdir -p /mnt/pmem/ompi-shm || true'\n"
            "echo 12345 | sudo -S sh -c 'chown gem5:gem5 /mnt/pmem/ompi-shm || true'\n"
            "echo 12345 | sudo -S sh -c 'chmod 777 /mnt/pmem/ompi-shm || true'\n"
        )

    def _generate_cmdline(self):
        raise NotImplementedError

    def generate_id_dict(self):
        raise NotImplementedError

    def generate_id_string(self):
        ret_id = ""
        for key, value in self.generate_id_dict().items():
            ret_id += f"{key.upper()}.{value}-"
        return ret_id[:-1]

    def _create_exit_event_handler(
        self,
        sample_stats: bool,
        sample_period: str,
        take_checkpoint: bool,
        restore_checkpoint: bool,
        checkpoint_path: Optional[Union[str, Path]],
        switch_and_checkpoint: bool = False,
    ):
        self._exit_handler = ExitEventHandlerWrapper(
            sample_stats,
            sample_period,
            self._num_regions_to_skip,
            take_checkpoint,
            restore_checkpoint,
            checkpoint_path,
            switch_and_checkpoint,
        )

    def get_exit_event_handler(
        self,
        board: AbstractBoard,
        sample_stats: bool,
        sample_period: str,
        take_checkpoint: bool,
        restore_checkpoint: bool,
        checkpoint_path: Optional[Union[str, Path]],
        switch_and_checkpoint: bool = False,
        write_checkpoint_manifest: bool = False,
    ):
        self._create_exit_event_handler(
            sample_stats,
            sample_period,
            take_checkpoint,
            restore_checkpoint,
            checkpoint_path,
            switch_and_checkpoint,
        )
        if self._exit_handler is None:
            raise RuntimeError("Failed to create an exit event handler.")
        if write_checkpoint_manifest:
            self._exit_handler._on_checkpoint = self._write_checkpoint_manifest
        return self._exit_handler.get_exit_event_handler(board)

    def _write_checkpoint_manifest(
        self, checkpoint_path: Path, board: AbstractBoard
    ) -> None:
        """Opt-in: write a checkpoint_manifest.json next to m5.cpt.

        Board-specific getters from upstream SIFT gem5 (get_kernel_path,
        get_disk_image_path, get_bootloader_path, get_checkpoint_path,
        getMSSFlag, is_kvm_core) are probed defensively so this remains safe
        even before those methods are ported to the local gem5 tree.
        """
        def _call_opt(obj, name, default=None):
            fn = getattr(obj, name, None)
            return fn() if callable(fn) else default

        restored_from = _call_opt(board, "get_checkpoint_path")
        mss_flag = _call_opt(
            board,
            "getMSSFlag",
            getattr(self._exit_handler, "_mss_flag", None),
        )
        cores = board.get_processor().get_cores()
        kvm = any(
            getattr(core, "is_kvm_core", lambda: False)() for core in cores
        )
        memory_size = _call_opt(board.get_memory(), "get_size")

        manifest = write_manifest(
            checkpoint_path,
            artifacts={
                "kernel": _call_opt(board, "get_kernel_path"),
                "disk_image": _call_opt(board, "get_disk_image_path"),
                "bootloader": _call_opt(board, "get_bootloader_path"),
            },
            workload=self.generate_id_dict(),
            variant=self.get_variant().value,
            kvm=kvm,
            memory_size=memory_size,
            mss_flag=mss_flag,
            restored_from=(
                None
                if restored_from is None
                else str(Path(restored_from).resolve())
            ),
            **self.checkpoint_state(),
        )
        inform(f"Wrote {manifest}.")

    def read_checkpoint_manifest(self, checkpoint_path: Path) -> dict:
        """Read and validate checkpoint_manifest.json against this workload."""
        manifest = read_manifest(checkpoint_path)
        if manifest.get("workload", {}).get("name") == "boot":
            expected = {"variant": self.get_variant().value}
        else:
            expected = {"workload": self.generate_id_dict()}
        for key, value in expected.items():
            if manifest.get(key) != value:
                raise ValueError(
                    f"{checkpoint_path} was taken with {key}={manifest.get(key)}, "
                    f"but this workload has {key}={value}."
                )
        return manifest

    def restore_checkpoint_manifest(
        self,
        manifest: dict,
        board: AbstractBoard,
        checkpoint_path: Optional[Union[str, Path]] = None,
    ) -> None:
        """Opt-in: restore exit-handler state, MSS flag, and any saved
        insights snippet from a checkpoint manifest."""
        if self._exit_handler is not None and "exit_handler" in manifest:
            self._exit_handler.set_state(manifest["exit_handler"])

        mss_flag = manifest.get("mss_flag")
        if mss_flag is not None:
            set_mss = getattr(board, "set_mss_flag", None) or getattr(
                board, "setMSSFlag", None
            )
            if callable(set_mss):
                set_mss(mss_flag)

        if checkpoint_path is None:
            get_ckpt = getattr(board, "get_checkpoint_path", None)
            if callable(get_ckpt):
                checkpoint_path = get_ckpt()

        if checkpoint_path is not None:
            ckpt_dir = Path(checkpoint_path)
            for name in (MANIFEST_NAME, SNIPPET_NAME, "process_info.txt"):
                if (ckpt_dir / name).exists():
                    shutil.copy(
                        ckpt_dir / name, get_outdir() / f"checkpoint_{name}"
                    )
            if (ckpt_dir / SNIPPET_NAME).exists():
                self.add_workload_insights(
                    board, (ckpt_dir / SNIPPET_NAME).read_text()
                )
                inform(f"Registered the insights in {SNIPPET_NAME}.")

    def add_workload_insights(
        self, board: AbstractBoard, snippet: Optional[str] = None
    ) -> None:
        """Register `snippet` (see workload_insights.py) with the board's
        processor if supported; a no-op when `snippet` is None."""
        if snippet is None:
            return
        processor = board.get_processor()
        if not hasattr(processor, "add_function_info"):
            warn(
                "Processor does not support add_function_info; "
                "skipping workload insights registration."
            )
            return
        access_sites, indirect_chains = process_snippet(snippet)
        for func_name, info in access_sites.items():
            processor.add_function_info(
                func_name,
                info["ret"],
                [site.label() for site in info["access_sites"]],
                [site.pc() for site in info["access_sites"]],
            )
        for indirect_chain in indirect_chains:
            name = (
                f"{indirect_chain[-1].label()}[{indirect_chain[0].label()}]"
                f"{indirect_chain[-1].label_version()}"
            )
            processor.add_indirect_chain(
                name, [inst.pc() for inst in indirect_chain]
            )
            for inst in indirect_chain:
                if inst.has_override():
                    processor.add_reg_index_override(inst.override())

    def needs_hov_mem(self) -> bool:
        return False

    def get_variant(self) -> WorkloadVariant:
        """The variant of this workload; ref-only workloads are ref."""
        return getattr(self, "_variant", WorkloadVariant.REF)

    def get_disk_image_path(self) -> Path:
        """Default upstream disk image path for this workload's variant."""
        return Path(DISK_IMAGES[self.get_variant()])

    @staticmethod
    def checkpoint_artifact_path(manifest: dict, role: str) -> Path:
        """Validated path of a checkpoint artifact recorded in `manifest`."""
        return artifact_path(manifest, role)

    def checkpoint_state(self) -> dict:
        """State stored in the checkpoint manifest and restored on resume."""
        return {
            "num_regions_to_skip": self._num_regions_to_skip,
            "exit_handler": (
                self._exit_handler.get_state()
                if self._exit_handler is not None
                else {}
            ),
        }


class FSMPIWorkloadWrapper(FSWorkloadWrapper):
    def __init__(
        self,
        cwd: str,
        binary_name: str,
        num_processes: int,
        num_regions_to_skip: int = 0,
        mpi: str = "vader",
        cmpi_cell_size: int = 0,
        cmpi_dax_size: Optional[str] = None,
    ):
        super().__init__(cwd, binary_name, num_processes, num_regions_to_skip)
        if mpi not in _MPI_CHOICES:
            raise ValueError(f"mpi must be one of {_MPI_CHOICES}, got {mpi!r}")
        # Which MPI stack the baseline wrappers launch (see _MPI_CHOICES).
        # Subclasses that support cMPI pick their cwd and launch line from it.
        self._mpi = mpi
        self._cmpi_cell_size = cmpi_cell_size
        self._cmpi_dax_size = cmpi_dax_size

    def _generate_pool_setup(self):
        if self._mpi != "cmpi":
            return super()._generate_pool_setup()
        # Same devdax namespace as the HACXL devdax runs (see
        # MPINPBHardwareBufferWrapper._generate_device_setup).
        return (
            "# Build devdax device for cMPI (cxl_shm.c mmaps /dev/dax0.0).\n"
            "echo 12345 | sudo -S sh -c 'mount -o remount,rw /'\n"
            "echo 12345 | sudo -S sh -c 'ndctl create-namespace -f -e namespace0.0 -m devdax --map=mem --align=2m'\n"
            f"echo 12345 | sudo -S sh -c 'chmod 666 {_CMPI_DAX_PATH} || true'\n"
            "echo 'devdax setup:'\n"
            "echo 12345 | sudo -S sh -c 'ndctl list || true'\n"
            "echo 12345 | sudo -S sh -c 'ls -l /dev/dax* || true'\n"
            "# Device size for CXL_SHM_DAX_SIZE (see _cmpi_mpiexec_command). The\n"
            "# dax bus and the dax_pmem_compat class put it in different places.\n"
            "ls -d /sys/bus/dax/devices/dax0.0 /sys/class/dax/dax0.0 2>&1\n"
            "CMPI_DAX_BYTES=$(cat /sys/bus/dax/devices/dax0.0/size "
            "/sys/class/dax/dax0.0/size 2>/dev/null | head -1)\n"
            'echo "cMPI devdax size: ${CMPI_DAX_BYTES:-unknown}"\n'
        )

    def _cmpi_mpiexec(self, workload_cmd: str) -> str:
        return _cmpi_mpiexec_command(
            self._num_processes, workload_cmd,
            self._cmpi_cell_size, self._cmpi_dax_size,
        )

    def _mpi_id_dict(self):
        """Extra id fields for non-default MPI stacks (vader ids unchanged)."""
        if self._mpi == "vader":
            return {}
        ret = {"mpi": self._mpi}
        if self._cmpi_cell_size:
            ret["cmpi-cell-size"] = self._cmpi_cell_size
        return ret

    @staticmethod
    def _pmix_mca_prefix():
        """Env-var prefix forcing a PMIx gds component into the guest mpirun.

        This Python wrapper is the gem5 CONFIG script: it runs on the x86 host
        and emits the ARM guest's shell command as text. If the host launch
        environment (set by the run .sh via `export PMIX_MCA_gds=...`, preserved
        because `helper` just execs the gem5 binary) carries PMIX_MCA_gds, we
        bake the LITERAL `PMIX_MCA_gds=<val> ` onto the guest mpirun line. Nothing
        is propagated across the host->guest boundary at runtime -- the guest
        just runs the literal natively -- so the host/guest arch difference is
        irrelevant (same as the --mca flags, which are also host-generated text).

        mpirun is the PMIx-server HNP and all ranks are its local children, so
        the value reaches server and clients alike. `gds=hash` makes every rank
        keep its OWN in-process copy of the modex/job data instead of the
        shared-memory dstore (ds12/ds21), whose r--s segments are physically
        shared across the simulated hosts -- the clean read-only lines that
        otherwise pay the coherency tax. Read at MPI_Init (before roi_begin), so
        it is baked into the checkpoint; each gds variant needs its OWN take.
        Empty when unset, so existing runs are unaffected.
        """
        val = os.environ.get("PMIX_MCA_gds", "").strip()
        if val:
            print(f"[pmix-gds] host env PMIX_MCA_gds={val} detected -> baking "
                  f"'PMIX_MCA_gds={val} ' onto the guest mpirun "
                  f"(gds=hash => per-process modex store, no shared dstore segment).",
                  flush=True)
            return f"PMIX_MCA_gds={val} "
        print("[pmix-gds] PMIX_MCA_gds not set in host env -> guest mpirun "
              "unchanged (PMIx picks the default shared-memory dstore).",
              flush=True)
        return ""

    def _create_exit_event_handler(
        self,
        sample_stats: bool,
        sample_period: str,
        take_checkpoint: bool,
        restore_checkpoint: bool,
        checkpoint_path: Optional[Union[str, Path]],
        switch_and_checkpoint: bool = False,
    ):
        self._exit_handler = MPIExitEventHandlerWrapper(
            self._num_processes,
            sample_stats,
            sample_period,
            self._num_regions_to_skip,
            take_checkpoint,
            restore_checkpoint,
            checkpoint_path,
            switch_and_checkpoint,
            # OSU wrappers set this class attr True; NPB leaves it absent/False.
            continue_after_work_end=getattr(
                self, "_continue_after_work_end", False),
        )


class BootWrapper(FSWorkloadWrapper):
    class BootExitEventHandlerWrapper(ExitEventHandlerWrapper):
        def __init__(
            self,
            take_checkpoint: bool = False,
            checkpoint_path: Optional[Union[str, Path]] = None,
        ):
            super().__init__(
                sample_stats=False,
                sample_period="none",
                take_checkpoint=take_checkpoint,
                restore_checkpoint=False,
                num_regions_to_skip=0,
                checkpoint_path=checkpoint_path,
            )

        def _get_exit_event_handler(self, board):
            def handle_exit():
                inform("Received an exit.")
                inform("It's from gem5_init.sh.")
                inform("Continuing simulation past gem5_init.sh.")
                yield SimStep.REMAINING_TIME
                inform("Received an exit.")
                inform("It's from after_boot.sh.")
                if self._take_checkpoint:
                    inform("Taking a checkpoint")
                    take_checkpoint(self._checkpoint_path)
                    self._after_checkpoint(board)
                    yield SimStep.STOP
                else:
                    inform("Continuing simulation past after_boot.sh.")
                    yield SimStep.REMAINING_TIME
                warn("Received an unexpected exit.")
                yield SimStep.STOP

            return {
                ExitEvent.EXIT: handle_exit(),
            }

    @staticmethod
    def parse_args(args):
        parser = argparse.ArgumentParser()
        parser.add_argument(
            "--variant",
            type=str,
            required=False,
            default="ref",
            choices=[variant.value for variant in WorkloadVariant],
        )
        parsed_args = parser.parse_args(args)
        return [WorkloadVariant(parsed_args.variant)]

    def __init__(self, variant: WorkloadVariant = WorkloadVariant.REF):
        super().__init__("/home/gem5", "", 1)
        self._variant = variant

    def generate_cmdline(self):
        return (
            "#! /bin/bash\n\n"
            f'# Disabling ASLR.\necho "12345" | sudo -S sysctl -w kernel.randomize_va_space=0\n\n'
            f"# Changing directory to the right cwd.\ncd {self._cwd}\n"
        )

    def _generate_cmdline(self):
        raise NotImplementedError

    def get_write_mmap_cmd(self):
        raise NotImplementedError

    def _create_exit_event_handler(
        self,
        sample_stats,
        sample_period,
        take_checkpoint,
        restore_checkpoint,
        checkpoint_path,
        switch_and_checkpoint=False,
    ):
        inform(
            "BootCommandWrapper ignores `sample_stats` and `sample_period`."
        )
        self._exit_handler = BootWrapper.BootExitEventHandlerWrapper(
            take_checkpoint=take_checkpoint,
            checkpoint_path=checkpoint_path,
        )

    def generate_id_dict(self):
        return {"name": "boot"}

    def needs_hov_mem(self) -> bool:
        return self._variant == WorkloadVariant.HOV

    @staticmethod
    def id_string_for(variant: WorkloadVariant) -> str:
        return f"NAME.boot-VARIANT.{variant.value}" 


class MPIBenchWrapper(FSMPIWorkloadWrapper):
    @staticmethod
    def parse_args(args):
        parser = argparse.ArgumentParser()
        parser.add_argument("--num-processes", type=int, required=True)
        parser.add_argument("--use-sve", type=str, required=True)

        parsed_args = parser.parse_args(args)
        return [parsed_args.num_processes, parsed_args.use_sve]

    def __init__(
        self,
        num_processes: int,
        use_sve: Union[bool, int, str],
    ):
        binary_name = (
            "mpi_bench_gem5_sve"
            if try_convert_bool(use_sve)
            else "mpi_bench_gem5"
        )
        super().__init__(
            "/home/gem5/workloads/mpi_bench", binary_name, num_processes
        )
        self._use_sve = try_convert_bool(use_sve)

    def _generate_cmdline(self):
        workload_cmd = f"./{self._binary_name} index.txt data.txt"
        return _mpirun_command_template.format(
            num_processes=self._num_processes, workload_cmd=workload_cmd
        )

    def generate_id_dict(self):
        return {
            "name": "mpi-bench",
            "use-sve": self._use_sve,
            "num-processes": self._num_processes,
        }


class BransonWrapper(FSMPIWorkloadWrapper):
    _base_input_path = "/home/gem5/workloads/branson/inputs"
    _input_translator = {
        "hohlraum_single": "3D_hohlraum_single_node.xml",
        "hohlraum_single_shrunk": "3D_hohlraum_single_node_shrunk.xml",
        "hohlraum_multi": "3D_hohlraum_multi_node.xml",
        "hohlraum_multi_shrunk": "3D_hohlraum_multi_node_shrunk.xml",
        "cube_decomp": "cube_decomp_test.xml",
    }

    snippet = """
offset: aaaaaaaa0000
func transport_photon:
    e404:   ldp@0       w20, w3, [x27]      label:  phtn                main
    e410:   sub         w5, w20, w4
    e424:   umaddl      x20, w5, w1, x2
    e470:   ldr         d12, [x20, #152]    label:  cell                main

    e584: ldr  x3, [sp, #176]               label:  phtn                main
    e590: lsl  x5, x3, #4
    e594: add  x6, x28, x5
    e5ac: ldr  d6,  [x6,  #8]               label: cell_tallies         main
ret e658

func main
ret b17c
"""

    @staticmethod
    def parse_args(args):
        parser = argparse.ArgumentParser()
        parser.add_argument("--num-processes", type=int, required=True)
        parser.add_argument(
            "--input-name",
            type=str,
            required=True,
            choices=BransonWrapper._input_translator.keys(),
        )

        parsed_args = parser.parse_args(args)
        return [
            parsed_args.num_processes,
            parsed_args.input_name,
        ]

    def __init__(
        self,
        num_processes: int,
        input_name: str,
        variant: WorkloadVariant = WorkloadVariant.REF,
    ):
        super().__init__(
            "/home/gem5/workloads/branson/build",
            f"BRANSON_{variant.value}",
            num_processes,
        )
        self._variant = variant
        self._input_name = BransonWrapper._input_translator[input_name]
        self._input_path = (
            f"{BransonWrapper._base_input_path}/{self._input_name}"
        )
        self._access_sites, self._indirect_chains = process_snippet(
            BransonWrapper.snippet
        )

    def _generate_cmdline(self):
        workload_cmd = f"./{self._binary_name} {self._input_path}"
        return _mpirun_command_template.format(
            num_processes=self._num_processes, workload_cmd=workload_cmd
        )

    def generate_id_dict(self):
        return {
            "name": "branson",
            "num-processes": self._num_processes,
            "input": self._input_name,
        }

    def add_workload_insights(self, board: AbstractBoard) -> None:
        processor = board.get_processor()
        for func_name, info in self._access_sites.items():
            labels = [site.label() for site in info["access_sites"]]
            pcs = [site.pc() for site in info["access_sites"]]
            processor.add_function_info(
                func_name,
                info["ret"],
                labels,
                pcs,
            )

        for indirect_chain in self._indirect_chains:
            name = f"{indirect_chain[-1].label()}[{indirect_chain[0].label()}]{indirect_chain[-1].label_version()}"
            processor.add_indirect_chain(
                name, [inst.pc() for inst in indirect_chain]
            )

            for override in [
                inst.override()
                for inst in indirect_chain
                if inst.has_override()
            ]:
                processor.add_reg_index_override(override)


def _hpcg_workload_cmd(binary_name: str, nx: int, ny: int, nz: int,
                       rt: int, npx: Optional[int] = None,
                       npy: Optional[int] = None,
                       npz: Optional[int] = None) -> str:
    """xhpcg argv shared by the vader and cxlbuf HPCG wrappers.

    Geometry/runtime go on the COMMAND LINE (--nx/--ny/--nz/--rt), not via
    hpcg.dat. The old echo'd dat file was silently ignored: ReadHpcgDat skips
    the first two lines as headers, and bash echo does not interpret \\n, so
    the single-line file was consumed as "header" and every run fell back to
    nx=ny=nz=16, 1800s. CLI args are parsed identically by every rank
    (init.cpp cparams) and bypass the file.

    NOTE dims are the LOCAL grid PER RANK, and each must be >= 16 and
    divisible by 8 (3 levels of MG coarsening). rt=0 selects HPCG's
    quickPath: minimal pre-ROI validation/timing phases and exactly one timed
    CG set -- which is all the sim measures anyway (checkpoint at the set's
    roi_begin, stop at its roi_end).

    npx/npy/npz force the PROCESS grid (init.cpp cparams); their product must
    equal the rank count. Left out (None), HPCG factors the rank count itself.
    """
    cmd = f"./{binary_name} --nx={nx} --ny={ny} --nz={nz} --rt={rt}"
    for flag, value in (("npx", npx), ("npy", npy), ("npz", npz)):
        if value is not None:
            cmd += f" --{flag}={value}"
    return cmd


def _hpcg_env_exports(roi_warm: Optional[int]) -> str:
    """Env knobs for the per-kernel HPCG binaries, exported in the readfile
    shell before mpirun (local ranks inherit them, as with the graph500
    knobs). main() reads HPCG_ROI_WARM when it arms the ROI, before the
    checkpoint, so the value is baked into each take.

    HPCG_ROI_WARM=W (hpcg/src/hpcg_roi.hpp): the checkpointed kernel call and
    the next W-1 finest-level calls run as cache warm-up after a restore (the
    take has no caches, so the restore starts cold); then a barrier, a stats
    reset from rank 0, and the measured call. None exports nothing, which the
    binary treats as W = 0: upstream behaviour, the first call is measured.
    """
    if roi_warm is None:
        return ""
    if roi_warm < 0:
        raise ValueError(f"roi_warm must be >= 0, got {roi_warm}")
    return (
        "# HPCG knobs (see _hpcg_env_exports).\n"
        f"export HPCG_ROI_WARM={roi_warm}\n"
    )


class HPCGWrapper(FSMPIWorkloadWrapper):
    snippet = """
offset: aaaaaaaa0000
func ComputeSPMV_ref
    21880:  ldrsw   x1, [x4, x0, lsl #2]        label:  cur_inds        main
    2188c:  ldr     d1, [x5, x1, lsl #3]        label:  xv              main
ret 218bc

func ComputeSYMGS_ref
    21990:  ldrsw x2, [x7, x0, lsl #2]          label:  currColInd      main
    2199c:  ldr   d1, [x1, x2, lsl #3]          label:  xv@0            main

    219f0:  ldrsw x2, [x6, x0, lsl #2]          label:  currColInd      main
    219fc:  ldr   d1, [x1, x2, lsl #3]          label:  xv@1            main
ret 21a34

func ComputeRestriction_ref
    21f20:  ldrsw x1, [x6, x0, lsl #2]          label:  f2c             main
    21f24:  ldr   d0, [x4, x1, lsl #3]          label:  rf              main

    21f20:  ldrsw x1, [x6, x0, lsl #2]          label:  f2c             main
    21f28:  ldr   d1, [x3, x1, lsl #3]          label:  Axf             main
ret 21f44

func ComputeProlongation_ref
    21ec8:  ldrsw x1, [x5, x0, lsl #2]          label:  f2c             main
    21ed4:  ldr   d0, [x2, x1, lsl #3]          label:  xfv             main
ret 21eec
"""

    @staticmethod
    def parse_args(args):
        parser = argparse.ArgumentParser()
        parser.add_argument("--num-processes", type=int, required=True)
        parser.add_argument("--dim-x", type=int, required=True)
        parser.add_argument("--dim-y", type=int, required=True)
        parser.add_argument("--dim-z", type=int, required=True)
        parser.add_argument("--seconds", type=int, required=True)
        parser.add_argument("--kernel", type=str, default=None)
        parser.add_argument(
            "--variant", type=str, default="ref", choices=["ref", "hov"]
        )
        # Cache warm-up calls before the measured kernel call; see
        # _hpcg_env_exports. Only the per-kernel binaries (--kernel) use it.
        parser.add_argument("--roi-warm", type=int, default=None)
        # Forced process grid (product = --num-processes); see
        # _hpcg_workload_cmd.
        parser.add_argument("--npx", type=int, default=None)
        parser.add_argument("--npy", type=int, default=None)
        parser.add_argument("--npz", type=int, default=None)

        parsed_args = parser.parse_args(args)
        return [
            parsed_args.num_processes,
            parsed_args.dim_x,
            parsed_args.dim_y,
            parsed_args.dim_z,
            parsed_args.seconds,
            parsed_args.kernel,
            WorkloadVariant(parsed_args.variant),
            parsed_args.roi_warm,
            parsed_args.npx,
            parsed_args.npy,
            parsed_args.npz,
        ]

    def __init__(
        self,
        num_processes: int,
        dim_x: int,
        dim_y: int,
        dim_z: int,
        seconds: int,
        kernel: Optional[str] = None,
        variant: WorkloadVariant = WorkloadVariant.REF,
        roi_warm: Optional[int] = None,
        npx: Optional[int] = None,
        npy: Optional[int] = None,
        npz: Optional[int] = None,
    ):
        if roi_warm is not None and kernel is None:
            raise ValueError(
                "roi_warm needs a per-kernel binary (kernel=...): the warm-up "
                "is implemented in hpcg_roi.hpp"
            )
        _hpcg_env_exports(roi_warm)  # validates roi_warm at construction
        grid = (npx, npy, npz)
        if any(n is not None for n in grid):
            if any(n is None for n in grid):
                raise ValueError("give all of npx, npy, npz or none of them")
            if npx * npy * npz != num_processes:
                raise ValueError(
                    f"npx*npy*npz = {npx * npy * npz} != num_processes "
                    f"= {num_processes}"
                )
        binary_name = (
            f"xhpcg_{kernel.lower()}_{variant.value}_gem5fs"
            if kernel is not None
            else "xhpcg"
        )
        super().__init__(
            "/home/gem5/workloads/hpcg/bin", binary_name, num_processes
        )
        self._x = dim_x
        self._y = dim_y
        self._z = dim_z
        self._secs = seconds
        self._kernel = kernel
        self._variant = variant
        self._roi_warm = roi_warm
        self._grid = grid

    def _generate_cmdline(self):
        # See _hpcg_workload_cmd for why CLI args replace hpcg.dat and the
        # dim/rt constraints.
        return _hpcg_env_exports(self._roi_warm) + _mpirun_command_template.format(
            num_processes=self._num_processes,
            workload_cmd=_hpcg_workload_cmd(
                self._binary_name, self._x, self._y, self._z, self._secs,
                *self._grid,
            ),
        )

    def generate_id_dict(self):
        d = {
            "name": "hpcg",
            "num-processes": self._num_processes,
            "dim-x": self._x,
            "dim-y": self._y,
            "dim-z": self._z,
            "set-time": self._secs,
        }
        if self._kernel is not None:
            d["kernel"] = self._kernel
            d["variant"] = self._variant.value
        # Only when set, so ids of runs without them are unchanged.
        if self._roi_warm is not None:
            d["roi-warm"] = self._roi_warm
        if self._grid[0] is not None:
            d["process-grid"] = "x".join(str(n) for n in self._grid)
        return d

    def needs_hov_mem(self) -> bool:
        return self._variant == WorkloadVariant.HOV


class UMEWrapper(FSMPIWorkloadWrapper):
    _base_input_path = "/home/gem5/workloads/UME/inputs"
    _input_translator = {
        "blake": ("blake/blake/blake", 1),
        "blakex128": ("blake/blake/blake.00128", 1),
        "pipe_3d": ("pipe_3d/pipe_3d/pipe_3d_00001", 8),
        "pipe_3dx2": ("pipe_3d/pipe_3d/pipe_3d_00001.00002", 8),
        "pipe_3dx4": ("pipe_3d/pipe_3d/pipe_3d_00001.00004", 8),
        "tgv": ("tgv/tgv/tgv_large_00001", 8),
    }
    _region_translator = {"gradzatz": 0, "gradzatz_invert": 1, "face_area": 2}

    gradzatz = """
offset: aaaaaaaa0000
func gradzatp:
    2d4bc:  ldr     w1, [x1, x0, lsl #2]    label:  c_to_p_map          main
    2d4c4:  sxtw    x6, w1
    2d4d4:  ldr     d0, [x7, x6, lsl #3]    label:  point_volume        gradzatp

    2d4bc:  ldr     w1, [x1, x0, lsl #2]    label:  c_to_p_map          main
    2d4d0:  smull   x1, w1, w12
    2d4f8:  ldr     q0, [x3, x1]            label:  point_gradient@0    main

    2d4bc:  ldr     w1, [x1, x0, lsl #2]    label:  c_to_p_map          main
    2d4d0:  smull   x1, w1, w12
    2d4ec:  add     x4, x3, x1
    2d50c:  ldr     d0, [x4, #16]           label:  point_gradient@1    main

    2d4e4:  ldr     w11, [x4, x0, lsl #2]   label:  c_to_z_map          main
    2d4fc:  ldr     d1, [x10, w11, sxtw #3] label:  zone_field          main
ret 2d628

func gradzatz:
    2dbac:  ldrsw   x1, [x1, x0, lsl #2]    label:  c_to_z_map          main
    2dbb4:  ldr     d0, [x20, x1, lsl #3]   label:  zone_volume@0       gradzatz

    2dd1c:  ldr     w1, [x1, x0, lsl #2]    label:  c_to_z_map          main
    2dd28:  ldr     d1, [x20, w1, sxtw #3]  label:  zone_volume@1       gradzatz

    2dd1c:  ldr     w1, [x1, x0, lsl #2]    label:  c_to_z_map          main
    2dd2c:  smull   x1, w1, w6
    2dd44:  ldr     q1, [x3, x1]            label:  zone_gradient@0     main

    2dd1c:  ldr     w1, [x1, x0, lsl #2]    label:  c_to_z_map          main
    2dd2c:  smull   x1, w1, w6
    2dd4c:  add	    x4, x3, x1
    2dd60:  ldr	    d1, [x4, #16]           label:  zone_gradient@1     main

    2dfd8:  ldr 	w2, [x2, x0, lsl #2]    label:  c_to_p_map          main
    2dfe8:  smull   x2, w2, w6
    2dff8:  ldr 	q3, [x5, x2]            label:  point_gradient@0    main

    2dd30:  ldr 	w2, [x2, x0, lsl #2]    label:  c_to_p_map          main
    2dd40:  smull   x2, w2, w6
    2dd48:  add	    x8, x5, x2
    2dd54:  ldr	    d2, [x8, #16]           label:  point_gradient@1    main
ret 2dea0

func main:
ret c134
"""

    gradzatz_invert = """
offset: aaaaaaaa0000
func gradzatp_invert:
    2c5f0:  ldr	    w3, [x17, x3, lsl #2]   label: c_to_z_map           main
    2c5fc:  ldr	    d2, [x9, w3, sxtw #3]   label: zone_field           main
ret 2c734

func gradzatz_invert:
    2ce00:  ldr 	w1, [x13, x1, lsl #2]   label:  c_to_p_map          main
    2ce08:  smull   x1, w1, w9
    2ce10:	ldr     q4, [x5, x1]            label:  point_gradient@0    main

    2ce00:  ldr 	w1, [x13, x1, lsl #2]   label:  c_to_p_map          main
    2ce08:  smull   x1, w1, w9
    2ce0c:  add 	x7, x5, x1
    2ce14:  ldr 	d5, [x7, #16]           label:  point_gradient@1    main
ret 2ce74

func main:
ret c134
"""

    face_area = """
offset: aaaaaaaa0000
func face_area:
    2bfa0:  ldrsw   x4, [x4, x2, lsl #2]    label:  s_to_f_map          main
    2bfd0:  ldr	    d3, [x0, x4, lsl #3]    label:  face_area           main

    2bfd4:  ldrsw   x6, [x8, x6]            label:  s_to_s2_map         main
    2bff0:  str     w9, [x20, x6, lsl #2]   label:  side_tag            face_area
ret 2c098

func main:
ret c134
"""
    snippet_translator = {
        "gradzatz": gradzatz,
        "gradzatz_invert": gradzatz_invert,
        "face_area": face_area,
    }

    @staticmethod
    def parse_args(args):
        parser = argparse.ArgumentParser()
        parser.add_argument(
            "--input-name",
            type=str,
            required=True,
            choices=UMEWrapper._input_translator.keys(),
        )
        parser.add_argument(
            "--region",
            type=str,
            required=True,
            choices=list(UMEWrapper._region_translator.keys()),
        )

        parsed_args = parser.parse_args(args)
        return [parsed_args.input_name, parsed_args.region]

    def __init__(
        self,
        input_name: str,
        region: str,
        variant: WorkloadVariant = WorkloadVariant.REF,
    ):
        input_file, num_processes = UMEWrapper._input_translator[input_name]
        binary_name = f"ume_mpi_{region}_{variant.value}"
        super().__init__(
            "/home/gem5/workloads/UME/build/src",
            binary_name,
            num_processes,
            0,
        )
        self._input_name = input_name
        self._input_file = input_file
        self._region_name = region
        self._variant = variant
        self._access_sites, self._indirect_chains = process_snippet(
            UMEWrapper.snippet_translator[region]
        )

    def get_mss_flag(self):
        if self._region_name == "gradzatz":
            return 1
        elif self._region_name == "gradzatz_invert":
            return 3
        elif self._region_name == "face_area":
            return 5

    def _generate_cmdline(self):
        workload_cmd = (
            f"./{self._binary_name} "
            f"{UMEWrapper._base_input_path}/{self._input_file}"
        )
        return _mpirun_command_template.format(
            num_processes=self._num_processes, workload_cmd=workload_cmd
        )

    def generate_id_dict(self):
        return {
            "name": "ume",
            "num-processes": self._num_processes,
            "input": self._input_name,
            "region": self._region_name,
        }

    def add_workload_insights(self, board: AbstractBoard) -> None:
        processor = board.get_processor()
        for func_name, info in self._access_sites.items():
            labels = [site.label() for site in info["access_sites"]]
            pcs = [site.pc() for site in info["access_sites"]]
            processor.add_function_info(
                func_name,
                info["ret"],
                labels,
                pcs,
            )

        for indirect_chain in self._indirect_chains:
            name = f"{indirect_chain[-1].label()}[{indirect_chain[0].label()}]{indirect_chain[-1].label_version()}"
            processor.add_indirect_chain(
                name, [inst.pc() for inst in indirect_chain]
            )

            for override in [
                inst.override()
                for inst in indirect_chain
                if inst.has_override()
            ]:
                processor.add_reg_index_override(override)


class NPBWrapper(FSWorkloadWrapper):

    @staticmethod
    def parse_args(args):
        parser = argparse.ArgumentParser()
        parser.add_argument("--workload", type=str, required=True)
        parser.add_argument("--size", type=str, required=True)

        parsed_args = parser.parse_args(args)
        return [parsed_args.workload, parsed_args.size]

    def __init__(
        self,
        workload: str,
        size: str,
    ):
        binary_name = f"{workload.lower()}.{size.upper()}.x"
        super().__init__(
            f"/home/gem5/workloads/NPB3.4-OMP/bin", f"{binary_name}"
        )
        self._workload = workload.lower()
        self._size = size.upper()

    def _generate_cmdline(self):
        return f"./{self._binary_name}"

    def generate_id_dict(self):
        return {"name": "npb", "workload": self._workload, "size": self._size}


class MPINPBWrapper(FSMPIWorkloadWrapper):
    # Binaries per MPI stack: the cMPI build lives in a sibling tree.
    _NPB_BIN_DIRS = {
        "vader": "/home/gem5/workloads/NPB3.4-MPI/bin",
        "cmpi": "/home/gem5/workloads/NPB3.4-MPI-cmpi/bin",
    }

    @staticmethod
    def parse_args(args):
        parser = argparse.ArgumentParser()
        parser.add_argument("--num-processes", type=int, required=True)
        parser.add_argument("--workload", type=str, required=True)
        parser.add_argument("--size", type=str, required=True)
        _add_mpi_args(parser)
        parser.add_argument("--vader-tune", type=str, default=None,
                            choices=list(_VADER_TUNE_MCA))

        parsed_args = parser.parse_args(args)
        return [
            parsed_args.num_processes,
            parsed_args.workload,
            parsed_args.size,
            parsed_args.mpi,
            parsed_args.cmpi_cell_size,
            parsed_args.cmpi_dax_size,
            parsed_args.vader_tune,
        ]

    def __init__(self, num_processes: int, workload: str, size: str,
                 mpi: str = "vader", cmpi_cell_size: int = 0,
                 cmpi_dax_size: Optional[str] = None,
                 vader_tune: Optional[str] = None):
        binary_name = f"{workload.lower()}.{size.upper()}.x"
        if mpi not in _MPI_CHOICES:
            raise ValueError(f"mpi must be one of {_MPI_CHOICES}, got {mpi!r}")
        super().__init__(
            self._NPB_BIN_DIRS[mpi], binary_name, num_processes,
            mpi=mpi, cmpi_cell_size=cmpi_cell_size,
            cmpi_dax_size=cmpi_dax_size,
        )
        self._num_processes = num_processes
        self._workload = workload.lower()
        self._size = size.upper()
        if vader_tune is not None and mpi != "vader":
            raise ValueError(f"vader_tune={vader_tune!r} only applies to mpi=vader")
        # None keeps the legacy launch line (_mpirun_command_template).
        self._vader_tune = vader_tune

    def _generate_cmdline(self):
        workload_cmd = f"./{self._binary_name}"
        if self._mpi == "cmpi":
            return self._cmpi_mpiexec(workload_cmd)
        if self._vader_tune is not None:
            return _vader_mpirun_command(self._num_processes, workload_cmd,
                                         self._vader_tune,
                                         self._pmix_mca_prefix())
        return _mpirun_command_template.format(
            num_processes=self._num_processes, workload_cmd=workload_cmd
        )

    def generate_id_dict(self):
        return {
            "name": "npb-mpi",
            "num-processes": self._num_processes,
            "workload": self._workload,
            "size": self._size,
            **({"vader-tune": self._vader_tune} if self._vader_tune else {}),
            **self._mpi_id_dict(),
        }


# The vader BASELINE wrappers for graph500/hpcg export NOTHING extra: like NPB
# and OSU, the binaries must be built with the SYSTEM mpicc (see
# install-benchmarks.sh) so they carry no RUNPATH, and the baseline then runs
# on the system OpenMPI + system vader by default (LD_LIBRARY_PATH unset).
#
# History (do not re-add custom-ompi exports here): the July-19 image built
# graph500/xhpcg with the CUSTOM mpicc, baking
# RUNPATH=/home/gem5/workloads/ompi/build-output/lib into the ELF. That forced
# the baseline onto the custom ompi's vader BTL -- a component nothing had ever
# exercised (custom ompi has only ever run cxlbuf) -- which segfaults every
# rank at MPI_Init. The identical annotated binary runs fine under gem5 on the
# cxlbuf device path, so the binary/annotations are exonerated; the bug is
# custom-vader. The device wrappers still select the custom stack via
# LD_LIBRARY_PATH in generate_cmdline (they need cxlbuf), which works with a
# system-built binary exactly as the NPB device runs already do.


def _graph500_env_exports(nbfs: int, warm_bfs: Optional[int] = None) -> str:
    """Env knobs shared by the vader and cxlbuf graph500 wrappers. Exported in
    the readfile shell before mpirun; all ranks are LOCAL (one OS), so mpirun's
    forked children inherit them -- same mechanism MMAP_DONE_PATH already uses.

    SKIP_VALIDATION is an official graph500 env var: it drops the per-root
    validate_result inside the ROI, leaving pure BFS + AML message traffic.
    NBFS caps the BFS-root count (stock main.c hard-codes 64, far too many to
    simulate). NBFS is honored ONLY by binaries built with the NBFS patch in
    workloads/graph500-graph500-3.0.0/src/main.c -- a stock binary silently
    runs all 64 roots, so check "Running BFS" lines in board.terminal.

    G500_WARM_BFS=W (also main.c): the first W roots inside the ROI are cache
    warm-up after a restore (the take has no caches); then a barrier and a
    stats reset from rank 0, so the final stats cover roots W..NBFS-1. main.c
    aborts at startup unless 0 <= W < NBFS. None exports nothing (W = 0).
    """
    exports = (
        "# Graph500 knobs (see _graph500_env_exports).\n"
        "export SKIP_VALIDATION=1\n"
        f"export NBFS={nbfs}\n"
    )
    if warm_bfs is not None:
        if not 0 <= warm_bfs < nbfs:
            raise ValueError(f"warm_bfs must be in [0, nbfs={nbfs}), got {warm_bfs}")
        exports += f"export G500_WARM_BFS={warm_bfs}\n"
    return exports


class MPIGraph500Wrapper(FSMPIWorkloadWrapper):
    """Graph500 v3.0.0 reference BFS over the STOCK BTLs (vader) -- the
    baseline analog of MPIGraph500HardwareBufferWrapper.

    ROI (src/main.c): roi_begin_ fires after graph generation, CSR
    construction, root selection, and one warm-up BFS (+ its validation);
    the ROI is the timed BFS loop over the roots; roi_end_ precedes the
    stats/SSSP section. Every rank calls roi_begin_/roi_end_ once, so the
    NPB checkpoint-at-work_begin / stop-at-work_end flow applies unchanged.

    graph500 requires a POWER-OF-TWO rank count (SIZE_MUST_BE_POWER_OF_TWO
    in common.h); 16 procs over 1/2/4 hosts is fine.
    """

    _G500_DIR = "/home/gem5/workloads/graph500-graph500-3.0.0/src"
    # Binaries per MPI stack: the cMPI build lives in a sibling tree.
    _G500_DIRS = {
        "vader": _G500_DIR,
        "cmpi": "/home/gem5/workloads/graph500-graph500-3.0.0-cmpi/src",
    }
    # Workload-name -> binary. roi_begin_/roi_end_ only bracket the BFS
    # kernel, so the sssp/custom variants still measure BFS unless main.c
    # grows more annotations; reference_bfs is the default experiment.
    _variant_translator = {
        "graph500": "graph500_reference_bfs",
        "graph500_bfs": "graph500_reference_bfs",
        "graph500_sssp": "graph500_reference_bfs_sssp",
        "graph500_custom": "graph500_custom_bfs",
    }

    @staticmethod
    def parse_args(args):
        parser = argparse.ArgumentParser()
        parser.add_argument("--num-processes", type=int, required=True)
        parser.add_argument(
            "--workload", type=str, default="graph500",
            choices=MPIGraph500Wrapper._variant_translator.keys(),
        )
        parser.add_argument("--scale", type=int, required=True)
        parser.add_argument("--edgefactor", type=int, default=16)
        parser.add_argument("--nbfs", type=int, default=4)
        _add_mpi_args(parser)
        parser.add_argument("--vader-tune", type=str, default=None,
                            choices=list(_VADER_TUNE_MCA))
        # Cache warm-up roots inside the ROI; see _graph500_env_exports.
        parser.add_argument("--warm-bfs", type=int, default=None)
        p = parser.parse_args(args)
        return [p.num_processes, p.workload, p.scale, p.edgefactor, p.nbfs,
                p.mpi, p.cmpi_cell_size, p.cmpi_dax_size, p.vader_tune,
                p.warm_bfs]

    def __init__(self, num_processes: int, workload: str = "graph500",
                 scale: int = 16, edgefactor: int = 16, nbfs: int = 4,
                 mpi: str = "vader", cmpi_cell_size: int = 0,
                 cmpi_dax_size: Optional[str] = None,
                 vader_tune: Optional[str] = None,
                 warm_bfs: Optional[int] = None):
        binary_name = MPIGraph500Wrapper._variant_translator[workload.lower()]
        if mpi not in _MPI_CHOICES:
            raise ValueError(f"mpi must be one of {_MPI_CHOICES}, got {mpi!r}")
        super().__init__(
            self._G500_DIRS[mpi], binary_name, num_processes,
            mpi=mpi, cmpi_cell_size=cmpi_cell_size,
            cmpi_dax_size=cmpi_dax_size,
        )
        self._workload = workload.lower()
        self._scale = scale
        self._edgefactor = edgefactor
        self._nbfs = nbfs
        if vader_tune is not None and mpi != "vader":
            raise ValueError(f"vader_tune={vader_tune!r} only applies to mpi=vader")
        # None keeps the legacy launch line (_mpirun_command_template).
        self._vader_tune = vader_tune
        # Validated by _graph500_env_exports; fail at construction, not launch.
        self._warm_bfs = warm_bfs
        _graph500_env_exports(nbfs, warm_bfs)

    def _generate_cmdline(self):
        workload_cmd = f"./{self._binary_name} {self._scale} {self._edgefactor}"
        exports = _graph500_env_exports(self._nbfs, self._warm_bfs)
        if self._mpi == "cmpi":
            # hydra forwards the exported NBFS/SKIP_VALIDATION to every rank.
            return exports + self._cmpi_mpiexec(workload_cmd)
        if self._vader_tune is not None:
            return (exports
                    + _vader_mpirun_command(self._num_processes, workload_cmd,
                                            self._vader_tune,
                                            self._pmix_mca_prefix()))
        return exports + _mpirun_command_template.format(
            num_processes=self._num_processes, workload_cmd=workload_cmd
        )

    def generate_id_dict(self):
        return {
            "name": "graph500-vader",
            "workload": self._workload,
            "num-processes": self._num_processes,
            "scale": self._scale,
            "edgefactor": self._edgefactor,
            "nbfs": self._nbfs,
            **({"vader-tune": self._vader_tune} if self._vader_tune else {}),
            **({"warm-bfs": self._warm_bfs} if self._warm_bfs is not None else {}),
            **self._mpi_id_dict(),
        }


class SimpleVectorWrapper(FSWorkloadWrapper):
    def __init__(
        self,
        cwd: str,
        binary_name: str,
        use_sve: Union[bool, str],
    ):
        self._processing_mode = (
            "sve" if try_convert_bool(use_sve) else "scalar"
        )
        suffix = "-sve.gem5fs" if try_convert_bool(use_sve) else ".gem5"
        super().__init__(cwd, binary_name + suffix)


class GUPSWrapper(SimpleVectorWrapper):
    @staticmethod
    def parse_args(args):
        parser = argparse.ArgumentParser()
        parser.add_argument("--num-elements", type=int, required=True)
        parser.add_argument("--updates-per-burst", type=int, required=True)
        parser.add_argument("--use-sve", type=str, required=True)

        parsed_args = parser.parse_args(args)
        return [
            parsed_args.num_elements,
            parsed_args.updates_per_burst,
            parsed_args.use_sve,
        ]

    def __init__(
        self,
        num_elements: int,
        updates_per_burst: int,
        use_sve: Union[bool, str],
    ):
        super().__init__(
            "/home/gem5/workloads/simple-vector-bench/gups/bin",
            "gups",
            use_sve,
        )
        self._num_elements = num_elements
        self._updates_per_burst = updates_per_burst

    def _generate_cmdline(self):
        return (
            f"./{self._binary_name} "
            f"{self._num_elements} "
            f"{self._updates_per_burst}"
        )

    def generate_id_dict(self):
        return {
            "name": "gups",
            "processing-mode": self._processing_mode,
            "num-elements": self._num_elements,
            "updates-per-burst": self._updates_per_burst,
        }


class PermutatingGatherWrapper(SimpleVectorWrapper):
    @staticmethod
    def parse_args(args):
        parser = argparse.ArgumentParser()
        parser.add_argument("--seed", type=int, required=True)
        parser.add_argument("--mod", type=int, required=True)
        parser.add_argument("--use-sve", type=str, required=True)

        parsed_args = parser.parse_args(args)
        return [parsed_args.seed, parsed_args.mod, parsed_args.use_sve]

    def __init__(
        self,
        seed: int,
        mod: int,
        use_sve: Union[bool, str],
    ):
        super().__init__(
            "/home/gem5/workloads/simple-vector-bench/"
            "permutating-gather/bin",
            "permutating-gather",
            use_sve,
        )
        self._seed = seed
        self._mod = mod

    def _generate_cmdline(self):
        return f"./{self._binary_name} {self._seed} {self._mod}"

    def generate_id_dict(self):
        return {
            "name": "permutating-gather",
            "processing-mode": self._processing_mode,
            "seed": self._seed,
            "mod": self._mod,
        }


class PermutatingScatterWrapper(SimpleVectorWrapper):
    @staticmethod
    def parse_args(args):
        parser = argparse.ArgumentParser()
        parser.add_argument("--seed", type=int, required=True)
        parser.add_argument("--mod", type=int, required=True)
        parser.add_argument("--use-sve", type=str, required=True)

        parsed_args = parser.parse_args(args)
        return [parsed_args.seed, parsed_args.mod, parsed_args.use_sve]

    def __init__(
        self,
        seed: int,
        mod: int,
        use_sve: Union[bool, str],
    ):
        super().__init__(
            "/home/gem5/workloads/simple-vector-bench/"
            "permutating-scatter/bin",
            "permutating-scatter",
            use_sve,
        )
        self._seed = seed
        self._mod = mod

    def _generate_cmdline(self):
        return f"./{self._binary_name} {self._seed} {self._mod}"

    def generate_id_dict(self):
        return {
            "name": "permutating-scatter",
            "processing-mode": self._processing_mode,
            "seed": self._seed,
            "mod": self._mod,
        }


class SpatterWrapper(SimpleVectorWrapper):
    _base_input_path = (
        "/home/gem5/workloads/simple-vector-bench/spatter-patterns"
    )
    _input_translator = {
        "flag": "001.json",
        "flag-nonfp": "001.nonfp.json",
        "flag-fp": "001.fp.json",
        "xrage": "spatter.json",
        "amg": "amg.json",
        "lulesh": "lulesh.json",
        "nekbone": "nekbone.json",
        "pennant": "pennant.json",
    }

    @staticmethod
    def parse_args(args):
        parser = argparse.ArgumentParser()
        parser.add_argument("--pattern_name", type=str, required=True)
        parser.add_argument("--use_sve", type=str, required=True)

        parsed_args = parser.parse_args(args)
        return [parsed_args.pattern_name, parsed_args.use_sve]

    def __init__(
        self,
        pattern_name: str,
        use_sve: Union[bool, str],
    ):
        super().__init__(
            "/home/gem5/workloads/simple-vector-bench/spatter/bin",
            "spatter",
            use_sve,
        )
        self._pattern_name = pattern_name
        self._json_file_path = (
            f"{SpatterWrapper._base_input_path}/"
            f"{SpatterWrapper._input_translator[self._pattern_name]}"
        )

    def _generate_cmdline(self):
        return f"./{self._binary_name} {self._json_file_path}"

    def generate_id_dict(self):
        return {
            "name": "spatter",
            "processing-mode": self._processing_mode,
            "pattern-name": self._pattern_name,
        }


class StreamWrapper(SimpleVectorWrapper):
    @staticmethod
    def parse_args(args):
        parser = argparse.ArgumentParser()
        parser.add_argument("--array_size", type=int, required=True)
        parser.add_argument("--use_sve", type=str, required=True)

        parsed_args = parser.parse_args(args)
        return [parsed_args.array_size, parsed_args.use_sve]

    def __init__(
        self,
        array_size,
        use_sve: Union[bool, str],
    ):
        super().__init__(
            "/home/gem5/workloads/simple-vector-bench/stream/bin",
            "stream",
            use_sve,
        )
        self._array_size = array_size

    def _generate_cmdline(self):
        return f"./{self._binary_name} {self._array_size}"

    def generate_id_dict(self):
        return {
            "name": "stream",
            "processing-mode": self._processing_mode,
            "array-size": self._array_size,
        }

class MPINPBHardwareBufferWrapper(MPINPBWrapper):
    def __init__(self, num_processes: int, workload: str, size: str, segment_size_mb: int = 16,
                 device_backing: str = "devdax", host_mpsc: bool = False,
                 mpsc_size_mb: int = 1, spsc_size_mb: int = 1):
        super().__init__(num_processes=num_processes, workload=workload, size=size)
        self._segment_size_mb = segment_size_mb
        # MPSC receive-ring / SPSC staging-lane sizes (MiB). Emitted as
        # btl_cxlbuf_mpsc_size / spsc_size so the BTL agrees with the device.
        # Defaults 1/1 = legacy layout. See _cxlbuf_mpirun.
        self._mpsc_size_mb = mpsc_size_mb
        self._spsc_size_mb = spsc_size_mb
        # host_mpsc: BTL allocates its receive ring from the cxl_mpsc driver
        # (cacheable host DRAM) instead of polling the device MPSC region.
        # Requires a --host-mpsc boot (reserved-memory pools + driver).
        self._host_mpsc = host_mpsc
        # How the cxlbuf pool is exposed to the guest:
        #   "devdax" -> ndctl -m devdax --map=mem; BTL mmaps the /dev/dax0.0 char device.
        #   "fsdax"  -> ndctl -m fsdax; ext4 mounted -o dax; BTL mmaps a fallocated file.
        # fsdax routes through the normal block/fs mmap path (which restores cleanly in
        # the baseline) instead of the devdax direct-PFN path.
        self._device_backing = device_backing
        self._cxl_device_path = (
            "/mnt/pmem/cxlpool" if device_backing == "fsdax" else "/dev/dax0.0"
        )

    @staticmethod
    def parse_args(args):
        parser = argparse.ArgumentParser()
        parser.add_argument("--num-processes", type=int, required=True)
        parser.add_argument("--workload", type=str, required=True)
        parser.add_argument("--size", type=str, required=True)
        parser.add_argument("--segment-size-mb", type=int, default=16)
        parser.add_argument("--device-backing", type=str,
                            choices=["devdax", "fsdax"], default="devdax")
        parser.add_argument("--host-mpsc", action="store_true")
        parser.add_argument("--mpsc-size-mb", type=int, default=1)
        parser.add_argument("--spsc-size-mb", type=int, default=1)

        parsed_args = parser.parse_args(args)
        return [
            parsed_args.num_processes,
            parsed_args.workload,
            parsed_args.size,
            parsed_args.segment_size_mb,
            parsed_args.device_backing,
            parsed_args.host_mpsc,
            parsed_args.mpsc_size_mb,
            parsed_args.spsc_size_mb,
        ]

    def _cxlbuf_mpirun(self, workload_cmd):
        """Build the cxlbuf-BTL mpirun line for an arbitrary workload command.
        Factored out so non-NPB device workloads (e.g. OSU) reuse the exact
        same BTL/coll/segment MCA flags -- only workload_cmd differs."""
        segment_size_bytes = self._segment_size_mb * 1024 * 1024
        mpsc_size_bytes = self._mpsc_size_mb * 1024 * 1024
        spsc_size_bytes = self._spsc_size_mb * 1024 * 1024
        host_mpsc_args = (
            "--mca btl_cxlbuf_host_mpsc 1 " if self._host_mpsc else ""
        )
        return (
            self._pmix_mca_prefix() +
            f'mpirun -np {self._num_processes} --allow-run-as-root --noprefix --bind-to core '
            "--mca btl cxlbuf,self "
            "--mca pml ob1 "
            # Force collectives through point-to-point over the cxlbuf BTL
            # (basic/libnbc), NOT shared-memory collectives (coll/sm). All
            # ranks are local peers (one OS, NUMA "hosts"), so OMPI would
            # otherwise pick coll/sm, whose shared buffer is read/written
            # cross-"host" during MPI_Allreduce etc. -> coherency tax our
            # device never sees. Matches the vader baseline's coll config so
            # the ONLY cross-rank data is device-mediated messages.
            "--mca coll basic,self,libnbc "
            "--mca coll_hcoll_enable 0 "
            f"--mca btl_cxlbuf_cxl_device_path {self._cxl_device_path} "
            f"--mca btl_cxlbuf_segment_size {segment_size_bytes} "
            # MPSC receive-ring / SPSC staging-lane sizes; must match the device
            # (mpsc_size / spsc_size) and the run script's segment math.
            f"--mca btl_cxlbuf_mpsc_size {mpsc_size_bytes} "
            f"--mca btl_cxlbuf_spsc_size {spsc_size_bytes} "
            f"--mca btl_cxlbuf_max_send_size 4000 "
            f"--mca btl_cxlbuf_eager_limit 4000 "
            f"--mca btl_cxlbuf_rndv_eager_limit 4000 "
            + host_mpsc_args +
            "--mca shmem mmap "
            f"{workload_cmd}"
        )

    def _generate_cmdline(self):
        return self._cxlbuf_mpirun(f"./{self._binary_name}")

    def _generate_device_setup(self):
        """Guest commands that create the cxlbuf pool device (devdax or fsdax)."""
        segment_size_bytes = self._segment_size_mb * 1024 * 1024
        mpsc_size_bytes = self._mpsc_size_mb * 1024 * 1024
        # Load the cxl_mpsc host-MPSC pool driver (cacheable_mpsc_plan phase
        # 2). ring_bytes sizes each per-rank MPSC ring; it MUST match the BTL's
        # btl_cxlbuf_mpsc_size and the device mpsc_size (all driven by
        # --mpsc-size-mb). Harmless no-op when the module is absent (old image)
        # or the DTB has no gem5,cxl-mpsc reserved-memory nodes (run without
        # --host-mpsc): the driver init returns -ENODEV, modprobe fails, and
        # the || true keeps the readfile going. (An old image's driver ignores
        # the unknown ring_bytes param harmlessly -> stays at its 1MiB default.)
        mpsc_driver_setup = (
            f"echo 12345 | sudo -S sh -c 'modprobe cxl_mpsc ring_bytes={mpsc_size_bytes} || "
            "modprobe cxl_mpsc || true'\n"
            "ls -l /dev/cxl_mpsc 2>/dev/null"
            " || echo 'cxl_mpsc: no device (driver not loaded)'\n"
            # Driver acceptance test (mpi_files/cxl_mpsc_test.c): runs only
            # when both the device and the staged binary exist; as root so
            # the pagemap PA check gets real PFNs.
            "if [ -e /dev/cxl_mpsc ] && [ -x /home/gem5/cxl_mpsc_test ]; then"
            " echo 12345 | sudo -S /home/gem5/cxl_mpsc_test 0; fi\n"
        )
        if self._device_backing == "fsdax":
            # The BTL opens O_RDWR (no O_CREAT) and never extends the file, so it
            # must be pre-sized to the full pool (n_ranks * segment_size) or a
            # rank touching its slice past EOF will SIGBUS. ext4 metadata lives
            # before the file extents, so the pmem region must be larger than this.
            pool_size = self._num_processes * segment_size_bytes
            pool_size_mb = pool_size // (1024 * 1024)
            path = self._cxl_device_path
            return (
                mpsc_driver_setup +
                "# Build fsdax pool for the cxlbuf hardware buffer.\n"
                "# The device delivers each message at a LINEAR offset from the\n"
                "# receiver's segment base, so the pool file MUST be physically\n"
                "# contiguous. ext4 interleaves per-block-group metadata, which\n"
                "# fragments large (>128MB) files -- filefrag shows physical gaps\n"
                "# (expected != physical_offset) and any segment straddling a gap\n"
                "# gets messages mis-delivered. XFS allocates large files as a\n"
                "# single contiguous extent, so prefer it; fall back to ext4.\n"
                "# We also dd-zero the file (not fallocate) so the extents are\n"
                "# WRITTEN, not 'unwritten': on DAX an unwritten extent is\n"
                "# converted on first write, which can change the physical layout\n"
                "# out from under the device's linear-offset assumption.\n"
                "echo 12345 | sudo -S sh -c 'mount -o remount,rw /'\n"
                "echo 12345 | sudo -S sh -c 'ndctl create-namespace -f -e namespace0.0 -m fsdax --align=2m'\n"
                "echo 12345 | sudo -S sh -c 'cat /sys/block/pmem0/queue/dax || true'\n"
                "# Prefer XFS (contiguous large-file extents); fall back to ext4.\n"
                "# agcount=1: one allocation group so a large file is a SINGLE\n"
                "# contiguous extent (default agcount=4 leaves a gap at each AG\n"
                "# boundary when the file spills past one AG).\n"
                "echo 12345 | sudo -S sh -c 'if command -v mkfs.xfs >/dev/null 2>&1; then mkfs.xfs -f -m reflink=0 -d agcount=1 /dev/pmem0; else mkfs.ext4 -F /dev/pmem0; fi'\n"
                "echo 12345 | sudo -S sh -c 'mkdir -p /mnt/pmem'\n"
                "echo 12345 | sudo -S sh -c 'mount -o dax /dev/pmem0 /mnt/pmem'\n"
                "# dd-zero (not fallocate) -> WRITTEN, contiguous extents.\n"
                f"echo 12345 | sudo -S sh -c 'dd if=/dev/zero of={path} bs=1M count={pool_size_mb} conv=fsync'\n"
                f"echo 12345 | sudo -S sh -c 'chmod 666 {path} || true'\n"
                "echo 12345 | sudo -S sh -c 'sync'\n"
                "echo 'fsdax pool contiguity (want 1 extent / no physical gaps):'\n"
                f"echo 12345 | sudo -S sh -c 'filefrag -v {path}'\n"
                "echo 'fsdax setup:'\n"
                "echo 12345 | sudo -S sh -c 'mount | grep pmem || true'\n"
                f"echo 12345 | sudo -S sh -c 'ls -l {path} || true'\n"
            )
        # devdax (default)
        return (
            mpsc_driver_setup +
            "# Build devdax device for the cxlbuf hardware buffer (one\n"
            "# contiguous physical region; the BTL mmaps /dev/dax0.0 directly).\n"
            "echo 12345 | sudo -S sh -c 'mount -o remount,rw /'\n"
            # --map=mem stores the devdax ZONE_DEVICE page-struct metadata in
            # system RAM (which IS checkpointed) instead of inside the device
            # (which is NOT) -- so the kernel's devdax bookkeeping survives a
            # post-mmap restore. (Baseline fsdax/normal-mem keeps it in RAM too.)
            "echo 12345 | sudo -S sh -c 'ndctl create-namespace -f -e namespace0.0 -m devdax --map=mem --align=2m'\n"
            "# Make the dax device accessible to the (non-root) gem5 user.\n"
            "echo 12345 | sudo -S sh -c 'chmod 666 /dev/dax0.0 || true'\n"
            "echo 'devdax setup:'\n"
            "echo 12345 | sudo -S sh -c 'ndctl list || true'\n"
            "echo 12345 | sudo -S sh -c 'ls -l /dev/dax* || true'\n"
        )

    def generate_cmdline(self):
        return (
            "#! /bin/bash\n\n"
            "# WILLADDED\n"
            'PASS="12345"\n'
            'NEW_HOSTNAME="gem5-node"\n'
            "echo $PASS | sudo -S hostname $NEW_HOSTNAME\n"
            "# 1. Map the hostname to avoid sudo/MPI resolution hangs\n"
            'echo "127.0.0.1 localhost $NEW_HOSTNAME" | echo $PASS | sudo -S tee /etc/hosts > /dev/null\n'
            "# 2. Force the loopback interface up\n"
            "echo $PASS | sudo -S ip link set lo up\n"
            "# 3. Check if any other interfaces exist (eth0, etc.)\n"
            "ip link show\n"
            + self._generate_device_setup()
            + "# DEDDALLIW\n"
            "# Disabling ASLR.\n"
            'echo "12345" | sudo -S sysctl -w kernel.randomize_va_space=0\n\n'
            "# Waiting for 10 minutes to make sure all services have started.\n"
            "# This will reduce interference with the workload.\n"
            'echo "Waiting for 120 seconds for services to start."\n'
            'echo "for debugging purposes we are only waiting 5 seconds"\n'
            "sleep 5\n"
            'echo "Wait is over."\n\n'
            "# Changing directory to the right cwd.\n"
            "# WILLADDED\n"
            'export PATH="/home/gem5/workloads/ompi/build-output/bin:$PATH"\n'
            'export LD_LIBRARY_PATH="/home/gem5/workloads/ompi/build-output/lib:/home/gem5/workloads/annotate/lib:$LD_LIBRARY_PATH"\n'
            f"cd {self._cwd}\n\n"
            "# Dumping the object file to a text file.\n"
            'echo "[guest] Dumping the object file to process_info.txt..."\n'
            'echo "objdump" >> process_info.txt\n'
            f"objdump -S {self._binary_name} >> process_info.txt\n\n"
            "# Creating the directory for mmap_done.\n"
            f"mkdir -p {self._cwd}/mmap_done\n"
            "# Writing 0 to the mmap_done.txt file to indicate that mmap is not done yet.\n"
            f"echo 0 > {self._cwd}/mmap_done/mmap_done.txt\n\n"
            "# Exporting MMAP_DONE_PATH.\n"
            f"export MMAP_DONE_PATH={self._cwd}/mmap_done/mmap_done.txt\n"
            "# Exporting PID_DUMP_PATH.\n"
            f"export PID_DUMP_PATH={self._cwd}/pids\n\n"
            'echo "Copying ompi files to host then checkpointing"\n'
            "m5 checkpoint \n\n"
            "# Running the command to launch workload.\n"
            f"{self._generate_cmdline()} &\n\n"
            # --- PAGEMAP EXPERIMENT START (temporary; delete to END marker to disable) ---
            # Log each cxlbuf process's pool VA -> physical address. Runs right
            # after mpirun (BEFORE the PID_DUMP wait) so it is already alive when
            # the work-begin checkpoint fires and resumes on restore. Finds ranks
            # by their pool mapping (devdax char dev or fsdax file; no PID_DUMP
            # dependency).
            # Compare PA BEFORE the checkpoint (expect 0x10..) vs AFTER restore:
            #   0x10.. -> PTE fine (routing/restore bug);  DRAM -> PTE changed;
            #   NOTPRESENT -> PTE cleared (re-fault pending).
            # PAGEMAP-EXP disabled: kept for reference but no longer emitted (it
            # was polluting board.terminal and interfering with data). Flip the
            # `True` below to `False` to re-enable the dump.
            + ("" if True else r'''cat > /tmp/pa.c <<'CEOF'
#include <stdio.h>
#include <stdint.h>
#include <stdlib.h>
#include <fcntl.h>
#include <unistd.h>
int main(int c,char**v){
  if(c<3)return 1;
  char p[64]; snprintf(p,sizeof(p),"/proc/%s/pagemap",v[1]);
  uint64_t va=strtoull(v[2],0,16), e=0;
  int fd=open(p,O_RDONLY); if(fd<0){printf("OPENFAIL\n");return 1;}
  if(pread(fd,&e,8,(va/4096)*8)!=8){printf("READFAIL\n");close(fd);return 1;}
  close(fd);
  if(e>>63) printf("PA=0x%lx\n",(unsigned long)((e&((1UL<<55)-1))*4096+va%4096));
  else printf("NOTPRESENT(0x%lx)\n",(unsigned long)e);
  return 0;
}
CEOF
gcc -O0 -o /tmp/pa /tmp/pa.c 2>/tmp/pa_build.log
# Make gem5-node resolvable so sudo doesn't eat a DNS timeout on every dump.
echo 12345 | sudo -S sh -c 'grep -q gem5-node /etc/hosts || echo "127.0.0.1 gem5-node" >> /etc/hosts' 2>/dev/null
(
  while true; do
    echo 12345 | sudo -S sh -c 'for mf in $(grep -lF __CXLDEV__ /proc/[0-9]*/maps 2>/dev/null); do pid=${mf#/proc/}; pid=${pid%/maps}; va=$(grep -m1 -F __CXLDEV__ /proc/$pid/maps | cut -d- -f1); [ -n "$va" ] && echo "[PAGEMAP-EXP] pid=$pid VA=0x$va $(/tmp/pa $pid 0x$va)"; done' 2>/dev/null
    sleep 0.2
  done
) &
'''.replace("__CXLDEV__", self._cxl_device_path))
            # --- PAGEMAP EXPERIMENT END ---
            + "# Storing process mmap to host.\n"
            "# Waiting for the PID_DUMP_PATH to be created.\n"
            "while true; do\n"
            "\tif [[ -d $PID_DUMP_PATH ]]; then\n"
            "\t\tnum_files=$(find $PID_DUMP_PATH -maxdepth 1 -name 'pid_*' | wc -l)\n"
            f"\t\tif [[ $num_files -eq {self._num_processes} ]]; then\n"
            "\t\t\tbreak\n"
            "\t\tfi\n"
            "\tfi\n"
            "\tsleep 0.0625\n"
            "done\n\n"
            "# Detecting all pids of the workload.\n"
            "RANK_PIDS=()\n"
            "for file in $PID_DUMP_PATH/pid_*; do\n"
            "\tpid=${file##*/pid_}\n"
            "\tRANK_PIDS+=($pid)\n"
            "done\n\n"
            "# Writing of the mmap of each pid to a text file on guest.\n"
            "for pid in ${RANK_PIDS[@]}; do\n"
            '\techo "PID: $pid" >> process_info.txt\n'
            '\techo "12345" | sudo -S cat /proc/$pid/maps >> process_info.txt\n'
            "done\n"
            "gem5-bridge --addr=0x10010000 writefile process_info.txt\n\n"
            "# Writing 1 to the mmap_done.txt file to indicate that mmap is done.\n"
            "echo 1 > $MMAP_DONE_PATH\n"
            "# Waiting for the workload to finish.\n"
            'echo "cxlbuf device info:"\n'
            'sleep 15 \n'
            f"ls -l {self._cxl_device_path} \n"
            'echo "End of script"\n'
            "wait\n"
        )


class MPIOSUHardwareBufferWrapper(MPINPBHardwareBufferWrapper):
    """OSU pt2pt microbenchmarks (osu_latency / osu_bw) over the cxlbuf device.

    Inherits ALL of MPINPBHardwareBufferWrapper's device machinery -- the pool
    setup (_generate_device_setup), the cxlbuf MCA flags (_cxlbuf_mpirun), and
    the outer boot/checkpoint script (generate_cmdline). Only three things
    differ from an NPB run: the working directory (OSU's install tree), the
    binary (osu_latency / osu_bw rather than <wl>.<class>.x), and the trailing
    `-i <iterations>` argument.

    OSU pt2pt is ALWAYS 2 processes -- one sender, one receiver. Pair with
    `--num-hosts 2 --num-hns 2` so each host holds exactly one core: the two
    ranks then land on different hosts by construction (cores_per_host = 1),
    which is exactly the cross-host message-latency measurement we want, with
    no --bind-to trickery needed (the mpirun already passes --bind-to core).
    """

    # Base OSU install dir; the per-category subdir (pt2pt / collective) is
    # appended per run. pt2pt = osu_latency/osu_bw (2 ranks); collective =
    # osu_allgather/osu_ialltoall/... (N ranks). The collective binaries need
    # the annotate.c fix in c/mpi/collective/core/Makefile.am + an image
    # rebuild before they exist in the guest.
    _OSU_MPI_DIR = (
        "/home/gem5/workloads/osu-micro-benchmarks-8.0b2/"
        "install/libexec/osu-micro-benchmarks/mpi"
    )
    # NOTE: the work_end bypass is DISABLED (flag absent -> defaults False).
    # It was only to flush OSU's board.terminal output; the per-size stats-dump
    # markers (roi_measure_begin_/end_) now capture latency DURING the size loop
    # (before roi_end), so the sim can stop cleanly at work_end. Keeping the
    # bypass made OSU never terminate, hanging the restore loop's `wait` (only
    # the first dir-latency ran). See MPIExitEventHandlerWrapper.

    def __init__(self, benchmark: str, iterations: int = 1000,
                 num_processes: int = 2, segment_size_mb: int = 16,
                 device_backing: str = "devdax", host_mpsc: bool = False,
                 max_bytes: int = 0, warmup: int = 0,
                 mpsc_size_mb: int = 1, spsc_size_mb: int = 1,
                 category: str = "pt2pt"):
        # Bypass MPINPBWrapper's "<workload>.<size>.x" naming: init the base FS
        # wrapper directly with the OSU dir + binary. Then set the device
        # fields exactly as MPINPBHardwareBufferWrapper.__init__ would.
        if category not in ("pt2pt", "collective"):
            raise ValueError(f"category must be pt2pt/collective, got {category!r}")
        self._category = category
        FSMPIWorkloadWrapper.__init__(
            self, f"{self._OSU_MPI_DIR}/{category}", benchmark, num_processes
        )
        self._num_processes = num_processes
        self._benchmark = benchmark
        self._iterations = iterations
        # OSU -m: cap the max message size (bytes). 0 => OSU's default range
        # (up to 4MiB). osu_bw at 4MiB under O3+CHI is very slow, so runs
        # normally pass a cap; osu_latency's default range is small and fine.
        self._max_bytes = max_bytes
        # OSU -x: warmup (skip) iterations per size. These run under the sim
        # too, so a large default (OSU uses ~100-200 for latency) inflates sim
        # time. 0 => leave OSU's default; runs normally pass a small value.
        self._warmup = warmup
        self._segment_size_mb = segment_size_mb
        self._mpsc_size_mb = mpsc_size_mb
        self._spsc_size_mb = spsc_size_mb
        self._host_mpsc = host_mpsc
        self._device_backing = device_backing
        self._cxl_device_path = (
            "/mnt/pmem/cxlpool" if device_backing == "fsdax" else "/dev/dax0.0"
        )

    @staticmethod
    def parse_args(args):
        parser = argparse.ArgumentParser()
        parser.add_argument("--benchmark", type=str, required=True,
                            help="OSU binary, e.g. osu_latency / osu_bw "
                                 "(pt2pt) or osu_allgather / osu_ialltoall "
                                 "(collective)")
        parser.add_argument("--iterations", type=int, default=1000)
        parser.add_argument("--num-processes", type=int, default=2)
        parser.add_argument("--segment-size-mb", type=int, default=16)
        parser.add_argument("--device-backing", type=str,
                            choices=["devdax", "fsdax"], default="devdax")
        parser.add_argument("--host-mpsc", action="store_true")
        parser.add_argument("--max-bytes", type=int, default=0)
        parser.add_argument("--warmup", type=int, default=0)
        parser.add_argument("--mpsc-size-mb", type=int, default=1)
        parser.add_argument("--spsc-size-mb", type=int, default=1)
        parser.add_argument("--category", type=str, default="pt2pt",
                            choices=["pt2pt", "collective"])
        p = parser.parse_args(args)
        return [p.benchmark, p.iterations, p.num_processes,
                p.segment_size_mb, p.device_backing, p.host_mpsc,
                p.max_bytes, p.warmup, p.mpsc_size_mb, p.spsc_size_mb,
                p.category]

    def _generate_cmdline(self):
        # Use the colon form ":MAX" (cap max, keep default min), NOT the bare
        # "MAX": this OMB refactor's single-value -m parse is broken (osu_util.c
        # ~443 uses `token` uninitialized in the no-colon branch, so `-m 65536`
        # sets max_message_size to garbage/0 -> empty size range -> the size
        # loop runs zero iterations and the benchmark prints only the header).
        # The colon branch initializes token correctly. Verified natively.
        size_arg = f" -m :{self._max_bytes}" if self._max_bytes else ""
        warmup_arg = f" -x {self._warmup}" if self._warmup else ""
        args = f" -i {self._iterations}{warmup_arg}{size_arg}"
        # OSU single-OS artifact fix: with PER_HOST_COPIES=1 (set by the run .sh,
        # preserved because helper just execs gem5), route each rank through
        # /home/gem5/hosts/per_host.sh so it execs its OWN host's private MPI/
        # benchmark copy (no cross-host shared code/read-only pages). per_host.sh
        # defaults OMPI_VARIANT=cxlbuf (the HACXL custom OMPI). Must be set at TAKE
        # time (it decides which libs are mapped before roi_begin), so A (off) and
        # B (on) are SEPARATE checkpoints. Default off -> unchanged ./<binary>.
        if os.environ.get("PER_HOST_COPIES", "").strip() == "1":
            print("[per-host-copies] routing OSU launch via /home/gem5/hosts/per_host.sh",
                  flush=True)
            target = f"/home/gem5/hosts/per_host.sh {self._binary_name}{args}"
        else:
            target = f"./{self._binary_name}{args}"
        return self._cxlbuf_mpirun(target)

    def generate_id_dict(self):
        return {
            "name": "osu-hwbuf",
            "benchmark": self._benchmark,
            "category": self._category,
            "num-processes": self._num_processes,
            "iterations": self._iterations,
        }


class MPIOSUWrapper(FSMPIWorkloadWrapper):
    """OSU pt2pt (osu_latency / osu_bw) over the STOCK BTLs (vader) -- the vader
    baseline analog of MPIOSUHardwareBufferWrapper. Same binary, same OSU args,
    same ROI annotations (mpi_exec_main.c roi_begin_/roi_end_ -> work_begin per
    rank, so the checkpoint-at-work_begin flow works identically), but messages
    go through shared memory instead of the device. ALWAYS 2 processes.

    The mpirun matches the device wrapper's flags where it matters --
    `--bind-to core`, `--mca coll basic,self,libnbc`, `--mca coll_hcoll_enable
    0` -- so the ONLY difference between the two sides is the transport
    (self,vader vs cxlbuf,self). Pair with `--num-hosts 2 --num-hns 2` so the
    two ranks land on different hosts (cores_per_host = 1), matching the device
    OSU runs.
    """

    _OSU_MPI_DIR = (
        "/home/gem5/workloads/osu-micro-benchmarks-8.0b2/"
        "install/libexec/osu-micro-benchmarks/mpi"
    )
    # Same OSU tree rebuilt against cMPI (--mpi cmpi).
    _OSU_CMPI_DIR = (
        "/home/gem5/workloads/osu-micro-benchmarks-8.0b2-cmpi/"
        "install/libexec/osu-micro-benchmarks/mpi"
    )
    # one-sided = osu_put_latency/osu_get_latency/... These get only the
    # whole-benchmark roi_begin_/roi_end_ from mpi_exec_main.c, not the
    # per-size roi_measure_* dumps pt2pt has.
    _CATEGORIES = ("pt2pt", "collective", "one-sided")
    # NOTE: the work_end bypass is DISABLED (flag absent -> defaults False).
    # It was only to flush OSU's board.terminal output; the per-size stats-dump
    # markers (roi_measure_begin_/end_) now capture latency DURING the size loop
    # (before roi_end), so the sim can stop cleanly at work_end. Keeping the
    # bypass made OSU never terminate, hanging the restore loop's `wait` (only
    # the first dir-latency ran). See MPIExitEventHandlerWrapper.

    # Vader transport-tuning variants. These isolate the two vader mechanisms
    # that muddied the default-vader OSU results (verified against the
    # OpenMPI 4.1.9 vader BTL source, opal/mca/btl/vader/btl_vader_component.c):
    #
    #   "default"  -- stock vader: small msgs use fast-boxes (fbox_max=32),
    #                 large msgs use rendezvous with CMA single-copy.
    #   "no-fbox"  -- btl_vader_fbox_max 0: disables the per-peer fast-box
    #                 small-message path, so ALL sizes go through the shared
    #                 FIFO. (fbox is a receiver-polled per-peer buffer; under
    #                 the cross-host sim its polling generates coherency traffic
    #                 the FIFO path does not.)
    #   "no-rndv"  -- btl_vader_single_copy_mechanism none: disables the CMA
    #                 single-copy rendezvous fast path, so large msgs fall back
    #                 to the two-copy send protocol, fragmented into
    #                 max_send_size (32K) eager chunks copied through shared
    #                 memory ("splits into eager messages"). Chosen over raising
    #                 btl_vader_eager_limit because the vader shared segment is
    #                 only 16MB -- an 8MiB eager buffer x free-list would
    #                 overflow it; single_copy=none needs no oversized buffers.
    #   "emulated" -- btl_vader_single_copy_mechanism emulated: keeps ob1's RGET
    #                 rendezvous above the eager limit, but the get is vader's
    #                 single-copy EMULATION (sc_emu) instead of CMA. The
    #                 receiver sends a GET request frag to the sender; the
    #                 sender memcpys its user buffer into that frag (which lives
    #                 in the receiver's shared segment, i.e. the dax range) and
    #                 returns it; the receiver copies it out. One chunk of at
    #                 most max_send_size - 48 B at a time (btl_vader_get.c:160,
    #                 btl_vader_sc_emu.c:103-104, btl_vader_frag.h:158-211).
    #
    # The flag is read at BTL init (during MPI_Init, BEFORE roi_begin), so it is
    # baked into the checkpoint -- each variant needs its OWN take.
    _VADER_TUNE_MCA = {
        "default": "",
        "no-fbox": "--mca btl_vader_fbox_max 0 ",
        "no-rndv": "--mca btl_vader_single_copy_mechanism none ",
        "emulated": "--mca btl_vader_single_copy_mechanism emulated ",
    }

    def __init__(self, benchmark: str, iterations: int = 1000,
                 num_processes: int = 2, max_bytes: int = 0, warmup: int = 0,
                 vader_tune: str = "default", category: str = "pt2pt",
                 mpi: str = "vader", cmpi_cell_size: int = 0,
                 cmpi_dax_size: Optional[str] = None):
        if category not in self._CATEGORIES:
            raise ValueError(
                f"category must be one of {self._CATEGORIES}, got {category!r}"
            )
        if mpi not in _MPI_CHOICES:
            raise ValueError(f"mpi must be one of {_MPI_CHOICES}, got {mpi!r}")
        if mpi != "vader" and vader_tune != "default":
            raise ValueError(f"vader_tune={vader_tune!r} only applies to mpi=vader")
        self._category = category
        osu_dir = self._OSU_CMPI_DIR if mpi == "cmpi" else self._OSU_MPI_DIR
        super().__init__(f"{osu_dir}/{category}", benchmark, num_processes,
                         mpi=mpi, cmpi_cell_size=cmpi_cell_size,
                         cmpi_dax_size=cmpi_dax_size)
        self._num_processes = num_processes
        self._benchmark = benchmark
        self._iterations = iterations
        self._max_bytes = max_bytes
        self._warmup = warmup
        if vader_tune not in self._VADER_TUNE_MCA:
            raise ValueError(
                f"vader_tune must be one of {list(self._VADER_TUNE_MCA)}, "
                f"got {vader_tune!r}"
            )
        self._vader_tune = vader_tune

    @staticmethod
    def parse_args(args):
        parser = argparse.ArgumentParser()
        parser.add_argument("--benchmark", type=str, required=True,
                            help="OSU binary, e.g. osu_latency / osu_bw "
                                 "(pt2pt) or osu_allgather / osu_ialltoall "
                                 "(collective)")
        parser.add_argument("--iterations", type=int, default=1000)
        parser.add_argument("--num-processes", type=int, default=2)
        parser.add_argument("--max-bytes", type=int, default=0)
        parser.add_argument("--warmup", type=int, default=0)
        parser.add_argument(
            "--vader-tune", type=str, default="default",
            choices=list(MPIOSUWrapper._VADER_TUNE_MCA),
        )
        parser.add_argument("--category", type=str, default="pt2pt",
                            choices=list(MPIOSUWrapper._CATEGORIES))
        _add_mpi_args(parser)
        p = parser.parse_args(args)
        return [p.benchmark, p.iterations, p.num_processes,
                p.max_bytes, p.warmup, p.vader_tune, p.category,
                p.mpi, p.cmpi_cell_size, p.cmpi_dax_size]

    def _generate_cmdline(self):
        # Use the colon form ":MAX" (cap max, keep default min), NOT the bare
        # "MAX": this OMB refactor's single-value -m parse is broken (osu_util.c
        # ~443 uses `token` uninitialized in the no-colon branch, so `-m 65536`
        # sets max_message_size to garbage/0 -> empty size range -> the size
        # loop runs zero iterations and the benchmark prints only the header).
        # The colon branch initializes token correctly. Verified natively.
        size_arg = f" -m :{self._max_bytes}" if self._max_bytes else ""
        warmup_arg = f" -x {self._warmup}" if self._warmup else ""
        workload_cmd = (
            f"./{self._binary_name} -i {self._iterations}"
            f"{warmup_arg}{size_arg}"
        )
        if self._mpi == "cmpi":
            return self._cmpi_mpiexec(workload_cmd)
        return (
            self._pmix_mca_prefix() +
            f'mpirun -np {self._num_processes} --allow-run-as-root --noprefix '
            "--bind-to core "
            "--mca btl self,vader "
            "--mca pml ob1 "
            "--mca coll basic,self,libnbc "
            "--mca coll_hcoll_enable 0 "
            "--mca btl_vader_backing_directory /mnt/pmem/ompi-shm "
            + self._VADER_TUNE_MCA[self._vader_tune] +
            "--mca shmem mmap "
            f"{workload_cmd}"
        )

    def generate_id_dict(self):
        return {
            "name": "osu-vader",
            "benchmark": self._benchmark,
            "category": self._category,
            "num-processes": self._num_processes,
            "iterations": self._iterations,
            "vader-tune": self._vader_tune,
            **self._mpi_id_dict(),
        }


class MPIGraph500HardwareBufferWrapper(MPINPBHardwareBufferWrapper):
    """Graph500 reference BFS over the cxlbuf device.

    Inherits ALL of MPINPBHardwareBufferWrapper's device machinery -- the pool
    setup (_generate_device_setup), the cxlbuf MCA flags (_cxlbuf_mpirun), and
    the outer boot/checkpoint script (generate_cmdline) -- exactly like
    MPIOSUHardwareBufferWrapper. Only the working directory, the binary, the
    "SCALE edgefactor" argv, and the SKIP_VALIDATION/NBFS env exports differ.
    See MPIGraph500Wrapper for the ROI layout and the NBFS caveat.
    """

    def __init__(self, num_processes: int, workload: str = "graph500",
                 scale: int = 16, edgefactor: int = 16, nbfs: int = 4,
                 segment_size_mb: int = 16, device_backing: str = "devdax",
                 host_mpsc: bool = False,
                 mpsc_size_mb: int = 1, spsc_size_mb: int = 1):
        # Bypass MPINPBWrapper's "<workload>.<size>.x" naming: init the base
        # FS wrapper directly with the graph500 dir + binary, then set the
        # device fields exactly as MPINPBHardwareBufferWrapper.__init__ would.
        binary_name = MPIGraph500Wrapper._variant_translator[workload.lower()]
        FSMPIWorkloadWrapper.__init__(
            self, MPIGraph500Wrapper._G500_DIR, binary_name, num_processes
        )
        self._num_processes = num_processes
        self._workload = workload.lower()
        self._scale = scale
        self._edgefactor = edgefactor
        self._nbfs = nbfs
        self._segment_size_mb = segment_size_mb
        self._mpsc_size_mb = mpsc_size_mb
        self._spsc_size_mb = spsc_size_mb
        self._host_mpsc = host_mpsc
        self._device_backing = device_backing
        self._cxl_device_path = (
            "/mnt/pmem/cxlpool" if device_backing == "fsdax" else "/dev/dax0.0"
        )

    @staticmethod
    def parse_args(args):
        parser = argparse.ArgumentParser()
        parser.add_argument("--num-processes", type=int, required=True)
        parser.add_argument(
            "--workload", type=str, default="graph500",
            choices=MPIGraph500Wrapper._variant_translator.keys(),
        )
        parser.add_argument("--scale", type=int, required=True)
        parser.add_argument("--edgefactor", type=int, default=16)
        parser.add_argument("--nbfs", type=int, default=4)
        parser.add_argument("--segment-size-mb", type=int, default=16)
        parser.add_argument("--device-backing", type=str,
                            choices=["devdax", "fsdax"], default="devdax")
        parser.add_argument("--host-mpsc", action="store_true")
        parser.add_argument("--mpsc-size-mb", type=int, default=1)
        parser.add_argument("--spsc-size-mb", type=int, default=1)
        p = parser.parse_args(args)
        return [p.num_processes, p.workload, p.scale, p.edgefactor, p.nbfs,
                p.segment_size_mb, p.device_backing, p.host_mpsc,
                p.mpsc_size_mb, p.spsc_size_mb]

    def _generate_cmdline(self):
        return _graph500_env_exports(self._nbfs) + self._cxlbuf_mpirun(
            f"./{self._binary_name} {self._scale} {self._edgefactor}"
        )

    def generate_id_dict(self):
        return {
            "name": "graph500-hwbuf",
            "workload": self._workload,
            "num-processes": self._num_processes,
            "scale": self._scale,
            "edgefactor": self._edgefactor,
            "nbfs": self._nbfs,
        }


class MPIHPCGHardwareBufferWrapper(MPINPBHardwareBufferWrapper):
    """HPCG over the cxlbuf device.

    Inherits ALL of MPINPBHardwareBufferWrapper's device machinery -- the pool
    setup (_generate_device_setup), the cxlbuf MCA flags (_cxlbuf_mpirun), and
    the outer boot/checkpoint script (generate_cmdline) -- exactly like the
    OSU and graph500 device wrappers. Only the working directory, the binary,
    and the --nx/--ny/--nz/--rt argv differ. See _hpcg_workload_cmd for the
    CLI-args rationale and dim/rt constraints; the measured region is one CG
    set (checkpoint at its roi_begin, stop at its roi_end), with the
    [HPCG-KERNELS] per-kernel sim-time line printed to board.terminal by rank
    0 just before roi_end_.
    """

    _HPCG_DIR = "/home/gem5/workloads/hpcg/bin"

    def __init__(self, num_processes: int, dim_x: int, dim_y: int,
                 dim_z: int, seconds: int, segment_size_mb: int = 16,
                 device_backing: str = "devdax", host_mpsc: bool = False,
                 mpsc_size_mb: int = 1, spsc_size_mb: int = 1):
        # Bypass MPINPBWrapper's "<workload>.<size>.x" naming: init the base
        # FS wrapper directly with the HPCG dir + binary, then set the device
        # fields exactly as MPINPBHardwareBufferWrapper.__init__ would.
        FSMPIWorkloadWrapper.__init__(
            self, self._HPCG_DIR, "xhpcg", num_processes
        )
        self._num_processes = num_processes
        self._x = dim_x
        self._y = dim_y
        self._z = dim_z
        self._secs = seconds
        self._segment_size_mb = segment_size_mb
        self._mpsc_size_mb = mpsc_size_mb
        self._spsc_size_mb = spsc_size_mb
        self._host_mpsc = host_mpsc
        self._device_backing = device_backing
        self._cxl_device_path = (
            "/mnt/pmem/cxlpool" if device_backing == "fsdax" else "/dev/dax0.0"
        )

    @staticmethod
    def parse_args(args):
        parser = argparse.ArgumentParser()
        parser.add_argument("--num-processes", type=int, required=True)
        parser.add_argument("--dim-x", type=int, required=True)
        parser.add_argument("--dim-y", type=int, required=True)
        parser.add_argument("--dim-z", type=int, required=True)
        parser.add_argument("--seconds", type=int, required=True)
        parser.add_argument("--segment-size-mb", type=int, default=16)
        parser.add_argument("--device-backing", type=str,
                            choices=["devdax", "fsdax"], default="devdax")
        parser.add_argument("--host-mpsc", action="store_true")
        parser.add_argument("--mpsc-size-mb", type=int, default=1)
        parser.add_argument("--spsc-size-mb", type=int, default=1)
        p = parser.parse_args(args)
        return [p.num_processes, p.dim_x, p.dim_y, p.dim_z, p.seconds,
                p.segment_size_mb, p.device_backing, p.host_mpsc,
                p.mpsc_size_mb, p.spsc_size_mb]

    def _generate_cmdline(self):
        return self._cxlbuf_mpirun(
            _hpcg_workload_cmd(
                self._binary_name, self._x, self._y, self._z, self._secs
            )
        )

    def generate_id_dict(self):
        return {
            "name": "hpcg-hwbuf",
            "num-processes": self._num_processes,
            "dim-x": self._x,
            "dim-y": self._y,
            "dim-z": self._z,
            "set-time": self._secs,
        }
