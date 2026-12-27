"""Zero platform CLI: inspect/control privacy, memory, skills, teach mode.

Run with:  python -m zero_app.cli <command> ...
Examples:
  python -m zero_app.cli privacy
  python -m zero_app.cli memory search "invoice"
  python -m zero_app.cli memory forget --all
  python -m zero_app.cli skills route "github issues dikhao"
  python -m zero_app.cli teach list
  python -m zero_app.cli mcp templates
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Optional, Sequence

from .config import CONFIG_DIR, AppConfig


def _print(payload: Any) -> None:
    print(json.dumps(payload, indent=2, ensure_ascii=False, default=str))


def _privacy_center(cfg: AppConfig):
    from .privacy import DataFlowLedger, PrivacyCenter

    return PrivacyCenter(
        local_only=bool(getattr(cfg, "local_only_mode", False)),
        should_redact=bool(cfg.redact_pii_in_ocr),
        capture_allow=list(getattr(cfg, "capture_allowed_apps", []) or []),
        capture_deny=list(cfg.blocked_apps or []) + list(getattr(cfg, "capture_denied_apps", []) or []),
        default_capture=str(getattr(cfg, "capture_consent_mode", "ask")),
        ledger=DataFlowLedger(CONFIG_DIR / "data-flow.jsonl"),
    )


def cmd_privacy(args: argparse.Namespace) -> int:
    cfg = AppConfig.load()
    _print(_privacy_center(cfg).dashboard_model())
    return 0


def cmd_memory(args: argparse.Namespace) -> int:
    from .memory_vault import MemoryVault

    vault = MemoryVault(CONFIG_DIR)
    if args.action == "inspect":
        _print(vault.inspect())
    elif args.action == "list":
        _print({"preferences": vault.list_preferences(), "app_notes": vault.list_app_notes()})
    elif args.action == "search":
        _print(vault.search_tasks(args.query or ""))
    elif args.action == "forget":
        if args.all:
            vault.delete_all()
            _print({"deleted": "all"})
        elif args.query:
            _print({"forgotten": vault.forget_tasks(query=args.query)})
        else:
            print("Use --all or a search query to forget.", file=sys.stderr)
            return 2
    elif args.action == "export":
        print(vault.export_json(args.path))
    return 0


def cmd_skills(args: argparse.Namespace) -> int:
    from .skills import SkillRouter, builtin_skills

    if args.action == "list":
        _print([
            {"id": s.id, "name": s.name, "description": s.description,
             "server": s.required_mcp_server,
             "intents": [i.id for i in s.intents]}
            for s in builtin_skills()
        ])
    elif args.action == "route":
        match = SkillRouter().match(args.query or "")
        _print({"skill": match.skill.id, "intent": match.intent.id,
                "tool": match.tool_name, "confidence": match.confidence,
                "arguments": match.arguments} if match else {"match": None})
    return 0


def cmd_teach(args: argparse.Namespace) -> int:
    from .teach_mode import SkillStore, verify_package

    store = SkillStore(CONFIG_DIR / "skills")
    if args.action == "list":
        _print(store.list_skills())
    elif args.action == "verify":
        _print(verify_package(json.loads(Path(args.path).read_text(encoding="utf-8"))))
    elif args.action == "search":
        _print([{"name": w.name, "steps": len(w.steps)} for w in store.search(args.query or "")])
    return 0


def cmd_mcp(args: argparse.Namespace) -> int:
    from .mcp_client import builtin_server_templates

    _print([
        {"name": t.name, "command": t.command, "args": t.args,
         "env_keys": sorted(t.env.keys()), "enabled": t.enabled}
        for t in builtin_server_templates()
    ])
    return 0


def cmd_audit(args: argparse.Namespace) -> int:
    from .policy import AuditLog

    _print(AuditLog(CONFIG_DIR / "audit.jsonl").tail(args.limit))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="zero", description="Zero Desktop AI platform CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("privacy", help="Privacy dashboard: local-only, redaction, data-flow summary")

    mem = sub.add_parser("memory", help="Inspect/search/forget user-controlled memory")
    mem.add_argument("action", choices=["inspect", "list", "search", "forget", "export"])
    mem.add_argument("query", nargs="?", default="")
    mem.add_argument("--all", action="store_true", help="forget everything")
    mem.add_argument("--path", default=None, help="export destination")

    sk = sub.add_parser("skills", help="Built-in app skills (GitHub/Gmail/Calendar/Notion via MCP)")
    sk.add_argument("action", choices=["list", "route"])
    sk.add_argument("query", nargs="?", default="")

    teach = sub.add_parser("teach", help="Teach Mode semantic skills")
    teach.add_argument("action", choices=["list", "search", "verify"])
    teach.add_argument("query", nargs="?", default="")
    teach.add_argument("--path", default="", help="skill package path for verify")

    sub.add_parser("mcp", help="Built-in MCP server templates (no credentials included)")

    audit = sub.add_parser("audit", help="Tail the secret-scrubbed policy audit timeline")
    audit.add_argument("--limit", type=int, default=20)
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    handlers = {
        "privacy": cmd_privacy, "memory": cmd_memory, "skills": cmd_skills,
        "teach": cmd_teach, "mcp": cmd_mcp, "audit": cmd_audit,
    }
    return handlers[args.command](args)


if __name__ == "__main__":
    raise SystemExit(main())
