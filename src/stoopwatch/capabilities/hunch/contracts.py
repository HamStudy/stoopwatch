"""User-directed investigation operations and deterministic handoff preparation."""

from enum import StrEnum


class Stage(StrEnum):
    INVESTIGATE = "investigate"
    REFINE = "refine"
    HANDOFF = "handoff"
