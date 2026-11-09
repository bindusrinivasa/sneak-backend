"""Username rules. Usernames are stored lowercase and compared case-insensitively."""

import re

MIN_LENGTH = 3
MAX_LENGTH = 20

_ALLOWED = re.compile(r"^[a-z0-9_.]+$")

RESERVED = frozenset(
    {
        "admin",
        "administrator",
        "api",
        "help",
        "me",
        "mod",
        "moderator",
        "null",
        "official",
        "root",
        "settings",
        "sneak",
        "staff",
        "support",
        "system",
        "team",
        "undefined",
    }
)


def normalize(username: str) -> str:
    return username.strip().removeprefix("@").lower()


def problem_with(username: str) -> str | None:
    """Why `username` (already normalized) can't be used, or None if it's fine."""
    if len(username) < MIN_LENGTH:
        return f"Use at least {MIN_LENGTH} characters."
    if len(username) > MAX_LENGTH:
        return f"Use at most {MAX_LENGTH} characters."
    if not _ALLOWED.match(username):
        return "Use only letters, numbers, underscores and periods."
    if username.startswith(".") or username.endswith("."):
        return "Usernames can't start or end with a period."
    if ".." in username:
        return "Usernames can't have two periods in a row."
    if username.isdigit():
        return "Include at least one letter."
    if username in RESERVED:
        return "That username is reserved."
    return None
