"""Simulated-pad test; no Bluetooth. Run: python test_app.py"""
import asyncio, time, unittest
from types import SimpleNamespace as NS
from unittest import mock


class FakePad:
    def __init__(self, ble_device):
        self.connected = False; self.speed = 0.0; self.calls = []; self.reject = 0; self.start_ok = True
    def register_status_callback(self, cb): self.cb = cb
    def register_disconnect_callback(self, cb): self.drop = cb
    def push(self, v): self.speed = v; self.cb(NS(distance=0, steps=0, speed=v))
    async def connect(self): self.connected = True
    async def start(self):
        self.calls.append("start")
        if self.start_ok: self.push(1.0)
        return self.start_ok
    async def set_speed(self, v): self.calls.append(v); self.push(v); return True
    async def pause(self):
        self.calls.append("pause")
        if self.reject: self.reject -= 1; return False
        self.push(0.0); return True


async def find(*a, **k): return NS(name="KS-HD-A1P")

with mock.patch("bleak.BleakScanner.find_device_by_filter", find), mock.patch("walkingpad_controller.WalkingPadController", FakePad):
    import app as m
    for _ in range(50):
        if m.connected: break
        time.sleep(0.1)


def until(cond, t=6):
    end = time.time() + t
    while not cond() and time.time() < end: time.sleep(0.05)
    return cond()


class T(unittest.TestCase):
    def test_flow(self):
        c, p = m.app.test_client(), m.controller
        self.assertTrue(m.connected); self.assertEqual(p.calls, [])
        self.assertEqual(c.get("/start").status_code, 405)
        self.assertEqual(c.post("/start", headers={"Sec-Fetch-Site": "cross-site"}).status_code, 403)
        c.post("/increase_speed"); self.assertEqual(p.calls, [])
        self.assertIn(b"Start New Session", c.get("/").data)
        c.post("/start"); self.assertTrue(until(lambda: p.speed == 1.0))
        page = c.get("/").data; self.assertIn(b"Active Session", page); self.assertIn(b"km/h", page)
        c.post("/increase_speed"); self.assertTrue(until(lambda: p.speed == 1.1))
        m.current_speed_kmh = 1.0  # telemetry lags: a fast second press must still count
        c.post("/increase_speed"); self.assertTrue(until(lambda: p.speed == 1.2))
        p.reject = 1; c.post("/pause")
        self.assertTrue(until(lambda: p.speed == 0)); self.assertEqual(p.calls[-2:], ["pause", "pause"])
        self.assertTrue(until(lambda: not m._pausing)); self.assertIn(b"Session Paused", c.get("/").data)
        c.post("/resume"); self.assertTrue(until(lambda: p.speed == 1.2))
        m._auto_pause_grace_until = 0; p.push(0.0); self.assertFalse(m.belt_running)
        p.push(2.0); self.assertTrue(m.belt_running)  # started by the remote
        c.post("/pause"); self.assertTrue(until(lambda: not m._pausing))
        p.start_ok = False; c.post("/start")
        self.assertTrue(until(lambda: p.calls[-1] == "pause" and not m.belt_running))
        p.drop(); self.assertIn(b"Connection Failed", c.get("/").data)


if __name__ == "__main__": unittest.main()
