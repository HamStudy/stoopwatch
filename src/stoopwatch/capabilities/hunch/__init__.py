"""Hunch: evidence-led investigation and a portable Markdown handoff."""

from stoopwatch.domain import CapabilityDefinition

from .contracts import Stage

DEFINITION = CapabilityDefinition(
    name="hunch", initial_stage=Stage.INVESTIGATE,
    transitions={stage: {Stage.INVESTIGATE, Stage.REFINE, Stage.HANDOFF}
                 for stage in Stage},
    invalidates={Stage.INVESTIGATE: {Stage.REFINE, Stage.HANDOFF},
                 Stage.REFINE: {Stage.HANDOFF}},
)
