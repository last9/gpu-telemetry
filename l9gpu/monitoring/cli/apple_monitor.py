#!/usr/bin/env python3
# Copyright (c) Last9, Inc.
"""Computes Apple Silicon / macOS GPU metrics averaged over a window and publishes metrics."""

import itertools
import json
import logging
import os
import socket
from dataclasses import asdict, dataclass, field
from typing import (
    Callable,
    Collection,
    Dict,
    Iterable,
    List,
    Literal,
    Mapping,
    Optional,
    Protocol,
    runtime_checkable,
    Tuple,
)

import click
import psutil
from l9gpu.exporters import registry
from l9gpu.monitoring.accumulate import Accumulator
from l9gpu.monitoring.click import (
    click_default_cmd,
    cluster_option,
    DynamicEpilogCommand,
    EpilogFormatter,
    get_docs_for_references,
    get_docs_for_registry,
    heterogeneous_cluster_v1_option,
    interval_option,
    log_folder_option,
    log_level_option,
    once_option,
    sink_option,
    sink_opts_option,
    stdout_option,
)
from l9gpu.monitoring.clock import Clock, ClockImpl
from l9gpu.monitoring.dataclass_utils import max_fields
from l9gpu.monitoring.device_telemetry_apple import (
    AppleDeviceTelemetryClient,
    AppleGPUDevice,
)
from l9gpu.monitoring.sink.protocol import DataType, SinkAdditionalParams, SinkImpl
from l9gpu.monitoring.sink.utils import Factory, HasRegistry
from l9gpu.monitoring.utils import error
from l9gpu.monitoring.utils.monitor import init_logger
from l9gpu.schemas.device_metrics import DeviceMetrics, DevicePlusJobMetrics
from l9gpu.schemas.host_metrics import HostMetrics
from l9gpu.schemas.indexed_device_metrics import IndexedDeviceMetrics
from l9gpu.schemas.job_info import JobInfo
from l9gpu.schemas.log import Log
from omegaconf import OmegaConf as oc
from typeguard import typechecked

LOGGER_NAME = "apple_monitor"

log_error = error.log_error(logger_name=LOGGER_NAME)
logger: logging.Logger  # initialization in main()


@runtime_checkable
class AppleTelemetryClientProtocol(Protocol):
    def get_device_count(self) -> int: ...

    def get_device_by_index(self, index: int) -> AppleGPUDevice: ...


def get_device_metrics_basic(handle: AppleGPUDevice) -> DeviceMetrics:
    """Retrieve Apple Silicon GPU metrics mapped to canonical DeviceMetrics."""
    metrics = DeviceMetrics(mem_used_percent=-1)

    metrics.gpu_architecture = log_error(handle.get_architecture)()

    utilization = log_error(handle.get_utilization_rates)()
    if utilization is not None:
        metrics.gpu_util = utilization.gpu / 100.0  # type: ignore[assignment]
        if utilization.memory is not None:
            metrics.mem_util = utilization.memory / 100.0  # type: ignore[assignment]

    memory_info = log_error(handle.get_memory_info)()
    if memory_info is not None:
        if memory_info.total > 0:
            metrics.mem_used_percent = int(memory_info.used / memory_info.total * 100)
        metrics.mem_used_bytes = memory_info.used
        metrics.mem_total_bytes = memory_info.total
        metrics.mem_free_bytes = memory_info.free
        # Apple Silicon uses unified memory shared between CPU and GPU
        metrics.mem_unified_used_bytes = memory_info.used
        metrics.mem_unified_total_bytes = memory_info.total

    temperature = log_error(handle.get_temperature)()
    if temperature is not None:
        metrics.temperature = temperature

    power_draw = log_error(handle.get_power_usage)()
    if power_draw is not None:
        metrics.power_draw = power_draw  # type: ignore[assignment]

    power_state = log_error(handle.get_power_state)()
    if power_state is not None:
        metrics.power_state = power_state

    recovery_count = log_error(handle.get_xid_errors)()
    if recovery_count is not None:
        metrics.xid_errors = recovery_count

    total_energy_mj = log_error(handle.get_total_energy_consumption)()
    if total_energy_mj is not None:
        metrics.total_energy_mj = total_energy_mj

    return metrics


def get_ram_utilization() -> float:
    """Return host RAM utilization as a fraction in [0.0, 1.0]."""
    mem = psutil.virtual_memory()
    return mem.used / mem.total


def compute_host_level_metrics(
    metrics: Iterable[DeviceMetrics],
    get_ram_utilization_fn: Callable[[], float],
) -> HostMetrics:
    gpu_utils = [m.gpu_util for m in metrics if m.gpu_util is not None]
    max_gpu_util = max(gpu_utils, default=0)
    min_gpu_util = min(gpu_utils, default=0)
    avg_gpu_util = sum(gpu_utils) / len(gpu_utils) if len(gpu_utils) > 0 else 0.0
    ram_util = get_ram_utilization_fn()
    return HostMetrics(
        max_gpu_util=max_gpu_util,
        min_gpu_util=min_gpu_util,
        avg_gpu_util=avg_gpu_util,
        ram_util=ram_util,
    )


def log_setup(
    log_folder: str,
    hostname: str,
    device_count: int,
    log_stdout: bool,
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"],
) -> Tuple[logging.Logger, logging.Handler, List[logging.Formatter]]:
    logger, handler = init_logger(
        logger_name=LOGGER_NAME,
        log_dir=os.path.join(log_folder, LOGGER_NAME + "_logs"),
        log_name=hostname + ".log",
        log_formatter=logging.Formatter("[%(asctime)s] - [General] - %(message)s"),
        log_stdout=log_stdout,
        log_level=getattr(logging, log_level),
    )
    gpu_specific_formatter = [
        logging.Formatter("[%(asctime)s] - [AppleGPU# {}] - %(message)s".format(idx))
        for idx in range(device_count)
    ]
    return logger, handler, gpu_specific_formatter


@runtime_checkable
class CliObject(EpilogFormatter, HasRegistry[SinkImpl], Protocol):
    def get_device_telemetry(self) -> AppleTelemetryClientProtocol: ...

    @property
    def clock(self) -> Clock: ...

    def get_ram_utilization(self) -> float: ...

    def get_hostname(self) -> str: ...

    def looptimes(self, once: bool) -> Iterable[int]: ...


@dataclass
class CliObjectImpl:
    registry: Mapping[str, Factory[SinkImpl]] = field(default_factory=lambda: registry)
    clock: Clock = field(default_factory=ClockImpl)

    def get_device_telemetry(self) -> AppleTelemetryClientProtocol:
        return AppleDeviceTelemetryClient()

    def get_ram_utilization(self) -> float:
        return get_ram_utilization()

    def get_hostname(self) -> str:
        return socket.gethostname().replace(".local", "")

    def format_epilog(self) -> str:
        return get_docs_for_registry(self.registry) + get_docs_for_references(
            [
                "https://omegaconf.readthedocs.io/en/2.2_branch/usage.html#from-a-dot-list"
            ]
        )

    def looptimes(self, once: bool) -> Iterable[int]:
        if once:
            return range(1)
        return itertools.count(0)


class CustomCommand(
    DynamicEpilogCommand[CliObject],
    obj_cls=CliObject,  # type: ignore[type-abstract]
):
    pass


_default_obj: CliObject = CliObjectImpl()


@click_default_cmd(cls=CustomCommand, context_settings={"obj": _default_obj})
@cluster_option
@sink_option
@sink_opts_option
@log_level_option
@log_folder_option
@stdout_option
@heterogeneous_cluster_v1_option
@click.option(
    "--push-interval",
    type=click.IntRange(min=1),
    default=60,
    help="The interval in seconds to push metrics.",
)
@click.option(
    "--collect-interval",
    type=click.IntRange(min=1),
    default=10,
    help="The interval in seconds to collect telemetry data.",
)
@interval_option(default=90)
@click.option(
    "--vendor",
    type=str,
    default="apple",
    show_default=True,
    help="GPU vendor name reported in metric resource attributes.",
)
@once_option
@click.pass_obj
@typechecked
def main(
    obj: CliObject,
    cluster: Optional[str],
    sink: str,
    sink_opts: Collection[str],
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"],
    log_folder: str,
    heterogeneous_cluster_v1: bool,
    push_interval: int,
    collect_interval: int,
    stdout: bool,
    interval: int,
    vendor: str,
    once: bool,
) -> None:
    """Script for reading Apple Silicon / macOS GPU metrics via IOKit and IOReport."""
    global logger

    device_telemetry = obj.get_device_telemetry()
    device_count = device_telemetry.get_device_count()
    hostname = obj.get_hostname()

    logger, log_handler, gpu_specific_formatter = log_setup(
        log_folder, hostname, device_count, stdout, log_level
    )

    base_resource = [
        f"gpu.vendor={vendor}",
        f"host.name={hostname}",
    ]
    if cluster:
        base_resource.append(f"k8s.cluster.name={cluster}")

    augmented_sink_opts = list(sink_opts)
    for attr in base_resource:
        augmented_sink_opts.append(f"metric_resource_attributes.{attr}")
        augmented_sink_opts.append(f"log_resource_attributes.{attr}")
    try:
        sink_impl = obj.registry[sink](
            **oc.from_dotlist(augmented_sink_opts)  # type: ignore[arg-type]
        )
    except ValueError as e:
        if hasattr(device_telemetry, "close"):
            device_telemetry.close()
        raise click.UsageError(str(e))

    gpu_uuid_by_index: Dict[int, Optional[str]] = {}
    gpu_model_by_index: Dict[int, Optional[str]] = {}
    for device_index in range(device_count):
        handle = log_error(device_telemetry.get_device_by_index)(device_index)
        if handle is not None:
            gpu_uuid_by_index[device_index] = log_error(handle.get_uuid)()
            gpu_model_by_index[device_index] = log_error(handle.get_name)()
        else:
            gpu_uuid_by_index[device_index] = None
            gpu_model_by_index[device_index] = None

    first_tick_ever = True
    try:
        for _ in obj.looptimes(once):
            run_st_time = obj.clock.monotonic()

            accumulators = [
                Accumulator[DeviceMetrics](max_fields(DeviceMetrics))
                for _ in range(device_count)
            ]

            first_sample = True
            while first_sample or (obj.clock.monotonic() - run_st_time < push_interval):
                first_sample = False
                # Avoid redundant refresh on the very first tick since __init__ already sampled
                if first_tick_ever:
                    first_tick_ever = False
                elif hasattr(device_telemetry, "refresh"):
                    log_error(device_telemetry.refresh)()

                for device_index, accumulator in enumerate(accumulators):
                    log_handler.setFormatter(gpu_specific_formatter[device_index])

                    handle = log_error(device_telemetry.get_device_by_index)(
                        device_index
                    )
                    if handle is None:
                        continue

                    accumulator.tell(get_device_metrics_basic(handle))

                if once and push_interval <= collect_interval:
                    break
                remaining = push_interval - (obj.clock.monotonic() - run_st_time)
                if remaining <= 0:
                    break
                obj.clock.sleep(min(collect_interval, remaining))

            log_time = obj.clock.unixtime()
            indexed_device_metrics: List[IndexedDeviceMetrics] = []
            collected_metrics: List[DeviceMetrics] = []

            for index, accumulator in enumerate(accumulators):
                metrics = accumulator.ask_maybe()
                if metrics is None:
                    logger.warning(
                        "Skipping AppleGPU# %d: no samples collected in window", index
                    )
                    continue

                collected_metrics.append(metrics)
                indexed_device_metrics.append(
                    IndexedDeviceMetrics(
                        gpu_index=index,
                        gpu_uuid=gpu_uuid_by_index.get(index),
                        gpu_model=gpu_model_by_index.get(index),
                        **asdict(metrics),
                    )
                )

                device_plus_job_metrics = DevicePlusJobMetrics(
                    gpu_id=index,
                    hostname=hostname,
                    **asdict(metrics),
                    **asdict(JobInfo()),
                )

                sink_impl.write(
                    Log(ts=log_time, message=[device_plus_job_metrics]),
                    additional_params=SinkAdditionalParams(data_type=DataType.LOG),
                )
                logger.debug(
                    json.dumps(asdict(device_plus_job_metrics), sort_keys=True)
                )

            host_level_metrics = compute_host_level_metrics(
                collected_metrics, obj.get_ram_utilization
            )
            logger.debug(json.dumps(asdict(host_level_metrics), sort_keys=True))

            sink_impl.write(
                Log(
                    ts=log_time,
                    message=indexed_device_metrics + [host_level_metrics],
                ),
                additional_params=SinkAdditionalParams(data_type=DataType.METRIC),
            )

            if not once:
                obj.clock.sleep(
                    max(0, interval - (obj.clock.monotonic() - run_st_time))
                )
    finally:
        if hasattr(sink_impl, "shutdown"):
            sink_impl.shutdown()
        if hasattr(device_telemetry, "close"):
            device_telemetry.close()
