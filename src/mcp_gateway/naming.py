"""Public names and the rewriting of original names in backend text (ADR 004)."""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping

PUBLIC_NAME_MAX = 64
_PUBLIC_NAME = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
# A name boundary: tool names may contain letters, digits, '_' and '-', so a
# match must not touch any of those on either side.
_NAME_CHAR = "A-Za-z0-9_-"


def default_public_name(prefix: str, name: str) -> str:
    """`<prefix>_<name>`, without repeating a prefix the name already carries."""
    if name == prefix or name.startswith(prefix + "_"):
        return name
    return f"{prefix}_{name}"


def validate_public_name(name: str) -> None:
    if not _PUBLIC_NAME.match(name):
        raise ValueError(
            f"public name '{name}' must use only A-Z a-z 0-9 _ - and have 1 to {PUBLIC_NAME_MAX} characters"
        )


def find_collisions(names: Iterable[tuple[str, str]]) -> dict[str, list[str]]:
    """Group `(public_name, owner)` pairs; return the names with more than one owner."""
    owners: dict[str, list[str]] = {}
    for public, owner in names:
        owners.setdefault(public, []).append(owner)
    return {public: who for public, who in owners.items() if len(who) > 1}


def _pattern(names: Iterable[str]) -> re.Pattern[str] | None:
    ordered = sorted(set(names), key=len, reverse=True)
    if not ordered:
        return None
    alternation = "|".join(re.escape(name) for name in ordered)
    return re.compile(rf"(?<![{_NAME_CHAR}])(?:{alternation})(?![{_NAME_CHAR}])")


def rewrite_names(text: str | None, mapping: Mapping[str, str]) -> str | None:
    """Replace whole-word original names with their public names, in one pass."""
    if not text:
        return text
    changed = {original: public for original, public in mapping.items() if original != public}
    pattern = _pattern(changed)
    if pattern is None:
        return text
    return pattern.sub(lambda match: changed[match.group(0)], text)


def surviving_names(text: str | None, mapping: Mapping[str, str]) -> set[str]:
    """Original names that still appear as whole words although they were renamed."""
    if not text:
        return set()
    changed = {original for original, public in mapping.items() if original != public}
    pattern = _pattern(changed)
    if pattern is None:
        return set()
    return set(pattern.findall(text))
