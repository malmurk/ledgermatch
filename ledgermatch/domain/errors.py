"""Every error a person can cause or meet. The message is written for that person."""

_LONGEST_MESSAGE = 500


class LedgermatchError(Exception):
    """Base class: a caller can show str(error) to the user.

    A message often repeats what a file or a form said, so what is too long is cut here.
    """

    def __init__(self, message: str = "") -> None:
        is_long = len(message) > _LONGEST_MESSAGE
        super().__init__(message[:_LONGEST_MESSAGE] + " [...]" if is_long else message)


class CurrencyMismatch(LedgermatchError):
    """Two amounts in different currencies met in one calculation."""


class StatementRefused(LedgermatchError):
    """The statement does not add up, or does not continue the books."""


class ImportRefused(LedgermatchError):
    """The file could not be read, is too large, or contradicts what is stored."""


class UnbalancedEntry(LedgermatchError):
    """Debits and credits of a ledger entry differ."""


class NotAllowed(LedgermatchError):
    """The person's role does not permit the operation."""


class AlreadyDecided(LedgermatchError):
    """Somebody else decided this proposal, line or invoice first."""


class PeriodLocked(LedgermatchError):
    """The month is closed, so nothing dated in it may change."""


class TooManyAttempts(LedgermatchError):
    """Too many tries in a short time, for example wrong passwords."""


class ServerBusy(LedgermatchError):
    """The server has no room for this right now. The same try works later."""


class NotFound(LedgermatchError):
    """No record with that id or name."""


class InvalidRequest(LedgermatchError):
    """The request itself makes no sense, for example parts that do not add up."""
