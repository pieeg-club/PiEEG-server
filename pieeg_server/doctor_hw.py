"""
Opt-in ADS1299 hardware self-test for `pieeg-server doctor --hardware`.

Verifies SPI register readback (ID + config), DRDY sample rate, 0xC0 status
headers, internal-short noise floor (0x01), and internal 1 Hz square-wave test
signal (0x05) across PiEEG-8 (1 chip), PiEEG-16 (2 chips), and PiEEG-24 (3 chips).

Isolated from the production streaming loop and uses no external dependencies
beyond `spidev` and Linux GPIO chardev ioctls.
"""

from __future__ import annotations

from dataclasses import dataclass
import errno
import glob
import math
import os
import platform
import struct
import time

try:
    import fcntl
except ImportError:
    fcntl = None

try:
    import spidev
except ImportError:
    spidev = None

from .profiles import get_profile

# ADS1299 commands
CMD_WAKEUP = 0x02
CMD_RESET = 0x06
CMD_START = 0x08
CMD_STOP = 0x0A
CMD_RDATAC = 0x10
CMD_SDATAC = 0x11

# ADS1299 registers
REG_ID = 0x00
REG_CONFIG1 = 0x01
REG_CONFIG2 = 0x02
REG_CONFIG3 = 0x03
REG_GPIO = 0x14
CH_REGS = tuple(range(0x05, 0x0D))  # CH1SET..CH8SET

FRAME_BYTES = 27
TARGET_SPS = 250
# Match pieeg-server microvolt scale: 4.5e6 * code / (2^24 - 1)
UV_SCALE = 4.5e6 / 16_777_215

# Thresholds (in pieeg-server uV scale, gain 1)
NOISE_WARN_UV = 5.0
NOISE_FAIL_UV = 15.0
RAILED_MEAN_UV = 2_000_000.0
# CONFIG2=0xD4 at gain 1 produces +-1875 uV (3750 uV p-p) 1 Hz square wave
TEST_P2P_MIN_UV = 2_200.0
TEST_P2P_MAX_UV = 5_300.0
TEST_RMS_MIN_UV = 1_100.0
TEST_RMS_MAX_UV = 2_650.0

# Linux GPIO chardev v1 ioctls
_GPIO_GET_CHIPINFO = 0x8044B401
_GPIO_GET_LINEHANDLE = 0xC16CB403
_GPIOHANDLE_GET_VALUES = 0xC040B408
_GPIOHANDLE_SET_VALUES = 0xC040B409
_REQ_INPUT = 1 << 0
_REQ_OUTPUT = 1 << 1


@dataclass(frozen=True)
class ChipSpec:
    index: int          # 0-based chip index
    label: str          # human label, e.g. "Chip 1 (ch 1-8)"
    spi_bus_dev: tuple[int, int]
    cs_gpio: int | None # None when hardware CE0 owns chip select
    drdy_gpio: int


def chip_specs_for_device(device: str, profile_name: str = "auto") -> list[ChipSpec]:
    """Return ADS1299 chip definitions for pieeg8, pieeg16, pieeg24, or jneeg."""
    if device == "jneeg":
        prof = get_profile("jetson-nano" if profile_name == "auto" else profile_name)
        return [ChipSpec(0, "Chip 1 (ch 1-8, CE0)", (0, 0), None, prof.drdy_pin)]
    if device == "pieeg8":
        prof = get_profile(profile_name)
        return [ChipSpec(0, "Chip 1 (ch 1-8, CE0)", (0, 0), None, prof.drdy_pin)]
    if device == "pieeg16":
        prof = get_profile(profile_name)
        return [
            ChipSpec(0, "Chip 1 (ch 1-8, CE0)", (0, 0), None, prof.drdy_pin),
            ChipSpec(1, f"Chip 2 (ch 9-16, GPIO{prof.cs_pin})", (0, 1), prof.cs_pin, prof.drdy_pin_2),
        ]
    if device == "pieeg24":
        return [
            ChipSpec(0, "Chip 1 (ch 1-8, CE0)", (0, 0), None, 26),
            ChipSpec(1, "Chip 2 (ch 9-16, GPIO19)", (0, 1), 19, 13),
            ChipSpec(2, "Chip 3 (ch 17-24, GPIO21)", (0, 1), 21, 5),
        ]
    raise ValueError(f"Unsupported SPI shield device for hardware check: {device!r}")


def detect_gpiochip(explicit: str | None = None, profile_name: str = "auto") -> tuple[str, str]:
    """Locate the 40-pin header GPIO chardev and its kernel label."""
    if explicit:
        return explicit, _read_chip_label(explicit)
    if fcntl is not None:
        fallback = None
        for path in sorted(glob.glob("/dev/gpiochip*")):
            label = _read_chip_label(path)
            if label.startswith("pinctrl-rp1") or label.startswith("pinctrl-bcm") or "tegra" in label:
                return path, label
            if fallback is None and label:
                fallback = (path, label)
        if fallback is not None:
            return fallback
    prof = get_profile(profile_name)
    return prof.gpio_chip, ""


def _read_chip_label(path: str) -> str:
    if fcntl is None:
        return ""
    try:
        fd = os.open(path, os.O_RDWR | os.O_CLOEXEC)
        try:
            buf = bytearray(68)
            fcntl.ioctl(fd, _GPIO_GET_CHIPINFO, buf)
            return buf[32:64].split(b"\x00", 1)[0].decode("ascii", errors="replace")
        finally:
            os.close(fd)
    except OSError:
        return ""


class _GpioLine:
    """Minimal Linux GPIO v1 line handle wrapper."""

    def __init__(self, chip_fd: int, offset: int, *, output: bool, default: int = 1, label: bytes = b"pieeg_doc"):
        self.offset = offset
        self.fd = -1
        buf = bytearray(364)
        struct.pack_into("I", buf, 0, offset)
        struct.pack_into("I", buf, 256, _REQ_OUTPUT if output else _REQ_INPUT)
        buf[260] = default & 1
        tag = label[:31]
        buf[324:324 + len(tag)] = tag
        struct.pack_into("I", buf, 356, 1)
        fcntl.ioctl(chip_fd, _GPIO_GET_LINEHANDLE, buf)
        self.fd = struct.unpack_from("i", buf, 360)[0]
        self._data = bytearray(64)

    def get(self) -> int:
        fcntl.ioctl(self.fd, _GPIOHANDLE_GET_VALUES, self._data)
        return self._data[0]

    def set(self, value: int) -> None:
        self._data[0] = value & 1
        fcntl.ioctl(self.fd, _GPIOHANDLE_SET_VALUES, self._data)

    def close(self) -> None:
        if self.fd >= 0:
            os.close(self.fd)
            self.fd = -1


def decode_ads1299_frame(raw: list[int] | bytes) -> tuple[bool, list[float]]:
    """Decode a 27-byte ADS1299 frame into (status_ok, 8 channel uV values)."""
    status_ok = len(raw) == FRAME_BYTES and (raw[0] & 0xF0) == 0xC0
    channels: list[float] = []
    for i in range(3, 27, 3):
        val = (raw[i] << 16) | (raw[i + 1] << 8) | raw[i + 2]
        if val & 0x800000:
            val -= 1 << 24
        channels.append(val * UV_SCALE)
    return status_ok, channels


def analyze_short_channel(samples: list[float]) -> tuple[str, float, str]:
    """Evaluate 1 channel in internal-short (0x01) mode.

    Returns (status, rms_uv, reason) where status is 'ok', 'warn', or 'fail'.
    """
    if not samples:
        return "fail", 0.0, "no samples"
    n = len(samples)
    mean = sum(samples) / n
    variance = sum((x - mean) ** 2 for x in samples) / n
    rms = math.sqrt(variance)
    ptp = max(samples) - min(samples)
    if ptp == 0.0:
        return "fail", rms, "stuck constant code"
    if abs(mean) >= RAILED_MEAN_UV:
        return "fail", rms, "railed"
    if rms > NOISE_FAIL_UV:
        return "fail", rms, f"{rms:.2f} uV rms"
    if rms >= NOISE_WARN_UV:
        return "warn", rms, f"{rms:.2f} uV rms"
    return "ok", rms, f"{rms:.2f} uV rms"


def analyze_test_signal_channel(samples: list[float]) -> tuple[bool, float, str]:
    """Evaluate 1 channel in internal test-signal (0x05) mode.

    Returns (ok, p2p_uv, reason).
    """
    if len(samples) < 50:
        return False, 0.0, "insufficient samples"
    n = len(samples)
    mean = sum(samples) / n
    centered = [x - mean for x in samples]
    rms = math.sqrt(sum(x * x for x in centered) / n)
    ordered = sorted(centered)
    lo = ordered[max(0, int(0.02 * (n - 1)))]
    hi = ordered[min(n - 1, int(0.98 * (n - 1)))]
    p2p = hi - lo
    if not (TEST_P2P_MIN_UV <= p2p <= TEST_P2P_MAX_UV):
        return False, p2p, f"{p2p:.0f} uVpp (expected ~3750)"
    if not (TEST_RMS_MIN_UV <= rms <= TEST_RMS_MAX_UV):
        return False, p2p, f"non-square waveform (rms {rms:.0f} uV)"
    crest = p2p / (2.0 * rms) if rms > 0 else 0.0
    if not (0.7 <= crest <= 1.4):
        return False, p2p, "irregular waveform"
    return True, p2p, f"{p2p:.0f} uVpp"


class _ShieldRig:
    """Manages SPI + GPIO access across 1, 2, or 3 ADS1299 chips for self-test."""

    def __init__(self, specs: list[ChipSpec], gpiochip_path: str, spi_hz: int, *, shared_clock: bool,
                 spi_factory=None, line_factory=None, sleep_fn=time.sleep, clock_fn=time.perf_counter):
        self.specs = specs
        self.gpiochip_path = gpiochip_path
        self.spi_hz = spi_hz
        self.shared_clock = shared_clock
        self._spi_factory = spi_factory or spidev.SpiDev
        self._line_factory = line_factory or _GpioLine
        self._sleep = sleep_fn
        self._clock = clock_fn
        self._chip_fd = -1
        self._spi: dict[tuple[int, int], object] = {}
        self._cs: dict[int, _GpioLine] = {}
        self._drdy: dict[int, _GpioLine] = {}

    def open(self) -> None:
        if self._line_factory is _GpioLine:
            self._chip_fd = os.open(self.gpiochip_path, os.O_RDWR | os.O_CLOEXEC)
        for spec in self.specs:
            if spec.spi_bus_dev not in self._spi:
                s = self._spi_factory()
                s.open(*spec.spi_bus_dev)
                s.max_speed_hz = self.spi_hz
                s.mode = 0b01
                s.bits_per_word = 8
                s.lsbfirst = False
                self._spi[spec.spi_bus_dev] = s
            if spec.cs_gpio is not None:
                self._cs[spec.index] = self._line_factory(
                    self._chip_fd, spec.cs_gpio, output=True, default=1,
                    label=f"pieeg_doc_cs{spec.index + 1}".encode(),
                )
            self._drdy[spec.index] = self._line_factory(
                self._chip_fd, spec.drdy_gpio, output=False, default=0,
                label=f"pieeg_doc_drdy{spec.index + 1}".encode(),
            )

    def close(self) -> None:
        for spec in self.specs:
            try:
                if spec.spi_bus_dev in self._spi and (spec.cs_gpio is None or spec.index in self._cs):
                    self.cmd(spec.index, CMD_STOP)
                    self.cmd(spec.index, CMD_SDATAC)
                    for reg in CH_REGS:
                        self.wreg(spec.index, reg, 0x00)
            except Exception:
                pass
        for s in self._spi.values():
            try:
                s.close()
            except Exception:
                pass
        for ln in list(self._cs.values()) + list(self._drdy.values()):
            try:
                ln.close()
            except Exception:
                pass
        self._spi.clear()
        self._cs.clear()
        self._drdy.clear()
        if self._chip_fd >= 0:
            os.close(self._chip_fd)
            self._chip_fd = -1

    def xfer(self, chip: int, data: list[int]) -> list[int]:
        spi = self._spi[self.specs[chip].spi_bus_dev]
        cs = self._cs.get(chip)
        if cs is not None:
            cs.set(0)
        try:
            return spi.xfer2(list(data))
        finally:
            if cs is not None:
                cs.set(1)

    def read_frame(self, chip: int) -> list[int]:
        spi = self._spi[self.specs[chip].spi_bus_dev]
        cs = self._cs.get(chip)
        if cs is not None:
            cs.set(0)
        try:
            return spi.readbytes(FRAME_BYTES)
        finally:
            if cs is not None:
                cs.set(1)

    def cmd(self, chip: int, c: int) -> None:
        self.xfer(chip, [c])

    def wreg(self, chip: int, reg: int, val: int) -> None:
        self.xfer(chip, [0x40 | reg, 0x00, val & 0xFF])

    def rreg(self, chip: int, reg: int) -> int:
        return self.xfer(chip, [0x20 | reg, 0x00, 0x00])[2]

    def config1_for(self, chip: int) -> int:
        # On PiEEG-24, chip 1 must enable CLK_EN (bit 5 -> 0xB6) to clock chips 2 & 3.
        return 0xB6 if (self.shared_clock and chip == 0) else 0x96

    def reset_and_configure(self, chip: int, ch_mode: int) -> tuple[int, dict[str, tuple[int, int]]]:
        """Reset one ADS1299, write standard registers, and verify via RREG.

        Returns (chip_id, mismatches_dict).
        """
        cfg1 = self.config1_for(chip)
        self.cmd(chip, CMD_WAKEUP)
        self.cmd(chip, CMD_STOP)
        self.cmd(chip, CMD_RESET)
        self._sleep(0.002)  # ADS1299 requires >= 18 tCLK (~9 us) after RESET
        self.cmd(chip, CMD_SDATAC)
        self._sleep(0.001)  # >= 4 tCLK (~2 us) after SDATAC

        if self.shared_clock and chip == 0:
            self.wreg(chip, REG_CONFIG1, cfg1)

        chip_id = self.rreg(chip, REG_ID)

        init_regs = [
            (REG_GPIO, 0x80),
            (REG_CONFIG1, cfg1),
            (REG_CONFIG2, 0xD4),
            (REG_CONFIG3, 0xFF),
            (0x04, 0x00),
            (0x0D, 0x00),
            (0x0E, 0x00),
            (0x0F, 0x00),
            (0x10, 0x00),
            (0x11, 0x00),
            (0x15, 0x20),
            (0x17, 0x00),
        ]
        for reg, val in init_regs:
            self.wreg(chip, reg, val)
        for reg in CH_REGS:
            self.wreg(chip, reg, ch_mode)

        mismatches: dict[str, tuple[int, int]] = {}
        # Verify key configuration registers (mask read-only status bits)
        got_gpio = self.rreg(chip, REG_GPIO)
        if (got_gpio & 0x0F) != 0x00:
            mismatches["GPIO(0x14)"] = (0x80, got_gpio)
        got_cfg1 = self.rreg(chip, REG_CONFIG1)
        if got_cfg1 != cfg1:
            mismatches["CONFIG1"] = (cfg1, got_cfg1)
        got_cfg2 = self.rreg(chip, REG_CONFIG2)
        if got_cfg2 != 0xD4:
            mismatches["CONFIG2"] = (0xD4, got_cfg2)
        got_cfg3 = self.rreg(chip, REG_CONFIG3)
        # Bit 0 of CONFIG3 (BIAS_STAT) is read-only; check bits 7..1
        if (got_cfg3 & 0xFE) != 0xFE:
            mismatches["CONFIG3"] = (0xFE, got_cfg3 & 0xFE)
        for idx, reg in enumerate(CH_REGS, start=1):
            got_ch = self.rreg(chip, reg)
            if got_ch != ch_mode:
                mismatches[f"CH{idx}SET"] = (ch_mode, got_ch)

        return chip_id, mismatches

    def set_channel_mode(self, ch_mode: int) -> dict[int, dict[str, tuple[int, int]]]:
        """Switch CH1SET..CH8SET on all chips and verify via RREG."""
        mismatches_by_chip: dict[int, dict[str, tuple[int, int]]] = {}
        for spec in self.specs:
            c = spec.index
            self.cmd(c, CMD_STOP)
            self.cmd(c, CMD_SDATAC)
            self._sleep(0.001)
            for reg in CH_REGS:
                self.wreg(c, reg, ch_mode)
            mm: dict[str, tuple[int, int]] = {}
            for idx, reg in enumerate(CH_REGS, start=1):
                got = self.rreg(c, reg)
                if got != ch_mode:
                    mm[f"CH{idx}SET"] = (ch_mode, got)
            if mm:
                mismatches_by_chip[c] = mm
        return mismatches_by_chip

    def start_streaming(self) -> None:
        # Start downstream chips before chip 1 so shared-clock boards stay aligned
        for spec in reversed(self.specs):
            self.cmd(spec.index, CMD_RDATAC)
        for spec in reversed(self.specs):
            self.cmd(spec.index, CMD_START)

    def wait_drdy_low(self, chip: int, timeout: float = 0.1) -> bool:
        ln = self._drdy[chip]
        deadline = self._clock() + timeout
        while ln.get() != 0:
            if self._clock() >= deadline:
                return False
        return True

    def collect(self, num_frames: int, settle_frames: int = 75) -> tuple[float, list[int], list[list[float]], int | None, int | None]:
        """Collect `num_frames` across all chips.

        Returns (measured_sps, valid_status_counts, per_channel_samples, timed_out_chip, stuck_low_chip).
        """
        num_chips = len(self.specs)
        saw_high = [False] * num_chips
        for _ in range(settle_frames):
            for c in range(num_chips):
                if self._drdy[c].get() != 0:
                    saw_high[c] = True
                if not self.wait_drdy_low(c):
                    return 0.0, [0] * num_chips, [], c, None
                self.read_frame(c)
                if self._drdy[c].get() != 0:
                    saw_high[c] = True

        valid_status = [0] * num_chips
        ch_data: list[list[float]] = [[] for _ in range(num_chips * 8)]
        t0 = self._clock()
        for _ in range(num_frames):
            for c in range(num_chips):
                if self._drdy[c].get() != 0:
                    saw_high[c] = True
                if not self.wait_drdy_low(c):
                    return 0.0, valid_status, ch_data, c, None
                status_ok, vals = decode_ads1299_frame(self.read_frame(c))
                if self._drdy[c].get() != 0:
                    saw_high[c] = True
                if status_ok:
                    valid_status[c] += 1
                base = c * 8
                for k, v in enumerate(vals):
                    ch_data[base + k].append(v)
        elapsed = max(1e-6, self._clock() - t0)
        for c in range(num_chips):
            if not saw_high[c]:
                return num_frames / elapsed, valid_status, ch_data, None, c
        return num_frames / elapsed, valid_status, ch_data, None, None


def run_hardware_check(
    device: str = "pieeg16",
    *,
    gpio_chip: str | None = None,
    spi_speed_hz: int | None = None,
    profile: str = "auto",
    ok_fn=print,
    warn_fn=print,
    fail_fn=print,
    _rig_kwargs: dict | None = None,
) -> tuple[int, int]:
    """Execute the 4-step ADS1299 hardware check and report via ok/warn/fail callbacks.

    Returns (issues_count, warnings_count).
    """
    issues = 0
    warnings = 0

    def ok(msg: str):
        ok_fn(msg)

    def warn(msg: str):
        nonlocal warnings
        warnings += 1
        warn_fn(msg)

    def fail(msg: str):
        nonlocal issues
        issues += 1
        fail_fn(msg)

    if _rig_kwargs is None:
        if platform.system() != "Linux":
            fail("ADC hardware check requires Linux (Raspberry Pi / Jetson) with SPI and GPIO")
            return issues, warnings
        if spidev is None or fcntl is None:
            fail("spidev not installed - run: pip install spidev")
            return issues, warnings

    specs = chip_specs_for_device(device, profile)
    prof_key = "jetson-nano" if device == "jneeg" and profile == "auto" else profile
    prof = get_profile(prof_key)
    speed = spi_speed_hz if spi_speed_hz is not None else prof.spi_speed_hz
    chip_path, chip_label = detect_gpiochip(gpio_chip, prof_key)
    shared_clock = device == "pieeg24"

    rig = _ShieldRig(
        specs, chip_path, speed, shared_clock=shared_clock,
        **(_rig_kwargs or {}),
    )
    try:
        try:
            rig.open()
        except OSError as e:
            if e.errno == errno.EBUSY:
                fail(
                    f"GPIO line busy on {chip_path} (pieeg-server is likely running) - "
                    "stop it first: sudo systemctl stop pieeg-server"
                )
            elif e.errno == errno.EACCES:
                fail(f"Permission denied opening {chip_path} or /dev/spidev0.* (check spi/gpio groups)")
            else:
                fail(f"Cannot open SPI/GPIO ({chip_path}): {e}")
            return issues, warnings

        label_suffix = f" ({chip_label})" if chip_label else ""
        ok(f"GPIO chip: {chip_path}{label_suffix}, SPI clock: {speed / 1e6:.1f} MHz")

        # ── Step 1: Chip ID + Register Readback (RREG) ──
        spi_ok = True
        chip_ids: list[int] = []
        for spec in specs:
            cid, mismatches = rig.reset_and_configure(spec.index, ch_mode=0x01)
            chip_ids.append(cid)
            id_valid = (cid & 0x1F) == 0x1E
            if not id_valid:
                spi_ok = False
                hint = "no SPI response" if cid in (0x00, 0xFF) else "unexpected ID"
                fail(f"{spec.label}: ID=0x{cid:02X} ({hint}, expected 0x3E)")
            elif mismatches:
                spi_ok = False
                mm_str = ", ".join(
                    f"{name} wrote 0x{exp:02X} read 0x{got:02X}"
                    for name, (exp, got) in list(mismatches.items())[:3]
                )
                fail(f"{spec.label}: ID=0x{cid:02X}, register readback mismatch ({mm_str})")
            else:
                ok(f"{spec.label}: ID=0x{cid:02X}, registers verified (RREG OK)")

            # On PiEEG-24, wait for chips 2 & 3 power-on reset after chip 1 enables CLK_EN
            if shared_clock and spec.index == 0:
                rig._sleep(0.2)

        if not spi_ok:
            if shared_clock and len(chip_ids) == 3 and (chip_ids[0] & 0x1F) == 0x1E and all(
                (c & 0x1F) != 0x1E for c in chip_ids[1:]
            ):
                fail("Diagnosis: Chip 1 responds, Chips 2-3 have no clock or CS response (check CLK net / GPIO19 & GPIO21)")
            else:
                fail("Diagnosis: SPI / chip-select communication failed (check 40-pin header seating and --device)")
            return issues, warnings

        # Let internal 4.5V reference buffer (PD_REFBUF=1) settle before converting
        rig._sleep(0.15)
        rig.start_streaming()

        # ── Step 2: DRDY Rate + 0xC0 Frame Header (1.0 s in 0x01 short mode) ──
        n_short = TARGET_SPS
        sps, valid_status, short_data, timeout_chip, stuck_low_chip = rig.collect(n_short, settle_frames=75)
        if timeout_chip is not None:
            spec = specs[timeout_chip]
            fail(f"{spec.label}: DRDY (GPIO{spec.drdy_gpio}) timed out (stuck high) - chip not converting or DRDY disconnected")
            fail("Diagnosis: DRDY signal failure (check GPIO header pin and clock)")
            return issues, warnings
        if stuck_low_chip is not None:
            spec = specs[stuck_low_chip]
            fail(f"{spec.label}: DRDY (GPIO{spec.drdy_gpio}) stuck low - never cleared on SPI read")
            fail("Diagnosis: DRDY signal shorted or SPI chip-select not reaching chip")
            return issues, warnings

        rate_ok = abs(sps - TARGET_SPS) <= TARGET_SPS * 0.10
        status_ok = all(v >= int(0.98 * n_short) for v in valid_status)
        status_summary = ", ".join(f"chip {i + 1}: {v}/{n_short}" for i, v in enumerate(valid_status))
        if rate_ok and status_ok:
            ok(f"DRDY & framing: {sps:.1f} SPS, 0xC0 status valid ({status_summary})")
        else:
            if not rate_ok:
                fail(f"Sample rate out of spec: {sps:.1f} SPS (expected ~{TARGET_SPS} SPS)")
            if not status_ok:
                fail(f"Corrupted SPI status headers ({status_summary} valid 0xC0 frames)")
            fail("Diagnosis: SPI framing / clock instability (check core_freq_fixed=1 or lower SPI speed)")
            return issues, warnings

        # ── Step 3: Internal Short (0x01) Noise Floor ──
        short_bad: list[str] = []
        short_warn: list[str] = []
        short_rms: list[float] = []
        for idx, ch_samples in enumerate(short_data, start=1):
            st, rms, reason = analyze_short_channel(ch_samples)
            short_rms.append(rms)
            if st == "fail":
                short_bad.append(f"ch{idx} ({reason})")
            elif st == "warn":
                short_warn.append(f"ch{idx} ({reason})")

        if short_bad:
            fail(f"Internal short (0x01): FAIL on {', '.join(short_bad)}")
        elif short_warn:
            warn(f"Internal short (0x01): marginal noise on {', '.join(short_warn)}")
        else:
            ok(f"Internal short (0x01): all {len(short_data)} channels OK ({min(short_rms):.2f}-{max(short_rms):.2f} uV rms)")

        # ── Step 4: Internal Test Signal (0x05) 1 Hz Square Wave ──
        mm_test = rig.set_channel_mode(0x05)
        if mm_test:
            bad_chips = ", ".join(str(c + 1) for c in sorted(mm_test))
            fail(f"Test signal (0x05): register write readback failed on chip(s) {bad_chips}")
            fail("Diagnosis: Intermittent SPI register write (check CS/SCLK connection)")
            return issues, warnings

        rig.start_streaming()
        _, _, test_data, timeout_chip2, stuck_low_chip2 = rig.collect(TARGET_SPS * 2, settle_frames=125)
        if timeout_chip2 is not None or stuck_low_chip2 is not None:
            bad_c = timeout_chip2 if timeout_chip2 is not None else stuck_low_chip2
            spec = specs[bad_c]
            fail(f"Test signal (0x05): DRDY failed on {spec.label}")
            return issues, warnings

        test_bad: list[str] = []
        test_p2p: list[float] = []
        for idx, ch_samples in enumerate(test_data, start=1):
            t_ok, p2p, reason = analyze_test_signal_channel(ch_samples)
            test_p2p.append(p2p)
            if not t_ok:
                test_bad.append(f"ch{idx} ({reason})")

        if test_bad:
            fail(f"Test signal (0x05): FAIL on {', '.join(test_bad)}")
        else:
            ok(f"Test signal (0x05): all {len(test_data)} channels OK ({min(test_p2p):.0f}-{max(test_p2p):.0f} uVpp)")

        # ── Final Verdict ──
        if short_bad or test_bad:
            fail(
                "Diagnosis: SPI and registers verified OK, but ADC analog self-test failed - "
                "confirmed hardware fault on affected channel(s)/chip"
            )
        elif short_warn:
            warn("Diagnosis: Hardware functional with slightly elevated internal noise floor")
        else:
            ok(f"Diagnosis: Hardware OK - all {len(short_data)} channels verified (internal noise & test signal in spec)")

    finally:
        rig.close()

    return issues, warnings
