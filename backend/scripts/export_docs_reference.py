"""Generate the reference artifacts the docs site publishes, from the running app.

  docs/site/reference/openapi.json  — `app.openapi()`, the REST contract (rendered by Swagger
                                       UI on the REST API page; input for the future client SDK)
  docs/site/reference/mcp-tools.md  — every MCP tool with its declared authorization gate and the
                                       first paragraph of its LLM-facing description, grouped the
                                       way the docs count them (read-only / changes state /
                                       live probe)
  docs/site/reference/configuration.md — every setting the backend reads, from `Settings`: its
                                       env var, type, default, constraints and docstring

Needs the backend environment (imports the FastAPI app and the MCP server), so the drift guard
is a CI step in the backend job, not a pre-commit hook:

    python -m backend.scripts.export_docs_reference          # regenerate
    python -m backend.scripts.export_docs_reference --check  # exit 1 if any file is stale
"""

from __future__ import annotations

import asyncio
import json
import re
import sys
import types
import typing
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
OPENAPI_OUT = ROOT / "docs/site/reference/openapi.json"
MCP_OUT = ROOT / "docs/site/reference/mcp-tools.md"
CONFIG_OUT = ROOT / "docs/site/reference/configuration.md"

# (first field of the section, heading), in `Settings` source order.
CONFIG_SECTIONS = [
    ("environment", "Runtime"),
    ("database_url", "Database and broker"),
    ("applicationinsights_connection_string", "Telemetry and metrics"),
    ("openlineage_url", "Lineage"),
    ("poll_staleness_alert_after_s", "Orchestration health"),
    ("deployment_region", "Residency and privacy"),
    ("audit_retention_days", "Audit log and tamper anchor"),
    ("otp_codes_retention_hours", "Retention sweeps"),
    ("stuck_run_threshold_minutes", "Reapers and workers"),
    ("asset_orphan_retention_days", "Assets and coverage"),
    ("secret_orphan_grace_days", "Orphan-secret sweep"),
    ("beat_watchdog_stale_after_s", "Scheduler watchdog"),
    ("azure_tenant_id", "Sign-in: Azure AD"),
    ("oidc_issuer", "Sign-in: generic OIDC"),
    ("auth_dev_bypass", "Sign-in: dev bypass"),
    ("cors_allow_origins", "Public surface"),
    ("rate_limit_enabled", "Rate limiting"),
    ("run_max_scan_bytes", "Run size caps"),
    ("run_admission_budget_bytes", "Worker memory admission"),
    ("uc_sql_pushdown", "Datasource queries"),
    ("batch_preview_max_objects", "Batch-target preview"),
    ("workspace_admin_emails", "Admins and MCP"),
    ("secret_store", "Secret store"),
    ("adf_webhook_secret_name", "Orchestration webhooks"),
    ("teams_webhook_secret_name", "Alerts: Teams and Slack"),
    ("email_smtp_host", "Alerts: email"),
    ("auth_email_smtp_host", "Sign-in: email OTP"),
    ("orchestration_poll_failure_alert_threshold", "Orchestration polling"),
    ("probe_snowflake_account", "Snowflake probe"),
]


def _first_paragraph(text: str) -> str:
    """The opening paragraph, one line, safe inside a Markdown table cell."""
    para = re.split(r"\n\s*\n", text.strip(), maxsplit=1)[0]
    return " ".join(line.strip() for line in para.splitlines()).replace("|", "\\|")


def build_openapi() -> str:
    from backend.app.main import app

    return json.dumps(app.openapi(), indent=2, sort_keys=True) + "\n"


def build_mcp_tools() -> str:
    from backend.app.mcp.server import mcp
    from backend.app.mcp.tool_gates import GATE_AUDIENCE, GATES, classification, unclassified

    registered = asyncio.run(mcp.list_tools())
    # The gate and the classification are declared once, where each tool is registered
    # (`tool_gates.classified_tool`, #1838); this page only reads them.
    if stray := unclassified(registered):
        raise SystemExit(f"tools registered without classified_tool: {stray}")
    tools = {t.name: t for t in registered}
    if unknown_gates := {g for g in GATES.values() if g not in GATE_AUDIENCE}:
        raise SystemExit(f"say who can call gate(s) {sorted(unknown_gates)} in GATE_AUDIENCE")
    kind = {name: classification(t.annotations) for name, t in tools.items()}

    # (count-table label, section heading, tools)
    groups = [
        (
            "Read-only",
            "Read-only",
            sorted(n for n in tools if kind[n] == "read_only"),
        ),
        (
            "Changes state",
            "Changes state",
            sorted(n for n in tools if kind[n] == "changes_state"),
        ),
        (
            "Live probe",
            "Live probe (opens a datasource with a stored credential — gated like a write)",
            sorted(n for n in tools if kind[n] == "live_probe"),
        ),
    ]
    lines = [
        "# MCP tools",
        "",
        "Every tool DataQ's MCP server exposes at `/mcp`, generated from the server itself — the",
        "gate column is the authorization each tool declares (the same table the RBAC test sweeps",
        "run against), and the description is the opening of what an AI assistant is shown.",
        "",
        "| | Count |",
        "|---|---|",
        f"| Tools | {len(tools)} |",
        *(f"| {label} | {len(names)} |" for label, _, names in groups),
        "",
        "No tool creates, edits or re-credentials a connection: every Admin-only capability is a",
        "connection mutation, and a credential must never transit an LLM.",
        "",
    ]
    for _, heading, names in groups:
        lines += [f"## {heading}", "", "| Tool | Who can call it | What it does |", "|---|---|---|"]
        for n in names:
            lines.append(
                f"| `{n}` | {GATE_AUDIENCE[GATES[n]]} | "
                f"{_first_paragraph(tools[n].description or '')} |"
            )
        lines.append("")
    lines += [
        "---",
        "",
        "*Generated by `backend/scripts/export_docs_reference.py` — edit the tool docstrings, not "
        + "this page.*",
        "",
    ]
    return "\n".join(lines)


def _cell(text: str) -> str:
    return " ".join(text.split()).replace("|", "\\|")


def _type(annotation: Any) -> str:
    args = typing.get_args(annotation)
    if typing.get_origin(annotation) is typing.Literal:
        return " \\| ".join(f"`{a}`" for a in args)
    if typing.get_origin(annotation) in (typing.Union, types.UnionType):
        inner = [a for a in args if a is not type(None)]
        return " or ".join(_type(a) for a in inner)
    return {bool: "boolean", int: "integer", float: "number", str: "string"}[annotation]


def _bounds(metadata: list[Any]) -> str:
    symbols = {"ge": "≥", "gt": ">", "le": "≤", "lt": "<"}
    return ", ".join(
        f"{sym} {getattr(m, attr)}"
        for m in metadata
        for attr, sym in symbols.items()
        if getattr(m, attr, None) is not None
    )


def _default(value: Any) -> str:
    if value is None:
        return "*unset*"
    if value == "":
        return "*empty*"
    if isinstance(value, bool):
        return f"`{str(value).lower()}`"
    return f"`{value}`"


def build_configuration() -> str:
    from backend.app.core.config import Settings

    fields = Settings.model_fields
    if missing := [name for name, f in fields.items() if not (f.description or "").strip()]:
        raise SystemExit(f"Settings fields without a docstring: {missing}")
    starts = dict(CONFIG_SECTIONS)
    if unknown := set(starts) - set(fields):
        raise SystemExit(f"CONFIG_SECTIONS names fields Settings lacks: {sorted(unknown)}")
    if next(iter(fields)) not in starts:
        raise SystemExit("CONFIG_SECTIONS must start at the first Settings field")
    lines = [
        "# Configuration",
        "",
        "Every setting the backend reads (api, worker and beat), generated from the code. Set each",
        "as an environment variable, or in the `.env.app` file the backend reads from its working",
        "directory. Names are not case-sensitive. An unknown name in `.env.app` refuses to boot.",
        "",
        "Settings that depend on each other are checked at startup: a half-configured generic",
        "OIDC or email OTP sign-in, secret store, tamper anchor or telemetry sink stops the boot",
        "with a message naming what is missing. Values marked as secrets belong in your platform's",
        "secret manager, never in a file you commit.",
        "",
        f"{len(fields)} settings in {len(CONFIG_SECTIONS)} groups.",
        "",
    ]
    for name, field in fields.items():
        if name in starts:
            lines += [
                *([""] if lines[-1] else []),
                f"## {starts[name]}",
                "",
                "| Variable | Type | Default | What it does |",
                "|---|---|---|---|",
            ]
        kind = _type(field.annotation)
        if bounds := _bounds(field.metadata):
            kind = f"{kind} ({bounds})"
        lines.append(
            f"| `{name.upper()}` | {kind} | {_default(field.default)} | "
            f"{_cell(field.description or '')} |"
        )
    lines += [
        "",
        "---",
        "",
        "*Generated by `backend/scripts/export_docs_reference.py` from the `Settings` docstrings "
        + "in `backend/app/core/config.py` — edit those, not this page.*",
        "",
    ]
    return "\n".join(lines)


def main() -> int:
    check = "--check" in sys.argv
    outputs = {
        OPENAPI_OUT: build_openapi(),
        MCP_OUT: build_mcp_tools(),
        CONFIG_OUT: build_configuration(),
    }
    if check:
        stale = [p for p, text in outputs.items() if not p.exists() or p.read_text() != text]
        for p in stale:
            print(
                f"{p.relative_to(ROOT)} is stale — "
                "run python -m backend.scripts.export_docs_reference",
                file=sys.stderr,
            )
        return 1 if stale else 0
    for p, text in outputs.items():
        p.write_text(text)
        print(f"wrote {p.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
