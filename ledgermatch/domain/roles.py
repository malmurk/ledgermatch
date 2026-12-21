"""Who may do what."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

from ledgermatch.domain.errors import NotAllowed
from ledgermatch.domain.money import Money


class Role(StrEnum):
    VIEWER = "viewer"
    PREPARER = "preparer"
    APPROVER = "approver"


class Permission(StrEnum):
    READ = "read"
    IMPORT = "import files"
    RUN_MATCHING = "run the matching"
    PROPOSE = "propose or reject a match"
    APPROVE = "approve a match"
    UNDO = "undo a match"
    LOCK = "lock a month"
    MANAGE_USERS = "manage users"


_PREPARER = {
    Permission.READ,
    Permission.IMPORT,
    Permission.RUN_MATCHING,
    Permission.PROPOSE,
}
_ALLOWED = {
    Role.VIEWER: {Permission.READ},
    Role.PREPARER: _PREPARER,
    Role.APPROVER: _PREPARER
    | {Permission.APPROVE, Permission.UNDO, Permission.LOCK, Permission.MANAGE_USERS},
}


def check_permission(role: Role, permission: Permission) -> None:
    """Refuse what the role does not include. Example: a viewer may not import files."""
    if permission not in _ALLOWED[role]:
        raise NotAllowed(f"A {role.value} may not {permission.value}")


@dataclass(frozen=True, slots=True)
class Actor:
    """The person who calls an operation. Always load it with get_actor, never from input."""

    name: str
    role: Role

    def must_be_allowed_to(self, permission: Permission) -> None:
        check_permission(self.role, permission)


def check_four_eyes(proposed_by: str, approver: str, amount: Money, limit: Money) -> None:
    """Nobody approves their own proposal above the limit.

    Example: with a limit of 1,000, Ana may approve her own proposal of 900, but her
    proposal of 1,000.01 needs another approver. Money out counts by its size.
    """
    if proposed_by == approver and limit < abs(amount):
        raise NotAllowed(
            f"You proposed this match yourself. Above {limit} another approver must approve it"
        )
