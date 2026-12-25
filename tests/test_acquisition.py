"""
Tests for the acquisition loop — the bridge between hardware and WebSocket server.

Validates:
- Frames arrive in the async queue at the expected rate
- Frame schema is correct (t, n, channels)
- Sample counter is monotonically increasing
- Queue overflow handling (frames dropped, no crash)
- Timestamps are realistic
"""

import asyncio
import math
import time

import pytest

from pieeg_server.mock import MockHardware, NUM_CHANNELS
from pieeg_server.acquisition import AcquisitionLoop, SAMPLE_RATE


@pytest.fixture
def event_loop():
    loop = asyncio.new_event_loop()
    yield loop
    loop.close()


@pytest.fixture
def acq(event_loop):
    hw = MockHardware()
    hw.open()
    a = AcquisitionLoop(hw, event_loop, mock=True)
    yield a
    a.stop()
    hw.close()


@pytest.fixture
def acq8(event_loop):
    hw = MockHardware(num_channels=8)
    hw.open()
    a = AcquisitionLoop(hw, event_loop, mock=True)
    yield a
    a.stop()
    hw.close()


class TestFrameSchema:
    """Every frame must have the correct structure."""

    def test_frame_has_required_keys(self, acq, event_loop):
        acq.start()

        async def check():
            frame = await asyncio.wait_for(acq.queue.get(), timeout=2.0)
            assert "t" in frame, "Missing timestamp 't'"
            assert "n" in frame, "Missing sample number 'n'"
            assert "channels" in frame, "Missing 'channels'"
            return frame

        frame = event_loop.run_until_complete(check())
        assert isinstance(frame["t"], float)
        assert isinstance(frame["n"], int)
        assert isinstance(frame["channels"], list)
        assert len(frame["channels"]) == NUM_CHANNELS

    def test_8ch_frame_has_8_channels(self, acq8, event_loop):
        acq8.start()

        async def check():
            frame = await asyncio.wait_for(acq8.queue.get(), timeout=2.0)
            assert len(frame["channels"]) == 8
            assert acq8.num_channels == 8

        event_loop.run_until_complete(check())

    def test_channel_values_are_finite(self, acq, event_loop):
        acq.start()

        async def check():
            for _ in range(100):
                frame = await asyncio.wait_for(acq.queue.get(), timeout=2.0)
                for val in frame["channels"]:
                    assert math.isfinite(val)

        event_loop.run_until_complete(check())


class TestSampleCounting:
    """Sample counter must be monotonically increasing."""

    def test_monotonic_counter(self, acq, event_loop):
        acq.start()

        async def check():
            prev_n = 0
            for _ in range(50):
                frame = await asyncio.wait_for(acq.queue.get(), timeout=2.0)
                assert frame["n"] > prev_n, (
                    f"Non-monotonic: prev={prev_n}, current={frame['n']}"
                )
                prev_n = frame["n"]

        event_loop.run_until_complete(check())

    def test_first_sample_is_1(self, acq, event_loop):
        acq.start()

        async def check():
            frame = await asyncio.wait_for(acq.queue.get(), timeout=2.0)
            assert frame["n"] == 1

        event_loop.run_until_complete(check())


class TestTimestamps:
    """Timestamps should be realistic Unix timestamps."""

    def test_timestamp_is_recent(self, acq, event_loop):
        acq.start()

        async def check():
            frame = await asyncio.wait_for(acq.queue.get(), timeout=2.0)
            now = time.time()
            # Timestamp should be within last 5 seconds
            assert abs(frame["t"] - now) < 5.0, (
                f"Timestamp too far from current time: {frame['t']}"
            )

        event_loop.run_until_complete(check())

    def test_timestamps_increase(self, acq, event_loop):
        acq.start()

        async def check():
            frames = []
            for _ in range(20):
                frame = await asyncio.wait_for(acq.queue.get(), timeout=2.0)
                frames.append(frame)

            for i in range(1, len(frames)):
                assert frames[i]["t"] >= frames[i - 1]["t"], (
                    f"Timestamp went backwards at frame {i}"
                )

        event_loop.run_until_complete(check())


class TestDataRate:
    """Mock acquisition should deliver data at approximately 250 Hz."""

    def test_approximate_sample_rate(self, acq, event_loop):
        """Collect 1 second of data and check count is near 250."""
        acq.start()

        async def check():
            # Drain a few initial samples
            for _ in range(5):
                await asyncio.wait_for(acq.queue.get(), timeout=2.0)

            t_start = time.time()
            count = 0
            while time.time() - t_start < 1.0:
                try:
                    await asyncio.wait_for(acq.queue.get(), timeout=0.1)
                    count += 1
                except asyncio.TimeoutError:
                    pass

            # Allow generous tolerance since we're on a non-RT OS
            assert 150 < count < 350, (
                f"Sample rate way off: {count} samples in ~1s (expected ~250)"
            )

        event_loop.run_until_complete(check())


class TestStartStop:
    """Acquisition can be started and stopped cleanly."""

    def test_stop_is_clean(self, acq, event_loop):
        acq.start()

        async def drain():
            await asyncio.wait_for(acq.queue.get(), timeout=2.0)

        event_loop.run_until_complete(drain())
        acq.stop()
        # Should not raise or hang

    def test_sample_count_accessible(self, acq, event_loop):
        acq.start()

        async def drain():
            for _ in range(10):
                await asyncio.wait_for(acq.queue.get(), timeout=2.0)

        event_loop.run_until_complete(drain())
        assert acq.sample_count >= 10


class _FakeSpiWorkerHardware:
    """Deterministic stand-in hardware used to test _spi_process_main logic."""

    instances = []

    def __init__(self, gpio_chip=None, num_channels=24, profile=None):
        self.gpio_chip = gpio_chip or "/dev/gpiochip4"
        self.num_channels = num_channels
        self._profile = profile
        self.spi_speed_hz = 4_000_000
        self.spike_threshold = -1
        self.spike_reset_after = 50
        self.bad_frames = [0, 0, 0]
        self._register_state = {}
        self.opened = False
        self.closed = False
        self.mode_val = 10.0
        self._polls = 0
        _FakeSpiWorkerHardware.instances.append(self)

    def open(self):
        self.opened = True

    def close(self):
        self.closed = True

    def configure_registers(self, reg_map):
        if reg_map.get(0xFF) == 0xFF:
            raise RuntimeError("simulated SPI register failure")
        self._register_state.update(reg_map)
        if reg_map.get(0x05) == 0x01:
            self.mode_val = 0.5

    @property
    def register_state(self):
        return dict(self._register_state)

    def poll_sample(self):
        self._polls += 1
        if self._polls % 2 == 0:
            time.sleep(0.0002)
            return [self.mode_val] * self.num_channels
        return None


class TestIsolatedSpiWorker:
    """Validate _spi_process_main settling, batching, reset flush, and cleanup."""

    def test_worker_settles_batches_flushes_on_reg_config_and_closes(self):
        import os
        import queue
        import threading
        from pieeg_server.acquisition import _spi_process_main, _PROC_BATCH_SIZE

        _FakeSpiWorkerHardware.instances.clear()
        data_q: queue.Queue = queue.Queue(maxsize=64)
        cmd_q: queue.Queue = queue.Queue()
        info_q: queue.Queue = queue.Queue()

        t = threading.Thread(
            target=_spi_process_main,
            args=(
                {"num_channels": 24, "gpio_chip": "/dev/gpiochip0"},
                data_q,
                cmd_q,
                info_q,
                os.getpid(),
                _FakeSpiWorkerHardware,
            ),
            daemon=True,
        )
        t.start()

        kind, gpio = info_q.get(timeout=2.0)
        assert kind == "ready"
        assert gpio == "/dev/gpiochip0"

        # Receive first post-settle batch (mode_val = 10.0)
        msg_kind, (batch, bad) = data_q.get(timeout=2.0)
        assert msg_kind == "batch"
        assert len(batch) == _PROC_BATCH_SIZE
        assert len(batch[0][1]) == 24
        assert batch[0][1][0] == 10.0
        assert bad == [0, 0, 0]

        # Send synchronous register reconfiguration -> must emit ('reset', (7, None))
        cmd_q.put(("reg_config", (7, {0x05: 0x01})))
        saw_reset = False
        post_batch = None
        deadline = time.time() + 2.0
        while time.time() < deadline:
            mk, payload = data_q.get(timeout=1.0)
            if mk == "reset" and payload == (7, None):
                saw_reset = True
            elif saw_reset and mk == "batch":
                post_batch = payload[0]
                break

        assert saw_reset is True
        assert post_batch is not None
        assert post_batch[0][1][0] == 0.5  # post-reset shorted value

        cmd_q.put(("stop", None))
        t.join(timeout=2.0)
        assert not t.is_alive()
        assert _FakeSpiWorkerHardware.instances[0].closed is True

    def test_spawn_process_end_to_end_and_sync_restart(self, event_loop):
        """Exercise AcquisitionLoop(process=True) across a real spawned OS process."""
        from pieeg_server.profiles import HardwareProfile

        custom_prof = HardwareProfile(
            name="custom-24", spi_speed_hz=1_000_000, manage_cs_pin=True, cs_pin_2=21
        )
        hw = _FakeSpiWorkerHardware(num_channels=24, profile=custom_prof)
        acq = AcquisitionLoop(
            hw, event_loop, process=True, hw_factory=_FakeSpiWorkerHardware
        )
        acq.start()
        try:
            async def collect_initial():
                frame = await asyncio.wait_for(acq.queue.get(), timeout=5.0)
                assert len(frame["channels"]) == 24
                assert frame["channels"][0] == 10.0

            event_loop.run_until_complete(collect_initial())

            # Worker failure must raise and NOT update shadow register_state
            with pytest.raises(RuntimeError, match="simulated SPI register failure"):
                acq.restart_with_config({0xFF: 0xFF})
            assert 0xFF not in hw.register_state

            # Reconfigure registers synchronously across the process boundary;
            # existing acq.queue must also be flushed of stale 10.0 samples
            acq.restart_with_config({0x05: 0x01})
            assert hw.register_state[0x05] == 0x01

            async def collect_post_reset():
                frame = await asyncio.wait_for(acq.queue.get(), timeout=5.0)
                assert frame["channels"][0] == 0.5

            event_loop.run_until_complete(collect_post_reset())
        finally:
            acq.stop()
            assert acq._proc is None

    def test_native_mode_exposes_sample_rate_and_guards_restart(self, event_loop):
        """Native mode exposes sample_rate and rejects unsupported live reg writes cleanly."""
        hw = MockHardware(num_channels=24)
        acq = AcquisitionLoop(hw, event_loop, native=True, sample_rate=2000)
        assert acq.sample_rate == 2000
        with pytest.raises(RuntimeError, match="not supported in --native mode"):
            acq.restart_with_config({0x05: 0x01})
