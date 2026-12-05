"""Software zeroing (Go Direct, PASCO, any device without its own calibration)."""
import time

import pytest
from fastapi.testclient import TestClient

from physllama.acquisition import Lab
from physllama.devices.base import Reading
from physllama.hardware import DeviceRegistry
from physllama.server import create_app


def channel(number, name, unit, excluded=(), minimum=20, step=0):
    return dict(number=number, name=name, unit=unit, minimum_ms=minimum, maximum_ms=10000,
                step_ms=step, excluded_channels=list(excluded), supported=True)


class ForceSensor:
    """Like a GDX-FOR: force (two exclusive ranges), acceleration and gyro."""
    __test__ = False
    demo = False
    battery = None
    charging = False
    driver, family, rssi = 'fake', 'Fake force', -40

    def __init__(self, timestamped=False):
        self.id, self.name = 'force-1', 'GDX-FOR 07100001'
        self.connected = False
        self.timestamped = timestamped
        self.sensors = [channel(1, 'Force', 'N', excluded=[2]), channel(2, 'Force ±10 N', 'N', excluded=[1]),
                        channel(3, 'X-axis acceleration', 'm/s²'), channel(4, 'X-axis gyro', 'rad/s'),
                        channel(5, 'Temperature', '°C')]
        self.raw = {1: 0.8, 2: 0.3, 3: 9.81, 4: -0.04, 5: 22.0}
        self.starts = []
        self.numbers = []

    def open(self, progress=None):
        self.connected = True

    def start(self, numbers, period):
        self.starts.append((list(numbers), period))
        self.numbers, self.period, self.last = numbers, period / 1000, time.monotonic()

    def read(self):
        now = time.monotonic()
        count = int((now - self.last) / self.period)
        if not count:
            return {}
        self.last += count * self.period
        if self.timestamped:
            return {n: [Reading(self.raw[n], now)] * count for n in self.numbers}
        return {n: [self.raw[n]] * count for n in self.numbers}

    def stop(self):
        pass

    def close(self):
        self.connected = False

    def refresh_battery(self):
        pass


def connected_lab(device):
    lab = Lab(DeviceRegistry(()))
    lab.loop = __import__('asyncio').new_event_loop()
    lab.devices[device.id] = device
    lab.connect(device.id)
    return lab


@pytest.mark.parametrize('timestamped', [False, True])
def test_zero_force_and_gyro_only_and_apply_until_cleared(timestamped):
    device = ForceSensor(timestamped)
    lab = connected_lab(device)
    info = lab.snapshot()['devices'][0]['calibration']
    assert info['label'] == 'Zero force and angular velocity'
    assert not info['calibrated'] and not info['clearable']

    lab.selected[device.id] = [2]  # the ±10 N range is plotted: zero that one
    lab.calibrate(device.id)
    numbers, period = device.starts[-1]
    assert sorted(numbers) == [2, 4]  # exclusive ranges are never started together; no accel/temperature
    assert lab.zeros[device.id] == pytest.approx({2: 0.3, 4: -0.04})
    info = lab.snapshot()['devices'][0]['calibration']
    assert info['calibrated'] and info['clearable']
    assert 'Force ±10 N (offset 0.3 N)' in info['status']

    lab.start({device.id: [2, 3, 4]}, periods={device.id: 20})
    time.sleep(0.1)
    lab.tick()
    lab.stop()
    values = {}
    for p in lab.points:
        values.setdefault(p['series'], set()).add(round(p['value'], 9))
    assert values == {'force-1/2': {0.0}, 'force-1/3': {9.81}, 'force-1/4': {0.0}}
    assert lab.series['force-1/2']['zero_offset'] == pytest.approx(0.3)
    assert lab.series['force-1/3']['zero_offset'] is None

    lab.clear_calibration(device.id)
    assert device.id not in lab.zeros
    assert not lab.snapshot()['devices'][0]['calibration']['calibrated']


def test_disconnect_and_reconnect_clear_the_zero():
    device = ForceSensor()
    lab = connected_lab(device)
    lab.calibrate(device.id)
    assert lab.zeros[device.id]
    lab.disconnect(device.id)
    assert device.id not in lab.zeros
    lab.connect(device.id)
    lab.calibrate(device.id)
    device.connected = False  # dropped connection, then reconnect
    lab.connect(device.id)
    assert device.id not in lab.zeros


def test_devices_without_zeroable_channels_or_with_own_calibration():
    device = ForceSensor()
    device.sensors = [channel(3, 'X-axis acceleration', 'm/s²')]
    lab = connected_lab(device)
    assert lab.snapshot()['devices'][0]['calibration'] is None
    with pytest.raises(ValueError, match='no channels that can be zeroed'):
        lab.calibrate(device.id)

    class SelfCalibrating(ForceSensor):
        calibration = dict(label='Calibrate gyroscope', kind='device', calibrated=False, clearable=False,
                           status='Gyroscope not calibrated', help='')
        calls = []

        def calibrate(self):
            self.calls.append('calibrate')

        def clear_calibration(self):
            self.calls.append('clear')

    own = SelfCalibrating()
    lab = connected_lab(own)
    assert lab.snapshot()['devices'][0]['calibration']['label'] == 'Calibrate gyroscope'
    lab.calibrate(own.id)
    lab.clear_calibration(own.id)
    assert own.calls == ['calibrate', 'clear'] and not own.starts and own.id not in lab.zeros


def test_calibrate_routes_and_requires_idle():
    device = ForceSensor()
    lab = Lab(DeviceRegistry(()))
    with TestClient(create_app(lab)) as client:
        lab.devices[device.id] = device
        assert client.post('/api/connect', json={'device_id': device.id}).status_code == 200
        zeroed = client.post('/api/calibrate', json={'device_id': device.id})
        assert zeroed.status_code == 200
        assert zeroed.json()['devices'][0]['calibration']['calibrated']
        assert client.post('/api/start', json={'selections': {device.id: [1]}}).status_code == 200
        assert client.post('/api/calibrate', json={'device_id': device.id}).status_code == 400
        assert client.post('/api/stop').status_code == 200
        cleared = client.post('/api/clear-calibration', json={'device_id': device.id})
        assert not cleared.json()['devices'][0]['calibration']['calibrated']
        assert client.post('/api/calibrate', json={'device_id': 'missing'}).status_code == 400
