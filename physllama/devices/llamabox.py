"""Llamabox: the PhysLlama BLE motion sensor (ESP32-C3 + MPU-6050, ESPHome).

Firmware and protocol: github.com/ryanmartinneutrino/llamabox (firmware/),
version 0.2.0 or later (acceleration and angular velocity); 0.3.0 or later
calibrates the gyroscope on request and stores the offsets on the box.
The box streams one notification per sample at a fixed 50 Hz, each stamped
with the device clock, so sample times keep the device's spacing rather than
Bluetooth delivery jitter. Slower intervals keep every Nth sample here.
Like the PASCO adapter, each box has its own worker thread and event loop.
"""
import asyncio
from concurrent.futures import Future
import math
import queue
import struct
import sys
import threading
import time

from bleak import BleakClient, BleakScanner
from bleak.exc import BleakBluetoothNotAvailableError

from .base import Reading

SERVICE = '76c42397-be59-4d39-9ea7-f73cdb177897'
STATUS = 'c86c9859-8f4d-4757-b97c-f1f30acea65c'   # u16 mV, u8 %, u8 flags
IMU = '830c5989-bbde-495e-bfb9-7ff98dbaa5f1'      # u32 ms, i16 ax ay az, i16 gx gy gz (raw)
CONTROL = '5d7a2c64-3f1e-4b9a-8c55-9a0f6b2de1b0'  # write u8: 0x01 calibrate gyro, 0x02 clear
OLD_ACCEL = '0e7a1f52-3c4b-4d8e-9a61-2f5b8c0d7d31'  # firmware 0.1.x, acceleration only
ACCEL_SCALE = 9.80665 / 4096                      # ±8 g range: m/s² per count
GYRO_SCALE = math.pi / 180 / 32.8                 # ±1000 °/s range: rad/s per count
NATIVE_MS = 20          # firmware sample_interval
NO_BATTERY_MV = 2500    # below this the divider sees no cell (USB only)
FLAG_CHARGING = 0x02
FLAG_GYRO_CALIBRATED, FLAG_CALIBRATING, FLAG_CALIBRATION_FAILED = 0x08, 0x10, 0x20
REQUIRES_LOCAL_DISCOVERY = sys.platform == 'darwin'
CHANNELS = [(1, 'Acceleration X', 'm/s²'), (2, 'Acceleration Y', 'm/s²'), (3, 'Acceleration Z', 'm/s²'),
            (4, 'Acceleration resultant', 'm/s²'), (5, 'Angular velocity X', 'rad/s'),
            (6, 'Angular velocity Y', 'rad/s'), (7, 'Angular velocity Z', 'rad/s')]


def parse_imu(data):
    """Return (device ms, {channel: value}), or None for a malformed packet."""
    if len(data) != 16:
        return None
    ms, *raw = struct.unpack('<I6h', bytes(data))
    ax, ay, az = (r * ACCEL_SCALE for r in raw[:3])
    gx, gy, gz = (r * GYRO_SCALE for r in raw[3:])
    return ms, {1: ax, 2: ay, 3: az, 4: math.sqrt(ax * ax + ay * ay + az * az), 5: gx, 6: gy, 7: gz}


def parse_status(data):
    """Return (battery percent or None without a cell, charging, flags)."""
    if len(data) != 4:
        return None, False, 0
    mv, percent, flags = struct.unpack('<HBB', bytes(data))
    if mv < NO_BATTERY_MV or percent > 100:
        return None, False, flags
    return percent, bool(flags & FLAG_CHARGING), flags


class FirmwareError(RuntimeError):
    """The box answers but its firmware lacks the motion stream; retrying won't help."""


class LlamaboxDevice:
    demo = False
    driver = 'llamabox'
    family = 'Llamabox'
    timing = 'device'
    default_period_ms = NATIVE_MS  # the box's own rate, rather than 50 → 60 ms
    ATTEMPTS = 3
    RETRY_DELAY = 1
    ATTEMPT_TIMEOUT = 30

    def __init__(self, device, advertisement):
        self.id = device.address
        self.name = advertisement.local_name or device.name or 'Llamabox'
        self.serial = self.name.rpartition('-')[2] if '-' in self.name else None
        self.rssi = advertisement.rssi
        self.discovered_device = device
        self.sensors = [dict(number=n, name=name, unit=unit, minimum_ms=NATIVE_MS, maximum_ms=10000,
                             step_ms=NATIVE_MS, excluded_channels=[], supported=True) for n, name, unit in CHANNELS]
        self.battery, self.charging = None, False
        self._flags = 0
        self._can_calibrate = False
        self.acquisition_note = ('The Llamabox samples at 50 Hz; slower intervals keep every Nth sample. '
                                 'Axes match the arrows printed on the box.')
        self.client = None
        self._ready = self._recording = self._closing = False
        self._thread = None
        self._commands = queue.Queue()
        self._samples = queue.Queue(maxsize=4096)
        self._error = None

    @property
    def connected(self):
        return self._ready and self.client is not None and bool(self.client.is_connected)

    # ---- worker thread (owns the event loop and the BleakClient)
    def _call(self, action, *args):
        future = Future()
        self._commands.put((future, action, args))
        return future.result(timeout=120)  # Includes all bounded connection retries.

    def open(self, progress=None):
        self.close()
        self._closing = False
        self._thread = threading.Thread(target=self._work, name=f'llamabox-{self.serial}', daemon=True)
        self._thread.start()
        self._call('_open', progress or (lambda **status: None))

    def _work(self):
        self._loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self._loop)
        try:
            while not self._closing:
                try:
                    future, action, args = self._commands.get(timeout=.002)
                except queue.Empty:
                    pass
                else:
                    try:
                        future.set_result(getattr(self, action)(*args))
                    except Exception as exc:
                        future.set_exception(exc)
                # Notifications are delivered while this loop runs.
                self._loop.run_until_complete(asyncio.sleep(.002))
        finally:
            pending = asyncio.all_tasks(self._loop)
            for task in pending:
                task.cancel()
            self._loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
            self._loop.close()

    def _run(self, coroutine, timeout):
        return self._loop.run_until_complete(asyncio.wait_for(coroutine, timeout))

    def _open(self, report):
        for attempt in range(1, self.ATTEMPTS + 1):
            report(status='connecting', attempt=attempt, max_attempts=self.ATTEMPTS,
                   message=f'Connecting to {self.name} — attempt {attempt} of {self.ATTEMPTS}. '
                           'Make sure its switch is ON.')
            try:
                deadline = time.monotonic() + self.ATTEMPT_TIMEOUT
                left = lambda: max(.1, deadline - time.monotonic())
                target = self.discovered_device
                if REQUIRES_LOCAL_DISCOVERY:
                    # A CoreBluetooth BLEDevice belongs to the scanning loop;
                    # resolve this exact UUID on the device worker instead.
                    target = self._run(BleakScanner.find_device_by_address(self.id, timeout=8), min(9, left()))
                    if target is None:
                        raise RuntimeError(f'The selected Bluetooth ID {self.id} is no longer advertising.')
                self.client = BleakClient(target, disconnected_callback=self._disconnected)
                self._run(self.client.connect(), min(20, left()))
                if self.client.services.get_characteristic(IMU) is None:
                    old = self.client.services.get_characteristic(OLD_ACCEL) is not None
                    raise FirmwareError(f'{self.name} runs ' + ('old Llamabox firmware (0.1.x). ' if old else
                                        'firmware without the motion stream. ') +
                                        'Update it to 0.2.0 or later (see the Llamabox firmware README).')
                self._can_calibrate = self.client.services.get_characteristic(CONTROL) is not None
                self._on_status(None, self._run(self.client.read_gatt_char(STATUS), min(5, left())))
                self._run(self.client.start_notify(STATUS, self._on_status), min(5, left()))
                # Subscribe once: re-subscribing at each Start loses the first
                # few packets. Samples are ignored while stopped.
                self._run(self.client.start_notify(IMU, self._on_imu), min(5, left()))
                self._ready = True
                self._error = None
                return
            except Exception as exc:
                self._release()
                if isinstance(exc, FirmwareError):
                    raise RuntimeError(str(exc)) from exc
                if isinstance(exc, (PermissionError, BleakBluetoothNotAvailableError)) or attempt == self.ATTEMPTS:
                    raise RuntimeError(f'Could not connect to {self.name}: {str(exc) or type(exc).__name__}. '
                                       'Turn its switch ON, keep it nearby, check Bluetooth permissions, '
                                       'then search and reconnect.') from exc
                report(status='retrying', attempt=attempt, max_attempts=self.ATTEMPTS,
                       message=f'{self.name}: retrying connection (attempt {attempt + 1} of {self.ATTEMPTS}).')
                self._loop.run_until_complete(asyncio.sleep(self.RETRY_DELAY * attempt))

    def _disconnected(self, client):
        self._ready = False

    def _on_status(self, characteristic, data):
        self.battery, self.charging, self._flags = parse_status(data)

    def _on_imu(self, characteristic, data):
        if not self._recording:
            return
        received = time.monotonic()
        sample = parse_imu(data)
        if sample is None:
            return
        ms, values = sample
        # Unwrap the 32-bit millisecond counter (wraps after 49.7 days).
        if self._last_ms is not None:
            ms += (self._last_ms - ms + 2**31) // 2**32 * 2**32
            if ms <= self._last_ms:
                return  # duplicate or out-of-order notification
        self._last_ms = ms
        device_s = ms / 1000
        if self._offset is None:
            # Pin the device clock to host time at the first sample of the run.
            self._offset = received - device_s
            self._due = device_s
        if self._period > NATIVE_MS / 1000:
            # Keep the first sample at or after each interval boundary. Half a
            # native period of tolerance absorbs the firmware's loop jitter.
            if device_s < self._due - NATIVE_MS / 2000:
                return
            self._due += self._period
            if self._due <= device_s:  # after a gap, restart the grid here
                self._due = device_s + self._period
        t = device_s + self._offset
        try:
            self._samples.put_nowait({n: [Reading(values[n], t)] for n in self._numbers})
        except queue.Full:
            self._error = RuntimeError(f'{self.name}: sample buffer is full; collection stopped '
                                       'without dropping older data.')
            self._recording = False

    # ---- gyroscope calibration (firmware 0.3.0+), stored on the box
    @property
    def calibration(self):
        if not self.connected:
            return None
        if not self._can_calibrate:
            return dict(label='Calibrate gyroscope', kind='device', available=False, calibrated=False, clearable=False,
                        status='Needs Llamabox firmware 0.3.0 or later.', help='')
        calibrated = bool(self._flags & FLAG_GYRO_CALIBRATED)
        return dict(label='Calibrate gyroscope', kind='device', available=True,
                    calibrated=calibrated, clearable=calibrated,
                    status='Gyroscope calibrated (saved on the box)' if calibrated else 'Gyroscope not calibrated',
                    help='Lay the box flat and still, then calibrate. It measures the gyroscope offset for '
                         'about one second and corrects every reading from then on, even after it is turned off.')

    def calibrate(self):
        self._call('_calibrate')

    def clear_calibration(self):
        self._call('_clear_calibration')

    def _status_flags(self):
        self._on_status(None, self._run(self.client.read_gatt_char(STATUS), 5))
        return self._flags

    def _calibrate(self):
        if not self.connected:
            raise RuntimeError(f'Reconnect {self.name} first.')
        if not self._can_calibrate:
            raise ValueError(f'{self.name} needs Llamabox firmware 0.3.0 or later to calibrate.')
        self._run(self.client.write_gatt_char(CONTROL, bytes([0x01]), response=True), 5)
        # The box averages 50 samples (1 s at 50 Hz), then updates its status.
        self._loop.run_until_complete(asyncio.sleep(1.1))
        deadline = time.monotonic() + 4
        while self._status_flags() & FLAG_CALIBRATING:
            if time.monotonic() > deadline or not self.connected:
                raise RuntimeError(f'{self.name} did not finish calibrating. Check that its switch is ON.')
            self._loop.run_until_complete(asyncio.sleep(.2))
        if self._flags & FLAG_CALIBRATION_FAILED:
            raise ValueError(f'{self.name} moved during calibration. Lay it flat and still, then try again.')
        if not self._flags & FLAG_GYRO_CALIBRATED:
            raise RuntimeError(f'{self.name} did not report a calibration.')

    def _clear_calibration(self):
        if not self.connected or not self._can_calibrate:
            raise ValueError(f'{self.name} has no stored calibration to clear.')
        self._run(self.client.write_gatt_char(CONTROL, bytes([0x02]), response=True), 5)
        self._status_flags()

    # ---- InputDevice
    def refresh_battery(self):
        # Status is notified every 5 s; nothing to request.
        pass

    def start(self, numbers, period):
        self._call('_start', numbers, period)

    def _start(self, numbers, period):
        if not self.connected:
            raise RuntimeError(f'Reconnect {self.name} before starting a new run.')
        self._clear_samples()
        self._numbers = list(numbers)
        self._period = max(period, NATIVE_MS) / 1000
        self._offset = self._due = self._last_ms = None
        self._error = None
        self._recording = True

    def read(self):
        result = {}
        for _ in range(4096):
            try:
                batch = self._samples.get_nowait()
            except queue.Empty:
                break
            for number, values in batch.items():
                result.setdefault(number, []).extend(values)
        if self._error and not result:
            raise self._error
        return result

    def _clear_samples(self):
        while not self._samples.empty():
            self._samples.get_nowait()

    def stop(self):
        if self._thread and self._thread.is_alive():
            self._call('_stop')

    def _stop(self):
        self._recording = False
        self._clear_samples()

    def _release(self):
        self._ready = False
        if self.client is not None:
            client, self.client = self.client, None
            self._run(client.disconnect(), 5)
            if client.is_connected:
                raise RuntimeError(f'Could not release {self.name}. Quit and reopen PhysLlama.')
        self.battery, self.charging = None, False

    def close(self):
        if self._thread and self._thread.is_alive():
            self._call('_close')
            self._thread.join(timeout=6)
            if self._thread.is_alive():
                raise RuntimeError('Llamabox worker did not shut down.')
        self._thread = None

    def _close(self):
        self._stop()
        self._release()
        self._closing = True


class LlamaboxDriver:
    id = 'llamabox'
    label = 'Llamabox'

    def matches(self, device, advertisement):
        name = advertisement.local_name or device.name or ''
        uuids = [u.lower() for u in (getattr(advertisement, 'service_uuids', None) or [])]
        return name.lower().startswith('llamabox') or SERVICE in uuids

    def create(self, device, advertisement):
        return LlamaboxDevice(device, advertisement)
