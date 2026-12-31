# Copyright (c) Last9, Inc.
"""Unit tests for Apple Silicon / macOS GPU telemetry and apple_monitor CLI."""

import json
import plistlib
import tempfile
import unittest
from dataclasses import dataclass, field
from typing import Any, Iterable, List, Mapping

from click.testing import CliRunner
from l9gpu.exporters.do_nothing import DoNothing
from l9gpu.monitoring.cli.apple_monitor import (
    AppleTelemetryClientProtocol,
    CliObjectImpl,
    compute_host_level_metrics,
    get_device_metrics_basic,
    main,
)
from l9gpu.monitoring.clock import Clock
from l9gpu.monitoring.device_telemetry_apple import (
    _extract_accelerators,
    _parse_ioreg_plist,
    AppleDeviceTelemetryClient,
    AppleGPUDevice,
)
from l9gpu.monitoring.device_telemetry_client import DeviceTelemetryException
from l9gpu.monitoring.sink.protocol import SinkImpl
from l9gpu.monitoring.sink.utils import Factory
from l9gpu.tests.fakes import FakeClock


def _make_sample_accel_plist(
    *,
    model: Any = "Apple M5 Pro",
    device_util: int = 42,
    renderer_util: int = 40,
    in_use_mem: int = 4 * 1024**3,
    alloc_mem: int = 6 * 1024**3,
    recovery_count: int = 0,
    power_state: int = 1,
    source_version: str = "362.5.1",
) -> bytes:
    entry = {
        "IOClass": "AGXAcceleratorG17X",
        "model": model,
        "IOSourceVersion": source_version,
        "IOPowerManagement": {"CurrentPowerState": power_state},
        "PerformanceStatistics": {
            "Device Utilization %": device_util,
            "Renderer Utilization %": renderer_util,
            "Tiler Utilization %": 5,
            "In use system memory": in_use_mem,
            "Alloc system memory": alloc_mem,
            "recoveryCount": recovery_count,
        },
    }
    return plistlib.dumps([entry])


def _make_platform_plist(uuid: str = "5C4225E9-9F1C-52FE-9DA6-8C642193473C") -> bytes:
    return plistlib.dumps([{"IOPlatformUUID": uuid}])


class TestAppleDeviceTelemetry(unittest.TestCase):
    def test_parse_ioreg_plist_empty_and_invalid(self) -> None:
        self.assertEqual(_parse_ioreg_plist(b""), [])
        self.assertEqual(_parse_ioreg_plist(b"   \n"), [])
        with self.assertRaises(DeviceTelemetryException):
            _parse_ioreg_plist(b"not-valid-plist")

    def test_extract_accelerators_nested(self) -> None:
        nested = [
            {
                "IOClass": "Root",
                "IORegistryEntryChildren": [
                    {
                        "model": "Apple M5 Pro",
                        "PerformanceStatistics": {"Device Utilization %": 12},
                    }
                ],
            }
        ]
        found = _extract_accelerators(nested)
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0]["model"], "Apple M5 Pro")

    def test_client_parses_metrics_and_identity(self) -> None:
        total_mem = 48 * 1024**3
        accel_bytes = _make_sample_accel_plist(
            device_util=35,
            in_use_mem=8 * 1024**3,
            recovery_count=2,
            power_state=1,
        )

        def fake_run(args: List[str]) -> bytes:
            if "IOAccelerator" in args:
                return accel_bytes
            if "IOPlatformExpertDevice" in args:
                return _make_platform_plist("TEST-UUID-1234")
            if "hw.memsize" in args:
                return f"{total_mem}\n".encode("utf-8")
            if "machdep.cpu.brand_string" in args:
                return b"Apple M5 Pro\n"
            raise AssertionError(f"Unexpected command: {args}")

        client = AppleDeviceTelemetryClient(run_cmd=fake_run, enable_ioreport=False)
        self.assertEqual(client.get_device_count(), 1)

        dev = client.get_device_by_index(0)
        self.assertEqual(dev.get_name(), "Apple M5 Pro")
        self.assertEqual(dev.get_uuid(), "APPLE-TEST-UUID-1234-0")
        self.assertEqual(dev.get_architecture(), "apple_silicon")
        self.assertEqual(dev.get_vbios_version(), "362.5.1")
        self.assertEqual(dev.get_power_state(), 1)
        self.assertEqual(dev.get_xid_errors(), 2)

        util = dev.get_utilization_rates()
        self.assertEqual(util.gpu, 35)
        self.assertIsNone(util.memory)

        mem = dev.get_memory_info()
        self.assertEqual(mem.used, 8 * 1024**3)
        self.assertEqual(mem.total, total_mem)
        self.assertEqual(mem.free, 40 * 1024**3)

        metrics = get_device_metrics_basic(dev)
        self.assertIsNotNone(metrics.gpu_util)
        assert metrics.gpu_util is not None
        self.assertAlmostEqual(metrics.gpu_util, 0.35)
        self.assertIsNone(metrics.mem_util)
        self.assertEqual(metrics.mem_used_bytes, 8 * 1024**3)
        self.assertEqual(metrics.mem_total_bytes, total_mem)
        self.assertEqual(metrics.mem_unified_used_bytes, 8 * 1024**3)
        self.assertEqual(metrics.mem_unified_total_bytes, total_mem)
        self.assertEqual(metrics.mem_used_percent, int(8 / 48 * 100))
        self.assertEqual(metrics.xid_errors, 2)
        self.assertEqual(metrics.gpu_architecture, "apple_silicon")

        with self.assertRaises(DeviceTelemetryException):
            client.get_device_by_index(-1)
        with self.assertRaises(DeviceTelemetryException):
            client.get_device_by_index(1)

    def test_bytes_model_name_decoding(self) -> None:
        dev = AppleGPUDevice(
            index=0,
            entry={
                "model": b"Apple M4 Max\x00",
                "PerformanceStatistics": {"Renderer Utilization %": 25},
            },
            platform_uuid="ABC",
            total_memory_bytes=64 * 1024**3,
            fallback_model="Fallback",
            power_watts=12.5,
            energy_mj=4500,
        )
        self.assertEqual(dev.get_name(), "Apple M4 Max")
        self.assertEqual(dev.get_utilization_rates().gpu, 25)
        self.assertEqual(dev.get_power_usage(), 12.5)
        self.assertEqual(dev.get_total_energy_consumption(), 4500)

    def test_no_accelerators_raises(self) -> None:
        def empty_run(args: List[str]) -> bytes:
            if "IOAccelerator" in args:
                return plistlib.dumps([])
            return b""

        with self.assertRaises(DeviceTelemetryException):
            AppleDeviceTelemetryClient(run_cmd=empty_run, enable_ioreport=False)

    def test_compute_host_level_metrics_empty(self) -> None:
        host = compute_host_level_metrics([], lambda: 0.42)
        self.assertEqual(host.max_gpu_util, 0)
        self.assertEqual(host.min_gpu_util, 0)
        self.assertEqual(host.avg_gpu_util, 0.0)
        self.assertAlmostEqual(host.ram_util, 0.42)


@dataclass
class _FakeAppleCliObject(CliObjectImpl):
    clock: Clock = field(default_factory=FakeClock)
    registry: Mapping[str, Factory[SinkImpl]] = field(
        default_factory=lambda: {"do_nothing": DoNothing}
    )
    fail_get_device: bool = False
    refresh_calls: int = 0
    closed: bool = False

    def get_device_telemetry(self) -> AppleTelemetryClientProtocol:
        parent = self

        class _Client:
            def get_device_count(self) -> int:
                return 1

            def refresh(self) -> None:
                parent.refresh_calls += 1

            def close(self) -> None:
                parent.closed = True

            def get_device_by_index(self, index: int) -> AppleGPUDevice:
                if parent.fail_get_device:
                    raise DeviceTelemetryException("transient ioreg error")
                return AppleGPUDevice(
                    index=index,
                    entry={
                        "model": "Apple M5 Pro",
                        "IOPowerManagement": {"CurrentPowerState": 1},
                        "PerformanceStatistics": {
                            "Device Utilization %": 50,
                            "In use system memory": 2 * 1024**3,
                            "recoveryCount": 0,
                        },
                    },
                    platform_uuid="FAKE-UUID",
                    total_memory_bytes=48 * 1024**3,
                    fallback_model="Apple M5 Pro",
                    power_watts=4.25,
                    energy_mj=1200,
                )

        return _Client()

    def get_ram_utilization(self) -> float:
        return 0.55

    def get_hostname(self) -> str:
        return "test-mac"

    def format_epilog(self) -> str:
        return ""

    def looptimes(self, once: bool) -> Iterable[int]:
        return range(1)


class TestAppleMonitorCLI(unittest.TestCase):
    def test_cli_once_emits_device_and_host_metrics(self) -> None:
        runner = CliRunner(mix_stderr=False)
        fake_obj = _FakeAppleCliObject()

        with tempfile.TemporaryDirectory() as tmp_dir:
            result = runner.invoke(
                main,
                [
                    f"--log-folder={tmp_dir}",
                    "--cluster=local-mac",
                    "--collect-interval=1",
                    "--push-interval=3",
                    "--sink=do_nothing",
                    "--stdout",
                    "--once",
                    "--log-level=DEBUG",
                ],
                obj=fake_obj,
                catch_exceptions=False,
            )

        self.assertEqual(result.exit_code, 0, result.output)
        self.assertTrue(fake_obj.closed)
        # First tick skips redundant refresh; 2 subsequent ticks in 3s window call refresh
        self.assertEqual(fake_obj.refresh_calls, 2)

        lines = [line for line in result.stdout.strip().split("\n") if line]
        self.assertEqual(len(lines), 2, result.stdout)

        device_payload = json.loads(lines[0].split("- ", 2)[2])
        self.assertEqual(device_payload["gpu_util"], 0.5)
        self.assertEqual(device_payload["power_draw"], 4.25)
        self.assertEqual(device_payload["gpu_architecture"], "apple_silicon")

        host_payload = json.loads(lines[1].split("- ", 2)[2])
        self.assertEqual(host_payload["max_gpu_util"], 0.5)
        self.assertAlmostEqual(host_payload["ram_util"], 0.55)

    def test_cli_resilient_when_all_samples_fail(self) -> None:
        runner = CliRunner(mix_stderr=False)
        fake_obj = _FakeAppleCliObject(fail_get_device=True)

        with tempfile.TemporaryDirectory() as tmp_dir:
            result = runner.invoke(
                main,
                [
                    f"--log-folder={tmp_dir}",
                    "--collect-interval=1",
                    "--push-interval=1",
                    "--sink=do_nothing",
                    "--once",
                ],
                obj=fake_obj,
                catch_exceptions=False,
            )

        self.assertEqual(result.exit_code, 0, result.output)
        self.assertTrue(fake_obj.closed)


if __name__ == "__main__":
    unittest.main()
