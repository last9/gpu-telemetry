# Copyright (c) Last9, Inc.
"""Apple Silicon / macOS GPU telemetry client using IOKit (IOAccelerator) and IOReport.

Works without root/sudo on Apple Silicon Macs (M1/M2/M3/M4/M5 series):
  - `ioreg -r -d 1 -w 0 -c IOAccelerator -a` (XML plist) exposes:
      * model name (e.g., "Apple M5 Pro")
      * driver version (IOSourceVersion)
      * PerformanceStatistics:
          - Device Utilization %
          - Renderer Utilization %
          - Tiler Utilization %
          - In use system memory (bytes)
          - Alloc system memory (bytes)
          - recoveryCount
      * IOPowerManagement.CurrentPowerState
  - `sysctl -n hw.memsize` provides total unified memory (bytes).
  - `ioreg -r -d 1 -w 0 -c IOPlatformExpertDevice -a` provides IOPlatformUUID.
  - Optional best-effort `libIOReport.dylib` sampler reads real-time GPU power (W)
    and cumulative GPU energy (mJ) from the "Energy Model" -> "GPU Energy" channel.
"""

import ctypes
import ctypes.util
import logging
import plistlib
import subprocess
import time
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

from l9gpu.monitoring.device_telemetry_client import (
    ApplicationClockInfo,
    DeviceTelemetryException,
    GPUMemory,
    GPUUtilization,
    ProcessInfo,
    RemappedRowInfo,
)

logger = logging.getLogger(__name__)


def _run_command_bytes(args: List[str]) -> bytes:
    """Run a command and return its raw stdout bytes."""
    try:
        result = subprocess.run(
            args,
            capture_output=True,
            timeout=10,
        )
        if result.returncode != 0:
            stderr = result.stderr.decode("utf-8", errors="replace").strip()
            raise DeviceTelemetryException(
                f"{args[0]} exited with code {result.returncode}: {stderr}"
            )
        return result.stdout
    except FileNotFoundError as e:
        raise DeviceTelemetryException(
            f"{args[0]} not found — Apple GPU monitoring requires macOS"
        ) from e
    except subprocess.TimeoutExpired as e:
        raise DeviceTelemetryException(f"{args[0]} timed out") from e


def _parse_ioreg_plist(raw: bytes) -> List[Dict[str, Any]]:
    """Parse XML plist output from `ioreg -a` into a list of dicts."""
    if not raw or not raw.strip():
        return []
    try:
        parsed = plistlib.loads(raw)
    except Exception as e:
        raise DeviceTelemetryException(f"Failed to parse ioreg plist: {e}") from e
    if isinstance(parsed, list):
        return [item for item in parsed if isinstance(item, dict)]
    if isinstance(parsed, dict):
        return [parsed]
    return []


def _extract_accelerators(entries: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Recursively collect IOAccelerator entries that contain PerformanceStatistics or model."""
    found: List[Dict[str, Any]] = []
    for entry in entries:
        if "PerformanceStatistics" in entry or "model" in entry:
            found.append(entry)
        children = entry.get("IORegistryEntryChildren")
        if isinstance(children, list):
            found.extend(
                _extract_accelerators([c for c in children if isinstance(c, dict)])
            )
    return found


def _get_platform_uuid(
    run_cmd: Callable[[List[str]], bytes] = _run_command_bytes,
) -> str:
    """Fetch macOS hardware IOPlatformUUID (fallback to 'unknown')."""
    try:
        raw = run_cmd(
            ["ioreg", "-r", "-d", "1", "-w", "0", "-c", "IOPlatformExpertDevice", "-a"]
        )
        entries = _parse_ioreg_plist(raw)
        for entry in entries:
            uuid = entry.get("IOPlatformUUID")
            if isinstance(uuid, str) and uuid:
                return uuid
    except DeviceTelemetryException:
        pass
    return "unknown"


def _get_total_memory_bytes(
    run_cmd: Callable[[List[str]], bytes] = _run_command_bytes,
) -> int:
    """Fetch total unified memory size in bytes via sysctl."""
    try:
        raw = run_cmd(["sysctl", "-n", "hw.memsize"])
        return int(raw.decode("utf-8").strip())
    except (DeviceTelemetryException, ValueError):
        return 0


def _get_cpu_brand(
    run_cmd: Callable[[List[str]], bytes] = _run_command_bytes,
) -> str:
    """Fetch Apple Silicon chip name via sysctl as fallback model name."""
    try:
        raw = run_cmd(["sysctl", "-n", "machdep.cpu.brand_string"])
        name = raw.decode("utf-8").strip()
        if name:
            return name
    except DeviceTelemetryException:
        pass
    return "Apple Silicon GPU"


class _IOReportGPUPowerSampler:
    """Best-effort, rootless GPU power/energy sampler using macOS libIOReport.dylib."""

    _CF_STRING_ENCODING_UTF8 = 0x08000100

    def __init__(self) -> None:
        self._available = False
        self._cf: Any = None
        self._ior: Any = None
        self._subscription: Any = None
        self._subscribed_channels: Any = None
        self._last_sample: Any = None
        self._last_ts: Optional[float] = None
        self._cumulative_mj: float = 0.0
        self._init_ioreport()

    def _cfstr(self, s: str) -> ctypes.c_void_p:
        return self._cf.CFStringCreateWithCString(
            None, s.encode("utf-8"), self._CF_STRING_ENCODING_UTF8
        )

    def _cfstr_to_py(self, cf_str: ctypes.c_void_p) -> str:
        if not cf_str:
            return ""
        buf = ctypes.create_string_buffer(256)
        ok = self._cf.CFStringGetCString(
            cf_str, buf, ctypes.sizeof(buf), self._CF_STRING_ENCODING_UTF8
        )
        return buf.value.decode("utf-8", errors="replace") if ok else ""

    def _init_ioreport(self) -> None:
        try:
            cf_path = ctypes.util.find_library("CoreFoundation")
            if not cf_path:
                return
            cf = ctypes.CDLL(cf_path)
            ior = ctypes.CDLL("/usr/lib/libIOReport.dylib")

            # CoreFoundation signatures
            cf.CFStringCreateWithCString.argtypes = [
                ctypes.c_void_p,
                ctypes.c_char_p,
                ctypes.c_uint32,
            ]
            cf.CFStringCreateWithCString.restype = ctypes.c_void_p

            cf.CFStringGetCString.argtypes = [
                ctypes.c_void_p,
                ctypes.c_char_p,
                ctypes.c_long,
                ctypes.c_uint32,
            ]
            cf.CFStringGetCString.restype = ctypes.c_bool

            cf.CFRelease.argtypes = [ctypes.c_void_p]
            cf.CFRelease.restype = None

            cf.CFDictionaryGetValue.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
            cf.CFDictionaryGetValue.restype = ctypes.c_void_p

            cf.CFArrayGetCount.argtypes = [ctypes.c_void_p]
            cf.CFArrayGetCount.restype = ctypes.c_long

            cf.CFArrayGetValueAtIndex.argtypes = [ctypes.c_void_p, ctypes.c_long]
            cf.CFArrayGetValueAtIndex.restype = ctypes.c_void_p

            # IOReport signatures
            ior.IOReportCopyChannelsInGroup.argtypes = [
                ctypes.c_void_p,
                ctypes.c_void_p,
                ctypes.c_uint64,
                ctypes.c_uint64,
                ctypes.c_uint64,
            ]
            ior.IOReportCopyChannelsInGroup.restype = ctypes.c_void_p

            ior.IOReportCreateSubscription.argtypes = [
                ctypes.c_void_p,
                ctypes.c_void_p,
                ctypes.POINTER(ctypes.c_void_p),
                ctypes.c_uint64,
                ctypes.c_void_p,
            ]
            ior.IOReportCreateSubscription.restype = ctypes.c_void_p

            ior.IOReportCreateSamples.argtypes = [
                ctypes.c_void_p,
                ctypes.c_void_p,
                ctypes.c_void_p,
            ]
            ior.IOReportCreateSamples.restype = ctypes.c_void_p

            ior.IOReportCreateSamplesDelta.argtypes = [
                ctypes.c_void_p,
                ctypes.c_void_p,
                ctypes.c_void_p,
            ]
            ior.IOReportCreateSamplesDelta.restype = ctypes.c_void_p

            ior.IOReportChannelGetChannelName.argtypes = [ctypes.c_void_p]
            ior.IOReportChannelGetChannelName.restype = ctypes.c_void_p

            ior.IOReportChannelGetUnitLabel.argtypes = [ctypes.c_void_p]
            ior.IOReportChannelGetUnitLabel.restype = ctypes.c_void_p

            ior.IOReportSimpleGetIntegerValue.argtypes = [
                ctypes.c_void_p,
                ctypes.c_int32,
            ]
            ior.IOReportSimpleGetIntegerValue.restype = ctypes.c_int64

            self._cf = cf
            self._ior = ior

            group = self._cfstr("Energy Model")
            channels = ior.IOReportCopyChannelsInGroup(group, None, 0, 0, 0)
            cf.CFRelease(group)
            if not channels:
                return

            sub_channels = ctypes.c_void_p()
            sub = ior.IOReportCreateSubscription(
                None, channels, ctypes.byref(sub_channels), 0, None
            )
            cf.CFRelease(channels)
            if not sub or not sub_channels.value:
                if sub_channels.value:
                    cf.CFRelease(sub_channels.value)
                if sub:
                    cf.CFRelease(sub)
                return

            self._subscription = sub
            self._subscribed_channels = sub_channels.value
            self._last_sample = ior.IOReportCreateSamples(
                self._subscription, self._subscribed_channels, None
            )
            if not self._last_sample:
                self.close()
                return
            self._last_ts = time.monotonic()
            self._available = True
        except Exception as e:
            logger.debug("IOReport GPU power sampler unavailable: %s", e)
            self.close()

    def close(self) -> None:
        """Release CoreFoundation handles held by the sampler."""
        self._available = False
        if self._cf is None:
            return
        for attr in ("_last_sample", "_subscribed_channels", "_subscription"):
            handle = getattr(self, attr, None)
            if handle:
                try:
                    self._cf.CFRelease(handle)
                except Exception:
                    pass
                setattr(self, attr, None)

    def __del__(self) -> None:
        self.close()

    def sample_power_and_energy(self) -> Tuple[Optional[float], Optional[int]]:
        """Return (gpu_power_watts, cumulative_gpu_energy_mj) since previous sample."""
        if not self._available:
            return None, None
        try:
            now = time.monotonic()
            dt = now - (self._last_ts or now)
            if dt < 0.05:
                time.sleep(0.1)
                now = time.monotonic()
                dt = now - (self._last_ts or now)

            curr = self._ior.IOReportCreateSamples(
                self._subscription, self._subscribed_channels, None
            )
            if not curr:
                return None, None

            delta = self._ior.IOReportCreateSamplesDelta(self._last_sample, curr, None)
            self._cf.CFRelease(self._last_sample)
            self._last_sample = curr
            self._last_ts = now

            if not delta:
                return None, None

            key = self._cfstr("IOReportChannels")
            arr = self._cf.CFDictionaryGetValue(delta, key)
            self._cf.CFRelease(key)

            gpu_energy_mj_total = 0.0
            found_gpu_energy = False
            if arr:
                count = self._cf.CFArrayGetCount(arr)
                for i in range(count):
                    item = self._cf.CFArrayGetValueAtIndex(arr, i)
                    name = self._cfstr_to_py(
                        self._ior.IOReportChannelGetChannelName(item)
                    )
                    if name == "GPU Energy":
                        raw_val = self._ior.IOReportSimpleGetIntegerValue(item, 0)
                        unit = self._cfstr_to_py(
                            self._ior.IOReportChannelGetUnitLabel(item)
                        ).strip()
                        # Convert energy delta to millijoules
                        if unit == "nJ":
                            energy_mj = raw_val / 1e6
                        elif unit == "uJ":
                            energy_mj = raw_val / 1e3
                        elif unit == "mJ":
                            energy_mj = float(raw_val)
                        elif unit == "J":
                            energy_mj = raw_val * 1e3
                        else:
                            # Default macOS Apple Silicon Energy Model unit is mJ
                            energy_mj = float(raw_val)
                        gpu_energy_mj_total += max(0.0, energy_mj)
                        found_gpu_energy = True

            self._cf.CFRelease(delta)

            if not found_gpu_energy or dt <= 0:
                return None, None

            # Watts = Joules / seconds = (mJ / 1000) / dt
            watts = (gpu_energy_mj_total / 1000.0) / dt
            self._cumulative_mj += gpu_energy_mj_total
            return round(watts, 3), int(self._cumulative_mj)
        except Exception as e:
            logger.debug("Failed to sample IOReport GPU power: %s", e)
            return None, None


class AppleGPUDevice:
    """Wraps a single Apple Silicon / macOS IOAccelerator entry."""

    def __init__(
        self,
        index: int,
        entry: Dict[str, Any],
        *,
        platform_uuid: str,
        total_memory_bytes: int,
        fallback_model: str,
        power_watts: Optional[float] = None,
        energy_mj: Optional[int] = None,
    ) -> None:
        self.index = index
        self._entry = entry
        self._perf: Dict[str, Any] = entry.get("PerformanceStatistics") or {}
        self._platform_uuid = platform_uuid
        self._total_memory_bytes = total_memory_bytes
        self._fallback_model = fallback_model
        self._power_watts = power_watts
        self._energy_mj = energy_mj

    def _int_perf(self, key: str) -> Optional[int]:
        val = self._perf.get(key)
        if isinstance(val, (int, float)) and not isinstance(val, bool):
            return int(val)
        return None

    def get_compute_processes(self) -> List[ProcessInfo]:
        return []

    def get_retired_pages_double_bit_ecc_error(self) -> Iterable[int]:
        return []

    def get_retired_pages_multiple_single_bit_ecc_errors(self) -> Iterable[int]:
        return []

    def get_retired_pages_pending_status(self) -> int:
        return 0

    def get_remapped_rows(self) -> RemappedRowInfo:
        return RemappedRowInfo(
            correctable=0,
            uncorrectable=0,
            pending=0,
            failure=0,
        )

    def get_ecc_uncorrected_volatile_total(self) -> int:
        return 0

    def get_ecc_corrected_volatile_total(self) -> int:
        return 0

    def get_enforced_power_limit(self) -> Optional[int]:
        return None

    def get_power_usage(self) -> Optional[float]:
        return self._power_watts

    def get_temperature(self) -> Optional[int]:
        return None

    def get_memory_info(self) -> GPUMemory:
        # Prefer resident "In use system memory", falling back to "Alloc system memory"
        used = self._int_perf("In use system memory")
        if used is None:
            used = self._int_perf("Alloc system memory") or 0
        total = self._total_memory_bytes
        free = max(0, total - used) if total > 0 else 0
        return GPUMemory(total=total, free=free, used=used)

    def get_allocated_memory_bytes(self) -> Optional[int]:
        return self._int_perf("Alloc system memory")

    def get_utilization_rates(self) -> GPUUtilization:
        gpu_pct = self._int_perf("Device Utilization %")
        if gpu_pct is None:
            gpu_pct = self._int_perf("Renderer Utilization %") or 0
        return GPUUtilization(gpu=gpu_pct, memory=None)

    def get_uuid(self) -> str:
        return f"APPLE-{self._platform_uuid}-{self.index}"

    def get_name(self) -> str:
        model = self._entry.get("model")
        if isinstance(model, str) and model.strip():
            return model.strip()
        if isinstance(model, bytes):
            decoded = model.rstrip(b"\x00").decode("utf-8", errors="replace").strip()
            if decoded:
                return decoded
        return self._fallback_model

    def get_architecture(self) -> str:
        return "apple_silicon"

    def get_clock_freq(self) -> ApplicationClockInfo:
        return ApplicationClockInfo(graphics_freq=0, memory_freq=0)

    def get_vbios_version(self) -> str:
        version = self._entry.get("IOSourceVersion")
        return str(version) if version is not None else "unknown"

    def get_throttle_reasons(self) -> Optional[int]:
        return None

    def get_power_state(self) -> Optional[int]:
        pm = self._entry.get("IOPowerManagement")
        if (
            isinstance(pm, dict)
            and isinstance(pm.get("CurrentPowerState"), int)
            and not isinstance(pm.get("CurrentPowerState"), bool)
        ):
            return int(pm["CurrentPowerState"])
        return None

    def get_pcie_throughput(self) -> Optional[Tuple[int, int]]:
        return None

    def get_fan_speed(self) -> Optional[int]:
        return None

    def get_encoder_decoder_util(self) -> Optional[Tuple[int, int]]:
        return None

    def get_xid_errors(self) -> Optional[int]:
        return self._int_perf("recoveryCount")

    def get_pcie_replay_count(self) -> Optional[int]:
        return None

    def get_total_energy_consumption(self) -> Optional[int]:
        return self._energy_mj


class AppleDeviceTelemetryClient:
    """Discovers and queries Apple Silicon / macOS GPUs via IOKit and IOReport."""

    def __init__(
        self,
        *,
        run_cmd: Callable[[List[str]], bytes] = _run_command_bytes,
        enable_ioreport: bool = True,
    ) -> None:
        self._run_cmd = run_cmd
        self._platform_uuid = _get_platform_uuid(run_cmd)
        self._total_memory_bytes = _get_total_memory_bytes(run_cmd)
        self._fallback_model = _get_cpu_brand(run_cmd)
        self._power_sampler: Optional[_IOReportGPUPowerSampler] = (
            _IOReportGPUPowerSampler() if enable_ioreport else None
        )
        self._entries: List[Dict[str, Any]] = []
        self._power_watts: Optional[float] = None
        self._energy_mj: Optional[int] = None
        self.refresh()

    def close(self) -> None:
        """Release underlying native resources."""
        if self._power_sampler is not None:
            self._power_sampler.close()

    def refresh(self) -> None:
        """Query fresh IOAccelerator statistics and optional IOReport power."""
        raw = self._run_cmd(
            ["ioreg", "-r", "-d", "1", "-w", "0", "-c", "IOAccelerator", "-a"]
        )
        entries = _extract_accelerators(_parse_ioreg_plist(raw))
        if not entries:
            raise DeviceTelemetryException(
                "No IOAccelerator GPU entries found via ioreg"
            )
        self._entries = entries
        if self._power_sampler is not None:
            self._power_watts, self._energy_mj = (
                self._power_sampler.sample_power_and_energy()
            )

    def get_device_count(self) -> int:
        return len(self._entries)

    def get_device_by_index(self, index: int) -> AppleGPUDevice:
        if index < 0 or index >= len(self._entries):
            raise DeviceTelemetryException(
                f"Apple GPU index {index} out of range (found {len(self._entries)} devices)"
            )
        return AppleGPUDevice(
            index=index,
            entry=self._entries[index],
            platform_uuid=self._platform_uuid,
            total_memory_bytes=self._total_memory_bytes,
            fallback_model=self._fallback_model,
            power_watts=self._power_watts,
            energy_mj=self._energy_mj,
        )
