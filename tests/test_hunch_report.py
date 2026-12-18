"""Public report validation and complete deterministic exports."""

import pytest
from pydantic import ValidationError
from test_agent import report

from stoopwatch.capabilities.hunch.report import InvestigationReport, render_markdown


@pytest.mark.parametrize("change", [
    {"diagnosis_evidence_ids": ["E2"]},
    {"evidence": []},
    {"evidence": [{"id": "E1", "source": "source.py", "observation": "Observed"}] * 2},
    {"status": "needs_context", "unknowns": []},
    {"confidence": "confirmed", "diagnosis_evidence_ids": []},
    {"summary": " "},
    {"thinking": "This field is not part of the public contract"},
])
def test_report_rejects_missing_support_and_undefined_fields(change):
    with pytest.raises(ValidationError):
        InvestigationReport.model_validate({**report(source="1/source.py"), **change})


def test_markdown_is_complete_and_uses_runtime_provenance_and_safe_command_fences():
    model = InvestigationReport.model_validate({**report(source="1/source.py"),
        "verification_commands": ["printf '```'"], "title": "Broken <script>"})
    context = {"organization_id": 1, "project_id": 2, "group_id": 3, "run_id": 4,
        "command_id": "command", "collected_at": "2026-12-18T00:00:00+00:00",
        "issue_url": "https://sentry.example/organizations/team/issues/3/",
        "repositories": [{"repository_id": 9, "provider": "gitlab", "full_name": "team/project",
            "url": "https://gitlab.example/team/project.git", "commit": "a" * 40, "branch": "main",
            "workspace_path": "1", "submodules": {"dependency": "b" * 40},
            "verification_commands": ["python -m pytest"]}],
        "sources": {"1/source.py": {"sha256": "c" * 64}},
        "skills": [{"name": "investigation", "status": "error", "message": "Locked source is unavailable"}],
        "warnings": [{"repository_id": 10, "reason": "Repository access is no longer available"}]}
    markdown = render_markdown(model, context)
    for expected in ["Problem and impact", "Observed behavior", "Expected behavior", "Evidence",
        "Diagnosis", "Alternative explanations", "Proposed fix", "Affected paths", "Reproduction guidance",
        "Verification plan", "Acceptance criteria", "Open questions", "Project skills", "Collection warnings",
        "a" * 40, "b" * 40, "c" * 64, "team/project", "1/source.py", "python -m pytest",
        "Locked source is unavailable", "Repository access is no longer available",
        "````sh\nprintf '```'\n````", "No source changes, tests, branches, or merge requests were made"]:
        assert expected in markdown
    assert "# Broken \\<script\\>" in markdown
    assert markdown.endswith("\n")


def test_needs_context_brief_remains_useful_without_source_or_permalink():
    model = InvestigationReport.model_validate(report())
    markdown = render_markdown(model, {"organization_id": 1, "project_id": 2, "group_id": 3,
        "run_id": 4, "command_id": "command", "collected_at": "now"})
    assert "needs\\_context" in markdown
    assert "No repository source was available" in markdown
    assert "No source evidence was available" in markdown
    assert "Unavailable; use the issue IDs below" in markdown
