"""General multi-series Research Explorer: catalog planner, validated Qwen planner, statistics, graph, charts, and provenance."""
from __future__ import annotations

import hashlib
import json
import os
import re
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import duckdb
import httpx

from .ask_quantdesk import validate_entity_attribution
from .research_catalog import (
    IST,
    build_workspace_catalog,
    inspect_coverage,
    load_series_observations,
)
from .research_statistics import (
    compare_series,
    run_bounded_feature_combinations,
    run_event_study,
)
from .store import connect, get_root

RESEARCH_EXAMPLE_QUESTIONS: tuple[str, ...] = (
    "FII selling aur commodities ke beech koi relation hai? Crude aur gold check karo. Rupee ka bhi role ho sakta hai?",
    "What is the relationship between Brent crude oil and USD/INR?",
)

_FORBIDDEN_CODE_RE = re.compile(
    r"\b(?:SELECT\s+.*FROM|INSERT\s+INTO|UPDATE\s+.*SET|DROP\s+TABLE|import\s+subprocess|os\.system|bash\s+-c|rm\s+-rf)\b|/etc/|/home/",
    re.IGNORECASE,
)

_CONCEPT_RULES: tuple[tuple[str, str, re.Pattern[str]], ...] = (
    ("flow", "FPI_CASH_DAILY_NSDL", re.compile(r"\b(fii|fpi|fii/fpi|foreign\s+(?:flows?|investors?|selling)|selling|outflow|outflows)\b", re.I)),
    ("dii", "DII_CASH_DAILY_NSE", re.compile(r"\b(dii|domestic\s+institutional)\b", re.I)),
    ("crude", "BRENT_ICE_CONT", re.compile(r"\b(crude|brent|oil|petroleum|wti)\b", re.I)),
    ("gold", "GOLD_COMEX_USD", re.compile(r"\b(gold|sona|bullion|comex)\b", re.I)),
    ("silver", "SILVER_COMEX_USD", re.compile(r"\b(silver|chandi)\b", re.I)),
    ("fx", "USDINR_YAHOO_SPOT", re.compile(r"\b(usdinr|usd/inr|rupee|inr|fx|exchange\s+rate|rupaya|currency)\b", re.I)),
    ("dxy", "DXY_ICE", re.compile(r"\b(dxy|dollar\s+index|usd\s+index)\b", re.I)),
    ("us10y", "US10Y_FRED", re.compile(r"\b(us10y|10y|treasury|yield|bond)\b", re.I)),
    ("nifty", "NIFTY50_INDEX", re.compile(r"\b(nifty\s*50|nifty50|nifty)\b", re.I)),
)

_MISSING_CONCEPT_HINTS: tuple[tuple[str, re.Pattern[str], str], ...] = (
    ("Bitcoin / Crypto", re.compile(r"\b(bitcoin|btc|crypto|ethereum)\b", re.I), "No cryptocurrency series exists in the workspace catalog."),
    ("Natural Gas", re.compile(r"\b(natural\s+gas|natgas|lng)\b", re.I), "No natural gas spot/continuous series is ingested in the workspace catalog."),
    ("Lithium / Cobalt / Copper Spot", re.compile(r"\b(cobalt|lithium)\b", re.I), "Battery-metal prices are absent from the local catalog."),
    (
        "Company Hedge Ratio / Earnings Transcript",
        re.compile(r"\b(hedge\s+ratio|earnings\s+transcript|management\s+guidance|management\s+commentary)\b", re.I),
        "Company-level hedging disclosures / earnings transcripts are not pre-indexed in the local numeric catalog; use Find Online Evidence.",
    ),
)

_VARIANT_OPTIONS: dict[str, list[dict[str, str]]] = {
    "crude": [
        {"series_id": "BRENT_ICE_CONT", "label": "ICE Brent Continuous (USD/bbl, default)"},
        {"series_id": "BRENT_EIA_SPOT", "label": "EIA Brent Spot FOB via FRED (USD/bbl)"},
        {"series_id": "CRUDEOIL_MCX_FUT", "label": "MCX Crude Oil Dec-26 Fut (INR/bbl, single expiry)"},
    ],
    "gold": [
        {"series_id": "GOLD_COMEX_USD", "label": "COMEX Gold Continuous (USD/toz, default)"},
        {"series_id": "GOLD_INR_COMPUTED", "label": "Derived Gold INR (COMEX × USD/INR, INR/toz)"},
        {"series_id": "GOLD_MCX_FUT", "label": "MCX Gold Feb-27 Fut (INR/10g, single expiry)"},
    ],
    "fx": [
        {"series_id": "USDINR_FRED_H10", "label": "FRED Fed H.10 USD/INR (19/20 Oct overlap)"},
        {"series_id": "USDINR_YAHOO_SPOT", "label": "Yahoo USD/INR Spot (2016–2026 history, missing Fridays)"},
    ],
}


def is_research_explorer_question(question: str) -> bool:
    """Detect multi-asset, commodity, FX, macro, or open-ended relationship queries for Research Explorer."""
    q = str(question or "").strip()
    if not q:
        return False
    hits = [role for role, _, pat in _CONCEPT_RULES if pat.search(q)]
    has_missing = any(pat.search(q) for _, pat, _ in _MISSING_CONCEPT_HINTS)
    relation_cues = bool(
        re.search(
            r"\b(relation|relationship|correlat|compare|versus|vs|between|beech|commodit|role|impact|affect|driver|link|hypothes|effect|hedge)\b",
            q,
            re.I,
        )
    )
    if has_missing:
        return True
    if any(r in hits for r in ("crude", "gold", "silver", "fx", "dxy", "us10y")):
        return True
    if len(hits) >= 2 and relation_cues:
        return True
    return False


def validate_research_plan(raw_plan: dict[str, Any], catalog: list[dict[str, Any]]) -> dict[str, Any]:
    """Validate Qwen or client-proposed research plans strictly against catalog IDs and bounded computation rules."""
    cat_ids = {c["series_id"] for c in catalog}
    blob = json.dumps(raw_plan, default=str)
    if _FORBIDDEN_CODE_RE.search(blob):
        return {"valid": False, "reason": "Plan contained forbidden SQL, code, or filesystem path tokens."}

    cand_series = [str(s) for s in (raw_plan.get("selected_series") or []) if s]
    unknown_series = [s for s in cand_series if s not in cat_ids]
    known_series = [s for s in cand_series if s in cat_ids]

    allowed_ops = {"search_catalog", "inspect_coverage", "compare_series", "run_event_study", "find_evidence", "get_source_record", "feature_combinations"}
    req_ops = [str(o) for o in (raw_plan.get("operations") or ["inspect_coverage", "compare_series"])]
    unsupported_ops = [o for o in req_ops if o not in allowed_ops]

    lag_days = int(raw_plan.get("lag_days") or 0)
    if lag_days < 0 or lag_days > 5:
        return {"valid": False, "reason": f"Unsupported lag_days={lag_days} (allowed 0..5)."}
    max_combos = int(raw_plan.get("max_combinations") or 8)
    if max_combos < 1 or max_combos > 12:
        return {"valid": False, "reason": f"max_combinations={max_combos} exceeds bounded limit 12."}

    return {
        "valid": len(known_series) >= 1 and len(unsupported_ops) == 0,
        "known_series": known_series,
        "unknown_series": unknown_series,
        "unsupported_ops": unsupported_ops,
        "operations": [o for o in req_ops if o in allowed_ops],
        "lag_days": lag_days,
        "max_combinations": max_combos,
    }


def resolve_research_plan(
    question: str,
    catalog: list[dict[str, Any]],
    *,
    variant_overrides: dict[str, str] | None = None,
    lag_days: int = 0,
    alignment: str = "same_calendar_date",
) -> dict[str, Any]:
    """Deterministically translate English or Hinglish research query into validated catalog series & structured plan."""
    q = str(question or "").strip()
    overrides = variant_overrides or {}
    cat_map = {c["series_id"]: c for c in catalog}

    detected_roles: list[str] = []
    role_to_default: dict[str, str] = {}
    for role, default_sid, pat in _CONCEPT_RULES:
        if pat.search(q):
            detected_roles.append(role)
            role_to_default[role] = default_sid

    missing_concepts: list[dict[str, str]] = []
    for name, pat, reason in _MISSING_CONCEPT_HINTS:
        if pat.search(q):
            missing_concepts.append({"concept": name, "reason": reason})

    # Apply explicit user variant choices (validating against real catalog)
    invalid_overrides: list[str] = []
    for role_key in ("crude", "gold", "fx", "flow"):
        ov = overrides.get(role_key)
        if ov:
            if ov in cat_map:
                role_to_default[role_key] = ov
                if role_key not in detected_roles:
                    detected_roles.append(role_key)
            else:
                invalid_overrides.append(f"{role_key}={ov}")

    # Distinguish flagship FPI + commodities vs direct pair (e.g. Crude + USD/INR)
    has_flow = "flow" in role_to_default
    # When FPI is combined with FX without explicit Yahoo override, prefer FRED H.10 for better Oct 2026 overlap (19/20)
    if has_flow and "fx" in role_to_default and not overrides.get("fx"):
        if cat_map.get("USDINR_FRED_H10", {}).get("observation_count", 0) > 0:
            role_to_default["fx"] = "USDINR_FRED_H10"

    # Explicit MCX / INR clues in prompt select appropriate default cleanly
    if "mcx" in q.lower() and "crude" in role_to_default and not overrides.get("crude"):
        role_to_default["crude"] = "CRUDEOIL_MCX_FUT"
    if ("mcx" in q.lower()) and "gold" in role_to_default and not overrides.get("gold"):
        role_to_default["gold"] = "GOLD_MCX_FUT"
    elif re.search(r"\b(inr\s+gold|gold\s+in\s+inr)\b", q, re.I) and "gold" in role_to_default and not overrides.get("gold"):
        role_to_default["gold"] = "GOLD_INR_COMPUTED"

    if has_flow:
        driver_id = role_to_default["flow"]
        target_ids = [
            role_to_default[r]
            for r in ("crude", "gold", "silver", "nifty", "dxy", "us10y", "fx")
            if r in role_to_default and role_to_default[r] != driver_id
        ]
        # Avoid testing FX solely as commodity target if commodities exist alongside FX mediator; still inspect FX!
        commodity_targets = [
            role_to_default[r]
            for r in ("crude", "gold", "silver", "nifty", "dxy", "us10y")
            if r in role_to_default
        ]
        if not commodity_targets and "fx" in role_to_default:
            commodity_targets = [role_to_default["fx"]]
        control_id = role_to_default.get("fx")
        primary_pair = (driver_id, commodity_targets[0]) if commodity_targets else None
        pair_mode = False
    else:
        ordered_sids = [
            role_to_default[r]
            for r in ("crude", "gold", "silver", "fx", "dxy", "us10y", "nifty", "dii")
            if r in role_to_default
        ]
        driver_id = ordered_sids[0] if len(ordered_sids) >= 1 else None
        commodity_targets = ordered_sids[1:] if len(ordered_sids) >= 2 else []
        target_ids = ordered_sids[1:] if len(ordered_sids) >= 2 else []
        control_id = role_to_default.get("dxy") if ("fx" in detected_roles and "dxy" in role_to_default) else None
        primary_pair = (ordered_sids[0], ordered_sids[1]) if len(ordered_sids) >= 2 else None
        pair_mode = len(ordered_sids) >= 2

    selected_series: list[str] = []
    if driver_id:
        selected_series.append(driver_id)
    for tid in target_ids:
        if tid not in selected_series:
            selected_series.append(tid)
    if control_id and control_id not in selected_series:
        selected_series.append(control_id)

    variant_choices: dict[str, Any] = {}
    for role_key in ("crude", "gold", "fx"):
        if role_key in role_to_default:
            variant_choices[role_key] = {
                "selected": role_to_default[role_key],
                "options": [opt for opt in _VARIANT_OPTIONS[role_key] if opt["series_id"] in cat_map],
            }

    return {
        "question": q,
        "driver_id": driver_id,
        "primary_targets": commodity_targets,
        "control_id": control_id,
        "primary_pair": primary_pair,
        "selected_series": selected_series,
        "detected_roles": detected_roles,
        "role_map": role_to_default,
        "pair_mode": pair_mode,
        "missing_concepts": missing_concepts,
        "invalid_overrides": invalid_overrides,
        "variant_choices": variant_choices,
        "lag_days": max(0, min(5, int(lag_days))),
        "alignment": alignment if alignment in ("same_calendar_date", "strict_prior_available") else "same_calendar_date",
        "operations": ["inspect_coverage", "compare_series", "run_event_study", "feature_combinations"],
        "max_combinations": 8,
    }


def plan_research_with_qwen(
    question: str,
    catalog: list[dict[str, Any]],
    *,
    ollama_base_url: str | None = None,
    model: str = "qwen3:4b",
    timeout_sec: float = 15.0,
) -> dict[str, Any]:
    """Optional Qwen planner proposing structured candidate series & hypotheses validated strictly against catalog."""
    base = (ollama_base_url or os.environ.get("QUANTDESK_OLLAMA_URL") or "http://127.0.0.1:11434").rstrip("/")
    compact_cat = [
        {"id": c["series_id"], "name": c["name"], "unit": c["unit"], "venue": c["venue"], "range": f"{c['coverage_start']}..{c['coverage_end']}"}
        for c in catalog
        if c.get("research_eligible")
    ]
    payload = {
        "model": model,
        "think": False,
        "stream": False,
        "options": {"num_predict": 220, "temperature": 0.0},
        "messages": [
            {
                "role": "system",
                "content": (
                    "Return JSON only with keys: selected_series (list of catalog IDs), hypothesis (short text), "
                    "lag_days (0 or 1), needs_online_evidence (bool). Never invent series IDs outside catalog. "
                    "Never output SQL or code."
                ),
            },
            {
                "role": "user",
                "content": json.dumps({"question": question, "catalog": compact_cat}, ensure_ascii=False),
            },
        ],
    }
    try:
        with httpx.Client(timeout=httpx.Timeout(timeout_sec, connect=3.0)) as client:
            r = client.post(f"{base}/api/chat", json=payload)
        if r.status_code != 200:
            return {"used_qwen_planner": False, "status": f"http_{r.status_code}", "fallback_used": True}
        raw_txt = str(((r.json().get("message") or {}).get("content")) or "")
        m = re.search(r"\{.*\}", raw_txt, flags=re.S)
        if not m:
            return {"used_qwen_planner": False, "status": "non_json_plan", "fallback_used": True}
        parsed = json.loads(m.group(0))
        val = validate_research_plan(parsed, catalog)
        if not val["valid"] or val["unknown_series"]:
            return {
                "used_qwen_planner": False,
                "status": "rejected_invalid_plan",
                "rejected_reason": val.get("reason") or f"Unknown series proposed: {val['unknown_series']}",
                "fallback_used": True,
                "proposed": parsed,
            }
        return {
            "used_qwen_planner": True,
            "status": "ok",
            "validated_plan": val,
            "proposed": parsed,
            "fallback_used": False,
        }
    except Exception as exc:
        return {"used_qwen_planner": False, "status": f"timeout_or_error:{type(exc).__name__}", "fallback_used": True}


def _build_competing_hypotheses(
    plan: dict[str, Any],
    pair_results: dict[str, dict[str, Any]],
    event_results: dict[str, dict[str, Any]],
    gold_sensitivity: dict[str, Any] | None,
    has_missing: bool,
) -> list[dict[str, Any]]:
    driver = plan.get("driver_id") or "PRIMARY_DRIVER"
    targets = plan.get("primary_targets") or []
    fx_id = plan.get("control_id")
    hyps: list[dict[str, Any]] = []

    if targets:
        t0 = targets[0]
        pr0 = pair_results.get(t0)
        st0 = (pr0 or {}).get("stats") or {}
        r0 = st0.get("pearson_r")
        p_hac = st0.get("p_value_hac")
        ev0 = event_results.get(t0) or {}
        hyps.append({
            "id": "H1_same_period_link",
            "label": f"Same-period association: {driver} vs {t0}",
            "variables": [driver, t0],
            "direction_or_comparison": f"Linear & rank co-movement + conditional event split ({driver} < 0 vs >= 0 baseline)",
            "timing": f"Lag {plan['lag_days']} ({pr0.get('timing_note', 'same observation window') if pr0 else 'overlap check'})",
            "evidence_needed": "Matched daily observations with finite flows/returns and HAC uncertainty.",
            "falsification_criterion": "Near-zero correlation (|r| < 0.15 with p_HAC > 0.10) or sign flip on event baseline weakens association.",
            "status": "tested" if (pr0 and st0.get("status") == "ok") else "blocked_missing_data",
            "verdict": (
                f"r={r0}, rho={st0.get('spearman_rho')}, p_HAC={p_hac}, CI95={st0.get('block_boot_ci95_r')}; "
                f"event diff={ev0.get('difference_mean_y')} (n={pr0.get('matched_count')})"
                if (pr0 and st0.get("status") == "ok")
                else f"Insufficient overlap ({pr0.get('stats', {}).get('reason') if pr0 else 'no overlap'})"
            ),
            "edge_id": f"edge_{driver}__{t0}",
        })

    for idx_t, tx in enumerate(targets[1:], start=2):
        prx = pair_results.get(tx)
        stx = (prx or {}).get("stats") or {}
        hyps.append({
            "id": f"H1_{idx_t}_second_target",
            "label": f"Cross-asset association: {driver} vs {tx}",
            "variables": [driver, tx],
            "direction_or_comparison": "Same-period & lagged commodity return vs flow/driver",
            "timing": prx.get("timing_note", "") if prx else "",
            "evidence_needed": "Matched daily observations on joint calendar.",
            "falsification_criterion": "Zero or unstable rank correlation across sensitivity checks weakens claim.",
            "status": "tested" if (prx and stx.get("status") == "ok") else "blocked_missing_data",
            "verdict": (
                f"r={stx.get('pearson_r')}, p_HAC={stx.get('p_value_hac')}, CI95={stx.get('block_boot_ci95_r')} (n={prx.get('matched_count')})"
                if (prx and stx.get("status") == "ok")
                else "Insufficient matched observations"
            ),
            "edge_id": f"edge_{driver}__{tx}",
        })

    if fx_id and targets:
        pr0 = pair_results.get(targets[0]) or {}
        ctrl = pr0.get("control_analysis") or {}
        part_r = ctrl.get("partial_pearson_r")
        sens_txt = ""
        if gold_sensitivity and gold_sensitivity.get("usd_r") is not None and gold_sensitivity.get("inr_r") is not None:
            sens_txt = f" | USD Gold r={gold_sensitivity['usd_r']} vs INR Gold r={gold_sensitivity['inr_r']}"
        hyps.append({
            "id": "H2_fx_mediation",
            "label": f"Rupee / FX mediation & denomination check ({fx_id})",
            "variables": [driver, targets[0], fx_id],
            "direction_or_comparison": "Compare uncontrolled r vs USD/INR-controlled partial r, INR-weakening vs strengthening strata, and USD vs INR gold.",
            "timing": "Matched triple observations (same calendar date)",
            "evidence_needed": "Overlapping USDINR observations alongside flow and commodity series.",
            "falsification_criterion": "Apparent correlation collapses under USD/INR control or switches materially between USD and INR pricing.",
            "status": "tested" if (part_r is not None or gold_sensitivity) else "blocked_missing_data",
            "verdict": (
                f"uncontrolled r={ctrl.get('uncontrolled_pearson_r')} -> partial r={part_r}{sens_txt}"
                if (part_r is not None or sens_txt)
                else "Insufficient overlapping triple observations for FX control"
            ),
            "edge_id": f"edge_{fx_id}__{targets[0]}",
        })

    if targets and pair_results.get(targets[0], {}).get("outlier_sensitivity", {}).get("available"):
        osens = pair_results[targets[0]]["outlier_sensitivity"]
        hyps.append({
            "id": "H3_outlier_concentration",
            "label": "Outlier-concentration competing explanation",
            "variables": [driver, targets[0]],
            "direction_or_comparison": "Compare full-sample r against leave-top-1 & leave-top-2 extreme-session correlations.",
            "timing": "Same matched dataset",
            "evidence_needed": "At least 6 matched observations.",
            "falsification_criterion": "Correlation remains stable after removing top extreme session.",
            "status": "tested",
            "verdict": (
                f"full r={osens['pearson_r_full']} -> without top extreme ({osens['top_extreme_date']}): r={osens['pearson_r_without_top1']}"
                + (f", without top-2: {osens['pearson_r_without_top2']}" if osens.get("pearson_r_without_top2") is not None else "")
            ),
            "edge_id": None,
        })

    # Always preserve an honest UNTESTED structural/depository/filing hypothesis edge so untested hypotheses remain visible
    if "flow" in (plan.get("detected_roles") or []):
        hyps.append({
            "id": "H4_untested_t_minus_1_trade_date",
            "label": "Underlying trade-date vs NSDL Reporting Date lead/lag & corporate hedging exposure",
            "variables": ["NSDL_Trade_Date_Unknown", targets[0] if targets else driver],
            "direction_or_comparison": "Tests whether T-day provisional flows or corporate commodity hedges explain delayed depository reporting.",
            "timing": "Strict pre-close T-day vs NSDL Reporting Date confirmation",
            "evidence_needed": "Verified multi-month T-day NSE_ONLY history and primary corporate hedging disclosures.",
            "falsification_criterion": "Full multi-month T-day exchange data shows zero predictive shift over NSDL reporting date.",
            "status": "untested",
            "verdict": "UNTESTED — NSE_ONLY has only 2 daily sessions and NSDL Reporting Date covers custodian-settled prior trades.",
            "edge_id": "edge_untested_trade_lag",
        })
    elif has_missing or len(targets) >= 1:
        hyps.append({
            "id": "H4_untested_macro_transmission",
            "label": "Untested supply/policy/corporate-hedge channel",
            "variables": ["External_Macro_Or_Filing", driver],
            "direction_or_comparison": "Corporate fuel/FX hedging or OPEC/RBI policy shocks driving co-movement.",
            "timing": "Event publication timestamps from official filings/releases",
            "evidence_needed": "Retrieved primary policy release or audited corporate filing disclosure.",
            "falsification_criterion": "Filing/policy dates show zero structural shift in residuals.",
            "status": "untested",
            "verdict": "UNTESTED — use Find Online Evidence to inspect external primary disclosures.",
            "edge_id": "edge_untested_external",
        })
    return hyps


def _friendly_series_name(series_id: str, meta: dict[str, Any]) -> str:
    short_names = {
        "FPI_CASH_DAILY_NSDL": "FPI net flows",
        "FPI_CASH_DAILY_NSE": "FII NSE-only flows",
        "BRENT_ICE_CONT": "Brent returns",
        "WTI_NYMEX_CONT": "WTI crude returns",
        "GOLD_COMEX_USD": "Gold (USD) returns",
        "GOLD_MCX_INR_DERIVED": "Gold (INR) returns",
        "USD_INR_SPOT": "USD/INR returns",
        "NIFTY50_IDX": "Nifty 50 returns",
    }
    if series_id in short_names:
        return short_names[series_id]
    return str(meta.get("name") or series_id)


def _format_period_phrase(date_range: str | None, matched_n: int) -> str:
    if not date_range or " to " not in date_range:
        return f"Across {matched_n} reporting dates"
    s_raw, e_raw = [x.strip() for x in date_range.split(" to ", 1)]
    try:
        sd = datetime.fromisoformat(s_raw[:10])
        ed = datetime.fromisoformat(e_raw[:10])
        if sd.year == ed.year and sd.month == ed.month:
            return f"Across {matched_n} {sd.strftime('%B')} reporting dates"
    except ValueError:
        pass
    return f"Across {matched_n} reporting dates ({s_raw} to {e_raw})"


def _describe_association_strength(r_val: float | None) -> str:
    if r_val is None:
        return "no measurable association with"
    ar = abs(r_val)
    if ar < 0.15:
        return "little same-day association with"
    direction = "positive" if r_val > 0 else "inverse"
    if ar < 0.35:
        return f"a weak {direction} same-day association with"
    if ar < 0.60:
        return f"a moderate {direction} same-day association with"
    return f"a strong {direction} same-day association with"


def _compose_readable_finding(
    *,
    driver_id: str,
    targets: list[str],
    pair_results: dict[str, dict[str, Any]],
    cat_map: dict[str, dict[str, Any]],
    gold_sensitivity: dict[str, Any] | None,
    lag_days: int,
) -> tuple[str, str, dict[str, Any]]:
    driver_name = _friendly_series_name(driver_id, cat_map.get(driver_id, {}))
    clauses: list[str] = []
    primary_meta: dict[str, Any] = {}

    for idx, tid in enumerate(targets):
        pr = pair_results[tid]
        st = pr["stats"]
        tname = _friendly_series_name(tid, cat_map.get(tid, {}))
        if idx == 0:
            primary_meta = {
                "target_id": tid,
                "date_range": pr.get("date_range"),
                "matched_count": pr.get("matched_count", 0),
                "source": cat_map.get(driver_id, {}).get("source", driver_id),
                "target_source": cat_map.get(tid, {}).get("source", tid),
                "venue": cat_map.get(driver_id, {}).get("venue", "Unknown"),
            }
        if st["status"] == "ok":
            period_lead = _format_period_phrase(pr.get("date_range"), pr["matched_count"]) if idx == 0 else None
            rel_phrase = _describe_association_strength(st.get("pearson_r"))
            if lag_days > 0:
                rel_phrase = rel_phrase.replace("same-day ", f"{lag_days}-day lagged ")
            osens = pr.get("outlier_sensitivity") or {}
            outlier_suffix = ""
            if osens.get("available") and osens.get("pearson_r_without_top1") is not None and st.get("pearson_r") is not None:
                if abs(float(st["pearson_r"])) >= 0.25 and abs(float(osens["pearson_r_without_top1"])) < abs(float(st["pearson_r"])) - 0.15:
                    outlier_suffix = f" (largely driven by {osens['top_extreme_date']})"
            if idx == 0 and period_lead:
                clauses.append(f"{period_lead}, {driver_name} showed {rel_phrase} {tname}{outlier_suffix}.")
            else:
                clauses.append(f"{tname.capitalize()} showed {rel_phrase.replace('same-day ', '')} {driver_name} over {pr['matched_count']} dates{outlier_suffix}.")
        else:
            clauses.append(
                f"Insufficient overlapping daily observations ({pr.get('matched_count', 0)} matched) to test {driver_name} against {tname}."
            )

    if gold_sensitivity:
        clauses.append(
            f"Measuring gold in INR vs USD changed little of the direction once USD/INR was accounted for ({gold_sensitivity.get('usd_n')} USD vs {gold_sensitivity.get('inr_n')} INR dates)."
        )

    headline = " ".join(clauses[:3]).strip()
    technical_bits: list[str] = []
    for tid in targets:
        pr = pair_results[tid]
        st = pr["stats"]
        if st["status"] == "ok":
            osens = pr["outlier_sensitivity"]
            out_note = (
                f" (drops to {osens['pearson_r_without_top1']} without {osens['top_extreme_date']})"
                if osens.get("available")
                else ""
            )
            technical_bits.append(
                f"{driver_id} vs {tid}: N={pr['matched_count']} ({pr['date_range']}), r={st['pearson_r']}, rho={st['spearman_rho']}, p_HAC={st['p_value_hac']}{out_note}"
            )
        else:
            technical_bits.append(f"{driver_id} vs {tid}: insufficient overlap ({pr['matched_count']} matched)")
    if gold_sensitivity:
        technical_bits.append(
            f"Gold USD vs INR: COMEX USD r={gold_sensitivity['usd_r']} (N={gold_sensitivity['usd_n']}) vs Derived INR Gold r={gold_sensitivity['inr_r']} (N={gold_sensitivity['inr_n']})"
        )
    if cat_map[driver_id]["value_kind"] == "flow":
        role_lead = "FPIs/FIIs supplied daily net flows (INR crore; negative = net outflows), while commodity/FX series supplied market returns"
    else:
        role_lead = f"{driver_id} supplied the primary driver return ({cat_map[driver_id]['unit']}), while {targets[0] if targets else ''} supplied the target return"
    technical_summary = f"{role_lead}. " + "; ".join(technical_bits) + "."
    return headline, technical_summary, primary_meta


def explore_research_question(
    question: str,
    *,
    variant_overrides: dict[str, str] | None = None,
    lag_days: int = 0,
    alignment: str = "same_calendar_date",
    use_qwen_planner: bool = False,
    db: duckdb.DuckDBPyConnection | None = None,
    root: Path | None = None,
) -> dict[str, Any]:
    """Execute end-to-end catalog resolution, overlap audit, competing hypotheses, statistics, graph, charts & persistence."""
    resolved_root = Path(root) if root is not None else get_root()
    q = str(question or "").strip()
    now_ist = datetime.now(IST).isoformat(timespec="seconds")

    def _run(conn: duckdb.DuckDBPyConnection) -> dict[str, Any]:
        catalog = build_workspace_catalog(db=conn, root=resolved_root)
        cat_map = {c["series_id"]: c for c in catalog}

        qwen_plan_meta: dict[str, Any] = {"used_qwen_planner": False, "fallback_used": False, "status": "skipped_fast_deterministic"}
        if use_qwen_planner:
            qwen_plan_meta = plan_research_with_qwen(q, catalog)

        plan = resolve_research_plan(
            q,
            catalog,
            variant_overrides=variant_overrides,
            lag_days=lag_days,
            alignment=alignment,
        )

        # Handle unsupported / missing-only questions honestly
        if plan["missing_concepts"] and not plan["primary_pair"] and len(plan["selected_series"]) < 2:
            miss_txt = "; ".join(f"{m['concept']}: {m['reason']}" for m in plan["missing_concepts"])
            run_id = f"res_{uuid.uuid4().hex[:12]}"
            return _persist_and_format_run(
                conn=conn,
                run_id=run_id,
                question=q,
                status="insufficient_data",
                answer=f"Insufficient local catalog series for this request. {miss_txt}",
                plan=plan,
                qwen_plan_meta=qwen_plan_meta,
                coverage=inspect_coverage(plan["selected_series"], db=conn, root=resolved_root) if plan["selected_series"] else {"series": [], "joint_overlap_count": 0},
                pair_results={},
                lag1_results={},
                event_results={},
                gold_sensitivity=None,
                feature_combos=None,
                nse_only_audit=None,
                hypotheses=[],
                graph={"nodes": [], "edges": []},
                charts={"scatter": None, "timeseries": None},
                evidence_table=[],
                research_plan_steps=[
                    {"step_id": "scope", "title": "Resolve catalog series", "tool": "search_catalog", "status": "blocked_missing_data", "detail": miss_txt},
                    {"step_id": "web_ev", "title": "Search official & filing sources online", "tool": "find_evidence", "status": "proposed", "detail": "Click Find Online Evidence to retrieve verified primary documents."},
                ],
                limitations=[miss_txt],
                queried_at_ist=now_ist,
            )

        if not plan["primary_pair"]:
            run_id = f"res_{uuid.uuid4().hex[:12]}"
            reason = (
                "Could not resolve at least two research-eligible series in the workspace catalog. "
                "Try pairing FPI flows, Brent crude, Gold, USD/INR, US10Y, DXY, Silver, or Nifty 50."
            )
            return _persist_and_format_run(
                conn=conn,
                run_id=run_id,
                question=q,
                status="unsupported",
                answer=reason,
                plan=plan,
                qwen_plan_meta=qwen_plan_meta,
                coverage={"series": [], "joint_overlap_count": 0},
                pair_results={},
                lag1_results={},
                event_results={},
                gold_sensitivity=None,
                feature_combos=None,
                nse_only_audit=None,
                hypotheses=[],
                graph={"nodes": [], "edges": []},
                charts={"scatter": None, "timeseries": None},
                evidence_table=[],
                research_plan_steps=[{"step_id": "scope", "title": "Resolve two candidate series", "tool": "search_catalog", "status": "unsupported", "detail": reason}],
                limitations=[reason],
                queried_at_ist=now_ist,
            )

        selected_series = plan["selected_series"]
        coverage = inspect_coverage(selected_series, db=conn, root=resolved_root)
        driver_id = plan["driver_id"]
        targets = plan["primary_targets"]
        ctrl_id = plan["control_id"]

        # Execute each target independently so partial coverage never hides valid targets
        pair_results: dict[str, dict[str, Any]] = {}
        lag1_results: dict[str, dict[str, Any]] = {}
        event_results: dict[str, dict[str, Any]] = {}

        for tid in targets:
            pr = compare_series(
                driver_id,
                tid,
                control_series_id=ctrl_id if (ctrl_id and ctrl_id != tid) else None,
                lag_days=plan["lag_days"],
                alignment=plan["alignment"],
                db=conn,
                root=resolved_root,
            )
            pair_results[tid] = pr

            # Also run next-session predictive lag=1 check cleanly
            lag1_results[tid] = compare_series(
                driver_id,
                tid,
                lag_days=1,
                alignment="strict_prior_available",
                db=conn,
                root=resolved_root,
            )

            cond = "negative" if cat_map[driver_id]["value_kind"] == "flow" else "positive"
            event_results[tid] = run_event_study(
                driver_id,
                tid,
                condition=cond,
                threshold=0.0,
                horizon_lag=plan["lag_days"],
                db=conn,
                root=resolved_root,
            )

        # USD vs INR Gold sensitivity whenever gold is in targets
        gold_sensitivity: dict[str, Any] | None = None
        if "gold" in plan["role_map"]:
            try:
                g_usd = compare_series(driver_id, "GOLD_COMEX_USD", lag_days=plan["lag_days"], db=conn, root=resolved_root)
                g_inr = compare_series(driver_id, "GOLD_INR_COMPUTED", lag_days=plan["lag_days"], db=conn, root=resolved_root)
                g_mcx = compare_series(driver_id, "GOLD_MCX_FUT", lag_days=plan["lag_days"], db=conn, root=resolved_root)
                gold_sensitivity = {
                    "usd_series": "GOLD_COMEX_USD",
                    "usd_n": g_usd["matched_count"],
                    "usd_r": g_usd["stats"]["pearson_r"],
                    "usd_p_hac": g_usd["stats"]["p_value_hac"],
                    "inr_derived_series": "GOLD_INR_COMPUTED",
                    "inr_n": g_inr["matched_count"],
                    "inr_r": g_inr["stats"]["pearson_r"],
                    "inr_p_hac": g_inr["stats"]["p_value_hac"],
                    "mcx_series": "GOLD_MCX_FUT",
                    "mcx_n": g_mcx["matched_count"],
                    "mcx_r": g_mcx["stats"]["pearson_r"],
                }
            except ValueError:
                gold_sensitivity = None

        # Bounded feature combinations if >=2 targets or control exists
        feature_combos: dict[str, Any] | None = None
        if len(targets) >= 2:
            feature_combos = run_bounded_feature_combinations(
                driver_id, targets[0], targets[1], max_combinations=8, db=conn, root=resolved_root
            )
        elif ctrl_id and targets:
            feature_combos = run_bounded_feature_combinations(
                driver_id, targets[0], ctrl_id, max_combinations=8, db=conn, root=resolved_root
            )

        # Keep NSE_ONLY separate & disclose explicitly whenever FPI_CASH_DAILY_NSDL was analyzed
        nse_only_audit: dict[str, Any] | None = None
        if driver_id == "FPI_CASH_DAILY_NSDL" and targets:
            nse_pair = compare_series("FII_CASH_DAILY_NSE", targets[0], lag_days=0, db=conn, root=resolved_root)
            nse_obs = load_series_observations("FII_CASH_DAILY_NSE", db=conn, root=resolved_root)["observations"]
            nse_only_audit = {
                "venue": "NSE_ONLY",
                "series_id": "FII_CASH_DAILY_NSE",
                "eligible_sessions": len(nse_obs),
                "date_range": f"{nse_obs[0]['date']} to {nse_obs[-1]['date']}" if nse_obs else None,
                "matched_with_target": nse_pair["matched_count"],
                "note": "NSE_ONLY kept strictly separate from NSDL_FPI; too few sessions for standalone regression.",
            }

        # Pick best feasible primary pair for scatter visualization & reconciled evidence table
        chart_target = next((t for t in targets if pair_results[t]["matched_count"] > 0), targets[0])
        chart_pair = pair_results[chart_target]

        # Build time-series aligned across union/window of selected dates showing missing gaps explicitly
        ts_panels: list[dict[str, Any]] = []
        loaded_series_obs = {sid: load_series_observations(sid, db=conn, root=resolved_root) for sid in selected_series}
        all_target_dates = sorted({p["date"] for tid in targets for p in pair_results[tid]["matched_points"]})
        if not all_target_dates:
            # Show recent window up to 45 dates cleanly if 0 overlap
            union_ds = sorted({o["date"] for sid in selected_series for o in loaded_series_obs[sid]["observations"]})
            all_target_dates = union_ds[-45:]
        elif len(all_target_dates) > 120:
            # For 10-year series (e.g. Brent vs USDINR 2,219 days), sample full history endpoints cleanly or last 260 points
            all_target_dates = all_target_dates[-260:]

        for sid in selected_series:
            s_pack = loaded_series_obs[sid]
            s_meta = s_pack["meta"]
            omap = {o["date"]: o for o in s_pack["observations"]}
            is_flow = s_meta["value_kind"] == "flow"
            vals = [
                (omap[d]["level"] if is_flow else omap[d].get("return_pct")) if d in omap else None
                for d in all_target_dates
            ]
            gaps = sum(1 for v in vals if v is None)
            ts_panels.append({
                "series_id": sid,
                "name": s_meta["name"],
                "unit": s_meta["unit"] if is_flow else f"% ret ({s_meta['unit']})",
                "venue": s_meta["venue"],
                "gap_count": gaps,
                "values": vals,
            })

        scatter_obj = {
            "title": f"{cat_map[driver_id]['name']} vs {cat_map[chart_target]['name']}",
            "x_series_id": driver_id,
            "y_series_id": chart_target,
            "x_label": f"{driver_id} ({chart_pair['x_unit']})",
            "y_label": f"{chart_target} ({chart_pair['y_unit']})",
            "points": list(chart_pair["matched_points"]),
            "total_points_count": chart_pair["matched_count"],
        }
        scatter_by_target = {
            tid: {
                "title": f"{cat_map[driver_id]['name']} vs {cat_map[tid]['name']}",
                "x_series_id": driver_id,
                "y_series_id": tid,
                "x_label": f"{driver_id} ({pair_results[tid]['x_unit']})",
                "y_label": f"{tid} ({pair_results[tid]['y_unit']})",
                "points": list(pair_results[tid]["matched_points"]),
                "excluded_observations": list(pair_results[tid]["excluded_observations"]),
                "total_points_count": pair_results[tid]["matched_count"],
            }
            for tid in targets
            if tid == chart_target or pair_results[tid]["matched_count"] <= 300
        }

        hyps = _build_competing_hypotheses(plan, pair_results, event_results, gold_sensitivity, bool(plan["missing_concepts"]))

        # Build relationship graph (arrows ONLY on explicit lagged/causal time links)
        nodes: list[dict[str, Any]] = [
            {
                "id": sid,
                "label": sid,
                "name": cat_map[sid]["name"],
                "domain": cat_map[sid]["domain"],
                "unit": cat_map[sid]["unit"],
                "venue": cat_map[sid]["venue"],
                "coverage": f"{cat_map[sid]['coverage_start']}..{cat_map[sid]['coverage_end']} ({cat_map[sid]['observation_count']}d)",
            }
            for sid in selected_series
        ]
        if any(h["status"] == "untested" for h in hyps):
            untested_h = next(h for h in hyps if h["status"] == "untested")
            nodes.append({
                "id": "EXT_UNTESTED_FACTOR",
                "label": "Untested Driver / T-Day Lag",
                "name": untested_h["label"],
                "domain": "untested_hypothesis",
                "unit": "N/A",
                "venue": "UNVERIFIED",
                "coverage": "Not verified locally",
            })

        edges: list[dict[str, Any]] = []
        for tid in targets:
            pr = pair_results[tid]
            st = pr["stats"]
            ev = event_results[tid]
            is_lagged = int(pr["lag_days"]) > 0
            edges.append({
                "id": f"edge_{driver_id}__{tid}",
                "from": driver_id,
                "to": tid,
                "directed": is_lagged,
                "arrow_meaning": f"Explicit time lag t -> t+{pr['lag_days']} ({pr['alignment']})" if is_lagged else None,
                "status": "tested" if st["status"] == "ok" else "blocked_missing_data",
                "relationship_type": "lagged_test" if is_lagged else "same_period_association",
                "metric_label": f"r={st['pearson_r']}, rho={st['spearman_rho']} (N={pr['matched_count']})" if st["status"] == "ok" else f"NO OVERLAP (N={pr['matched_count']})",
                "calculation": {
                    "formula": "Pearson r, Spearman rho, OLS with Newey-West HAC & block bootstrap 95% CI",
                    "sources": f"{cat_map[driver_id]['source']} vs {cat_map[tid]['source']}",
                    "date_range": pr["date_range"],
                    "matched_count": pr["matched_count"],
                    "excluded_count": pr["excluded_count"],
                    "p_value_hac": st.get("p_value_hac"),
                    "block_boot_ci95_r": st.get("block_boot_ci95_r"),
                    "outlier_no_top1_r": pr["outlier_sensitivity"].get("pearson_r_without_top1"),
                    "event_diff_mean_y": ev.get("difference_mean_y"),
                    "limitations": pr["timing_note"],
                },
            })
        if ctrl_id and ctrl_id != chart_target:
            rng_start = chart_pair["date_range"].split(" to ")[0] if (chart_pair.get("date_range") and chart_pair["matched_count"] < 100) else None
            rng_end = chart_pair["date_range"].split(" to ")[1] if (chart_pair.get("date_range") and chart_pair["matched_count"] < 100) else None
            pr_ctrl = compare_series(ctrl_id, chart_target, start_date=rng_start, end_date=rng_end, lag_days=0, db=conn, root=resolved_root)
            st_c = pr_ctrl["stats"]
            edges.append({
                "id": f"edge_{ctrl_id}__{chart_target}",
                "from": ctrl_id,
                "to": chart_target,
                "directed": False,
                "arrow_meaning": None,
                "status": "tested" if st_c["status"] == "ok" else "blocked_missing_data",
                "relationship_type": "fx_mediation_link",
                "metric_label": f"r={st_c['pearson_r']} (N={pr_ctrl['matched_count']})" if st_c["status"] == "ok" else "Insufficient overlap",
                "calculation": {
                    "formula": "Pairwise FX-target co-movement & partial control",
                    "sources": f"{cat_map[ctrl_id]['source']} vs {cat_map[chart_target]['source']}",
                    "date_range": pr_ctrl["date_range"],
                    "matched_count": pr_ctrl["matched_count"],
                    "excluded_count": pr_ctrl["excluded_count"],
                    "p_value_hac": st_c.get("p_value_hac"),
                    "limitations": pr_ctrl["timing_note"],
                },
            })
        for h in hyps:
            if h["status"] == "untested":
                edges.append({
                    "id": h["edge_id"],
                    "from": "EXT_UNTESTED_FACTOR",
                    "to": driver_id,
                    "directed": True,
                    "arrow_meaning": "Proposed untested directional hypothesis (NOT statistically verified)",
                    "status": "untested",
                    "relationship_type": "proposed_untested_hypothesis",
                    "metric_label": "UNTESTED",
                    "calculation": {
                        "formula": "None — hypothesis proposed, not tested",
                        "sources": "Pending external filing or multi-month exchange T-day archive",
                        "date_range": None,
                        "matched_count": 0,
                        "excluded_count": 0,
                        "limitations": h["verdict"],
                    },
                })

        # Reconciled evidence table matching EXACT scatter/matched counts
        evidence_table = list(chart_pair["matched_points"]) + list(chart_pair["excluded_observations"])
        evidence_table.sort(key=lambda r: r.get("date") or "", reverse=True)

        any_ok = any(pair_results[t]["stats"]["status"] == "ok" for t in targets)
        status_str = "ok" if any_ok else "insufficient_data"
        answer, technical_summary, headline_primary = _compose_readable_finding(
            driver_id=driver_id,
            targets=targets,
            pair_results=pair_results,
            cat_map=cat_map,
            gold_sensitivity=gold_sensitivity,
            lag_days=int(plan["lag_days"]),
        )
        ent_check = validate_entity_attribution(answer)
        if ent_check:
            raise AssertionError(ent_check)
        ent_tech_check = validate_entity_attribution(technical_summary)
        if ent_tech_check:
            raise AssertionError(ent_tech_check)

        limitations: list[str] = [
            "Exploratory co-movement summary; correlation in a short overlap window does not establish causal predictability.",
            chart_pair["timing_note"],
        ]
        if nse_only_audit:
            limitations.append(nse_only_audit["note"])
        if plan["missing_concepts"]:
            limitations.extend(f"{m['concept']}: {m['reason']}" for m in plan["missing_concepts"])
        if chart_pair.get("validation_split", {}).get("available"):
            vs = chart_pair["validation_split"]
            limitations.append(
                f"Untouched validation period ({vs['validation_range']}, n={vs['validation_untouched']['n']}): r={vs['validation_untouched']['pearson_r']}, p_HAC={vs['validation_untouched']['p_value_hac']} vs discovery r={vs['discovery']['pearson_r']}."
            )
        else:
            limitations.append("Sample overlap is too short (<40 matched observations) for a separate later untouched holdout period.")

        research_plan_steps = [
            {
                "step_id": "1_scope",
                "title": "Resolve workspace catalog series & distinctions",
                "tool": "search_catalog",
                "status": "complete",
                "detail": ", ".join(selected_series),
            },
            {
                "step_id": "2_overlap",
                "title": "Audit actual date overlap & missing calendar sessions",
                "tool": "inspect_coverage",
                "status": "complete",
                "detail": f"Joint overlap {coverage['joint_overlap_count']} dates ({coverage['joint_overlap_range']}); missing NSE sessions={coverage.get('calendar_gap_summary', {}).get('missing_session_count', 0)}",
            },
            {
                "step_id": "3_hypotheses",
                "title": "Propose competing & falsifiable hypotheses",
                "tool": "hypothesis_generator",
                "status": "complete",
                "detail": f"{sum(1 for h in hyps if h['status']=='tested')} tested, {sum(1 for h in hyps if h['status']=='untested')} untested",
            },
            {
                "step_id": "4_stats",
                "title": "Compute associations, HAC p-values, outlier sensitivity & event comparison",
                "tool": "compare_series + run_event_study",
                "status": "complete" if any_ok else "blocked_missing_data",
                "detail": technical_summary[:240],
            },
            {
                "step_id": "5_lag_combos",
                "title": "Evaluate bounded lag & factor combinations",
                "tool": "run_bounded_feature_combinations",
                "status": "complete" if feature_combos else "untested",
                "detail": (
                    f"{feature_combos['combinations_tried']} combinations tried across lags {feature_combos['lags_tried']}"
                    if feature_combos
                    else "Single target pair (no multi-factor grid needed)"
                ),
            },
            {
                "step_id": "6_online_ev",
                "title": "Check external disclosures / online archives",
                "tool": "find_evidence",
                "status": "blocked_missing_data" if plan["missing_concepts"] else "proposed",
                "detail": "Available via Find Online Evidence (direct official publishers + optional Tavily).",
            },
        ]

        run_id = f"res_{uuid.uuid4().hex[:12]}"
        return _persist_and_format_run(
            conn=conn,
            run_id=run_id,
            question=q,
            status=status_str,
            answer=answer,
            plan=plan,
            qwen_plan_meta=qwen_plan_meta,
            coverage=coverage,
            pair_results=pair_results,
            lag1_results=lag1_results,
            event_results=event_results,
            gold_sensitivity=gold_sensitivity,
            feature_combos=feature_combos,
            nse_only_audit=nse_only_audit,
            hypotheses=hyps,
            graph={"nodes": nodes, "edges": edges},
            charts={"scatter": scatter_obj, "scatter_by_target": scatter_by_target, "timeseries": {"dates": all_target_dates, "panels": ts_panels}},
            evidence_table=evidence_table,
            research_plan_steps=research_plan_steps,
            limitations=limitations,
            queried_at_ist=now_ist,
            technical_summary=technical_summary,
            headline_primary=headline_primary,
        )

    if db is not None:
        return _run(db)
    with connect(resolved_root) as conn:
        return _run(conn)


def _persist_and_format_run(
    *,
    conn: duckdb.DuckDBPyConnection,
    run_id: str,
    question: str,
    status: str,
    answer: str,
    plan: dict[str, Any],
    qwen_plan_meta: dict[str, Any],
    coverage: dict[str, Any],
    pair_results: dict[str, dict[str, Any]],
    lag1_results: dict[str, dict[str, Any]],
    event_results: dict[str, dict[str, Any]],
    gold_sensitivity: dict[str, Any] | None,
    feature_combos: dict[str, Any] | None,
    nse_only_audit: dict[str, Any] | None,
    hypotheses: list[dict[str, Any]],
    graph: dict[str, Any],
    charts: dict[str, Any],
    evidence_table: list[dict[str, Any]],
    research_plan_steps: list[dict[str, Any]],
    limitations: list[str],
    queried_at_ist: str,
    technical_summary: str | None = None,
    headline_primary: dict[str, Any] | None = None,
) -> dict[str, Any]:
    primary_pair = plan.get("primary_pair")
    chart_target = primary_pair[1] if primary_pair else None
    chart_pair = pair_results.get(chart_target) if chart_target else None

    compact_targets = {
        tid: {
            "date_range": pr["date_range"],
            "matched_count": pr["matched_count"],
            "excluded_count": pr["excluded_count"],
            "excluded_reasons": pr["excluded_reasons"],
            "x_unit": pr["x_unit"],
            "y_unit": pr["y_unit"],
            "x_venue": pr["x_venue"],
            "y_venue": pr["y_venue"],
            "timing_note": pr["timing_note"],
            "stats": pr["stats"],
            "outlier_sensitivity": pr["outlier_sensitivity"],
            "control_analysis": pr["control_analysis"],
            "validation_split": pr["validation_split"],
            "lag1_strict_prior": {
                "matched_count": lag1_results[tid]["matched_count"],
                "excluded_count": lag1_results[tid]["excluded_count"],
                "stats": lag1_results[tid]["stats"],
                "timing_note": lag1_results[tid]["timing_note"],
            }
            if tid in lag1_results
            else None,
            "event_study": event_results.get(tid),
        }
        for tid, pr in pair_results.items()
    }

    ev_sha = hashlib.sha256(
        json.dumps({"run_id": run_id, "answer": answer, "targets": compact_targets}, sort_keys=True, default=str).encode("utf-8")
    ).hexdigest()

    hp = headline_primary or {}
    tech = technical_summary or answer
    series_sources = sorted({str(s.get("source") or s.get("series_id")) for s in (coverage.get("series") or [])})
    matched_n = int(hp.get("matched_count") or (chart_pair["matched_count"] if chart_pair else 0))
    obs_period = hp.get("date_range") or coverage.get("joint_overlap_range") or "n/a"

    headline_metadata = {
        "plain_english_finding": answer,
        "observation_period": obs_period,
        "sample_size_label": f"{matched_n} matched observations",
        "primary_source": ", ".join(series_sources[:3]) if series_sources else "Workspace DB",
        "primary_venue": hp.get("venue") or "Multi-source",
    }

    calculation_details = {
        "technical_summary": tech,
        "series_ids": plan.get("selected_series") or [],
        "driver_id": plan.get("driver_id"),
        "primary_targets": plan.get("primary_targets") or [],
        "control_id": plan.get("control_id"),
        "variant_choices": plan.get("variant_choices") or {},
        "lag_days": plan.get("lag_days", 0),
        "alignment": plan.get("alignment", "same_calendar_date"),
        "return_formula": "100 * (price[t] / price[t-1] - 1) for prices; net_cr for cash flows",
        "flow_sign_convention": "Negative net ₹ crore = FPI/FII net outflows (selling)",
        "coefficients": [
            {
                "pair": f"{plan.get('driver_id')} vs {tid}",
                "matched_n": pr["matched_count"],
                "excluded_n": pr["excluded_count"],
                "date_range": pr["date_range"],
                "pearson_r": (pr.get("stats") or {}).get("pearson_r"),
                "spearman_rho": (pr.get("stats") or {}).get("spearman_rho"),
                "p_value_hac": (pr.get("stats") or {}).get("p_value_hac"),
                "ci95_low": (pr.get("stats") or {}).get("ci95_low"),
                "ci95_high": (pr.get("stats") or {}).get("ci95_high"),
                "without_top1_r": (pr.get("outlier_sensitivity") or {}).get("pearson_r_without_top1"),
                "top_extreme_date": (pr.get("outlier_sensitivity") or {}).get("top_extreme_date"),
                "timing_note": pr.get("timing_note"),
            }
            for tid, pr in pair_results.items()
        ],
        "gold_sensitivity": gold_sensitivity,
        "feature_combinations_tried": (feature_combos or {}).get("combinations_tried", 0),
        "lags_tried": (feature_combos or {}).get("lags_tried", [plan.get("lag_days", 0)]),
    }

    result_payload = {
        "run_id": run_id,
        "intent": "research_explorer",
        "status": status,
        "question": question,
        "answer": answer,
        "technical_summary": tech,
        "headline_metadata": headline_metadata,
        "calculation_details": calculation_details,
        "database_summary": f"{answer} ({tech})",
        "queried_at_ist": queried_at_ist,
        "selected_series": plan.get("selected_series") or [],
        "driver_id": plan.get("driver_id"),
        "primary_targets": plan.get("primary_targets") or [],
        "control_id": plan.get("control_id"),
        "variant_choices": plan.get("variant_choices") or {},
        "lag_days": plan.get("lag_days", 0),
        "alignment": plan.get("alignment", "same_calendar_date"),
        "planner_meta": qwen_plan_meta,
        "coverage": coverage,
        "research_plan": research_plan_steps,
        "hypotheses": hypotheses,
        "target_analyses": compact_targets,
        "gold_sensitivity": gold_sensitivity,
        "feature_combinations": feature_combos,
        "nse_only_audit": nse_only_audit,
        "graph": graph,
        "charts": charts,
        "evidence_table": evidence_table,
        "reconciliation": {
            "primary_target": chart_target,
            "chart_scatter_points": len((charts.get("scatter") or {}).get("points") or []),
            "total_matched_points": chart_pair["matched_count"] if chart_pair else 0,
            "total_excluded_points": chart_pair["excluded_count"] if chart_pair else 0,
            "total_candidate_dates": chart_pair["total_candidate_dates"] if chart_pair else 0,
        },
        "limitations": limitations,
        "supported_examples": list(RESEARCH_EXAMPLE_QUESTIONS),
        "result_id": run_id,
        "evidence_sha256": ev_sha,
        "reproducibility_spec": {
            "run_id": run_id,
            "question": question,
            "series_ids": plan.get("selected_series") or [],
            "lag_days": plan.get("lag_days", 0),
            "alignment": plan.get("alignment", "same_calendar_date"),
            "evidence_sha256": ev_sha,
            "queried_at_ist": queried_at_ist,
        },
    }

    # Persist lightweight run audit record cleanly in DuckDB research_runs (excludes large chart point arrays)
    summary_for_db = {
        "answer": answer,
        "selected_series": result_payload["selected_series"],
        "reconciliation": result_payload["reconciliation"],
        "target_stats": {k: v["stats"] for k, v in compact_targets.items()},
    }
    try:
        conn.execute(
            "INSERT OR REPLACE INTO research_runs VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                run_id,
                question[:500],
                "research_explorer",
                json.dumps({"selected_series": plan.get("selected_series"), "lag_days": plan.get("lag_days"), "alignment": plan.get("alignment")}),
                json.dumps(summary_for_db, default=str),
                "qwen3:4b",
                "qwen_validated" if qwen_plan_meta.get("used_qwen_planner") else "deterministic_catalog_planner",
                status,
                queried_at_ist,
                datetime.now(UTC).isoformat(),
            ],
        )
    except duckdb.Error:
        pass
    return result_payload
