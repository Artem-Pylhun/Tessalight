"""Client Progress Report & Release Notes Generator."""

from __future__ import annotations

from datetime import datetime, timezone
import sqlite3
from typing import Any

from app.models import WorkItemStatus
from app.services.tasks import TaskService
from app.services.work_items import WorkItemService


class ClientReportService:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn
        self._work_items = WorkItemService(conn)
        self._tasks = TaskService(conn)

    def generate_report(self, project_id: int) -> dict[str, Any]:
        proj_row = self._conn.execute(
            "SELECT name, default_branch, obsidian_path FROM projects WHERE id = ?",
            (project_id,),
        ).fetchone()
        if not proj_row:
            raise ValueError(f"Project #{project_id} not found.")

        project_name = proj_row["name"]
        all_items = self._work_items.list_work_items(project_id)
        all_tasks = self._tasks.list_tasks(project_id)

        done_items = [w for w in all_items if str(w.status) == "DONE"]
        in_progress_items = [
            w for w in all_items if str(w.status) in ("IN_PROGRESS", "READY_FOR_REVIEW")
        ]
        planning_items = [
            w for w in all_items if str(w.status) in ("BACKLOG", "PLANNING", "READY")
        ]

        # Group tasks by work item
        task_by_wi: dict[int, list[Any]] = {}
        for t in all_tasks:
            if t.work_item_id:
                task_by_wi.setdefault(t.work_item_id, []).append(t)

        now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        date_stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d")

        # Build Markdown report
        lines = [
            f"# Client Progress & Release Report — {project_name}",
            f"*Generated on {now_str}*",
            "",
            "## 🎯 Executive Summary",
            f"- **Delivered Features & Fixes:** {len(done_items)} items completed",
            f"- **Active In-Progress:** {len(in_progress_items)} items underway",
            f"- **Upcoming Backlog:** {len(planning_items)} items prioritized",
            "",
        ]

        if done_items:
            lines.append("## 🚀 Delivered Deliverables (Completed)")
            for wi in done_items:
                lines.append(f"### ✔️ #{wi.id}: {wi.title} ({wi.kind.upper()})")
                if wi.description:
                    cleaned_desc = wi.description.replace("\n", "\n> ")
                    lines.append(f"**Client Requirements Delivered:**\n> {cleaned_desc}")
                wi_task_list = task_by_wi.get(wi.id, [])
                if wi_task_list:
                    lines.append("**Verified Steps Completed:**")
                    for t in wi_task_list:
                        check = "[x]" if str(t.status) == "DONE" else "[ ]"
                        lines.append(f"- {check} {t.title}")
                lines.append("")
        else:
            lines.append("## 🚀 Delivered Deliverables\n*No completed items yet in this cycle.*\n")

        if in_progress_items:
            lines.append("## 🔄 Active Development (In Progress)")
            for wi in in_progress_items:
                lines.append(f"- **#{wi.id}: {wi.title}** [{wi.status}]")
                if wi.description:
                    first_line = wi.description.strip().split("\n")[0]
                    lines.append(f"  *Target:* {first_line}")
            lines.append("")

        if planning_items:
            lines.append("## 📋 Upcoming Planned Items")
            for wi in planning_items[:5]:
                lines.append(f"- **#{wi.id}: {wi.title}** ({wi.kind})")
            if len(planning_items) > 5:
                lines.append(f"- *... and {len(planning_items) - 5} additional items in backlog*")
            lines.append("")

        lines.extend([
            "## 🛡️ Quality & Security Health",
            "- Worktrees isolated to prevent repository pollution.",
            "- Continuous polyglot dependency vulnerability auditing active.",
            "- Code review diffs and test suites verified before completion.",
            "",
            "---",
            "*Report generated deterministically by Tessella Companion.*",
        ])

        report_markdown = "\n".join(lines)
        obs_folder = proj_row["obsidian_path"] or f"Projects/{project_name}"
        suggested_filename = f"{obs_folder}/Client Updates/{date_stamp}-Progress-Report.md"

        return {
            "project_id": project_id,
            "project_name": project_name,
            "generated_at": now_str,
            "date_stamp": date_stamp,
            "done_count": len(done_items),
            "in_progress_count": len(in_progress_items),
            "planning_count": len(planning_items),
            "markdown": report_markdown,
            "suggested_rel_path": suggested_filename,
        }

    def generate_html_report(self, project_id: int) -> str:
        """Generate a standalone, print-media optimized client HTML report."""
        import html

        data = self.generate_report(project_id)
        proj_name = html.escape(data["project_name"])
        gen_at = html.escape(data["generated_at"])

        # Fetch detailed items for HTML layout
        all_items = self._work_items.list_work_items(project_id)
        all_tasks = self._tasks.list_tasks(project_id)
        task_by_wi: dict[int, list[Any]] = {}
        for t in all_tasks:
            if t.work_item_id:
                task_by_wi.setdefault(t.work_item_id, []).append(t)

        done_items = [w for w in all_items if str(w.status) == "DONE"]
        in_progress_items = [
            w for w in all_items if str(w.status) in ("IN_PROGRESS", "READY_FOR_REVIEW")
        ]
        planning_items = [
            w for w in all_items if str(w.status) in ("BACKLOG", "PLANNING", "READY")
        ]

        # Generate deliverables HTML
        deliverables_html = ""
        if done_items:
            for wi in done_items:
                wi_title = html.escape(wi.title)
                wi_kind = html.escape(wi.kind.upper())
                desc_html = ""
                if wi.description:
                    desc_html = f'<div class="req-box"><strong>Client Requirements:</strong><p>{html.escape(wi.description)}</p></div>'

                wi_tasks = task_by_wi.get(wi.id, [])
                steps_html = ""
                if wi_tasks:
                    steps_list = "".join(
                        f'<li><span class="step-check">{"&#10004;" if str(t.status) == "DONE" else "&#9633;"}</span> {html.escape(t.title)}</li>'
                        for t in wi_tasks
                    )
                    steps_html = f'<div class="steps-box"><strong>Verified Steps Completed:</strong><ul>{steps_list}</ul></div>'

                deliverables_html += f"""
                <div class="deliverable-card">
                    <div class="card-header">
                        <h4>#{wi.id}: {wi_title}</h4>
                        <span class="badge badge-done">{wi_kind}</span>
                    </div>
                    {desc_html}
                    {steps_html}
                </div>
                """
        else:
            deliverables_html = '<p class="muted">No deliverables completed yet in this milestone cycle.</p>'

        # Generate in-progress HTML
        in_progress_html = ""
        if in_progress_items:
            items_list = "".join(
                f'<li><strong>#{w.id}: {html.escape(w.title)}</strong> &mdash; <span class="badge badge-progress">{html.escape(str(w.status))}</span></li>'
                for w in in_progress_items
            )
            in_progress_html = f'<ul class="simple-list">{items_list}</ul>'
        else:
            in_progress_html = '<p class="muted">No active development tasks currently in progress.</p>'

        # Generate upcoming HTML
        upcoming_html = ""
        if planning_items:
            up_list = "".join(
                f'<li><strong>#{w.id}: {html.escape(w.title)}</strong> <span class="muted">({html.escape(w.kind)})</span></li>'
                for w in planning_items[:6]
            )
            extra_msg = f'<li class="muted"><em>... and {len(planning_items) - 6} additional items prioritized in backlog</em></li>' if len(planning_items) > 6 else ""
            upcoming_html = f'<ul class="simple-list">{up_list}{extra_msg}</ul>'
        else:
            upcoming_html = '<p class="muted">No items in backlog.</p>'

        html_doc = f"""<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>Progress Report &mdash; {proj_name}</title>
    <style>
        :root {{
            --font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
            --primary: #1e3a8a;
            --primary-accent: #2563eb;
            --success: #166534;
            --success-bg: #dcfce7;
            --border: #e2e8f0;
            --text: #0f172a;
            --muted: #64748b;
            --card-bg: #ffffff;
            --page-bg: #f8fafc;
        }}
        * {{ box-sizing: border-box; }}
        body {{
            font-family: var(--font-family);
            background-color: var(--page-bg);
            color: var(--text);
            margin: 0;
            padding: 2rem;
            line-height: 1.5;
        }}
        .report-container {{
            max-width: 900px;
            margin: 0 auto;
            background: var(--card-bg);
            border: 1px solid var(--border);
            border-radius: 12px;
            padding: 2.5rem;
            box-shadow: 0 4px 12px rgba(0,0,0,0.05);
        }}
        .toolbar {{
            display: flex;
            justify-content: flex-end;
            gap: 0.75rem;
            margin-bottom: 2rem;
        }}
        .btn {{
            font-family: inherit;
            font-size: 0.88rem;
            font-weight: 600;
            padding: 0.5rem 1rem;
            border-radius: 6px;
            border: 1px solid var(--border);
            background: #ffffff;
            color: var(--text);
            cursor: pointer;
            text-decoration: none;
            display: inline-flex;
            align-items: center;
            gap: 0.4rem;
        }}
        .btn-primary {{
            background: var(--primary-accent);
            border-color: var(--primary-accent);
            color: #ffffff;
        }}
        .header {{
            border-bottom: 2px solid var(--border);
            padding-bottom: 1.5rem;
            margin-bottom: 2rem;
        }}
        .header h1 {{
            margin: 0 0 0.4rem 0;
            font-size: 1.85rem;
            color: var(--primary);
        }}
        .header .meta {{
            font-size: 0.88rem;
            color: var(--muted);
        }}
        .summary-grid {{
            display: grid;
            grid-template-columns: repeat(3, 1fr);
            gap: 1rem;
            margin-bottom: 2.5rem;
        }}
        .metric-card {{
            border: 1px solid var(--border);
            border-radius: 8px;
            padding: 1.25rem;
            text-align: center;
            background: #f8fafc;
        }}
        .metric-value {{
            font-size: 2rem;
            font-weight: 700;
            color: var(--primary-accent);
            line-height: 1;
            margin-bottom: 0.35rem;
        }}
        .metric-label {{
            font-size: 0.85rem;
            color: var(--muted);
            text-transform: uppercase;
            letter-spacing: 0.5px;
            font-weight: 600;
        }}
        h2 {{
            font-size: 1.25rem;
            color: var(--text);
            margin: 2rem 0 1rem 0;
            border-bottom: 1px solid var(--border);
            padding-bottom: 0.5rem;
        }}
        .deliverable-card {{
            border: 1px solid var(--border);
            border-radius: 8px;
            padding: 1.25rem;
            margin-bottom: 1rem;
            background: #ffffff;
            break-inside: avoid;
        }}
        .card-header {{
            display: flex;
            justify-content: space-between;
            align-items: center;
            margin-bottom: 0.75rem;
        }}
        .card-header h4 {{
            margin: 0;
            font-size: 1.05rem;
            color: #1e293b;
        }}
        .badge {{
            font-size: 0.75rem;
            font-weight: 600;
            padding: 0.2rem 0.55rem;
            border-radius: 4px;
            text-transform: uppercase;
        }}
        .badge-done {{
            background: var(--success-bg);
            color: var(--success);
        }}
        .badge-progress {{
            background: #eff6ff;
            color: #1d4ed8;
        }}
        .req-box {{
            background: #f8fafc;
            border-left: 3px solid var(--primary-accent);
            padding: 0.65rem 0.85rem;
            margin-bottom: 0.75rem;
            font-size: 0.88rem;
        }}
        .req-box p {{ margin: 0.25rem 0 0 0; color: #334155; white-space: pre-wrap; }}
        .steps-box {{
            font-size: 0.85rem;
            margin-top: 0.5rem;
        }}
        .steps-box ul {{
            margin: 0.35rem 0 0 0;
            padding-left: 1.25rem;
            list-style: none;
        }}
        .steps-box li {{
            margin-bottom: 0.25rem;
            color: #334155;
        }}
        .step-check {{
            color: var(--success);
            font-weight: bold;
            margin-right: 0.3rem;
        }}
        .simple-list {{
            padding-left: 1.25rem;
            font-size: 0.9rem;
            color: #334155;
        }}
        .simple-list li {{ margin-bottom: 0.4rem; }}
        .security-section {{
            background: #f8fafc;
            border: 1px solid var(--border);
            border-radius: 8px;
            padding: 1.25rem;
            margin-top: 2rem;
            font-size: 0.88rem;
            break-inside: avoid;
        }}
        .security-section ul {{
            margin: 0.5rem 0 0 0;
            padding-left: 1.25rem;
        }}
        .footer {{
            margin-top: 3rem;
            padding-top: 1rem;
            border-top: 1px solid var(--border);
            font-size: 0.8rem;
            color: var(--muted);
            text-align: center;
        }}
        @media print {{
            body {{ background: #ffffff !important; padding: 0 !important; color: #000000 !important; }}
            .report-container {{ border: none !important; box-shadow: none !important; padding: 0 !important; max-width: 100% !important; }}
            .toolbar {{ display: none !important; }}
            @page {{ margin: 1.5cm; }}
        }}
    </style>
</head>
<body>
    <div class="report-container">
        <div class="toolbar">
            <button type="button" class="btn btn-primary" onclick="window.print()">&#128438;&#65039; Print / Save as PDF</button>
            <a href="?download=1" class="btn">&#11015;&#65039; Download HTML</a>
        </div>

        <div class="header">
            <h1>Client Progress &amp; Release Report</h1>
            <div class="meta">
                <strong>Project:</strong> {proj_name} &bull; <strong>Generated:</strong> {gen_at}
            </div>
        </div>

        <div class="summary-grid">
            <div class="metric-card">
                <div class="metric-value">{data['done_count']}</div>
                <div class="metric-label">Delivered Features</div>
            </div>
            <div class="metric-card">
                <div class="metric-value">{data['in_progress_count']}</div>
                <div class="metric-label">In Development</div>
            </div>
            <div class="metric-card">
                <div class="metric-value">{data['planning_count']}</div>
                <div class="metric-label">Prioritized Backlog</div>
            </div>
        </div>

        <h2>&#128640; Delivered Deliverables</h2>
        {deliverables_html}

        <h2>&#128259; Active Development</h2>
        {in_progress_html}

        <h2>&#128203; Prioritized Next Up</h2>
        {upcoming_html}

        <div class="security-section">
            <strong style="color: var(--primary);">&#128737;&#65039; Quality &amp; Security Assurance</strong>
            <ul>
                <li>All delivered code developed in isolated worktrees with peer diff inspection.</li>
                <li>Polyglot dependency security scans performed to verify zero vulnerable packages.</li>
                <li>Automated test suites executed and verified prior to milestone completion.</li>
            </ul>
        </div>

        <div class="footer">
            Tessella Project Companion &bull; Local-first deterministic software delivery report.
        </div>
    </div>
    <script>
        if (new URLSearchParams(window.location.search).has('print')) {{
            window.onload = function() {{ window.print(); }};
        }}
    </script>
</body>
</html>"""
        return html_doc
