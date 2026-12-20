"""Synthetic run data projected by the real backend for stock frontend checks."""

import json

from stoopwatch.domain import Actor, Principal
from stoopwatch.native_seer import project_state

RUN_UUID = "ef3ae76a-93e3-4f21-b12c-ec589c699d55"
REPORT = {"status": "ready", "summary": "Synthetic evidence and proposed fix.",
          "diagnosis": "The fixture deliberately supplies no production data.",
          "confidence": "likely", "reproduction_steps": [],
          "proposed_fix": ["Check the failure condition."]}


def payload(stage, status, *, previous=None):
    stages = ["investigate", "refine", "handoff"]
    completed = stage if status == "completed" else previous
    artifacts = {name: {"report": REPORT, "brief": {"content": "synthetic brief"}}
                 for name in stages[:stages.index(completed) + 1]} if completed else {}
    run = {"id": 19, "sentry_run_id": RUN_UUID, "revision": 2,
           "scope": {"organization_id": 41, "project_id": 4, "group_id": 71},
           "owner_user_id": 7, "status": status, "current_stage": stage,
           "completed_stage": completed, "updated_at": "2026-12-19T12:00:00Z",
           "artifacts": artifacts, "commands": []}
    if status == "failed":
        run["commands"] = [{"error": {"kind": "model_refused", "message": "The fixture model refused the request."}}]
    principal = Principal(actor=Actor(type="user", id=7), organization_id=41, project_id=4)
    return project_state(run, principal, can_write=True)


def payloads():
    result = {f"{stage}_{status}": payload(stage, status, previous=previous)
              for stage, previous in (("investigate", None), ("refine", "investigate"), ("handoff", "refine"))
              for status in ("queued", "running", "completed", "failed")}
    result["reinvestigate_running"] = payload("investigate", "running", previous="handoff")
    result["rerefine_running"] = payload("refine", "running", previous="handoff")
    return result


if __name__ == "__main__":
    print(json.dumps(payloads()))
