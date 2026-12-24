"""Following one axis: whether it has arrived or stalled, and what a reading is worth.

Times are those of the transport's clock. Speeds: see docs/dish/limits.md.

Measurements decide where an axis is. What is known of its moves only decides whether one
reading is enough to act on (`expects`) or a second one has to agree with it.
"""
from .driver import AZ_TRAVEL, EL_TRAVEL, SPEED, reach

_READING_ERROR = 1.5  # deg


class Axis:
    # name, travel, smallest change that counts as progress, how long it must be still
    # near the target, and away from it
    _AZ = ("azimuth", AZ_TRAVEL, 0.2, 0.3, 1.5)
    # Elevation is only judged from quiet readings after the expected travel time. Two
    # of them are 1 s and one reading, together over 1.5 s, apart.
    _EL = ("elevation", EL_TRAVEL, 0.3, 0.0, 1.0)

    def __init__(self, name):
        self.name = name
        (self.label, self.travel, self._noise, self._settled_after,
         self._stalled_after) = self._AZ if name == "az" else self._EL
        self.moving = False      # moves, or may be moving
        self.target = None       # deg, as last sent; None if unknown
        self.requested = False   # the target is one somebody asked for, not that of a hold
        self.goals = set()       # every target it can have, None for an unknown one
        self.confirmed = True    # the dish has answered the last command that moves it
        self.started = 0.0
        self.due = 0.0           # when the next elevation reading is worth taking
        self.origin = None       # where it was at rest when the last command went out
        self.only_watch = False  # never correct this move, only see where it ends
        self.holds = 0           # how often in a row it was told to stay where it is
        self.given_up = False    # held in vain; it may still be pushing
        self.repeat = False      # it ended short of its target and is to be sent there again
        self.repeats = 0         # how often in a row it was sent there again
        self.off_target = None   # {"message", "ts"} once it was left short of its target
        self.read_at = 0.0
        self._last = None        # the last reading on this connection
        self._resting = None     # the reading at which it came to rest, or was given up
        self._mark = None        # where and when progress was last seen
        self._patience = 0.0

    # Readings

    def expects(self, reading, now):
        """Whether a reading is on the way from the last one to where it was sent."""
        if self._last is None or not self.goals or None in self.goals:
            return False
        way = {self._last, *self.goals}
        return min(way) - _READING_ERROR <= reading <= max(way) + _READING_ERROR \
            and abs(reading - self._last) <= reach(self.name, now - self.read_at) + _READING_ERROR

    def seen(self, reading, since):
        """A reading that is believed, taken at `since` or later."""
        self._last, self.read_at = reading, since

    def forget(self):
        """After a new connection nothing known before counts."""
        self._last = self._resting = self.origin = None

    def nearest(self, deg):
        """The closest whole degree it can be sent to."""
        low, high = self.travel
        return min(max(round(deg), low), high)

    # Moves

    def begin(self, target, now, patience=1.5, requested=False):
        """A command that moves this axis goes out now. It is not confirmed yet.
        `requested` is for a move somebody asked for, not a hold."""
        self.origin = None if self.moving else self._last
        if not self.moving:
            self.goals = set()
        self.due = now + (0.3 if self.name == "az" else self._elevation_time(target))
        self.goals.add(target)
        self.repeats = self.repeats + 1 if self.repeat and requested \
            and target == self.target else 0
        self.repeat, self.off_target = False, None
        self.moving, self.target, self.started = True, target, now
        self.confirmed = self.only_watch = self.given_up = False
        self.requested = requested
        self.holds = 0
        self._mark, self._patience = None, patience

    def confirm(self):
        """The dish has answered the last command, so earlier targets are void."""
        self.confirmed = True
        self.goals = {self.target}

    def watch(self, now):
        """It may be moving, to wherever. Only observe where it ends."""
        if not self.moving:
            self.target, self.goals = None, set()
        self.goals.add(None)
        self.moving = self.only_watch = True
        self.given_up = self.repeat = False
        self.started = self.due = now
        self._mark, self._patience = None, 1.2

    def rest(self):
        """It has come to rest where it was last read."""
        self.moving = self.given_up = self.repeat = False
        self.goals, self._resting = set(), self._last

    def give_up(self):
        """Holding it was in vain. It counts as moving, but nothing is waited for."""
        self.given_up, self._resting = True, self._last
        self.requested = False  # it takes a new move to show that it is free

    def resume(self, now):
        """After having been given up it moves again."""
        self.given_up = False
        self.started = self.due = now
        self._mark = None

    def creeps(self, reading, tolerance):
        """Left short of its target, it may still get closer by itself: that is no motion
        to report. Once there, it is no longer off its target."""
        if self.off_target and not self.moving \
                and abs(reading - self.target) <= abs(self._resting - self.target):
            self._resting = reading
            if self.near_target(reading, tolerance):
                self.off_target = None

    def has_left(self, reading):
        """Whether an axis believed to stand still is clearly somewhere else."""
        return (self.given_up or not self.moving) and self._resting is not None \
            and abs(reading - self._resting) > _READING_ERROR

    def _elevation_time(self, target):
        """How long a move to `target` takes, from the last reading or the last target."""
        if target is None:
            return 1.0
        starts = {self._last, self.target if self.moving else None} - {None}
        distance = max((abs(target - start) for start in starts), default=27)
        return 0.8 + max(0, distance - 5) / SPEED["el"] + min(distance, 5) / 3.5

    def judge(self, value, now, tolerance):
        """What a valid reading says about the move: "arrived", "stalled", "settled"
        (at rest, with no target to compare) or None."""
        if now < self.due and self._mark is None:
            return None
        if self._mark is None or abs(value - self._mark[0]) > self._noise:
            self._mark = value, now
        still = now - self._mark[1]
        if self.target is None or self.only_watch:
            return "settled" if still >= self._patience else None
        if self.near_target(value, tolerance):
            return "arrived" if still >= self._settled_after else None
        return "stalled" if still >= self._stalled_after else None

    @property
    def last(self):
        """The last reading on this connection, None if there is none."""
        return self._last

    def is_at(self, deg, tolerance):
        """Whether it was last read there."""
        return self._last is not None and abs(self._last - deg) <= tolerance

    def near_target(self, value, tolerance):
        return abs(value - self.target) <= tolerance
