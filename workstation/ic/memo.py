"""Investment Committee Memo export to self-contained HTML and binary ReportLab PDF."""
from __future__ import annotations

import html
import io
from typing import Any

from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import getSampleStyleSheet
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle


def export_ic_memo_html(dossier: dict[str, Any], decisions: list[dict[str, Any]] | None = None) -> str:
    sc = dossier.get("scorecard") or {}
    val = dossier.get("validation_summary") or {}
    metrics = dossier.get("run_metrics") or {}
    prov = dossier.get("provenance_summary") or {}
    blocks = sc.get("hard_blocks") or []
    warns = val.get("warnings") or []

    rows_html = "".join(
        f"<tr><td>{html.escape(k)}</td><td>{v['weight']}</td><td>{v['weighted_points']}</td></tr>"
        for k, v in (sc.get("breakdown") or {}).items()
    )
    warn_html = "".join(
        f"<li><b>[{html.escape(str(w.get('severity')))}] {html.escape(str(w.get('code')))}</b>: {html.escape(str(w.get('message')))}</li>"
        for w in warns
    )
    block_html = "".join(f"<li>{html.escape(str(b))}</li>" for b in blocks) or "<li>None</li>"
    dec_html = "".join(
        f"<tr><td>{html.escape(d['created_at'][:19])}</td><td>{html.escape(d['reviewer_role'])}</td><td>{html.escape(d['verdict'])}</td><td>{html.escape(d['from_stage'])} -> {html.escape(d['to_stage'])}</td><td>{html.escape(d['notes'])}</td></tr>"
        for d in (decisions or [])
    )

    return f"""<!DOCTYPE html>
<html lang="en">
<head><meta charset="utf-8"><title>QuantDesk IC Memo - {html.escape(str(dossier['strategy_id']))}</title>
<style>
body {{ font-family: ui-monospace, SFMono-Regular, Menlo, monospace; background: #0f172a; color: #e2e8f0; margin: 24px; }}
.badge {{ display:inline-block; padding: 4px 8px; border-radius: 4px; background:#f59e0b; color:#111827; font-weight:700; margin-right:6px; }}
.block {{ border:1px solid #ef4444; background:#450a0a; padding:12px; margin:12px 0; }}
table {{ border-collapse: collapse; width:100%; margin:12px 0; }}
th, td {{ border:1px solid #334155; padding:6px 10px; text-align:left; font-size:12px; }}
th {{ background:#1e293b; color:#fbbf24; }}
</style></head>
<body>
<h1>QuantDesk Investment Committee Memo: {html.escape(str(dossier['strategy_id']))} (v{html.escape(str(dossier['strategy_version']))})</h1>
<p><span class="badge">PAPER ONLY - NO LIVE TRADING</span> <span class="badge">STAGE: {html.escape(str(dossier['stage']))}</span> <span class="badge">SCORE: {sc.get('total_score', 0)}/100</span></p>
<h2>Hypothesis & Economic Rationale</h2>
<p><b>Hypothesis:</b> {html.escape(str(dossier.get('hypothesis', '')))}</p>
<p><b>Rationale:</b> {html.escape(str(dossier.get('economic_rationale', '')))}</p>
<p><b>Failure Modes:</b> {html.escape(str(dossier.get('failure_modes', '')))}</p>
<div class="block"><h3>Hard Integrity / Promotion Blocks</h3><ul>{block_html}</ul></div>
<h2>Backtest & Validation Summary</h2>
<p>Total Return: {metrics.get('total_return')} | Max Drawdown: {metrics.get('max_drawdown')} | Trial Count: {val.get('trial_count')} | DSR: {val.get('dsr')} | PBO: {val.get('pbo')}</p>
<p><b>Provenance & Units:</b> Membership={html.escape(str(prov.get('membership_policy') or 'direct'))} (Rev: {html.escape(str(prov.get('membership_revision') or 'n/a'))}, Exploratory={prov.get('exploratory_only')}) | DataRev={html.escape(str(prov.get('data_revision') or 'n/a'))} | Cash={html.escape(str(prov.get('cash_unit') or 'INR crore'))} | Derivatives={html.escape(str(prov.get('derivatives_oi_unit') or 'contracts'))} | CostMode={html.escape(str(prov.get('cost_mode') or 'n/a'))}</p>
<ul>{warn_html}</ul>
<h2>Scorecard Breakdown (Missing Evidence = 0.0)</h2>
<table><thead><tr><th>Criterion</th><th>Weight</th><th>Weighted Points</th></tr></thead><tbody>{rows_html}</tbody></table>
<h2>Decision Audit Log</h2>
<table><thead><tr><th>Timestamp</th><th>Role</th><th>Verdict</th><th>Stage Transition</th><th>Notes</th></tr></thead><tbody>{dec_html or '<tr><td colspan="5">No IC decisions logged yet</td></tr>'}</tbody></table>
<p><small>Artifact Hashes: {html.escape(str(dossier.get('artifact_hashes', {})))}</small></p>
</body></html>"""


def export_ic_memo_pdf(dossier: dict[str, Any], decisions: list[dict[str, Any]] | None = None) -> bytes:
    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=A4, title=f"IC Memo {dossier['strategy_id']}")
    styles = getSampleStyleSheet()
    sc = dossier.get("scorecard") or {}
    val = dossier.get("validation_summary") or {}
    prov = dossier.get("provenance_summary") or {}
    blocks = sc.get("hard_blocks") or []

    story: list[Any] = [
        Paragraph(f"QuantDesk Investment Committee Memo - {dossier['strategy_id']} ({dossier['stage']} | PAPER ONLY)", styles["Title"]),
        Spacer(1, 8),
        Paragraph(f"Dossier ID: {dossier['dossier_id']} | Score: {sc.get('total_score', 0)}/100 | Synthetic: {dossier.get('synthetic')}", styles["Normal"]),
        Spacer(1, 6),
        Paragraph(f"<b>Provenance & Units:</b> Membership={html.escape(str(prov.get('membership_policy') or 'direct'))} (Exploratory={prov.get('exploratory_only')}) | Cash={html.escape(str(prov.get('cash_unit') or 'INR crore'))} | Derivatives={html.escape(str(prov.get('derivatives_oi_unit') or 'contracts'))}", styles["Normal"]),
        Spacer(1, 4),
        Paragraph(f"<b>Hypothesis:</b> {html.escape(str(dossier.get('hypothesis', '')))}", styles["Normal"]),
        Spacer(1, 4),
        Paragraph(f"<b>Economic Rationale:</b> {html.escape(str(dossier.get('economic_rationale', '')))}", styles["Normal"]),
        Spacer(1, 6),
        Paragraph(f"<b>Validation:</b> Trials={val.get('trial_count')} | DSR={val.get('dsr')} | PBO={val.get('pbo')} | Holdout Uses={val.get('holdout_unlock_count')}", styles["Normal"]),
        Paragraph(f"<b>Hard Promotion Blocks:</b> {', '.join(blocks) if blocks else 'None'}", styles["Normal"]),
        Spacer(1, 10),
    ]

    table_data = [["Criterion", "Weight", "Weighted Points"]]
    for k, v in (sc.get("breakdown") or {}).items():
        table_data.append([str(k), str(v["weight"]), str(v["weighted_points"])])
    t = Table(table_data)
    t.setStyle(TableStyle([("GRID", (0, 0), (-1, -1), 0.5, "#64748b"), ("BACKGROUND", (0, 0), (-1, 0), "#e2e8f0")]))
    story.append(t)

    if decisions:
        story.append(Spacer(1, 10))
        story.append(Paragraph("<b>Decision Log:</b>", styles["Heading3"]))
        for d in decisions:
            story.append(Paragraph(f"{d['created_at'][:19]} [{d['reviewer_role']}] {d['verdict']} ({d['from_stage']} -> {d['to_stage']}): {html.escape(str(d['notes']))}", styles["Normal"]))

    doc.build(story)
    return buf.getvalue()
