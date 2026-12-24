"""The only path to the dish: limits, exclusion, STOP, faults and telemetry.

All methods belong to the event loop the controller was started on. Every command
passes the Gate, which calls `_sending` before and `_done` after it: that is where moves
are noticed, whoever asked for them.
"""
import asyncio
import contextlib
import contextvars
import logging
import math
import re
import time

from .driver import moves_dish
from .errors import (Busy, ControllerError, Faulted, NoPowerSwitch, OutOfLimits,
                     PowerSwitchFailed, Stopped, Unreachable)
from .feeds import Log, Signal
from .gate import Gate
from .lease import DISTURBING_PERIOD, Lease
from .motion import Axis
from .orientation import Pose
from .power import http_off
from .protocol import ProtocolError, moves_heard, requested_move
from .service import Service
from .stopping import Stopping
from .transport import CommandTimeout, LinkDown, TransportError

log = logging.getLogger(__name__)

_SWITCH_TIMEOUT = 10.0    # s
_SLOW_PERIOD = 10.0       # s between readings of what rarely changes
_UNKNOWN_MOVE = 5.0       # s at rest after which a command without a known target is over
_LOG_SIZE = 500
# An axis that ends this close to its target is not blocked. Serial traffic during a move
# makes elevation end up to 3 deg low, see docs/dish/limits.md.
_SHORT = 5.0              # deg
_REPEATS = 2              # how often such a move is sent again before it is left there

_NUDGES = {("az", "cw"): 0.5, ("az", "ccw"): -0.5, ("el", "up"): 0.5, ("el", "down"): -0.5}
_POLLS = {"adctest 1", "adctest 2", "elev"}
_POLL_REPLY = re.compile(r"[\r\n]*(Ch[12] = |Current elevation: *)\d+[\r\n]+GO>[\r\n]*")

# The lease for which the current task is sending a move.
_holder = contextvars.ContextVar("holder", default=None)

_UNITS = {"az": "deg", "el": "deg", "rf": "adc", "lnb_volts": "V", "lnb_tone": "",
          "tuner": "", "firmware": "", "cpld": ""}


class Controller:
    """States: offline, fault, scanning (leased), moving, idle; the first that applies.

    `power_switch` is an async callable that cuts the power and raises if that is not
    confirmed. It is used if the configured method is "mqtt".

    `events` and `console` are Logs. Telemetry is left out of the console log. The
    controller takes over `on_console` of the transport unless it is already set.
    """

    def __init__(self, dish, config, data_dir, power_switch=None):
        self.events = Log(_LOG_SIZE)
        self.console = Log(_LOG_SIZE)
        self._dish = dish
        self._transport = dish.transport
        self._gate = dish.transport = Gate(dish.transport, self._sending, self._done)
        if self._transport.on_console is None:
            self._transport.on_console = self._on_console
        self._power_switch = power_switch
        self._service = Service(self, data_dir)
        self._axes = {name: Axis(name) for name in ("az", "el")}
        self._readers = {"az": dish.read_az, "el": dish.read_el, "rf": dish.read_rf,
                         "lnb": dish.read_lnb, "version": dish.version}
        self._values = {name: {"value": None, "unit": unit, "ts": None, "available": False}
                        for name, unit in _UNITS.items()}
        self._tried = {}          # when each reader was last used, on the dish's clock
        self._connection = None   # the connection in use, None while there is none
        self._silent = False
        self._pending = 0         # accepted operations that may not have been sent yet
        self._blocking = None     # the command that keeps the console busy
        self._blocking_turn = 0
        self._switching = None    # the task that is cutting the power
        self._power_off = False   # confirmed: never correct a move that ends by itself
        self._power_off_at = 0.0
        self._lease = None
        self._fault = None
        self._stopping = Stopping(self)
        self._elevation_poll = None
        self._monitor = None
        self._closed = False
        self._dirty = False
        self._version = 0
        self._changed = Signal()
        self.orientation = None   # knows the compass direction, see orientation.py
        self.configure(config)

    # Life cycle and configuration

    async def start(self):
        """Connect if possible. Only reads are sent."""
        if self._config.load_error:
            self.events.add("warning", self._config.load_error)
        await self._transport.open()
        self._link_up()
        self._monitor = asyncio.create_task(self._watch())

    async def close(self):
        """Hold what is still moving, since nobody would notice a stall any more."""
        if self._monitor:
            self._monitor.cancel()
            await asyncio.gather(self._monitor, return_exceptions=True)
        self.lock()
        if self._link_up() and (self._stopping.task or self._moving()):
            with contextlib.suppress(ControllerError, TransportError):
                await self.stop()
        if self._switching:
            await asyncio.wait({self._switching})
        await self._transport.close()
        await self._gate.drain()
        self._closed = True
        self._publish()
        self.events.close()
        self.console.close()

    def configure(self, config):
        """Apply a changed configuration.

        An axis on its way to a target outside new limits is held. Otherwise nothing is
        sent to the dish. The serial settings belong to the transport.
        """
        self._config = config
        method = config.get("power.method")
        self._switch = None
        if method == "http":
            url = config.get("power.off_url")
            self._switch = lambda: http_off(url)
        elif method == "mqtt":
            self._switch = self._power_switch
        self._hold_outside_limits()
        self._publish()

    def _hold_outside_limits(self):
        if self._connection is None:
            return
        outside = {}
        for name, axis in self._axes.items():
            # What is being held is left alone. A hold under way for another axis joins in.
            if self._stopping.includes(name) or not axis.moving or axis.only_watch \
                    or axis.holds and axis.confirmed:
                continue
            for goal in axis.goals - {None}:
                if not self._within_limits(name, goal):
                    outside[name] = goal
        if outside:
            names = set(outside)
            text = " and ".join(f"{self._axes[name].label} is held: its target of "
                                f"{goal:g} deg is outside the new limits"
                                for name, goal in outside.items())
            self.events.add("warning", text)
            self._stopping.halt(Stopped, "limits", text, names)

    # State

    def snapshot(self):
        """The current state, ready for JSON. Never touches the dish."""
        values = {name: dict(value) for name, value in self._values.items()}
        notice = self._stopping.notice
        compass = dict(values["az"])
        pose = self.pose()
        if pose is None:
            compass.update(value=None, available=False)
        elif compass["value"] is not None:
            # On a tilted base the elevation matters a little: a middle one until it is read.
            el = 30 if values["el"]["value"] is None else values["el"]["value"]
            compass["value"] = round(pose.to_compass(compass["value"], el)[0], 2)
        link = "down" if self._connection is None else "silent" if self._silent else "up"
        return values | {
            "compass_az": compass,
            "state": self._state(),
            "link": link,
            "moving": {name: axis.moving for name, axis in self._axes.items()},
            "targets": {name: axis.target for name, axis in self._axes.items()},
            "owner": self._lease.owner if self._lease else None,
            "blocking": self._blocking,
            "unlocked_until": self._service.unlocked_until,
            "fault": self._fault and dict(self._fault),
            "notice": notice and notice | {"axes": dict(notice["axes"])},
            "off_target": {name: dict(axis.off_target) for name, axis in self._axes.items()
                           if axis.off_target},
            "unstopped": {name: dict(entry)
                          for name, entry in self._stopping.unstopped.items()},
            "hard_stop": self._switch is not None,
            "config_warnings": [self._config.load_error] if self._config.load_error else [],
        }

    def pose(self):
        """How the unit stands as far as is known, a Pose or None."""
        if self.orientation:
            return self.orientation.best()[0]
        get = self._config.get
        return Pose(get("orientation.heading_offset"), get("orientation.el_offset")) \
            if get("orientation.aligned") else None

    def snapshot_angles(self):
        """{"az", "el"}: the last readings, None for one that is not available."""
        return {name: self._values[name]["value"] if self._values[name]["available"] else None
                for name in self._axes}

    def _state(self):
        if self._connection is None:
            return "offline"
        if self._fault:
            return "fault"
        if self._lease:
            return "scanning"
        return "moving" if self._stopping.task or self._moving() else "idle"

    async def subscribe(self):
        """The current snapshot, then the latest one after every change."""
        seen = None
        while not self._closed:
            if seen == self._version:
                await self._changed.wait()
                continue
            seen = self._version
            yield self.snapshot()

    def _publish(self):
        self._dirty = False
        self._version += 1
        self._changed.fire()

    def _set(self, name, value, available=True):
        self._values[name].update(value=value, ts=time.time(), available=available)
        self._dirty = True

    def _on_console(self, direction, text):
        if text not in _POLLS and not _POLL_REPLY.fullmatch(text):
            self.console.add(direction, text)

    # Conditions

    def _moving(self):
        return any(axis.moving for axis in self._axes.values())

    def _need_link(self):
        if not self._link_up():
            raise LinkDown("the dish is not connected")

    def _need_control(self, lease=None):
        """Refuse what would disturb a lease, a stop or a blocking command."""
        if self._lease is not lease:
            raise Busy(f"{self._lease.owner} controls the dish")
        if self._stopping.task:
            raise Busy("the dish is being stopped")
        if self._blocking:
            raise Busy(f"the console is busy with {self._blocking!r}")

    def _permit_motion(self, lease=None):
        """Raise if nothing may move now; the result is for `_check`."""
        self.clear_passing_fault()
        if self._fault:
            raise Faulted(f"motion is blocked: {self._fault['message']}")
        self._need_link()
        self._need_control(lease)
        if notice := self._stopping.notice:
            raise Busy(f"{notice['message']}; the dish is not yet seen at rest there")
        self._stopping.interrupted = None
        self._power_off = False
        return self._gate.epoch

    def _check(self, permit):
        """Raise if a stop, a fault or a lost link has come since the permit was given."""
        self._need_link()
        if permit != self._gate.epoch:
            raise Stopped("stopped before the move was sent")

    def _limits(self, axis):
        return self._config.get(f"limits.{axis}_min"), self._config.get(f"limits.{axis}_max")

    def _within_limits(self, name, deg):
        low, high = self._limits(name)
        return low <= deg <= high  # false for NaN

    def _check_limits(self, name, deg):
        if isinstance(deg, bool) or not isinstance(deg, (int, float)) \
                or not self._within_limits(name, deg):
            low, high = self._limits(name)
            raise OutOfLimits(f"{self._axes[name].label} must be a number from {low:g} to "
                              f"{high:g} deg")

    def _destination(self, name, deg):
        """The whole degree that is sent: the nearest one within the limits."""
        self._check_limits(name, deg)
        low, high = self._limits(name)
        whole = min(max(round(deg), math.ceil(low)), math.floor(high))
        self._check_limits(name, whole)
        return whole

    # Motion

    async def goto(self, az=None, el=None):
        """Start a move; returns the whole degrees the dish was sent to."""
        return await self._goto(az, el)

    async def _goto(self, az, el, lease=None):
        targets = {name: self._destination(name, deg)
                   for name, deg in (("az", az), ("el", el)) if deg is not None}
        if not targets:
            raise ValueError("a move needs an azimuth or an elevation")
        permit = self._permit_motion(lease)
        with self._operation():
            for name, deg in targets.items():
                self._check(permit)
                token = _holder.set(lease)
                try:
                    await self._send_move(self._mover(name)(deg))
                finally:
                    _holder.reset(token)
        if not lease:
            self.events.add("info", "moving to " + ", ".join(
                f"{self._axes[name].label} {deg} deg" for name, deg in targets.items()))
        return targets

    def _mover(self, name):
        return self._dish.move_az if name == "az" else self._dish.move_el

    async def nudge(self, axis, direction):
        """One small, inexact step, from a position that is read first."""
        step = _NUDGES.get((axis, direction))
        if step is None:
            raise ValueError("nudge takes az with cw or ccw, or el with up or down")
        permit = self._permit_motion()
        with self._operation():
            position = await self._sample(axis)
            low, high = self._limits(axis)
            if not (position + step <= high if step > 0 else low <= position + step):
                raise OutOfLimits(f"a step could leave the limits of {low:g} to {high:g} deg")
            self._check(permit)
            await self._send_move(self._dish.nudge(axis, direction))

    async def _send_move(self, sending):
        try:
            await sending
        except LinkDown:
            self._link_up()
            raise

    @contextlib.contextmanager
    def _operation(self):
        self._pending += 1
        try:
            yield
        finally:
            self._pending -= 1

    async def wait_idle(self):
        """Wait until both axes are at rest; raises if the last motion was stopped,
        faulted or lost sight of, once the hold has been sent. Raises Unreachable if
        readings do not show it within motion.timeout_s."""
        epoch = self._gate.epoch
        clock = asyncio.create_task(self._wake_regularly())
        try:
            while self._stopping.task or not self._is_over(epoch):
                await self._changed.wait()
        finally:
            clock.cancel()

    async def _wake_regularly(self):
        while True:
            await self._transport.sleep(1.0)
            self._changed.fire()

    def _is_over(self, epoch):
        """Whether both axes have come to rest since `epoch`; raises if they will not."""
        if self._stopping.interrupted:
            kind, text = self._stopping.interrupted
            raise kind(text)
        if epoch != self._gate.epoch:
            raise Stopped("the move was stopped")
        moving = [axis for axis in self._axes.values() if axis.moving]
        followed = [axis for axis in moving if not axis.given_up]
        if moving and not followed:
            raise Faulted(f"{moving[0].label} was held without success and may still be "
                          "pushing")
        limit = self._config.get("motion.timeout_s")
        for axis in followed:
            # Before the extra second, a move with a target is found to take too long.
            if self._transport.now() - axis.started > limit + 1:
                raise Unreachable(f"{axis.label} could not be seen at rest within {limit:g} s")
        return not moving

    def _sending(self, text):
        """The gate is about to send this command. Raises if that is no longer allowed."""
        if text in _POLLS or not moves_dish(text):
            return
        move = requested_move(text)
        if not self._stopping.task:  # else it is a hold
            if lease := _holder.get():
                lease.check()
            if move:  # the limits may have changed while it waited
                self._check_limits(move.axis, move.target)
        now = self._transport.now()
        if move:
            self._axes[move.axis].begin(move.target, now, requested=not self._stopping.task)
        else:
            for axis in self._moved_by(text):
                axis.begin(None, now, 1.5 if "nudge" in text else _UNKNOWN_MOVE)
        if self._elevation_poll:
            self._elevation_poll.cancel()  # its samples would span the start of the move
        self._publish()

    def _moved_by(self, text):
        """The axes a command without a known target can move."""
        if text.startswith(("aznudge", "elnudge")):
            return [self._axes[text[:2]]]
        return self._axes.values()

    def _done(self, text, reply):
        """The gate has finished this command, successfully or not."""
        if text not in _POLLS and reply is not None and moves_dish(text):
            move = requested_move(text)
            if move and moves_heard(reply)[0][-1:] == [move]:
                self._axes[move.axis].confirm()
            elif not move and "Unknown command" not in reply:
                for axis in self._moved_by(text):
                    axis.confirm()
        if text == self._blocking:
            self._blocking = None
            self._publish()
        if self._transport.unrequested_move:
            self._hold_unrequested()

    def _hold_unrequested(self):
        move, self._transport.unrequested_move = self._transport.unrequested_move, None
        axis = self._axes[move.axis]
        axis.begin(move.target, self._transport.now())
        self._stopping.start_over()
        self._stopping.halt(Faulted, "unexpected_move", "the dish started a move to "
                            f"{axis.label} {move.target:.1f} deg that nobody asked for",
                            set(self._axes))

    # Stopping

    async def stop(self):
        """Drop everything that waits, end a lease, and hold every axis that may move.

        Returns {"held": {axis: degrees}, "unconfirmed": {axis: degrees}, "message"}. The
        dish coasts before it returns to the held position. Holds that the dish took, but
        so late that it can have been far from there, are the unconfirmed ones. They set
        the notice of the snapshot, and nothing may move until it has gone. Raises
        Unreachable, and enters a fault with the code "unreachable", if an axis did not
        take any hold.
        """
        return await self._stopping.stop()

    # Faults

    def _enter_fault(self, code, text, blocks=True):
        """One that does not block motion is shown until the next move."""
        self._fault = {"code": code, "message": text, "ts": time.time(), "blocks": blocks}
        self.events.add("fault", text)
        log.warning("fault: %s", text)
        self._publish()

    def clear_passing_fault(self):
        """Somebody wants to move the dish: only a fault that blocks motion stays."""
        if self._fault and not self._fault["blocks"]:
            self._fault = None
            self._publish()

    def ack_fault(self):
        """Allow motion again."""
        if self._fault:
            self._fault = None
            self.events.add("info", "fault acknowledged")
            self._publish()

    # Link

    def _link_up(self):
        """Whether the dish is connected; notices a change since the last call."""
        transport = self._transport
        connection = transport.connection if transport.connected else None
        if connection != self._connection:
            if self._connection is not None:
                self._link_lost()
            self._connection = connection
            if connection is not None:
                self._link_found()
            self._publish()
        return connection is not None

    def _link_lost(self):
        for value in self._values.values():
            value["available"] = False
        moving = {name: axis.label for name, axis in self._axes.items() if axis.moving}
        text = "the connection to the dish was lost"
        if moving:
            text += f"; {' and '.join(moving.values())} may still be moving"
            self._stopping.mark(moving.keys(), "the connection to the dish was lost while it "
                                "was moving")
        self.events.add("warning", text)
        self._stopping.interrupt(LinkDown, "link", text)

    def _link_found(self):
        self._tried.clear()
        self._silent = False
        text = "connected to the dish"
        if self._moving():
            text += ("; it was moving when the connection was lost, its position is being "
                     "read and no move is sent")
        for axis in self._axes.values():  # until readings show that it is at rest
            axis.forget()
            axis.watch(self._transport.now())
        self.events.add("info", text)

    # Telemetry

    async def _watch(self):
        while True:
            try:
                await self._tick()
            except Exception:  # without this task a stall would go unnoticed
                log.exception("watching the dish failed")
            await self._transport.sleep(self._pause())

    async def _tick(self):
        self._service.check_expiry()
        if self._link_up():
            if self._transport.unrequested_move:
                self._hold_unrequested()
            self._check_times()
            for axis in self._axes.values():
                if axis.repeat:
                    await self._repeat(axis)
            if self._is_due("az"):
                await self._poll("az")
            if self._is_due("rf"):
                await self._poll("rf")
            if self._is_due("el"):
                await self._poll_elevation()
            for name in ("version", "lnb"):
                if self._is_due(name):
                    await self._poll(name)
        if self._dirty:
            self._publish()

    def _pause(self):
        now = self._transport.now()
        due = min(self._due(name) for name in ("az", "rf", "el"))
        return min(max(due - now, 0.02), 0.25)

    def _is_due(self, name):
        return self._transport.now() >= self._due(name)

    def _due(self, name):
        """When the next reading is to be taken by the controller itself."""
        # An axis that was given up is read as if it were at rest.
        az, el = (axis.moving and not axis.given_up for axis in self._axes.values())
        if self._connection is None or self._stopping.task or self._blocking:
            return math.inf
        if name == "el" and el:
            return self._axes["el"].due
        if self._lease and not (name == "az" and (az or el)):
            return math.inf
        if name in ("version", "lnb"):
            known = name == "version" and self._values["firmware"]["available"]
            period = math.inf if known or az or el else _SLOW_PERIOD
        elif name == "el":
            period = math.inf if az else max(1.0, 1 / self._config.get("telemetry.idle_hz"))
        elif el:
            if self._axes["el"].repeats and not az:
                return math.inf  # traffic is what made it end short
            if self._axes["el"].due - self._transport.now() < 1.0 and not az:
                return math.inf  # little traffic before elevation is judged
            period = DISTURBING_PERIOD
        elif az:
            # A lease holder that reads by itself is not disturbed.
            period = DISTURBING_PERIOD if self._lease \
                else 1 / self._config.get("telemetry.moving_hz")
        else:
            period = 1 / self._config.get("telemetry.idle_hz")
        return self._tried.get(name, -math.inf) + period

    async def _poll(self, name):
        with contextlib.suppress(Stopped, TransportError, ProtocolError):
            await self._sample(name)

    async def _poll_elevation(self):
        """In a task of its own, so that a move can end it between two samples."""
        poll = asyncio.create_task(self._poll("el"))
        if not self._axes["el"].moving:
            self._elevation_poll = poll
        try:
            await asyncio.wait({poll})
        finally:
            self._elevation_poll = None
            poll.cancel()
            await asyncio.gather(poll, return_exceptions=True)

    async def _sample(self, name):
        """Read a value and draw every conclusion from it."""
        started = self._tried[name] = self._transport.now()
        try:
            value = await self._readers[name]()
        except LinkDown:
            self._link_up()
            raise
        except (CommandTimeout, ProtocolError) as error:
            self._unreadable(name, error)
            raise
        if self._silent:
            self._silent = False
            self.events.add("info", "the dish answers again")
        axis = self._axes.get(name)
        if name == "lnb":
            self._set("lnb_volts", value[0])
            self._set("lnb_tone", value[1])
        elif name == "version":
            self._set("firmware", value.firmware)
            self._set("cpld", value.cpld)
        elif not axis:
            self._set(name, value)
        elif not axis.moving or started >= axis.started:  # else taken before the move
            now = self._transport.now()
            self._set(name, round(value, 2))
            axis.creeps(value, self._config.get("motion.tolerance_deg"))
            if axis.has_left(value) and not self._stopping.task:
                if axis.given_up:
                    axis.resume(now)
                    self.events.add("warning", f"{axis.label} is moving again")
                else:
                    axis.watch(now)
                    self.events.add("warning", f"{axis.label} is moving although nobody "
                                    "asked for it")
                self._publish()
            axis.seen(value, started)
            if axis.moving and not self._stopping.task:
                self._judge(axis, value)
        return value

    def _unreadable(self, name, error):
        for value in {"lnb": ("lnb_volts", "lnb_tone"),
                      "version": ("firmware", "cpld")}.get(name, (name,)):
            self._values[value]["available"] = False
        self._dirty = True
        if name == "el":
            self._axes["el"].due = self._transport.now() + 1.0
        if isinstance(error, CommandTimeout) and not self._silent:
            self._silent = True
            self.events.add("warning", f"the dish does not answer: {error}")

    def _judge(self, axis, value):
        now = self._transport.now()
        tolerance = self._config.get("motion.tolerance_deg")
        verdict = axis.judge(value, now, tolerance)
        if verdict is None:
            if axis.name == "el" and now >= axis.due:
                axis.due = now + 1.0
        elif verdict == "stalled" and self._is_short(axis, value):
            self._ended_short(axis, value, tolerance)
        elif verdict == "stalled":
            self._stalled(axis, "stall", f"{axis.label} stopped at {value:.1f} deg, before "
                          f"its target of {axis.target:.1f} deg", value)
        else:
            axis.rest()
            if axis.only_watch and axis.target is not None \
                    and not axis.near_target(value, tolerance):
                self.events.add("warning", f"{axis.label} is at rest at {value:.1f} deg, not "
                                f"at its target of {axis.target:.1f} deg")
            self._stopping.at_rest(axis, value, tolerance)
            self._stopping.review_notice()
            self._publish()

    def _is_short(self, axis, value):
        """Whether a move somebody asked for has ended a little off its target."""
        return axis.requested and not self._power_off and abs(value - axis.target) <= _SHORT

    def _ended_short(self, axis, value, tolerance):
        """Send it there again; if that does not help, report it and carry on."""
        text = f"{axis.label} stopped at {value:.1f} deg, before its target of " \
               f"{axis.target:.1f} deg"
        if axis.repeats < _REPEATS:
            axis.due = self._transport.now() + 1.0
            if not axis.repeat:
                axis.repeat = True
                log.info("%s; sending it there again", text)
            return
        axis.rest()
        text += "; it stays there"
        axis.off_target = {"message": text, "ts": time.time()}
        self.events.add("warning", text)
        log.warning("%s", text)
        self._stopping.at_rest(axis, value, tolerance)
        self._stopping.review_notice()
        self._publish()

    async def _repeat(self, axis):
        """Send an axis once more to the target it ended short of. Whatever else is about
        to be sent goes first, as it may be a newer target."""
        if self._pending or self._stopping.task or self._fault or self._blocking \
                or not axis.moving:
            return
        with contextlib.suppress(ControllerError, TransportError, ProtocolError):
            await self._mover(axis.name)(axis.target)

    def _check_times(self):
        now, limit = self._transport.now(), self._config.get("motion.timeout_s")
        for axis in self._axes.values():
            if not axis.moving or axis.given_up or self._stopping.task \
                    or now - axis.started <= limit:
                continue
            if axis.only_watch or axis.target is None:  # nothing to correct
                notice = self._stopping.notice
                if notice and axis.name in notice["axes"]:
                    self._stopping.change_notice({axis.name})
                    self._enter_fault("timeout", f"{axis.label} was not seen at rest within "
                                      f"{limit:g} s after it was held")
            else:
                axis.started = now  # should the hold fail, not to try without a pause
                self._stalled(axis, "timeout", f"{axis.label} did not reach "
                              f"{axis.target:.1f} deg within {limit:g} s", None)

    def _stalled(self, axis, code, text, value):
        if axis.given_up:
            return
        self._stopping.change_notice({axis.name})  # it becomes a fault, or a hold once more
        if self._power_off:
            axis.rest()
            self._stopping.unmark({axis.name})
            self.events.add("warning", text)
            self._publish()
            return
        if axis.holds >= 2:  # more of the same would not help, unless somebody asks for it
            self._stopping.mark({axis.name}, "it was held in vain, and its motor may still "
                                "be pushing", stuck=True)
            axis.give_up()
            text += ("; it was told to hold its position, without success. Its motor may "
                     f"still be pushing: {self._stopping.cut_power()}, or use STOP to try "
                     "holding it again")
        elif not axis.confirmed and value is not None and axis.origin is not None \
                and abs(value - axis.origin) < 1:
            text = (f"the move of {axis.label} to {axis.target:.1f} deg was not confirmed "
                    "and has not moved the dish")
        names = {name for name, other in self._axes.items()
                 if other.moving and not other.given_up}
        self._stopping.halt(Faulted, code, text, names)

    # Lease

    def acquire(self, owner):
        """Exclusive control for a scan: a Lease. Not a coroutine."""
        self._permit_motion()
        if self._pending or self._moving():
            raise Busy("the dish is in use")
        self._lease = Lease(self, owner)
        self.events.add("info", f"{owner} controls the dish")
        self._publish()
        return self._lease

    def _lease_ended(self, text):
        self.events.add("info", f"{self._lease.owner} no longer controls the dish: {text}")
        self._lease = None
        self._publish()

    # LNB, receiver and service commands

    async def set_lnb(self, volts, tone):
        """0, 13, 14 or 18 V; the 22 kHz tone only with 13 or 18 V."""
        if type(volts) is not int or type(tone) is not bool:
            raise ValueError("the LNB takes a whole number of volts, and tone on or off")
        self._need_link()
        self._need_control()
        self._tried.pop("lnb", None)  # whatever comes of it, the state is read again
        with self._operation():
            await self._dish.set_lnb(volts, tone)
        self._set("lnb_volts", volts)
        self._set("lnb_tone", tone)
        self.events.add("info", f"LNB set to {volts} V, tone {'on' if tone else 'off'}")
        self._publish()

    async def tune(self, mhz, sr, std, pol):
        """Tune the receiver, which also sets the LNB. The dish reports no lock."""
        self._need_link()
        self._need_control()
        with self._operation():
            try:
                await self._dish.tune(mhz, sr, std, pol)
            finally:
                self._tried.pop("lnb", None)
        self.events.add("info", f"tuned to {mhz} MHz, {sr} kbit/s")

    async def read_lnb(self):
        """Ask the dish for (volts, tone on) now. The voltage is as set, not measured."""
        self._need_link()
        with self._operation():
            state = await self._sample("lnb")
        self._publish()
        return state

    async def raw(self, text):
        """Send a console line and return the reply.

        Moves to an angle and nudges are checked and followed like any other. Everything
        that is not known to be a harmless read needs the unlock.
        """
        return await self._service.raw(text)

    async def unlock(self, seconds=None):
        """Allow service commands for a while, access.unlock_s at most, after saving
        NVRAM to the data directory."""
        await self._service.unlock(seconds)

    def lock(self):
        """End the unlock, or one that is being prepared."""
        self._service.lock()

    # Power

    async def emergency_off(self):
        """Cut the power of the dish. Returns once the switch has confirmed it.

        Whatever still moves is told to stop at the same time.
        """
        if self._switch is None:
            raise NoPowerSwitch("no power switch is configured; there is no hard stop")
        self.events.add("warning", "emergency off")
        if self._link_up() and self._moving():
            self._stopping.halt(Stopped, "power", "the power was switched off")
        else:
            self._stopping.interrupt(Stopped, "power", "the power was switched off")
        if not self._switching:
            self._switching = asyncio.create_task(self._switch_off())
        failure = await asyncio.shield(self._switching)
        if failure:
            raise PowerSwitchFailed(failure)

    async def _switch_off(self):
        """Returns why it was not confirmed, or None. Runs on if its caller is gone."""
        try:
            async with asyncio.timeout(_SWITCH_TIMEOUT):
                await self._switch()
        except Exception as error:
            # Errors of an injected switch may quote its address.
            text = str(error) if isinstance(error, PowerSwitchFailed) else \
                f"switching off was not confirmed ({type(error).__name__})"
            self.events.add("fault", text)
            return text
        else:
            self._power_off = True  # once the power is back, nothing must be sent to move it
            self._power_off_at = self._transport.now()
            self._stopping.unmark(self._axes)
            self.events.add("warning", "the power of the dish was switched off")
            return None
        finally:
            self._switching = None
