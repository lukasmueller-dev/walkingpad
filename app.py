import asyncio
import ipaddress
import logging
import os
import threading
import webbrowser
from threading import Timer
import time
from collections import deque
from urllib.parse import urlsplit

from bleak import BleakScanner
from flask import Flask, abort, render_template, redirect, url_for, jsonify, make_response, request
from walkingpad_controller import WalkingPadController

# ── Logging Setup ────────────────────────────────────────────────────────
# All print() statements will be replaced with this logging configuration.
# It provides timed, leveled output. Set level=logging.DEBUG to see verbose messages.
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(levelname)s - %(message)s',
)

# ── Conversion constants ─────────────────────────────────────────────────
KM_TO_MI = 0.621371
KCAL_PER_MILE = 95  # rough kcal per mile

# Speed control constants
MAX_SPEED_KMH = 6.0  # Approx 3.7 mph, a common max for these pads
MIN_SPEED_KMH = 1.0
SPEED_STEP = 0.1  # Speed change per button press in km/h
SLOW_WALK_SPEED_KMH = 4.5 # Approx 2.8 MPH
PAD_NAME_PREFIXES = ("KS-HD-", "WalkingPad")



def kcal_estimate(miles: float) -> float:
    return KCAL_PER_MILE * miles

# In app.py
def format_seconds_to_hms(total_seconds):
    """Converts total seconds to H:MM:SS string format."""
    hours = total_seconds // 3600
    minutes = (total_seconds % 3600) // 60
    seconds = total_seconds % 60
    return f"{hours}:{minutes:02}:{seconds:02}"


# ── Flask & global state ────────────────────────────────────────────────
app = Flask(__name__)

connected = connecting = connection_failed = False
ble_loop: asyncio.AbstractEventLoop | None = None
controller: WalkingPadController | None = None
_target_speed_kmh = _target_until = 0.0
_ramping = False  # the belt moves towards the target
_pausing = False  # a pause is in progress; the belt may still run down
_sped_up = False  # the belt gained speed since Start or Resume; a run-down never does
_belt_command = 0  # a newer pause or start supersedes the older task
_auto_pause_grace_until = 0
speed_history = deque(maxlen=15)

session_active = belt_running = False
resume_speed_kmh = 2.0  # default if none yet

current_speed_kmh = current_distance_km = 0.0
current_steps = 0
current_calories = 0.0
current_session_active_seconds = 0 

_last_dev_dist = _last_dev_steps = 0


def _local_host(host):
    """An address or a private name; a DNS rebinding page needs a public domain."""
    name = (urlsplit("//" + host).hostname or "").rstrip(".")
    # shortcut: a custom domain gets a 403, add a setting when one is in use.
    if "." not in name and ":" not in name or name.endswith((".local", ".ts.net")):
        return True
    try:
        return bool(ipaddress.ip_address(name))
    except ValueError:
        return False


@app.before_request
def reject_cross_site_commands():
    """Other websites must not be able to move the belt."""
    if request.method != "POST":
        return
    site, origin = request.headers.get("Sec-Fetch-Site"), request.headers.get("Origin")
    if site is None and origin:  # plain http, or an old browser
        site = "same-origin" if urlsplit(origin).netloc == request.host else "cross-site"
    if site not in (None, "same-origin") or not _local_host(request.host):
        abort(403)


# ── Context processor so templates always know flags ────────────────────
@app.context_processor
def inject_flags():
    return dict(connected=connected, connecting=connecting, connection_failed=connection_failed)


# ── BLE helpers ─────────────────────────────────────────────────────────
async def _connect_to_pad() -> bool:
    global controller
    logging.info("Scanning for the pad...")
    dev = await BleakScanner.find_device_by_filter(
        lambda d, adv: (adv.local_name or d.name or "").startswith(PAD_NAME_PREFIXES), timeout=20
    )
    if not dev:
        logging.error("Could not find WalkingPad. Ensure it is on and in range.")
        return False

    logging.info(f"Device found: {dev.name}")
    controller = WalkingPadController(ble_device=dev)
    controller.register_status_callback(
        lambda st: process_status_packet(st.distance, st.steps, st.speed)
    )
    controller.register_disconnect_callback(_handle_disconnect)
    await controller.connect()
    return controller.connected


def _send_speed(speed_kmh):
    """Set the speed of a moving belt; never starts it."""
    # FTMS set_speed() starts a belt that is paused or running down.
    # shortcut: private attribute, use a public set_target_speed() when the library has one.
    ftms = controller._ftms
    return (ftms.set_target_speed if ftms else controller.set_speed)(speed_kmh)


def _halt():
    """PAUSE until accepted: KS-HD-A1P rejects STOP while the belt moves."""
    global _belt_command
    _belt_command += 1  # at the request, not when the task first runs
    return _pause_until_accepted(_belt_command)


async def _pause_until_accepted(command):
    global _pausing
    for _ in range(10):
        if not (_pausing and connected and command == _belt_command):
            return
        accepted = False
        try:
            accepted = await controller.pause()
        except Exception as exc:
            logging.warning(f"Pause error: {exc}")
        await asyncio.sleep(1)
        if accepted:
            for _ in range(8):
                if current_speed_kmh == 0 or command != _belt_command:
                    break
                await asyncio.sleep(1)
            break
    else:
        logging.error("Pause was not accepted. Use the remote.")
    if command == _belt_command:
        _pausing = False


def _run_belt(speed_kmh=None):
    """Start or resume the belt, then optionally set the speed."""
    global _belt_command
    _belt_command += 1
    return _start_belt(_belt_command, speed_kmh)


async def _start_belt(command, speed_kmh):
    global belt_running, _pausing
    started = False
    try:
        started = await controller.start()
        if started and speed_kmh and belt_running and command == _belt_command:
            await _send_speed(speed_kmh)
    except Exception as exc:
        logging.error(f"Start error: {exc}")
    if not started and belt_running and command == _belt_command:
        logging.error("Belt did not start; sending a pause.")
        belt_running = False
        _pausing = True
        await _halt()


def _step_base():
    """Last requested speed while telemetry lags behind it, else the reported speed."""
    return _target_speed_kmh if time.time() < _target_until else current_speed_kmh


def _change_speed(speed_kmh):
    global _target_speed_kmh, _target_until, _ramping
    if belt_running and current_speed_kmh > 0:
        _target_speed_kmh = round(speed_kmh, 1)
        _target_until = time.time() + 3
        _ramping = False  # the old ramp may still run the other way
        asyncio.run_coroutine_threadsafe(_send_speed(_target_speed_kmh), ble_loop)
    return redirect(url_for("root"))


def process_status_packet(dev_dist, dev_steps, new_reported_speed_kmh):
    """Update cumulative stats (meters, steps, km/h) AND handle auto-pause."""
    global session_active, belt_running, resume_speed_kmh, _auto_pause_grace_until
    global current_speed_kmh, current_distance_km, current_steps, current_calories
    global _last_dev_dist, _last_dev_steps, _target_speed_kmh, _target_until, _sped_up, _ramping

    # Belt started by the remote, or still moving after a reconnect: show the Pause button.
    if new_reported_speed_kmh > 0 and not belt_running and not _pausing:
        session_active = belt_running = True
        _target_speed_kmh = round(new_reported_speed_kmh, 1)
        _ramping = False

    # The pad was at the target and changed: the remote did it. A ramp never leaves the target.
    if belt_running and new_reported_speed_kmh > 0 and round(current_speed_kmh, 1) == _target_speed_kmh:
        _target_speed_kmh = round(new_reported_speed_kmh, 1)

    # A ramp towards the target keeps _step_base() on the target.
    old, new = current_speed_kmh, new_reported_speed_kmh
    if belt_running and (old < new <= _target_speed_kmh or _target_speed_kmh <= new < old):
        _target_until = time.time() + 3
        _ramping = True
    elif belt_running and new > 0 and _ramping and (
        # The remote did it: the ramp turned away, or stopped short for 10 s.
        abs(new - _target_speed_kmh) > abs(old - _target_speed_kmh) or time.time() > _target_until + 7
    ):
        _target_speed_kmh = round(new, 1)
        _ramping = False

    if belt_running and new_reported_speed_kmh > current_speed_kmh:
        _sped_up = True

    # Continuously populate the speed history with stable, non-zero speeds.
    if belt_running and new_reported_speed_kmh > MIN_SPEED_KMH:
        speed_history.append(new_reported_speed_kmh)

    # AUTO-PAUSE LOGIC
    if time.time() > _auto_pause_grace_until:
        if belt_running and new_reported_speed_kmh == 0 and (current_speed_kmh > 0 or _sped_up):
            logging.info("Belt has stopped unexpectedly. Auto-pausing session.")
            
            # Use the OLDEST speed from history to ignore the deceleration phase.
            if speed_history:
                resume_speed_kmh = speed_history[0] # Use the first (oldest) item
            else:
                # Fallback if pause happens too quickly after starting
                resume_speed_kmh = MIN_SPEED_KMH

            belt_running = False

    # CUMULATIVE STATS LOGIC (is unchanged)
    # ...
    if dev_dist < _last_dev_dist:
        _last_dev_dist = 0
    current_distance_km += (dev_dist - _last_dev_dist) / 1000.0
    _last_dev_dist = dev_dist

    if dev_steps < _last_dev_steps:
        _last_dev_steps = 0
    current_steps += dev_steps - _last_dev_steps
    _last_dev_steps = dev_steps

    current_speed_kmh = new_reported_speed_kmh
    current_calories = kcal_estimate(current_distance_km * KM_TO_MI)


async def _count_active_time():
    """Count walking seconds; keeps the BLE loop alive until the link drops."""
    global current_session_active_seconds
    while connected:
        if belt_running and current_speed_kmh > 0:
            current_session_active_seconds += 1
        await asyncio.sleep(1)


def _ble_thread():
    global connected, connecting, connection_failed, ble_loop
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    ble_loop = loop
    try:
        connected = loop.run_until_complete(_connect_to_pad())
    except Exception as exc:
        logging.error(f"Connection failed: {exc}")
    connection_failed = not connected
    connecting = False
    if connected:
        loop.run_until_complete(_count_active_time())
    loop.close()


def _start_ble_thread():
    global connecting, connection_failed
    if connected or connecting:
        return
    connecting = True
    connection_failed = False
    threading.Thread(target=_ble_thread, daemon=True).start()

def _handle_disconnect():
    """Callback function to handle unexpected disconnections."""
    global connected, belt_running, connection_failed, current_speed_kmh, _pausing
    if connected: # Only log if we thought we were connected
        logging.warning("Device has disconnected unexpectedly.")
        connection_failed = True
    connected = belt_running = _pausing = False
    current_speed_kmh = 0.0

# ── Flask routes ────────────────────────────────────────────────────────
@app.route("/")
def root():
    if not connected:
        return render_template("connecting.html") #

    time_active_display = "0:00:00" # Default for start/paused if not running
    if session_active: # Only calculate if a session is or was active
        time_active_display = format_seconds_to_hms(current_session_active_seconds)

    if not session_active:
        # For start_session, always show 0 time initially
        return render_template("start_session.html", time_active="0:00:00")

    template = "active_session.html" if belt_running else "paused_session.html"

    return render_template(
        template,
        speed=current_speed_kmh,
        target_speed=_target_speed_kmh,
        distance=current_distance_km,
        steps=current_steps,
        calories=current_calories,
        time_active=time_active_display 
    )


@app.route("/reconnect", methods=["POST"], endpoint="reconnect")
@app.route("/manual_reconnect", methods=["POST"], endpoint="manual_reconnect")
def reconnect():
    if not connected and not connecting:
        _start_ble_thread()
    return redirect(url_for("root"))


@app.route("/start", methods=["POST"])
def start_session():
    """Begin a new session: reset counters, start belt, launch stats monitor."""
    global session_active, belt_running, current_distance_km, current_steps, current_calories, resume_speed_kmh
    global current_session_active_seconds, _pausing, _target_speed_kmh, _sped_up, _ramping

    if not connected or belt_running:
        return redirect(url_for("root"))

    current_distance_km = current_steps = current_calories = 0.0
    current_session_active_seconds = 0
    resume_speed_kmh = 2.0
    speed_history.clear() 

    _pausing = _sped_up = False
    session_active = True
    belt_running = True
    _target_speed_kmh, _ramping = MIN_SPEED_KMH, False
    asyncio.run_coroutine_threadsafe(_run_belt(), ble_loop)
    return redirect(url_for("root"))


# ── Pause / Resume ───────────────────────────────────────────────────────

@app.route("/pause", methods=["POST"], endpoint="pause")
@app.route("/pause_session", methods=["POST"], endpoint="pause_session")
def pause_session():
    global belt_running, resume_speed_kmh, _pausing
    if not belt_running:
        return redirect(url_for("root"))
    
    # Use the most recent speed from our history for manual pause
    if speed_history:
        resume_speed_kmh = speed_history[-1]

    _pausing = True
    belt_running = False
    asyncio.run_coroutine_threadsafe(_halt(), ble_loop)
    return redirect(url_for("root"))


@app.route("/resume", methods=["POST"], endpoint="resume")
@app.route("/resume_session", methods=["POST"], endpoint="resume_session")
def resume_session():
    global belt_running, _auto_pause_grace_until, _pausing # session_active ensures we only resume active sessions
    global _target_speed_kmh, _sped_up, _ramping
    
    if not connected or not session_active: # Can't resume if no session was active
        logging.warning("Resume called but no active session.")
        return redirect(url_for("root"))

    if belt_running: # Already running, do nothing
        logging.info("Resume called but belt is already running.")
        return redirect(url_for("root"))

    # --- CRITICAL FIX: Optimistically set state for UI and grace period ---
    logging.info("Resume button clicked. Setting app state to active.")
    _pausing = _sped_up = False
    belt_running = True
    _auto_pause_grace_until = time.time() + 7 # Generous 7-second grace period for commands to take effect
    _target_speed_kmh, _ramping = round(resume_speed_kmh, 1), False
    asyncio.run_coroutine_threadsafe(_run_belt(resume_speed_kmh), ble_loop)
    # The redirect will now happen after belt_running is True in the main thread.
    return redirect(url_for("root"))


@app.route("/end_session", methods=["POST"])
def end_session():
    """Reset the stats of a stopped session; sends nothing to the pad."""
    global session_active, current_distance_km, current_steps, current_calories, current_session_active_seconds
    if belt_running or _pausing or current_speed_kmh > 0:
        return redirect(url_for("root"))

    # Keep _last_dev_*: the pad keeps its counters, so they must not be added again.
    current_distance_km = current_steps = current_calories = 0.0
    current_session_active_seconds = 0
    speed_history.clear()
    session_active = False
    return redirect(url_for("root"))


# ── Speed Controls ───────────────────────────────────────────────────────
@app.route("/decrease_speed", methods=["POST"])
def decrease_speed():
    """Decrease the belt speed by one step."""
    return _change_speed(max(MIN_SPEED_KMH, _step_base() - SPEED_STEP))


@app.route("/slow_speed", methods=["POST"])
def slow_speed():
    """Set the belt speed to a predefined slow walk speed."""
    return _change_speed(SLOW_WALK_SPEED_KMH)


@app.route("/increase_speed", methods=["POST"])
def increase_speed():
    """Increase the belt speed by one step."""
    return _change_speed(min(MAX_SPEED_KMH, _step_base() + SPEED_STEP))


@app.route("/max_speed", methods=["POST"])
def max_speed():
    """Set the belt speed to maximum."""
    return _change_speed(MAX_SPEED_KMH)


# ── Live JSON endpoint ───────────────────────────────────────────────────
@app.route("/stats", endpoint="get_stats")
def stats_json():
    # Calculate formatted_time_active within the function scope
    formatted_time_active = format_seconds_to_hms(current_session_active_seconds)

    data = dict(
        is_connected=connected,      
        is_running=belt_running,     
        speed=round(current_speed_kmh, 1),
        target_speed=_target_speed_kmh,
        distance=round(current_distance_km, 2),
        steps=current_steps,
        calories=round(current_calories),
        time_active=formatted_time_active 
    )

    resp = make_response(jsonify(data))
    resp.headers["Cache-Control"] = "no-store"
    return resp


# ── Shutdown endpoint ──────────────────────────────────────────────────
@app.route("/shutdown", methods=['POST'])
def shutdown():
    """Forcefully shut down the Flask application process."""
    global belt_running, _pausing
    if belt_running or _pausing:
        _pausing = True
        belt_running = False
        try:
            asyncio.run_coroutine_threadsafe(_halt(), ble_loop).result(timeout=20)
        except Exception as exc:
            logging.error(f"Pause before shutdown failed: {exc!r}")
    logging.info("Server shutting down via forceful exit...")
    os._exit(0)


# ── Kick off BLE thread ──────────────────────────────────────────────────
# The server is no longer started here. This just pre-starts the BLE thread.
_start_ble_thread()