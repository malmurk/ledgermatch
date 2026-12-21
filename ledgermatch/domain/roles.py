"""Who may do what."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

from ledgermatch.domain.errors import NotAllowed


class Role(StrEnum):
    VIEWER = "viewer"
    PREPARER = "preparer"
    APPROVER = "approver"
    ADMINISTRATOR = "administrator"


class Permission(StrEnum):
    READ = "read"
    IMPORT = "import files"
    RUN_MATCHING = "run the matching"
    PROPOSE = "propose or reject a match"
    APPROVE = "approve a match"
    UNDO = "undo a match"
    LOCK = "lock or reopen a month"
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
    Role.APPROVER: _PREPARER | {Permission.APPROVE, Permission.UNDO, Permission.LOCK},
    # Who makes accounts must not decide about money: two accounts would be two pairs of eyes.
    Role.ADMINISTRATOR: {Permission.READ, Permission.MANAGE_USERS},
}


def check_permission(role: Role, permission: Permission) -> None:
    """Refuse what the role does not include. Example: a viewer may not import files."""
    if permission not in _ALLOWED[role]:
        article = "An" if role.value[0] == "a" else "A"
        raise NotAllowed(f"{article} {role.value} may not {permission.value}")


@dataclass(frozen=True, slots=True)
class Actor:
    """The person who calls an operation. Always load it with get_actor, never from input."""

    name: str
    role: Role

    def must_be_allowed_to(self, permission: Permission) -> None:
        check_permission(self.role, permission)


def check_four_eyes(asked_by: str, decides: str, what: str) -> None:
    """Nobody confirms what they asked for themselves, whatever the amount.

    Example: Ana puts a match forward, so Bo may approve it and Ana may not.
    """
    if asked_by == decides:
        raise NotAllowed(f"You {what} yourself. Another approver must confirm it")
