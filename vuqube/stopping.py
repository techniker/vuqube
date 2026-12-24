"""Stopping: holding axes where they are, and what is left to say about it afterwards.

The dish has no command to stop. An axis is held by sending it to where it has just been
read. Every stop, whatever its cause, ends in `_hold_axes`.
"""
import asyncio
import logging
import time

from .errors import Faulted, Stopped, Unreachable
from .protocol import ProtocolError
from .transport import CommandTimeout, LinkDown

log = logging.getLogger(__name__)

HOLD_ATTEMPTS = 3         # holds sent per axis, until one is confirmed in time
_HOLD_TIME = 10.0         # s for a stop in all, not counting the commands under way at its
                          # start and at its end
# s from a reading to the confirmation of the hold. Meanwhile the dish can have moved on by
# 5 deg in azimuth and 2.5 deg in elevation.
_PROMPT = {"az": 0.15, "el": 0.25}
_MAY_MOVE = "the dish may still be moving"


class Stopping:
    """The part of a Controller that holds axes, with its state."""

    def __init__(self, controller):
        self._controller = controller
        self._axes = controller._axes
        self._gate = controller._gate
        self._transport = controller._transport
        self.task = None         # holds axes at the moment, None if there is nothing to do
        self.interrupted = None  # (class, text): why the last motion did not arrive
        self.notice = None       # about holds that were not confirmed in time
        self.unstopped = {}      # axis: {"reason", "ts"}, for which to cut the power
        self._stuck = {}         # those of them held in vain, and where they stood then
        self._to_hold = set()    # axes the task has not started on yet
        self._holding = set()    # axes it has started on
        self._fault = None       # the fault to enter once they are held

    async def stop(self):
        if not self._controller._link_up():
            text = f"the dish is not connected; {_MAY_MOVE}"
            self.interrupt(Stopped, "stop", "stopped")
            self.mark({name for name, axis in self._axes.items() if axis.moving},
                      "the dish was not connected when it was to be stopped")
            self._controller._enter_fault("unreachable", text)
            raise Unreachable(text)
        if not self.task and not self._controller._moving():
            self.interrupt(Stopped, "stop", "stopped")
            text = "nothing was moving"
            blocking = self._controller._blocking
            if blocking and self._gate.current == blocking:
                text += (f"; the console is busy with {blocking!r} and takes no command "
                         "until that ends")
            self._controller.events.add("info", f"stop: {text}")
            self._controller._publish()
            return {"held": {}, "unconfirmed": {}, "message": text}
        held, late, failure = await asyncio.shield(self.halt(Stopped, "stop", "stopped"))
        if failure:
            raise Unreachable(failure)
        text = "; ".join([f"holding {self._places(held)}"] * bool(held)
                         + [self._late_text(late)] * bool(late))
        self._controller.events.add("info", f"stop: {text}")
        return {"held": held, "unconfirmed": late, "message": text}

    def interrupt(self, kind, reason, text):
        """Drop what waits and end a lease. Takes effect before this returns."""
        faulting = self.task and self.interrupted and self.interrupted[0] is Faulted
        if kind is Faulted or not faulting and (
                self.task or self._controller._pending or self._controller._moving()):
            self.interrupted = kind, text
        if self._controller._lease:
            self._controller._lease.end(reason, text)
        self._gate.drop()

    def halt(self, kind, code, text, names=None):
        """Start holding `names`, by default all axes that may move, or have the hold under
        way include them. With Faulted, `code` is the fault to enter afterwards."""
        self.interrupt(kind, "fault" if kind is Faulted else code, text)
        if kind is Faulted:
            self._fault = code, text
        if names is None:
            names = {name for name, axis in self._axes.items() if axis.moving}
        self._to_hold |= names - self._holding
        if not self.task:
            self.task = asyncio.create_task(self._hold_axes())
            self._gate.reserve(self.task)
        self._controller._publish()
        return self.task

    def includes(self, name):
        """Whether an axis is being held, or is about to be."""
        return name in self._holding | self._to_hold

    def start_over(self):
        """Whatever has been held is void, so that `halt` holds it again."""
        self._holding.clear()

    async def _hold_axes(self):
        """Returns the degrees held by axis, those of holds that were accepted but not in
        time to be sure of the place, and what went wrong with the other axes or None."""
        held, late, left, failure = {}, {}, {}, "there was no time for it"
        holds = {name: axis.holds for name, axis in self._axes.items()}
        try:
            await self._gate.drain()  # a move under way decides what has to be held
            end = self._transport.now() + _HOLD_TIME
            while self._transport.now() < end:
                for name in self._to_hold:
                    left[name] = HOLD_ATTEMPTS
                    held.pop(name, None)
                    late.pop(name, None)
                self._holding |= self._to_hold
                self._to_hold.clear()
                if not any(left.values()):
                    break
                for name in ("az", "el"):  # azimuth is faster
                    if not left.get(name):
                        continue
                    axis = self._axes[name]
                    try:
                        place = await self._locate(axis)
                        left[name] -= 1  # only what is sent counts
                        late.pop(name, None)
                        deg = axis.nearest(place)
                        if await self._hold(axis, deg, holds[name]):
                            held[name], left[name] = deg, 0
                        else:
                            late[name] = deg
                    except (CommandTimeout, ProtocolError) as error:
                        failure = error
                        await self._transport.sleep(0.05)
        except LinkDown as error:
            failure = error
        except Exception as error:  # a stop must always end with an answer
            log.exception("holding the dish failed")
            failure = error
        finally:
            missing = (self._to_hold | left.keys()) - held.keys() - late.keys()
            self._to_hold.clear()
            self._holding.clear()
            self.task = None
            self._gate.release()
            self._controller._changed.fire()  # also if this task is cancelled
        fault, self._fault = self._fault, None
        problems = [self._late_text(late)] if late else []
        if missing:
            labels = " and ".join(self._axes[name].label for name in sorted(missing))
            text = f"{labels} could not be stopped ({failure}); {_MAY_MOVE}"
            if self.mark(missing, f"it could not be stopped ({failure})"):
                text += f"; {self.cut_power()}"
            problems.append(text)
        self.change_notice(held.keys() | missing, late)
        if fault:  # what led to the stop matters more than how it went
            # An axis that is safely held after a stall needs nobody to look after it.
            blocks = fault[0] not in ("stall", "timeout") or bool(problems or self.unstopped)
            self._controller._enter_fault(fault[0], "; ".join([fault[1], *problems]), blocks)
        elif missing:
            self._controller._enter_fault("unreachable", "; ".join(problems))
        elif late:
            self._controller.events.add("warning", problems[0])
        self._controller._publish()
        return held, late, "; ".join(problems) if missing else None

    def _places(self, places):
        return ", ".join(f"{self._axes[name].label} {deg} deg"
                         for name, deg in places.items())

    def _late_text(self, places):
        return " and ".join(f"{self._axes[name].label} held at {deg} deg"
                            for name, deg in places.items()) + ", confirmation was late"

    def change_notice(self, settled, late=None):
        """Take the `settled` axes out of the notice, and put `late` ones in.

        The notice ends as soon as none of the axes left in it is moving: one that came to
        rest elsewhere than it was held has been taken out by `review_notice`.
        """
        axes = self.notice["axes"] if self.notice else {}
        axes = {name: deg for name, deg in axes.items() if name not in settled} | (late or {})
        if axes and not any(self._axes[name].moving for name in axes):
            self._controller.events.add("info", f"{self._places(axes)}: at rest where held")
            axes = {}
        since = time.time() if late or not self.notice else self.notice["ts"]
        self.notice = {"code": "unconfirmed", "message": self._late_text(axes), "ts": since,
                       "axes": axes} if axes else None
        self._controller._publish()

    def review_notice(self):
        """An axis has come to rest. Where it was held, that is as good as a confirmation
        in time; elsewhere it is a fault."""
        if not self.notice:
            return
        tolerance = self._controller._config.get("motion.tolerance_deg")
        elsewhere = {name: deg for name, deg in self.notice["axes"].items()
                     if not self._axes[name].moving
                     and not self._axes[name].is_at(deg, tolerance)}
        self.change_notice(elsewhere)
        for name, deg in elsewhere.items():
            self._controller._enter_fault("stall", f"{self._axes[name].label} has come to rest "
                                          f"away from {deg} deg, where it was held")

    def cut_power(self):
        return "cut the power of the dish" \
            + (" with emergency off" if self._controller._switch else "")

    def mark(self, names, reason, stuck=False):
        """Note axes that may still move or push. Returns those that are noted now.

        `stuck` is for an axis held in vain; that it stands still does not end the note.
        Without power there is nothing to note, but a dish that has been read since it was
        switched off has power."""
        controller, now = self._controller, self._transport.now()
        for name in names:
            axis = self._axes[name]
            if controller._power_off and axis.read_at < controller._power_off_at:
                continue
            if name not in self.unstopped or stuck and name not in self._stuck:
                self.unstopped[name] = {"reason": reason, "ts": time.time()}
            if stuck:
                self._stuck[name] = axis.last
            if not axis.moving:  # its readings must show that it is at rest
                axis.watch(now)
        controller._publish()
        return names & self.unstopped.keys()

    def at_rest(self, axis, value, tolerance):
        """An axis has been read at rest. One held in vain must also have got there with a
        move somebody asked for, away from where it stood, or its motor may still be
        pushing. A hold proves nothing: its target is where the axis is anyway."""
        if axis.name in self._stuck:
            stood = self._stuck[axis.name]
            if not axis.requested or not axis.confirmed or axis.target is None \
                    or not axis.near_target(value, tolerance) \
                    or stood is not None and abs(value - stood) <= tolerance:
                return
        self.unmark({axis.name})

    def unmark(self, names):
        for name in names:
            self.unstopped.pop(name, None)
            self._stuck.pop(name, None)

    async def _locate(self, axis):
        """Where an axis is, read on this connection. Every way of stopping gets its
        position here, and from nowhere else."""
        self._controller._link_up()
        connection = self._controller._connection
        place = await self._controller._dish.locate(
            axis.name, lambda value: axis.expects(value, self._transport.now()))
        if not self._controller._link_up() or self._controller._connection != connection:
            raise LinkDown("the connection to the dish was lost")
        axis.seen(place, self._gate.sent_at)
        return place

    async def _hold(self, axis, deg, holds):
        """Tell an axis to stay where it has just been read. `holds` is how often in a row
        it was held before. Returns whether the dish took it so soon that it cannot have
        been far away; a reading taken later could not show that it has not been."""
        try:
            await self._controller._mover(axis.name)(deg)
            holds += 1
        finally:  # a command the dish did not confirm has not held anything
            axis.holds = holds
        return self._transport.now() - axis.read_at <= _PROMPT[axis.name]
