"""Hunch: evidence-led investigation and a portable Markdown handoff."""

from stoopwatch.domain import CapabilityDefinition

from .contracts import Stage

DEFINITION = CapabilityDefinition(
    name="hunch", initial_stage=Stage.INVESTIGATE,
    transitions={Stage.INVESTIGATE: {Stage.REFINE}, Stage.REFINE: {Stage.REFINE}},
)
