"""Read-only local viewer for a check report. No database connections."""
from __future__ import annotations

import json
from pathlib import Path

from dqdoctor.models import CheckOutcome
from dqdoctor.outputs import render_html
from dqdoctor.storage import read_text


def _load(report: Path) -> tuple[CheckOutcome, str]:
    text = read_text(report)
    try:
        data = json.loads(text)
        if not isinstance(data, dict) or data.get("schema_version") != "1.0":
            raise ValueError
        if not isinstance(data.get("tables"), list):
            raise ValueError
        return CheckOutcome.model_validate(data), text
    except ValueError:
        raise ValueError("Expected a dq-doctor check --json report.") from None


def create_app(report: Path):
    try:
        from flask import Flask, Response
    except ImportError as exc:
        raise ImportError(
            "Flask is required for the dashboard. "
            "Install with: pip install 'dq-doctor[dashboard]'"
        ) from exc

    report_path = Path(report).resolve()
    if not report_path.is_file():
        raise FileNotFoundError(f"Report not found: {report_path}")
    _load(report_path)
    app = Flask(__name__, static_folder=None)

    @app.after_request
    def private(response):
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    @app.get("/")
    @app.get("/report.json")
    def show():
        from flask import request

        try:
            outcome, text = _load(report_path)
        except (OSError, ValueError):
            return Response("Report unavailable", status=503, mimetype="text/plain")
        if request.path == "/report.json":
            return Response(text, mimetype="application/json")
        return render_html(outcome, redacted=True)

    return app


def run_dashboard(report: Path, host: str = "127.0.0.1", port: int = 8501) -> None:
    app = create_app(report)
    print(f"dq-doctor dashboard serving {report} at http://{host}:{port}")
    app.run(host=host, port=port, debug=False)
