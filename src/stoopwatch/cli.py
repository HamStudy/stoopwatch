"""Deployment and operator commands. Argument mistakes are ordinary usage errors."""

import argparse
import asyncio
import json
import math
from pathlib import Path

from pydantic import ValidationError

from .activity import Activity
from .config import load_settings, resolve_secret
from .configuration import SettingsCipher
from .domain import Actor, Principal, Scope, StoopwatchError
from .models import ModelCatalog
from .probing import PROBE_MAX_ITERATIONS, PROBE_TIMEOUT_SECONDS, probe_model_profile
from .providers import resolve_profile_credentials
from .server import Services, create_app


def positive_float(value: str) -> float:
    try:
        parsed = float(value)
        if not math.isfinite(parsed) or parsed <= 0:
            raise ValueError
        return parsed
    except ValueError:
        raise argparse.ArgumentTypeError("Enter a finite positive number") from None


def positive_int(value: str) -> int:
    try:
        parsed = int(value)
        if parsed <= 0:
            raise ValueError
        return parsed
    except ValueError:
        raise argparse.ArgumentTypeError("Enter a positive integer") from None


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser(prog="stoopwatch", description="Stoopwatch service and operator tools")
    result.add_argument("--config", help="Configuration JSON file (or use STOOPWATCH_CONFIG_JSON)")
    commands = result.add_subparsers(dest="operation", required=True)
    commands.add_parser("serve", help="Run the HTTP service and PostgreSQL workers")
    commands.add_parser("check-config", help="Validate configuration, credentials and model metadata")
    probe = commands.add_parser("probe-model", help="Perform a live tool-calling probe against a configured model")
    probe.add_argument("--profile", required=True)
    probe.add_argument("--timeout-seconds", type=positive_float,
        help=f"Diagnostic deadline; defaults to the profile timeout or {PROBE_TIMEOUT_SECONDS} seconds")
    probe.add_argument("--max-iterations", type=positive_int,
        help=f"Diagnostic model-request limit; defaults to the profile limit or {PROBE_MAX_ITERATIONS}")
    for name in ("inspect", "export"):
        command = commands.add_parser(name, help="Inspect a run" if name == "inspect" else "Export its latest completed Markdown brief")
        command.add_argument("--organization", type=int, required=True)
        command.add_argument("--project", type=int, required=True)
        command.add_argument("--group", type=int, required=True)
        command.add_argument("--run", type=int, required=True)
        command.add_argument("--user", type=int, required=True, help="Sentry user ID; current permissions are rechecked")
        if name == "export":
            command.add_argument("--output", type=Path, help="Write Markdown to this file instead of stdout")
    return result


async def probe_model(settings, base, profile_name: str, *, timeout_seconds: float | None = None,
                      max_iterations: int | None = None) -> dict:
    if profile_name not in settings.profiles:
        raise StoopwatchError("configuration", "Unknown deployment model profile; probe-model uses deployment configuration")
    profile = settings.profiles[profile_name]
    facts = await ModelCatalog(settings.catalog_url, settings.catalog_file).resolve(profile)
    timeout = timeout_seconds if timeout_seconds is not None else profile.timeout_seconds or PROBE_TIMEOUT_SECONDS
    iterations = max_iterations if max_iterations is not None else profile.max_iterations or PROBE_MAX_ITERATIONS
    result = await probe_model_profile(profile, resolve_profile_credentials(profile, base), facts, settings.work_root,
                                       timeout_seconds=timeout, max_iterations=iterations)
    return {**result, "profile": profile_name, "model": facts,
            "diagnostic_limits": {"timeout_seconds": timeout, "max_iterations": iterations}}


async def operator(args, settings, base):
    if args.operation == "probe-model":
        return await probe_model(settings, base, args.profile, timeout_seconds=args.timeout_seconds,
                                 max_iterations=args.max_iterations)
    if args.operation == "check-config":
        # Resolve every selected dependency without printing its value.
        resolve_secret(settings.database, base)
        SettingsCipher(settings, base)
        for reference in [*settings.sentry.signing_secrets, settings.sentry.rpc_secret, settings.sentry.scm_rpc_secret,
                          settings.sentry.git_private_key]:
            resolve_secret(reference, base)
        if settings.error_dsn:
            resolve_secret(settings.error_dsn, base)
        for server in settings.mcp_servers:
            for reference in [*server.secrets.values(), *server.headers.values()]:
                resolve_secret(reference, base)
        catalog = ModelCatalog(settings.catalog_url, settings.catalog_file)
        facts = {}
        for name, profile in settings.profiles.items():
            resolve_profile_credentials(profile, base)
            facts[name] = await catalog.resolve(profile)
        return {"status": "valid", "profiles": facts}
    scope = Scope(organization_id=args.organization, project_id=args.project, group_id=args.group)
    service = Services(settings, base)
    try:
        await service.store.open()
        principal = Principal(actor=Actor(type="user", id=args.user),
                              organization_id=scope.organization_id, project_id=scope.project_id)
        run = await service.read_run(scope, principal, args.run)
        return service.workflow.export(run) if args.operation == "export" else {"run": run}
    finally:
        await service.store.close()
        await service.client.aclose()
        service.activity.close()


def main(argv=None) -> int:
    args = parser().parse_args(argv)
    activity = Activity()
    try:
        settings, base = load_settings(args.config)
        if args.operation == "serve":
            import uvicorn
            uvicorn.run(create_app(settings, base), host=settings.host, port=settings.port,
                        access_log=False, log_config=None)
        else:
            result = asyncio.run(operator(args, settings, base))
            if args.operation == "export":
                content = result["content"]
                if args.output:
                    # Never silently overwrite an existing handoff or other file.
                    with args.output.open("x", encoding="utf-8") as destination:
                        destination.write(content)
                else:
                    print(content, end="" if content.endswith("\n") else "\n")
            else:
                print(json.dumps(result, separators=(",", ":"), default=str))
        return 0
    except (ValidationError, OSError):
        activity.emit("configuration_failed", "error", reason="Configuration or required local resources are invalid")
        return 2
    except StoopwatchError as error:
        activity.failure("operator_command_failed", error)
        return 1
    except KeyboardInterrupt:
        return 130
    except Exception as error:
        activity.failure("operator_command_failed", error)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
