# SPDX-License-Identifier: GPL-3.0-or-later
"""Register native CLI commands and the two board-scoped model tools."""
from __future__ import annotations

import json
import sys

from .delivery.service import Queries


DESCRIPTIONS = {
    "delivery_policy_check": "Observe the explicitly selected board's v2 delivery policy. No grants or effects.",
    "delivery_context": "Observe bounded native phase, artifact and review facts for one selected-board task. No effect clearance.",
}


def schema(name: str) -> dict:
    properties = {"board": {"type": "string", "description": "Literal board slug; required outside a verified worker."}}
    if name == "delivery_context":
        properties["task_id"] = {"type": "string", "description": "Literal task identifier; defaults only to verified worker's own task."}
    return {"name": name, "description": DESCRIPTIONS[name],
            "parameters": {"type": "object", "properties": properties, "additionalProperties": False}}


def setup_cli(parser) -> None:
    commands = parser.add_subparsers(dest="delivery_operation", required=True)
    commands.add_parser("policy-validate", help="Validate the entire shared v2 policy (operators only)")
    sync = commands.add_parser("policy-sync", allow_abbrev=False,
                               help="Preview missing board policies (operators only)")
    sync.add_argument("--apply", action="store_true", help="Add missing entries to the existing policy")
    for operation in ("policy-check", "context"):
        command = commands.add_parser(operation)
        command.add_argument("--board")
        if operation == "context":
            command.add_argument("--task-id")


def explicit_profile_override() -> bool:
    # Hermes consumes --profile before plugin parsing. Stock v0.22.2 does not
    # alias its `python -m` entry in sys.modules under the importable name.
    main = sys.modules.get("__main__")
    if getattr(getattr(main, "__spec__", None), "name", None) != "hermes_cli.main":
        main = sys.modules.get("hermes_cli.main")
    return main is not None and main.explicit_cli_profile() is not None


def register(ctx) -> None:
    queries = Queries(ctx)
    for name in DESCRIPTIONS:
        ctx.register_tool(name=name, toolset="kanban_delivery", schema=schema(name), handler=queries.tool(name))

    def cli(args) -> None:
        if args.delivery_operation == "policy-validate":
            result = queries.validate_policy(profile_override=explicit_profile_override())
        elif args.delivery_operation == "policy-sync":
            result = queries.sync_policy(profile_override=explicit_profile_override(), apply=args.apply)
        else:
            name = "delivery_policy_check" if args.delivery_operation == "policy-check" else "delivery_context"
            params = {"board": args.board} if args.board is not None else {}
            if name == "delivery_context" and args.task_id is not None:
                params["task_id"] = args.task_id
            result = queries.query(name, params)
        print(json.dumps(result, sort_keys=True, ensure_ascii=False))
        if not result["ok"]:
            raise SystemExit(1)

    ctx.register_cli_command(name="delivery", help="Native delivery observations and operator policy commands",
                             setup_fn=setup_cli, handler_fn=cli)
