"""Live Hunch acceptance using disposable local source and the configured model.

This script makes billable model requests. It never connects to Sentry or SCM,
executes proposed verification commands, edits source, or publishes changes.
"""

import argparse
import asyncio
import hashlib
import json
import shutil
import tempfile
from datetime import UTC, datetime
from pathlib import Path

from stoopwatch.capabilities.hunch.agent import AgentRequest, AgentRunner
from stoopwatch.capabilities.hunch.report import render_markdown
from stoopwatch.config import load_settings, resolve_secret
from stoopwatch.models import ModelCatalog
from stoopwatch.skills import SkillsResolver, content_hash


async def main(args):
    settings, base = load_settings(args.config)
    profile = settings.profiles[args.profile]
    facts = await ModelCatalog(settings.catalog_url, settings.catalog_file).resolve(profile)
    settings.work_root.mkdir(parents=True, exist_ok=True)
    root = Path(tempfile.mkdtemp(prefix="live-hunch-", dir=settings.work_root))
    try:
        workspace = root / "workspace"
        workspace.mkdir()
        source = workspace / "calculator.py"
        source.write_text("# Existing application context.\n" * 2000 +
            "\ndef discounted_price(price, percent):\n    return price * (1 - percent)\n")
        (workspace / "README.md").write_text("discounted_price in calculator.py must interpret percent in percentage points.\n")
        skills = []
        if args.with_skill:
            files = {
                "SKILL.md": b"---\nname: price-review\ndescription: Review percentage pricing defects\n---\n"
                            b"Read references/acceptance.md before proposing a price calculation fix.\n",
                "references/acceptance.md": b"The proposed verification must cover 0, 20 and 100 percentage points.\n",
            }
            for name, content in files.items():
                target = workspace / "guidance" / "price-review" / name
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(content)
            (workspace / "skills-lock.json").write_text(json.dumps({"version": 2, "skills": {
                "price-review": {"source": "./guidance", "sourceType": "local",
                                 "computedHash": content_hash(files, 2)}}}))

            async def no_git(*_args, **_kwargs):
                raise AssertionError("A local fixture skill must not need Git transport")

            skills = await SkillsResolver(root / "skill-scratch", no_git).restore(workspace, root / "skills")
            assert len(skills) == 1 and skills[0]["status"] == "ready", skills
            skills[0]["namespace"] = "fixture"
        original = hashlib.sha256(source.read_bytes()).hexdigest()
        model = {**profile.model_dump(exclude={"api_key"}), **facts,
                 "api_key": resolve_secret(profile.api_key, base).get_secret_value()}
        result = await AgentRunner().run(AgentRequest(stage="investigate",
            prompt="Investigate the reported failure: discounted_price(100, 20) returns -1900 instead of 80. "
                "Inspect the source and README, identify the cause with observed evidence citations, "
                "and return a complete structured brief proposing the minimal fix and verification for an external agent. "
                "This is a disposable fixture, so deployment impact is unknown. Do not invent repository identity."
                + (" Use fixture_list_skills, fixture_load_skill and fixture_read_skill_file to read price-review "
                   "and references/acceptance.md. Cite the supporting file using source ID "
                   "skill:fixture/price-review/references/acceptance.md and incorporate its verification guidance."
                   if args.with_skill else ""),
            workspace=workspace, state_dir=root / "state", model=model,
            skills=skills,
            max_iterations=profile.max_iterations, timeout_seconds=profile.timeout_seconds))
        assert hashlib.sha256(source.read_bytes()).hexdigest() == original, "Hunch must not change source"
        assert result.report is not None and result.report.status == "ready"
        assert result.usage["tool_calls"] >= 1 and result.report.evidence
        assert any(item.source == "calculator.py" for item in result.report.evidence)
        assert result.report.proposed_fix and result.report.acceptance_criteria
        if args.with_skill:
            assert "skill:fixture/price-review/SKILL.md" in result.provenance["sources"]
            assert any(item.source == "skill:fixture/price-review/references/acceptance.md"
                       for item in result.report.evidence), "The official skill resource must inform the brief"
        context = {"organization_id": "fixture", "project_id": "fixture", "group_id": "fixture",
            "run_id": "live-acceptance", "command_id": "live-acceptance", "collected_at": datetime.now(UTC).isoformat(),
            "repositories": [], "sources": result.provenance["sources"],
            "warnings": [{"repository_id": "fixture", "reason": "Disposable local source; no Sentry or SCM connection was used."}]}
        markdown = render_markdown(result.report, context)
        output = await asyncio.to_thread(Path(args.output).resolve) if args.output else None
        if output:
            await asyncio.to_thread(output.write_text, markdown)
        print(json.dumps({"status": "passed", "model": profile.model, "source_bytes": source.stat().st_size,
            "source_unchanged": True, "report_status": result.report.status, "usage": result.usage,
            "locked_skill_used": args.with_skill,
            "brief": str(output) if output else None}))
    finally:
        await asyncio.to_thread(shutil.rmtree, root, True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True)
    parser.add_argument("--profile", required=True)
    parser.add_argument("--output", help="Optional Markdown artifact destination")
    parser.add_argument("--with-skill", action="store_true", help="Restore a locked fixture skill and exercise official skill tools")
    asyncio.run(main(parser.parse_args()))
