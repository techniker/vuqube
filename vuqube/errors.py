"""Why the controller refuses or ends an operation. `code` names the reason for clients."""


class ControllerError(Exception):
    code = "error"


class OutOfLimits(ControllerError, ValueError):
    """The target is not a number within the configured limits."""
    code = "out_of_limits"


class Busy(ControllerError):
    code = "busy"


class Locked(ControllerError):
    """The command needs the service unlock."""
    code = "locked"


class Faulted(ControllerError):
    """Motion is blocked until the fault is acknowledged."""
    code = "fault"


class Stopped(ControllerError):
    """The operation was dropped or interrupted by a stop, a fault or a lost link."""
    code = "stopped"


class LeaseEnded(Stopped):
    """The lease is over; `reason` is "stop", "fault", "limits", "link", "power" or "released"."""
    code = "lease_ended"

    def __init__(self, message, reason):
        super().__init__(message)
        self.reason = reason


class Unreachable(ControllerError):
    """A stop could not be delivered; the dish may still be moving."""
    code = "unreachable"


class BackupFailed(ControllerError):
    """NVRAM could not be saved, so nothing was unlocked."""
    code = "backup_failed"


class NoPowerSwitch(ControllerError):
    code = "no_power_switch"


class PowerSwitchFailed(ControllerError):
    """Switching off was not confirmed."""
    code = "power_switch_failed"
