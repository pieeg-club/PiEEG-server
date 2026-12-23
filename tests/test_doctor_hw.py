"""Tests for the opt-in ADS1299 hardware self-test (`pieeg-server doctor --hardware`)."""

from __future__ import annotations

import errno
import math
import sys

import pytest

from pieeg_server.__main__ import parse_args
from pieeg_server.doctor_hw import (
    CH_REGS,
    CMD_RDATAC,
    CMD_RESET,
    CMD_SDATAC,
    CMD_START,
    CMD_STOP,
    REG_CONFIG1,
    REG_CONFIG3,
    UV_SCALE,
    analyze_short_channel,
    analyze_test_signal_channel,
    run_hardware_check,
)


def _encode_24bit(uv: float) -> tuple[int, int, int]:
    code = int(round(uv / UV_SCALE))
    code = max(-(1 << 23), min((1 << 23) - 1, code))
    if code < 0:
        code += 1 << 24
    return (code >> 16) & 0xFF, (code >> 8) & 0xFF, code & 0xFF


class _FakeAds1299:
    """Simulated ADS1299 state machine with realistic RREG/RDATAC/CS/CLK behavior."""

    def __init__(
        self,
        *,
        chip_id: int = 0x3E,
        needs_ext_clock: bool = False,
        ignore_writes: bool = False,
        bad_status: bool = False,
        noisy_channels: set[int] | None = None,
        stuck_channels: set[int] | None = None,
        dead_test_channels: set[int] | None = None,
        drdy_stuck: int | None = None,
    ):
        self.chip_id = chip_id
        self.needs_ext_clock = needs_ext_clock
        self.ext_clock_present = not needs_ext_clock
        self.ignore_writes = ignore_writes
        self.bad_status = bad_status
        self.noisy_channels = noisy_channels or set()
        self.stuck_channels = stuck_channels or set()
        self.dead_test_channels = dead_test_channels or set()
        self.drdy_stuck = drdy_stuck
        self.rdatac = True
        self.converting = False
        self.drdy_level = 1
        self.sample_idx = 0
        self.regs: dict[int, int] = {}
        self._apply_reset_defaults()

    def _apply_reset_defaults(self):
        self.rdatac = True
        self.regs = {
            0x00: self.chip_id,
            0x01: 0x96,
            0x02: 0xC0,
            0x03: 0x60,
            0x14: 0x0F,
        }
        for r in CH_REGS:
            self.regs[r] = 0x61

    def xfer(self, data: list[int]) -> list[int]:
        if not self.ext_clock_present:
            return [0x00] * len(data)
        cmd = data[0]
        if len(data) == 1:
            if cmd == CMD_RESET:
                self._apply_reset_defaults()
            elif cmd == CMD_SDATAC:
                self.rdatac = False
            elif cmd == CMD_RDATAC:
                self.rdatac = True
            elif cmd == CMD_START:
                self.converting = True
                self.drdy_level = 0
            elif cmd == CMD_STOP:
                self.converting = False
            return [0x00]
        if (cmd & 0xE0) == 0x40 and len(data) >= 3:
            reg = cmd & 0x1F
            # Real ADS1299 ignores WREG while in RDATAC mode
            if not self.rdatac and not self.ignore_writes:
                val = data[2] & 0xFF
                # Simulate read-only bit 0 (BIAS_STAT=0) on CONFIG3
                if reg == REG_CONFIG3:
                    val &= 0xFE
                self.regs[reg] = val
            return [0x00] * len(data)
        if (cmd & 0xE0) == 0x20 and len(data) >= 3:
            reg = cmd & 0x1F
            if self.rdatac:
                return [0x00] * len(data)
            return [0x00, 0x00, self.regs.get(reg, 0x00)]
        return [0x00] * len(data)

    def read_frame(self) -> list[int]:
        if not self.ext_clock_present:
            return [0x00] * 27
        header = [0x00, 0x00, 0x00] if self.bad_status else [0xC0, 0x00, 0x00]
        out = list(header)
        t = self.sample_idx / 250.0
        self.sample_idx += 1
        # DRDY goes high right after clocking out frame
        self.drdy_level = 1
        for k, reg in enumerate(CH_REGS):
            mode = self.regs.get(reg, 0x00) & 0x07
            if k in self.stuck_channels:
                uv = 0.0
            elif mode == 0x01:
                if k in self.noisy_channels:
                    uv = 1200.0 * math.sin(2 * math.pi * 50 * t + k)
                else:
                    uv = 0.6 * math.sin(2 * math.pi * 17 * t + k)
            elif mode == 0x05 and (self.regs.get(0x02, 0) & 0x10):
                if k in self.dead_test_channels:
                    uv = 0.5 * math.sin(2 * math.pi * 17 * t)
                else:
                    sq = 1875.0 if (t % 1.0) < 0.5 else -1875.0
                    uv = sq + 0.5 * math.sin(2 * math.pi * 17 * t + k)
            else:
                uv = 500.0 * math.sin(2 * math.pi * 50 * t + k)
            out.extend(_encode_24bit(uv))
        return out


class _FakeHarness:
    """Wires 1..3 _FakeAds1299 chips into _ShieldRig's spi_factory & line_factory."""

    def __init__(self, chips: list[_FakeAds1299], *, shared_clock: bool = False, busy_gpio: bool = False):
        self.chips = chips
        self.shared_clock = shared_clock
        self.busy_gpio = busy_gpio
        self.cs_levels: dict[int, int] = {19: 1, 21: 1}
        self.now = 0.0

    def _active_chip_on_bus(self, bus_dev: tuple[int, int]) -> _FakeAds1299 | None:
        if bus_dev == (0, 0):
            return self.chips[0]
        # spidev(0, 1): routed by manual CS lines GPIO19 (chip 2) and GPIO21 (chip 3)
        active = []
        if len(self.chips) >= 2 and self.cs_levels.get(19, 1) == 0:
            active.append(self.chips[1])
        if len(self.chips) >= 3 and self.cs_levels.get(21, 1) == 0:
            active.append(self.chips[2])
        return active[0] if len(active) == 1 else None

    def _propagate_clock(self):
        if self.shared_clock and self.chips:
            clk_en = bool(self.chips[0].regs.get(REG_CONFIG1, 0) & 0x20)
            for downstream in self.chips[1:]:
                downstream.ext_clock_present = clk_en

    def spi_factory(self):
        harness = self

        class _Spi:
            def __init__(self):
                self.bus_dev = (0, 0)
                self.max_speed_hz = 4_000_000
                self.mode = 1
                self.bits_per_word = 8
                self.lsbfirst = False

            def open(self, bus: int, dev: int):
                self.bus_dev = (bus, dev)

            def xfer2(self, data: list[int]) -> list[int]:
                chip = harness._active_chip_on_bus(self.bus_dev)
                if chip is None:
                    return [0x00] * len(data)
                res = chip.xfer(data)
                harness._propagate_clock()
                return res

            def readbytes(self, n: int) -> list[int]:
                chip = harness._active_chip_on_bus(self.bus_dev)
                if chip is None:
                    return [0x00] * n
                return chip.read_frame()[:n]

            def close(self):
                pass

        return _Spi()

    def line_factory(self, _chip_fd: int, offset: int, *, output: bool, default: int = 1, label: bytes = b""):
        if self.busy_gpio:
            raise OSError(errno.EBUSY, "Device or resource busy")
        harness = self
        if output:
            harness.cs_levels[offset] = default & 1

        drdy_map = {26: 0, 216: 0, 13: 1, 5: 2}

        class _Line:
            def get(self) -> int:
                idx = drdy_map[offset]
                chip = harness.chips[idx]
                if chip.drdy_stuck is not None:
                    if chip.drdy_stuck == 1:
                        harness.now += 0.02
                    return chip.drdy_stuck
                if not chip.converting or not chip.ext_clock_present:
                    harness.now += 0.02
                    return 1
                # Simulate 250 Hz conversion period (4 ms) when waiting for DRDY low
                if chip.drdy_level == 1:
                    chip.drdy_level = 0
                    if idx == 0:
                        harness.now += 1.0 / 250.0
                    return 1
                return 0

            def set(self, value: int):
                harness.cs_levels[offset] = value & 1

            def close(self):
                pass

        return _Line()

    def rig_kwargs(self) -> dict:
        return {
            "spi_factory": self.spi_factory,
            "line_factory": self.line_factory,
            "sleep_fn": lambda _s: None,
            "clock_fn": lambda: self.now,
        }


class TestDoctorHardwareChecks:
    @pytest.mark.parametrize("device,num_chips", [("pieeg8", 1), ("pieeg16", 2), ("pieeg24", 3)])
    def test_healthy_boards_pass(self, device, num_chips):
        chips = [
            _FakeAds1299(needs_ext_clock=(device == "pieeg24" and i > 0))
            for i in range(num_chips)
        ]
        harness = _FakeHarness(chips, shared_clock=(device == "pieeg24"))
        oks, warns, fails = [], [], []
        issues, warnings = run_hardware_check(
            device=device,
            ok_fn=oks.append,
            warn_fn=warns.append,
            fail_fn=fails.append,
            _rig_kwargs=harness.rig_kwargs(),
        )
        assert issues == 0
        assert warnings == 0
        assert fails == []
        assert any("Hardware OK" in m for m in oks)

    def test_spi_no_response_detected_before_analog_tests(self):
        chips = [_FakeAds1299(chip_id=0x00), _FakeAds1299(chip_id=0x3E)]
        harness = _FakeHarness(chips)
        fails = []
        issues, _ = run_hardware_check(
            device="pieeg16",
            ok_fn=lambda _: None,
            warn_fn=lambda _: None,
            fail_fn=fails.append,
            _rig_kwargs=harness.rig_kwargs(),
        )
        assert issues >= 2
        assert any("Chip 1" in m and "no SPI response" in m for m in fails)
        assert any("SPI / chip-select communication failed" in m for m in fails)

    def test_register_readback_catches_ignored_writes(self):
        chips = [_FakeAds1299(ignore_writes=True), _FakeAds1299()]
        harness = _FakeHarness(chips)
        fails = []
        issues, _ = run_hardware_check(
            device="pieeg16",
            ok_fn=lambda _: None,
            warn_fn=lambda _: None,
            fail_fn=fails.append,
            _rig_kwargs=harness.rig_kwargs(),
        )
        assert issues >= 2
        assert any("register readback mismatch" in m for m in fails)

    def test_chip1_analog_fault_distinguished_from_spi_issue(self):
        chips = [
            _FakeAds1299(noisy_channels=set(range(8)), dead_test_channels=set(range(8))),
            _FakeAds1299(),
        ]
        harness = _FakeHarness(chips)
        oks, fails = [], []
        issues, _ = run_hardware_check(
            device="pieeg16",
            ok_fn=oks.append,
            warn_fn=lambda _: None,
            fail_fn=fails.append,
            _rig_kwargs=harness.rig_kwargs(),
        )
        assert issues >= 3
        assert any("Chip 1" in m and "RREG OK" in m for m in oks)
        assert any("Internal short (0x01): FAIL" in m for m in fails)
        assert any("Test signal (0x05): FAIL" in m for m in fails)
        assert any("confirmed hardware fault" in m for m in fails)

    def test_drdy_stuck_high_and_stuck_low_caught(self):
        # Stuck high -> timeout
        h_high = _FakeHarness([_FakeAds1299(drdy_stuck=1)])
        fails_high = []
        run_hardware_check(
            device="pieeg8",
            ok_fn=lambda _: None,
            warn_fn=lambda _: None,
            fail_fn=fails_high.append,
            _rig_kwargs=h_high.rig_kwargs(),
        )
        assert any("timed out (stuck high)" in m for m in fails_high)

        # Stuck low on chip 2 while chip 1 clocks normally
        h_low = _FakeHarness([_FakeAds1299(), _FakeAds1299(drdy_stuck=0)])
        fails_low = []
        run_hardware_check(
            device="pieeg16",
            ok_fn=lambda _: None,
            warn_fn=lambda _: None,
            fail_fn=fails_low.append,
            _rig_kwargs=h_low.rig_kwargs(),
        )
        assert any("Chip 2" in m and "stuck low" in m for m in fails_low)

    def test_corrupt_chip1_status_header_caught(self):
        harness = _FakeHarness([_FakeAds1299(bad_status=True), _FakeAds1299()])
        fails = []
        issues, _ = run_hardware_check(
            device="pieeg16",
            ok_fn=lambda _: None,
            warn_fn=lambda _: None,
            fail_fn=fails.append,
            _rig_kwargs=harness.rig_kwargs(),
        )
        assert issues >= 2
        assert any("Corrupted SPI status headers" in m for m in fails)

    def test_gpio_busy_reports_stop_service_hint(self):
        harness = _FakeHarness([_FakeAds1299()], busy_gpio=True)
        fails = []
        issues, _ = run_hardware_check(
            device="pieeg8",
            ok_fn=lambda _: None,
            warn_fn=lambda _: None,
            fail_fn=fails.append,
            _rig_kwargs=harness.rig_kwargs(),
        )
        assert issues == 1
        assert any("systemctl stop pieeg-server" in m for m in fails)

    def test_stuck_constant_channel_fails_short_test(self):
        status, rms, reason = analyze_short_channel([0.0] * 250)
        assert status == "fail"
        assert rms == 0.0
        assert "stuck" in reason

        status_railed, _, reason_railed = analyze_short_channel([2_200_000.0, 2_200_000.5] * 125)
        assert status_railed == "fail"
        assert "railed" in reason_railed

    def test_square_wave_validator_rejects_spikes(self):
        # Single huge glitch spike with 3750 uV p2p should fail RMS / crest check
        spikes = [0.0] * 480 + [1875.0] * 10 + [-1875.0] * 10
        ok, _, _ = analyze_test_signal_channel(spikes)
        assert not ok

    def test_cli_parses_doctor_hardware_flags(self, monkeypatch):
        monkeypatch.setattr(
            sys, "argv",
            ["pieeg-server", "doctor", "--hardware", "--device", "pieeg24", "--spi-speed", "1000000"],
        )
        args = parse_args()
        assert args.command == "doctor"
        assert args.hardware is True
        assert args.device == "pieeg24"
        assert args.spi_speed == 1_000_000
