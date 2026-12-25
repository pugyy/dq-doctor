"""Markdown export: contract + column dictionary."""
from __future__ import annotations

from html import escape
from pathlib import Path

from dqdoctor import __version__
from dqdoctor.contract import Contract
from dqdoctor.datasources import redact_url
from dqdoctor.storage import atomic_write


def _cell(value: str) -> str:
    text = escape(" ".join(value.splitlines()), quote=False)
    return text.replace("|", "&#124;").replace("`", "&#96;")


def export_markdown(contract: Contract) -> str:
    lines = [f"# dq-doctor {__version__} contract", ""]
    lines.append(f"- Datasource: `{_cell(redact_url(contract.datasource or '-'))}`")
    lines.append(f"- Generated: {_cell(contract.generated_at or '-')}")
    lines.append("")
    for table, tr in sorted(contract.tables.items()):
        lines.append(f"## {_cell(table)}")
        lines.append("")
        lines.append("| Rule ID | Type | Column | Severity | Params | Enabled |")
        lines.append("|--------|------|--------|----------|--------|---------|")
        for r in tr.rules:
            params = ", ".join(f"{k}={v!r}" for k, v in r.params.items()) or "-"
            lines.append(
                f"| `{_cell(r.id)}` | {r.type} | {_cell(r.column)} | {r.severity} "
                f"| {_cell(params)} | {'yes' if r.enabled else 'no'} |"
            )
        lines.append("")
    return "\n".join(lines) + "\n"


def save(contract: Contract, out: Path) -> Path:
    return atomic_write(out, export_markdown(contract))
