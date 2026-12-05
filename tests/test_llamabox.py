import asyncio
import math
import struct
import threading
import time
from types import SimpleNamespace

import pytest

from physllama.acquisition import Lab, default_period
from physllama.devices.llamabox import (ACCEL_SCALE, CONTROL, GYRO_SCALE, IMU, OLD_ACCEL, SERVICE, STATUS,
                                        LlamaboxDevice, LlamaboxDriver, parse_imu, parse_status)
from physllama.hardware import DeviceRegistry, default_registry


def scanned(address='B8:1F:3F:2C:24:3E', name='llamabox-2c243c', uuids=()):
    return (SimpleNamespace(address=address, name=name),
            SimpleNamespace(local_name=name, rssi=-50, service_uuids=list(uuids)))


def imu_packet(ms, accel=(0, 0, 4096), gyro=(0, 0, 0)):
    return struct.pack('<I6h', ms, *accel, *gyro)


class FakeBox:
    """Fake BleakClient for a Llamabox: the test pushes IMU notifications."""
    instances = []
    firmware = '0.3'
    fail_connect = 0
    moving = False

    def __init__(self, target, disconnected_callback=None):
        self.target = target
        self.owner = threading.get_ident()
        self.on_disconnect = disconnected_callback
        self.is_connected = False
        self.notify = {}
        self.status = struct.pack('<HBB', 3872, 50, 0b011)
        chars = {STATUS} | {'0.1': {OLD_ACCEL}, '0.2': {IMU}, '0.3': {IMU, CONTROL}}[self.firmware]
        self.writes = []
        self.services = SimpleNamespace(get_characteristic=lambda uuid: uuid if uuid in chars else None)
        self.instances.append(self)

    async def connect(self):
        assert threading.get_ident() == self.owner
        if self.fail_connect:
            type(self).fail_connect -= 1
            raise TimeoutError('connect failed')
        self.is_connected = True

    async def read_gatt_char(self, uuid):
        assert uuid == STATUS
        return self.status

    async def start_notify(self, uuid, callback):
        assert threading.get_ident() == self.owner
        self.notify[uuid] = callback

    async def write_gatt_char(self, uuid, data, response=None):
        assert uuid == CONTROL and response is True
        self.writes.append(bytes(data))
        mv, pct, flags = struct.unpack('<HBB', self.status)
        if data[0] == 1:
            flags = (flags & ~0x28) | (0x20 if self.moving else 0x08)
        elif data[0] == 2:
            flags &= ~0x28
        self.status = struct.pack('<HBB', mv, pct, flags)

    async def stop_notify(self, uuid):
        self.notify.pop(uuid, None)

    async def disconnect(self):
        assert threading.get_ident() == self.owner
        self.is_connected = False

    def push(self, device, uuid, data):
        """Deliver a notification on the device's worker loop, as Bleak does."""
        done = threading.Event()
        device._loop.call_soon_threadsafe(lambda: (self.notify[uuid](None, bytearray(data)), done.set()))
        assert done.wait(2)


@pytest.fixture
def box(monkeypatch):
    FakeBox.instances, FakeBox.firmware, FakeBox.fail_connect, FakeBox.moving = [], '0.3', 0, False
    monkeypatch.setattr('physllama.devices.llamabox.BleakClient', FakeBox)
    monkeypatch.setattr('physllama.devices.llamabox.REQUIRES_LOCAL_DISCOVERY', False)
    monkeypatch.setattr(LlamaboxDevice, 'RETRY_DELAY', 0)
    return FakeBox


def test_driver_matches_name_or_service_and_is_registered():
    driver = LlamaboxDriver()
    assert driver.matches(*scanned())
    assert driver.matches(*scanned(name='Llamabox-ABCDEF'))
    assert driver.matches(*scanned(name=None, uuids=[SERVICE.upper()]))
    assert not driver.matches(*scanned(name='GDX-ACC'))
    assert not driver.matches(*scanned(name='Smart Cart 123-456>5'))
    assert 'llamabox' in [f['id'] for f in default_registry().families()]
    device = driver.create(*scanned())
    assert (device.id, device.serial, device.family, device.timing) == ('B8:1F:3F:2C:24:3E', '2c243c', 'Llamabox', 'device')
    assert [s['unit'] for s in device.sensors] == ['m/s²'] * 4 + ['rad/s'] * 3
    assert default_period(device) == 20


def test_packet_decoding():
    ms, values = parse_imu(imu_packet(1234, (4096, -2048, 0), (328, 0, -3280)))
    assert ms == 1234
    assert values[1] == pytest.approx(9.80665)
    assert values[2] == pytest.approx(-4.903325)
    assert values[4] == pytest.approx(math.hypot(9.80665, 4.903325))
    assert values[5] == pytest.approx(math.radians(10))
    assert values[7] == pytest.approx(math.radians(-100))
    assert ACCEL_SCALE * 4096 == pytest.approx(9.80665) and GYRO_SCALE * 32.8 == pytest.approx(math.pi / 180)
    assert parse_imu(b'\x00' * 15) is None
    assert parse_status(struct.pack('<HBB', 3872, 50, 0b011)) == (50, True, 0b011)
    assert parse_status(struct.pack('<HBB', 6, 0, 0b001111)) == (None, False, 0b001111)  # USB only, no cell
    assert parse_status(b'') == (None, False, 0)


def test_stream_uses_device_clock_worker_thread_and_battery(box):
    device = LlamaboxDevice(*scanned())
    try:
        device.open()
        client = box.instances[-1]
        assert client.owner != threading.get_ident()
        assert (device.battery, device.charging) == (50, True)
        client.push(device, STATUS, struct.pack('<HBB', 3900, 52, 0b001))
        assert (device.battery, device.charging) == (52, False)
        before = time.monotonic()
        device.start([1, 3, 4, 7], 20)
        for i, ms in enumerate([1000, 1017, 1040, 1063, 1080]):  # firmware jitter
            client.push(device, IMU, imu_packet(ms, (0, 0, 4096 + i), (0, 0, 328)))
        client.push(device, IMU, imu_packet(1063))  # duplicate/out of order: ignored
        client.push(device, IMU, b'short')          # malformed: ignored
        readings = device.read()
        assert sorted(readings) == [1, 3, 4, 7]
        times = [r.timestamp for r in readings[3]]
        assert times[0] >= before
        assert [round((t - times[0]) * 1000) for t in times] == [0, 17, 40, 63, 80]  # device spacing kept
        assert readings[7][0].value == pytest.approx(math.radians(10))
        assert readings[4][0].value == pytest.approx(9.80665)
        device.stop()
        client.push(device, IMU, imu_packet(1100))  # ignored while stopped
        assert device.read() == {}
    finally:
        device.close()
        device.close()  # idempotent
    assert not box.instances[-1].is_connected


def test_slower_interval_keeps_every_nth_sample_and_restarts_after_gaps(box):
    device = LlamaboxDevice(*scanned())
    try:
        device.open()
        client = box.instances[-1]
        device.start([1], 100)
        stamps = [i * 20 + (3 if i % 2 else -3) for i in range(1, 21)]  # 0.02..0.4 s, jittered
        stamps += [2000 + i * 20 for i in range(11)]                      # after a ~1.6 s gap
        for ms in stamps:
            client.push(device, IMU, imu_packet(ms))
        times = [r.timestamp for r in device.read()[1]]
        gaps = [round((b - a) * 1000) for a, b in zip(times, times[1:])]
        assert all(90 <= g <= 110 for g in gaps[:3])
        assert gaps[3] > 1000
        assert gaps[4:] == [100, 100]
    finally:
        device.close()


def test_old_firmware_is_reported_without_retrying(box):
    box.firmware = '0.1'
    device = LlamaboxDevice(*scanned())
    try:
        with pytest.raises(RuntimeError, match='old Llamabox firmware'):
            device.open()
        assert len(box.instances) == 1
        assert not box.instances[0].is_connected
    finally:
        device.close()


def test_connection_retries_with_fresh_clients(box):
    box.fail_connect = 2
    device = LlamaboxDevice(*scanned())
    try:
        device.open()
        assert device.connected and len(box.instances) == 3
    finally:
        device.close()


def test_lab_records_llamabox_and_detects_disconnect(box, monkeypatch):
    device = LlamaboxDevice(*scanned())
    lab = Lab(DeviceRegistry((LlamaboxDriver(),)))
    try:
        device.open()
        lab.attach(device)
        lab.start({device.id: [1, 2, 3, 5, 6, 7]}, periods={device.id: 20})
        client = box.instances[-1]
        for ms in range(500, 600, 20):
            client.push(device, IMU, imu_packet(ms, (100, 200, 4096), (10, 20, 30)))
        lab.tick()
        assert len(lab.points) == 5 * 6
        assert {lab.series[s['series']]['unit'] for s in lab.points} == {'m/s²', 'rad/s'}
        client.on_disconnect(client)
        with pytest.raises(RuntimeError, match='disconnected'):
            lab.tick()
    finally:
        device.close()


def test_gyro_calibration_is_done_and_stored_by_the_box(box, monkeypatch):
    monkeypatch.setattr('physllama.devices.llamabox.asyncio.sleep', fast_sleep)
    device = LlamaboxDevice(*scanned())
    lab = Lab(DeviceRegistry((LlamaboxDriver(),)))
    try:
        lab.loop = asyncio.new_event_loop()
        lab.attach(device)
        info = lab.snapshot()['devices'][0]['calibration']
        assert (info['label'], info['kind'], info['calibrated']) == ('Calibrate gyroscope', 'device', False)
        assert lab.zeroable(device) == []  # the box corrects itself; no software zero on top
        box.moving = True
        with pytest.raises(ValueError, match='moved during calibration'):
            lab.calibrate(device.id)
        box.moving = False
        lab.calibrate(device.id)
        assert box.instances[-1].writes == [b'\x01', b'\x01']
        info = lab.snapshot()['devices'][0]['calibration']
        assert info['calibrated'] and info['clearable'] and 'saved on the box' in info['status']
        lab.clear_calibration(device.id)
        assert box.instances[-1].writes[-1] == b'\x02'
        assert not lab.snapshot()['devices'][0]['calibration']['calibrated']
    finally:
        device.close()


def test_firmware_0_2_cannot_calibrate(box):
    box.firmware = '0.2'
    device = LlamaboxDevice(*scanned())
    try:
        device.open()
        assert device.calibration['available'] is False
        assert '0.3.0' in device.calibration['status']
        with pytest.raises(ValueError, match='0.3.0'):
            device.calibrate()
    finally:
        device.close()


_real_sleep = asyncio.sleep


async def fast_sleep(delay, *args):
    await _real_sleep(min(delay, 0.001), *args)
