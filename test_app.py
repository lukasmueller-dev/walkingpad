"""Simulated-pad test; no Bluetooth. Run: python test_app.py"""
import asyncio, time, unittest
from types import SimpleNamespace as NS
from unittest import mock


class FakePad:
    def __init__(self, ble_device):
        self.connected = False; self.speed = 0.0; self.calls = []; self.reject = 0; self.start_ok = True
        self._ftms = self; self.coast = self.slow = False; self.starts = []; self.distance = self.steps = 0; self.ramp = False  # ramp: a new target reports nothing
    def register_status_callback(self, cb): self.cb = cb
    def register_disconnect_callback(self, cb): self.drop = cb
    def push(self, v): self.speed = v; self.cb(NS(distance=self.distance, steps=self.steps, speed=v))
    async def connect(self): self.connected = True
    async def start(self):
        self.calls.append("start")
        if self.slow:  # no acknowledgement until the test sets the result
            self.starts.append(asyncio.get_running_loop().create_future())
            return await self.starts[-1]
        if self.start_ok: self.push(1.0)
        return self.start_ok
    async def set_speed(self, v): self.calls.append("start")  # the library may start the belt
    async def set_target_speed(self, v):
        self.calls.append(v)
        if not self.ramp: self.push(v)
        return True
    async def pause(self):
        self.calls.append("pause")
        if self.reject: self.reject -= 1; return False
        if not self.coast: self.push(0.0)
        return True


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
        self.target_speed(c, p)
        self.end_session(c, p)
        self.speed_in_rundown(c, p)
        self.second_pause(c, p)
        self.cancelled_start(c, p)
        self.close_during_pause(c, p)
        self.remote_start_pages(c, p)
        self.step_in_ramp(c, p)
        self.foreign_requests(c, p)
        self.stop_in_grace(c, p)
        self.remote_in_ramp(c, p)
        p.start_ok = False; c.post("/start")
        self.assertTrue(until(lambda: p.calls[-1] == "pause" and not m.belt_running))
        p.drop(); self.assertIn(b"Connection Failed", c.get("/").data)

    def assert_target(self, c, v):
        self.assertEqual(c.get("/stats").json["target_speed"], v)
        self.assertIn(f'id="target_speed">{v} km/h'.encode(), c.get("/").data)

    def target_speed(self, c, p):
        p.ramp = True
        c.post("/start"); self.assertTrue(until(lambda: p.calls[-1] == "start" and p.speed == 1.0))
        self.assert_target(c, 1.0)
        c.post("/max_speed"); self.assert_target(c, 6.0)  # shown at once
        for v in (1.0, 2.5, 4.0): p.push(v); self.assert_target(c, 6.0)  # ramp
        p.push(6.0); p.push(3.0); self.assert_target(c, 3.0)  # remote, after the target was reached
        p.push(3.5); self.assert_target(c, 3.5)
        c.post("/pause"); self.assertTrue(until(lambda: not m._pausing))
        c.post("/resume"); self.assertTrue(until(lambda: p.calls[-1] == 3.5))
        self.assert_target(c, 3.5)  # the pad still reports its start speed
        m._auto_pause_grace_until = 0; p.push(0.0); self.assertFalse(m.belt_running)
        p.push(2.0); self.assert_target(c, 2.0)  # started by the remote
        p.push(2.4); self.assert_target(c, 2.4)
        c.post("/pause"); self.assertTrue(until(lambda: not m._pausing))
        p.ramp = False

    def end_session(self, c, p):
        c.post("/start"); self.assertTrue(until(lambda: p.calls[-1] == "start" and p.speed == 1.0))
        p.distance, p.steps = 500, 700; p.push(2.0)
        m.current_session_active_seconds = 60
        calls = list(p.calls)

        def refused():
            c.post("/end_session")
            self.assertTrue(m.session_active); self.assertEqual(m.current_steps, 700)

        refused()  # belt runs
        m.belt_running, m._pausing, m.current_speed_kmh = False, True, 0.0; refused()  # run-down
        m._pausing, m.current_speed_kmh = False, 2.0; refused()  # still reports a speed
        m.current_speed_kmh = 0.0
        self.assertIn(b"End session", c.get("/").data)
        self.assertEqual(c.get("/end_session").status_code, 405)
        self.assertIn(b"Start New Session", c.post("/end_session", follow_redirects=True).data)
        stats = c.get("/stats").json
        self.assertEqual([stats[k] for k in ("distance", "steps", "calories", "time_active")], [0, 0, 0, "0:00:00"])
        self.assertFalse(m.session_active); self.assertEqual(len(m.speed_history), 0)
        self.assertEqual(p.calls, calls)  # nothing sent to the pad
        p.distance, p.steps = 510, 715; p.push(0.0)  # the pad kept its counters
        self.assertEqual((m.current_steps, round(m.current_distance_km, 2)), (15, 0.01))


    def speed_in_rundown(self, c, p):
        c.post("/start"); self.assertTrue(until(lambda: p.calls[-1] == "start" and p.speed == 1.0))
        p.push(3.0); p.push(2.0)  # stopped by the remote, running down
        starts = p.calls.count("start")
        c.post("/increase_speed"); self.assertTrue(until(lambda: p.calls[-1] == 2.1))
        self.assertEqual(p.calls.count("start"), starts)
        c.post("/pause"); self.assertTrue(until(lambda: not m._pausing))


    def second_pause(self, c, p):
        c.post("/start"); self.assertTrue(until(lambda: p.calls[-1] == "start" and p.speed == 1.0))
        pauses = p.calls.count("pause")
        p.coast = True; c.post("/pause"); self.assertTrue(until(lambda: p.calls[-1] == "pause"))
        c.post("/resume"); self.assertTrue(until(lambda: p.calls[-1] != "pause"))
        p.coast, p.reject = False, 1; c.post("/pause")
        self.assertTrue(until(lambda: p.calls.count("pause") == pauses + 2))
        p.speed = m.current_speed_kmh = 0.0  # the first task now sees standstill
        self.assertTrue(until(lambda: p.calls.count("pause") == pauses + 3))
        self.assertTrue(until(lambda: not m._pausing))


    def cancelled_start(self, c, p):
        p.slow = True; c.post("/start"); self.assertTrue(until(lambda: len(p.starts) == 1))
        c.post("/pause"); self.assertTrue(until(lambda: not m._pausing))
        c.post("/resume"); self.assertTrue(until(lambda: len(p.starts) == 2))
        pauses = p.calls.count("pause")
        m.ble_loop.call_soon_threadsafe(p.starts[0].set_result, False); time.sleep(0.3)
        self.assertEqual(p.calls.count("pause"), pauses); self.assertTrue(m.belt_running)
        m.ble_loop.call_soon_threadsafe(p.starts[1].set_result, True); p.slow = False
        c.post("/pause"); self.assertTrue(until(lambda: not m._pausing))


    def close_during_pause(self, c, p):
        c.post("/start"); self.assertTrue(until(lambda: p.calls[-1] == "start" and p.speed == 1.0))
        p.reject = 1; c.post("/pause"); self.assertTrue(until(lambda: p.reject == 0))
        with mock.patch("os._exit") as stop:  # The mocked os._exit returns, so Flask answers 500.
            c.post("/shutdown")
        stop.assert_called_once(); self.assertEqual(p.speed, 0.0)
        self.assertTrue(until(lambda: not m._pausing))


    def remote_start_pages(self, c, p):
        self.assertIn(b"data.is_running", c.get("/").data)  # paused page
        c.post("/end_session"); self.assertIn(b"data.is_running", c.get("/").data)  # start page


    def step_in_ramp(self, c, p):
        c.post("/start"); self.assertTrue(until(lambda: p.calls[-1] == "start" and p.speed == 1.0))
        p.ramp = True; c.post("/max_speed")
        m._target_until = 0; p.push(3.0)  # more than 3 s later, still on the way
        c.post("/decrease_speed"); self.assertTrue(until(lambda: p.calls[-1] == 5.9))
        c.post("/pause"); self.assertTrue(until(lambda: not m._pausing))
        m.resume_speed_kmh, m._target_until = 4.0, 0
        c.post("/resume"); self.assertTrue(until(lambda: p.calls[-1] == 4.0))
        c.post("/increase_speed"); self.assertTrue(until(lambda: p.calls[-1] == 4.1))
        c.post("/pause"); self.assertTrue(until(lambda: not m._pausing))
        p.ramp = False


    def foreign_requests(self, c, p):
        calls = list(p.calls)
        def post(host, **headers):
            return c.post("/max_speed", base_url=f"http://{host}", headers=headers).status_code
        self.assertEqual(post("evil.example:5000"), 403)  # DNS rebinding
        self.assertEqual(post("evil.example:5000", Origin="http://evil.example:5000"), 403)
        self.assertEqual(post("127.0.0.1:5000", Origin="http://evil.example"), 403)
        self.assertEqual(p.calls, calls)
        for host in ("127.0.0.1:5000", "[::1]:5000", "192.168.1.5", "pad:7370", "pad.local", "pad.tail1.ts.net"):
            self.assertEqual(post(host, Origin=f"http://{host}"), 302, host)


    def stop_in_grace(self, c, p):
        c.post("/start"); self.assertTrue(until(lambda: p.calls[-1] == "start" and p.speed == 1.0))
        c.post("/pause"); self.assertTrue(until(lambda: not m._pausing))
        c.post("/resume"); self.assertTrue(until(lambda: m.current_speed_kmh > 0))
        p.push(0.0); self.assertTrue(m.belt_running)  # stopped by the remote, in the grace period
        m._auto_pause_grace_until = 0; p.push(0.0); self.assertFalse(m.belt_running)


    def remote_in_ramp(self, c, p):
        c.post("/start"); self.assertTrue(until(lambda: p.calls[-1] == "start" and p.speed == 1.0))
        p.ramp = True; c.post("/max_speed"); p.push(3.4)
        p.push(3.2); self.assert_target(c, 3.2)  # slowed by the remote on the way to 6.0
        p.push(2.0); self.assert_target(c, 2.0)
        c.post("/max_speed"); p.push(3.0); p.push(3.0); self.assert_target(c, 6.0)
        m._target_until = time.time() - 8; p.push(3.0); self.assert_target(c, 3.0)  # ramp stopped short
        c.post("/max_speed"); p.push(5.0); c.post("/slow_speed")
        p.push(5.1); self.assert_target(c, 4.5)  # a report from the old ramp keeps the new target
        c.post("/pause"); self.assertTrue(until(lambda: not m._pausing))
        p.ramp = False


if __name__ == "__main__": unittest.main()
