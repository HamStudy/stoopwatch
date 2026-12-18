"""The two user-directed operations supported by Hunch."""

from enum import StrEnum


class Stage(StrEnum):
    INVESTIGATE = "investigate"
    REFINE = "refine"
