"""DuckDB transactional store, schema migrations, raw receipts, and partitioned Parquet snapshots."""
from __future__ import annotations

import hashlib
import importlib.metadata
import os
import sys
import tempfile
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import duckdb
import pandas as pd

_DEFAULT_ROOT = Path(os.getenv("QUANTDESK_HOME", "private-data/workstation"))


def get_root() -> Path:
    """Resolve current workstation storage root, honoring patches to workstation.data.ROOT."""
    mod = sys.modules.get("workstation.data")
    if mod is not None and hasattr(mod, "ROOT"):
        return Path(mod.ROOT)
    return Path(os.getenv("QUANTDESK_HOME", str(_DEFAULT_ROOT)))


def digest_bytes(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def current_code_version() -> str:
    """Compute a deterministic hash across core workstation engine/data/strategy files."""
    here = Path(__file__).resolve().parents[1]
    targets = sorted(
        p
        for p in here.rglob("*.py")
        if "__pycache__" not in p.parts and "tests" not in p.parts and ".venv" not in p.parts
    )
    h = hashlib.sha256()
    for path in targets:
        rel = path.relative_to(here).as_posix().encode("utf-8")
        h.update(rel + b"\0" + path.read_bytes() + b"\0")
    return h.hexdigest()


def dependency_versions() -> dict[str, str]:
    versions: dict[str, str] = {"python": sys.version.split()[0]}
    for pkg in ("polars", "pandas", "numpy", "scipy", "duckdb", "pyarrow", "fastapi", "pydantic"):
        try:
            versions[pkg] = importlib.metadata.version(pkg)
        except importlib.metadata.PackageNotFoundError:
            versions[pkg] = "missing"
    return versions


_MIGRATIONS: list[tuple[str, str]] = [
    (
        "001_initial",
        """
        CREATE TABLE IF NOT EXISTS datasets(id VARCHAR PRIMARY KEY, meta VARCHAR);
        CREATE TABLE IF NOT EXISTS runs(id VARCHAR PRIMARY KEY, result VARCHAR);
        CREATE TABLE IF NOT EXISTS trials(
            id UUID DEFAULT uuid(),
            run_id VARCHAR,
            created TIMESTAMP DEFAULT now()
        );
        """,
    ),
    (
        "002_institutional_foundation",
        """
        CREATE TABLE IF NOT EXISTS raw_receipts(
            sha256 VARCHAR PRIMARY KEY,
            filename VARCHAR,
            provider VARCHAR,
            segment VARCHAR,
            byte_size BIGINT,
            ingested_at VARCHAR
        );
        CREATE TABLE IF NOT EXISTS instruments(
            instrument_id VARCHAR PRIMARY KEY,
            exchange VARCHAR,
            segment VARCHAR,
            isin VARCHAR,
            symbol VARCHAR,
            sector VARCHAR,
            industry VARCHAR,
            lot_size INTEGER,
            multiplier DOUBLE,
            currency VARCHAR,
            meta VARCHAR
        );
        CREATE TABLE IF NOT EXISTS membership_intervals(
            universe_id VARCHAR,
            instrument_id VARCHAR,
            symbol VARCHAR,
            effective_from VARCHAR,
            effective_to VARCHAR,
            available_at VARCHAR,
            source VARCHAR,
            is_member BOOLEAN,
            PRIMARY KEY (universe_id, instrument_id, effective_from, available_at)
        );
        CREATE TABLE IF NOT EXISTS corporate_actions(
            instrument_id VARCHAR,
            symbol VARCHAR,
            ex_date VARCHAR,
            available_at VARCHAR,
            action_type VARCHAR,
            shares_per_old DOUBLE,
            cash_per_old DOUBLE,
            supported BOOLEAN,
            unsupported_reason VARCHAR,
            source VARCHAR,
            PRIMARY KEY (instrument_id, ex_date, action_type, available_at)
        );
        CREATE TABLE IF NOT EXISTS trial_registry(
            attempt_id VARCHAR PRIMARY KEY,
            config_id VARCHAR,
            run_id VARCHAR,
            dataset_id VARCHAR,
            strategy_id VARCHAR,
            status VARCHAR,
            seed BIGINT,
            code_version VARCHAR,
            params_json VARCHAR,
            error VARCHAR,
            created_at VARCHAR,
            finished_at VARCHAR
        );
        CREATE TABLE IF NOT EXISTS jobs(
            job_id VARCHAR PRIMARY KEY,
            kind VARCHAR,
            status VARCHAR,
            progress DOUBLE,
            message VARCHAR,
            payload_json VARCHAR,
            result_id VARCHAR,
            error VARCHAR,
            created_at VARCHAR,
            updated_at VARCHAR
        );
        CREATE TABLE IF NOT EXISTS reference_configs(
            key VARCHAR PRIMARY KEY,
            payload_json VARCHAR,
            updated_at VARCHAR
        );
        CREATE TABLE IF NOT EXISTS audit_log(
            id UUID DEFAULT uuid(),
            event_type VARCHAR,
            payload_json VARCHAR,
            created_at VARCHAR
        );
        """,
    ),
    (
        "003_institutional_registries",
        """
        CREATE TABLE IF NOT EXISTS calendar_registry(
            calendar_id VARCHAR PRIMARY KEY,
            exchange VARCHAR,
            market_segment VARCHAR,
            timezone VARCHAR,
            source_reference VARCHAR,
            retrieved_at VARCHAR,
            verification_status VARCHAR,
            coverage_start VARCHAR,
            coverage_end VARCHAR,
            content_hash VARCHAR,
            sessions_json VARCHAR
        );
        CREATE TABLE IF NOT EXISTS fee_schedule_registry(
            schedule_id VARCHAR PRIMARY KEY,
            version VARCHAR,
            exchange VARCHAR,
            segment VARCHAR,
            classification VARCHAR,
            effective_from VARCHAR,
            effective_to VARCHAR,
            cost_mode VARCHAR,
            source_reference VARCHAR,
            verification_status VARCHAR,
            payload_json VARCHAR,
            created_at VARCHAR
        );
        CREATE TABLE IF NOT EXISTS dataset_capabilities(
            dataset_key VARCHAR PRIMARY KEY,
            status VARCHAR,
            provenance_json VARCHAR,
            available_at VARCHAR,
            coverage_start VARCHAR,
            coverage_end VARCHAR,
            verification_status VARCHAR,
            updated_at VARCHAR
        );
        """,
    ),
    (
        "004_governance_validation_workspaces",
        """
        CREATE TABLE IF NOT EXISTS holdout_registry(
            dataset_id VARCHAR PRIMARY KEY,
            cutoff_date VARCHAR,
            holdout_fraction DOUBLE,
            locked BOOLEAN,
            unlock_count INTEGER,
            last_unlocked_at VARCHAR,
            last_unlocked_by VARCHAR,
            last_reason VARCHAR,
            created_at VARCHAR
        );
        CREATE TABLE IF NOT EXISTS validation_reports(
            report_id VARCHAR PRIMARY KEY,
            run_id VARCHAR,
            dataset_id VARCHAR,
            strategy_id VARCHAR,
            trial_count INTEGER,
            effective_trials DOUBLE,
            psr DOUBLE,
            dsr DOUBLE,
            pbo DOUBLE,
            holdout_used_count INTEGER,
            report_json VARCHAR,
            created_at VARCHAR
        );
        CREATE TABLE IF NOT EXISTS preregistrations(
            prereg_id VARCHAR PRIMARY KEY,
            strategy_id VARCHAR,
            dataset_id VARCHAR,
            hypothesis VARCHAR,
            success_criteria_json VARCHAR,
            planned_trials INTEGER,
            lock_hash VARCHAR,
            locked_at VARCHAR,
            deviations_json VARCHAR
        );
        CREATE TABLE IF NOT EXISTS dossiers(
            dossier_id VARCHAR PRIMARY KEY,
            strategy_id VARCHAR,
            version VARCHAR,
            stage VARCHAR,
            run_id VARCHAR,
            payload_json VARCHAR,
            updated_at VARCHAR
        );
        CREATE TABLE IF NOT EXISTS ic_decisions(
            decision_id VARCHAR PRIMARY KEY,
            dossier_id VARCHAR,
            strategy_id VARCHAR,
            from_stage VARCHAR,
            to_stage VARCHAR,
            verdict VARCHAR,
            reviewer_role VARCHAR,
            notes VARCHAR,
            evidence_refs_json VARCHAR,
            score_total DOUBLE,
            hard_blocks_json VARCHAR,
            created_at VARCHAR
        );
        CREATE TABLE IF NOT EXISTS research_journal(
            entry_id VARCHAR PRIMARY KEY,
            title VARCHAR,
            body VARCHAR,
            strategy_id VARCHAR,
            run_ids_json VARCHAR,
            tags_json VARCHAR,
            created_at VARCHAR
        );
        CREATE TABLE IF NOT EXISTS paper_observations(
            obs_id VARCHAR PRIMARY KEY,
            strategy_id VARCHAR,
            obs_date VARCHAR,
            realized_return DOUBLE,
            realized_ic DOUBLE,
            predicted_return DOUBLE,
            source VARCHAR,
            created_at VARCHAR
        );
        CREATE TABLE IF NOT EXISTS model_risk_register(
            model_id VARCHAR PRIMARY KEY,
            owner VARCHAR,
            version VARCHAR,
            assumptions VARCHAR,
            limitations VARCHAR,
            last_validated_at VARCHAR,
            status VARCHAR
        );
        CREATE TABLE IF NOT EXISTS workspaces(
            workspace_id VARCHAR PRIMARY KEY,
            name VARCHAR,
            layout_json VARCHAR,
            state_json VARCHAR,
            notes VARCHAR,
            updated_at VARCHAR
        );
        """,
    ),
    (
        "005_market_data_infrastructure",
        """
        CREATE TABLE IF NOT EXISTS instrument_master(
            internal_id VARCHAR PRIMARY KEY,
            isin VARCHAR,
            symbol VARCHAR,
            company_name VARCHAR,
            exchange VARCHAR,
            segment VARCHAR,
            instrument_type VARCHAR,
            upstox_key VARCHAR,
            sector VARCHAR,
            industry VARCHAR,
            sub_industry VARCHAR,
            market_cap_bucket VARCHAR,
            tick_size DOUBLE,
            lot_size INTEGER,
            expiry VARCHAR,
            active BOOLEAN,
            effective_from VARCHAR,
            effective_to VARCHAR,
            listing_date VARCHAR,
            previous_symbols_json VARCHAR,
            source_provenance VARCHAR,
            master_version VARCHAR,
            updated_at VARCHAR
        );
        CREATE TABLE IF NOT EXISTS universe_mappings(
            universe_id VARCHAR PRIMARY KEY,
            expected_count INTEGER,
            mapped_count INTEGER,
            unmapped_count INTEGER,
            ambiguous_count INTEGER,
            missing_history_count INTEGER,
            report_json VARCHAR,
            created_at VARCHAR
        );
        CREATE TABLE IF NOT EXISTS market_bars_catalog(
            instrument_id VARCHAR,
            symbol VARCHAR,
            exchange VARCHAR,
            segment VARCHAR,
            timeframe VARCHAR,
            year INTEGER,
            start_date VARCHAR,
            end_date VARCHAR,
            row_count INTEGER,
            adjustment VARCHAR,
            parquet_path VARCHAR,
            content_hash VARCHAR,
            source VARCHAR,
            ingested_at VARCHAR,
            PRIMARY KEY (instrument_id, timeframe, year)
        );
        CREATE TABLE IF NOT EXISTS data_quarantine(
            quarantine_id VARCHAR PRIMARY KEY,
            dataset_key VARCHAR,
            instrument_id VARCHAR,
            symbol VARCHAR,
            timestamp VARCHAR,
            timeframe VARCHAR,
            issue_type VARCHAR,
            raw_record_json VARCHAR,
            resolution VARCHAR,
            corrective_action VARCHAR,
            source VARCHAR,
            detected_at VARCHAR
        );
        CREATE TABLE IF NOT EXISTS data_reconciliation_log(
            recon_id VARCHAR PRIMARY KEY,
            recon_date VARCHAR,
            symbol VARCHAR,
            instrument_id VARCHAR,
            primary_source VARCHAR,
            primary_close DOUBLE,
            reference_source VARCHAR,
            reference_close DOUBLE,
            abs_diff DOUBLE,
            pct_diff DOUBLE,
            status VARCHAR,
            details_json VARCHAR,
            checked_at VARCHAR
        );
        CREATE TABLE IF NOT EXISTS download_jobs(
            job_id VARCHAR PRIMARY KEY,
            universe VARCHAR,
            timeframe VARCHAR,
            provider VARCHAR,
            start_date VARCHAR,
            end_date VARCHAR,
            status VARCHAR,
            total_instruments INTEGER,
            completed_instruments INTEGER,
            failed_instruments INTEGER,
            total_bars BIGINT,
            bytes_written BIGINT,
            current_instrument VARCHAR,
            throughput_bars_sec DOUBLE,
            eta_seconds DOUBLE,
            error_summary VARCHAR,
            config_json VARCHAR,
            started_at VARCHAR,
            updated_at VARCHAR
        );
        CREATE TABLE IF NOT EXISTS download_checkpoints(
            job_id VARCHAR,
            instrument_id VARCHAR,
            symbol VARCHAR,
            timeframe VARCHAR,
            chunk_start VARCHAR,
            chunk_end VARCHAR,
            status VARCHAR,
            bars INTEGER,
            receipt_sha256 VARCHAR,
            error VARCHAR,
            attempts INTEGER,
            updated_at VARCHAR,
            PRIMARY KEY (job_id, instrument_id, timeframe, chunk_start, chunk_end)
        );
        CREATE TABLE IF NOT EXISTS macro_series(
            series_id VARCHAR,
            date VARCHAR,
            value DOUBLE,
            available_at VARCHAR,
            source VARCHAR,
            PRIMARY KEY (series_id, date)
        );
        CREATE TABLE IF NOT EXISTS fii_dii_flows(
            date VARCHAR PRIMARY KEY,
            fii_net_cr DOUBLE,
            dii_net_cr DOUBLE,
            fii_fut_idx_long DOUBLE,
            fii_fut_idx_short DOUBLE,
            fii_fut_stk_long DOUBLE,
            fii_fut_stk_short DOUBLE,
            available_at VARCHAR,
            source VARCHAR
        );
        CREATE TABLE IF NOT EXISTS fno_bhav_oi(
            date VARCHAR,
            symbol VARCHAR,
            instrument_type VARCHAR,
            expiry VARCHAR,
            open DOUBLE,
            high DOUBLE,
            low DOUBLE,
            close DOUBLE,
            settle_pr DOUBLE,
            contracts DOUBLE,
            oi DOUBLE,
            chg_oi DOUBLE,
            lot_size INTEGER,
            spot_close DOUBLE,
            available_at VARCHAR,
            source VARCHAR,
            PRIMARY KEY (date, symbol, instrument_type, expiry)
        );
        CREATE TABLE IF NOT EXISTS delivery_daily(
            date VARCHAR,
            symbol VARCHAR,
            series VARCHAR,
            ttl_trd_qty DOUBLE,
            deliv_qty DOUBLE,
            deliv_per DOUBLE,
            available_at VARCHAR,
            source VARCHAR,
            PRIMARY KEY (date, symbol, series)
        );
        """,
    ),
    (
        "006_p0_institutional_repairs",
        """
        CREATE TABLE IF NOT EXISTS fno_participant_positions(
            session_date VARCHAR,
            participant VARCHAR,
            instrument_category VARCHAR,
            metric_kind VARCHAR,
            long_contracts DOUBLE,
            short_contracts DOUBLE,
            net_contracts DOUBLE,
            unit VARCHAR DEFAULT 'contracts',
            vintage_id VARCHAR,
            source VARCHAR,
            published_at VARCHAR,
            first_seen_at VARCHAR,
            fetched_at VARCHAR,
            available_at VARCHAR,
            raw_sha256 VARCHAR,
            PRIMARY KEY (session_date, participant, instrument_category, metric_kind, vintage_id, source)
        );
        CREATE TABLE IF NOT EXISTS fii_dii_cash_flows(
            session_date VARCHAR,
            venue_scope VARCHAR,
            investor_category VARCHAR,
            gross_buy_cr DOUBLE,
            gross_sell_cr DOUBLE,
            net_cr DOUBLE,
            currency VARCHAR DEFAULT 'INR',
            scale VARCHAR DEFAULT 'crore',
            frequency VARCHAR,
            provisional_status VARCHAR,
            source VARCHAR,
            release_evidence VARCHAR,
            published_at VARCHAR,
            first_seen_at VARCHAR,
            fetched_at VARCHAR,
            available_at VARCHAR,
            raw_sha256 VARCHAR,
            vintage_id VARCHAR,
            quality_disposition VARCHAR DEFAULT 'VALID',
            PRIMARY KEY (session_date, venue_scope, investor_category, frequency, source, vintage_id)
        );
        CREATE TABLE IF NOT EXISTS macro_observations(
            series_id VARCHAR,
            observation_date VARCHAR,
            period_start VARCHAR,
            period_end VARCHAR,
            effective_date VARCHAR,
            value DOUBLE,
            unit VARCHAR,
            frequency VARCHAR,
            nominal_currency VARCHAR,
            provisional_status VARCHAR,
            source VARCHAR,
            source_id VARCHAR,
            source_url VARCHAR,
            calendar VARCHAR,
            published_at VARCHAR,
            first_seen_at VARCHAR,
            fetched_at VARCHAR,
            available_at VARCHAR,
            vintage_id VARCHAR,
            raw_sha256 VARCHAR,
            release_evidence VARCHAR,
            quality_disposition VARCHAR DEFAULT 'VALID',
            regime_notes VARCHAR,
            PRIMARY KEY (series_id, observation_date, source_id, vintage_id, raw_sha256)
        );
        CREATE TABLE IF NOT EXISTS index_valuations(
            index_name VARCHAR,
            session_date VARCHAR,
            pe DOUBLE,
            pb DOUBLE,
            div_yield DOUBLE,
            frequency VARCHAR,
            source VARCHAR,
            source_id VARCHAR,
            source_url VARCHAR,
            published_at VARCHAR,
            first_seen_at VARCHAR,
            fetched_at VARCHAR,
            available_at VARCHAR,
            vintage_id VARCHAR,
            raw_sha256 VARCHAR,
            quality_disposition VARCHAR DEFAULT 'REFERENCE_ONLY',
            methodology_notes VARCHAR,
            PRIMARY KEY (index_name, session_date, source_id, vintage_id, raw_sha256)
        );
        CREATE TABLE IF NOT EXISTS reference_bundle_imports(
            bundle_id VARCHAR PRIMARY KEY,
            bundle_name VARCHAR,
            snapshot_date VARCHAR,
            observations_sha256 VARCHAR,
            manifest_sha256 VARCHAR,
            coverage_match BOOLEAN,
            total_rows INTEGER,
            valid_rows INTEGER,
            rejected_rows INTEGER,
            usage_policy VARCHAR,
            manifest_json VARCHAR,
            coverage_report_json VARCHAR,
            imported_at VARCHAR
        );
        CREATE TABLE IF NOT EXISTS staged_observations(
            bundle_id VARCHAR,
            series_id VARCHAR,
            observation_date VARCHAR,
            value DOUBLE,
            unit VARCHAR,
            frequency VARCHAR,
            source_id VARCHAR,
            source_url VARCHAR,
            raw_sha256 VARCHAR,
            validation_status VARCHAR,
            rejection_reason VARCHAR,
            staged_at VARCHAR,
            PRIMARY KEY (bundle_id, series_id, observation_date)
        );
        CREATE TABLE IF NOT EXISTS data_revisions(
            revision_id VARCHAR PRIMARY KEY,
            domain VARCHAR,
            change_type VARCHAR,
            summary_json VARCHAR,
            created_at VARCHAR
        );
        """,
    ),
    (
        "007_feed_scheduler_state",
        """
        CREATE TABLE IF NOT EXISTS feed_sync_state(
            feed_key VARCHAR,
            source_key VARCHAR,
            instrument_id VARCHAR,
            timeframe VARCHAR,
            frequency VARCHAR,
            last_attempt_at VARCHAR,
            last_success_at VARCHAR,
            latest_actual_obs VARCHAR,
            next_run_at VARCHAR,
            status VARCHAR,
            failure_kind VARCHAR,
            last_error VARCHAR,
            rows_added BIGINT,
            missed_periods_recovered INTEGER,
            details_json VARCHAR,
            updated_at VARCHAR,
            PRIMARY KEY (feed_key, source_key, instrument_id, timeframe)
        );
        CREATE TABLE IF NOT EXISTS scheduler_runs(
            run_id VARCHAR PRIMARY KEY,
            trigger_kind VARCHAR,
            started_at VARCHAR,
            finished_at VARCHAR,
            status VARCHAR,
            feeds_attempted INTEGER,
            feeds_succeeded INTEGER,
            feeds_failed INTEGER,
            missed_recovered INTEGER,
            summary_json VARCHAR
        );
        """,
    ),
    (
        "008_research_explorer_learning",
        """
        CREATE TABLE IF NOT EXISTS research_runs(
            run_id VARCHAR PRIMARY KEY,
            question VARCHAR,
            intent VARCHAR,
            plan_json VARCHAR,
            result_json VARCHAR,
            model_version VARCHAR,
            planner_mode VARCHAR,
            status VARCHAR,
            queried_at_ist VARCHAR,
            created_at VARCHAR
        );
        CREATE TABLE IF NOT EXISTS web_evidence_cache(
            evidence_id VARCHAR PRIMARY KEY,
            query VARCHAR,
            url VARCHAR,
            normalized_url VARCHAR,
            publisher VARCHAR,
            title VARCHAR,
            retrieval_path VARCHAR,
            retrieved_at VARCHAR,
            published_at VARCHAR,
            publication_date_known BOOLEAN,
            observation_period VARCHAR,
            page_or_table_ref VARCHAR,
            passage_excerpt VARCHAR,
            figure_vs_commentary VARCHAR,
            raw_sha256 VARCHAR,
            cache_path VARCHAR,
            state VARCHAR,
            eligible_for_numerical_analysis BOOLEAN,
            rejection_reason VARCHAR,
            changed_from_sha256 VARCHAR
        );
        CREATE TABLE IF NOT EXISTS research_feedback(
            feedback_id VARCHAR PRIMARY KEY,
            run_id VARCHAR,
            disputed_claim VARCHAR,
            expected_correction VARCHAR,
            evidence_ref VARCHAR,
            category VARCHAR,
            question VARCHAR,
            model_version VARCHAR,
            review_state VARCHAR,
            reviewer_role VARCHAR,
            review_notes VARCHAR,
            split VARCHAR,
            duplicate_group VARCHAR,
            submitted_at VARCHAR,
            reviewed_at VARCHAR
        );
        CREATE TABLE IF NOT EXISTS training_examples(
            example_id VARCHAR PRIMARY KEY,
            feedback_id VARCHAR,
            category VARCHAR,
            prompt VARCHAR,
            ideal_response_json VARCHAR,
            evidence_ref VARCHAR,
            split VARCHAR,
            duplicate_group VARCHAR,
            approved_by VARCHAR,
            exported_count INTEGER,
            created_at VARCHAR,
            last_exported_at VARCHAR
        );
        CREATE TABLE IF NOT EXISTS learning_events(
            event_id VARCHAR PRIMARY KEY,
            event_type VARCHAR,
            details_json VARCHAR,
            created_at VARCHAR
        );
        CREATE TABLE IF NOT EXISTS eval_baselines(
            eval_id VARCHAR PRIMARY KEY,
            suite_name VARCHAR,
            model_version VARCHAR,
            total_cases INTEGER,
            passed_cases INTEGER,
            failure_counts_json VARCHAR,
            metrics_json VARCHAR,
            split VARCHAR,
            created_at VARCHAR
        );
        """,
    ),
]


_MIGRATION_LOCK = threading.Lock()


def apply_migrations(db: duckdb.DuckDBPyConnection) -> list[str]:
    with _MIGRATION_LOCK:
        db.execute(
            "CREATE TABLE IF NOT EXISTS schema_migrations(version VARCHAR PRIMARY KEY, applied_at VARCHAR)"
        )
        applied_rows = {r[0] for r in db.execute("SELECT version FROM schema_migrations").fetchall()}
        newly_applied: list[str] = []
        for version, ddl in _MIGRATIONS:
            if version in applied_rows:
                continue
            db.execute("BEGIN TRANSACTION")
            try:
                for stmt in ddl.strip().split(";"):
                    sql = stmt.strip()
                    if sql:
                        db.execute(sql)
                db.execute(
                    "INSERT INTO schema_migrations VALUES (?, ?)",
                    [version, datetime.now(UTC).isoformat()],
                )
                db.execute("COMMIT")
                newly_applied.append(version)
            except Exception:
                db.execute("ROLLBACK")
                raise
        return newly_applied


def connect(root: Path | None = None) -> duckdb.DuckDBPyConnection:
    target_root = Path(root) if root is not None else get_root()
    target_root.mkdir(parents=True, exist_ok=True)
    db = duckdb.connect(str(target_root / "catalog.duckdb"))
    apply_migrations(db)
    return db


def save_raw_receipt(
    raw_bytes: bytes,
    filename: str,
    *,
    provider: str = "upload",
    segment: str = "NSE_EQ",
    root: Path | None = None,
) -> dict[str, Any]:
    target_root = Path(root) if root is not None else get_root()
    receipts_dir = target_root / "raw_receipts"
    receipts_dir.mkdir(parents=True, exist_ok=True)
    sha = digest_bytes(raw_bytes)
    dest = receipts_dir / f"{sha}.raw"
    if dest.exists():
        if dest.read_bytes() != raw_bytes:
            raise ValueError(f"Immutable raw receipt digest collision on {sha}")
    else:
        with tempfile.NamedTemporaryFile(dir=receipts_dir, delete=False) as tmp:
            tmp_path = Path(tmp.name)
            tmp.write(raw_bytes)
            tmp.flush()
            os.fsync(tmp.fileno())
        try:
            os.link(tmp_path, dest)
        except FileExistsError:
            if dest.read_bytes() != raw_bytes:
                raise ValueError(f"Immutable raw receipt digest collision on {sha}")
        finally:
            tmp_path.unlink(missing_ok=True)
    ingested_at = datetime.now(UTC).isoformat()
    with connect(target_root) as db:
        db.execute(
            "INSERT INTO raw_receipts VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT DO NOTHING",
            [sha, filename, provider, segment, len(raw_bytes), ingested_at],
        )
    return {
        "sha256": sha,
        "path": str(dest),
        "byte_size": len(raw_bytes),
        "ingested_at": ingested_at,
    }


def _safe_partition_token(raw: str) -> str:
    cleaned = "".join(ch if ch.isalnum() or ch in ("-", "_") else "_" for ch in str(raw))
    return cleaned or "unknown"


def write_partitioned_snapshot(
    bars: pd.DataFrame,
    key: str,
    *,
    provider: str = "upload",
    segment: str = "NSE_EQ",
    partition_date: str = "multi",
    root: Path | None = None,
) -> dict[str, str]:
    """Write an immutable Parquet snapshot partitioned by provider/segment/date and link flat compatibility path."""
    target_root = Path(root) if root is not None else get_root()
    target_root.mkdir(parents=True, exist_ok=True)
    part_dir = (
        target_root
        / "snapshots"
        / f"provider={_safe_partition_token(provider)}"
        / f"segment={_safe_partition_token(segment)}"
        / f"date={_safe_partition_token(partition_date)}"
    )
    part_dir.mkdir(parents=True, exist_ok=True)
    part_path = part_dir / f"{key}.parquet"
    flat_path = target_root / f"{key}.parquet"

    if not part_path.exists():
        with tempfile.NamedTemporaryFile(dir=part_dir, suffix=".parquet", delete=False) as tmp:
            tmp_name = Path(tmp.name)
        try:
            bars.to_parquet(tmp_name, index=False)
            try:
                os.link(tmp_name, part_path)
            except FileExistsError:
                pass
        finally:
            tmp_name.unlink(missing_ok=True)

    if not flat_path.exists():
        try:
            os.link(part_path, flat_path)
        except OSError:
            with tempfile.NamedTemporaryFile(dir=target_root, suffix=".parquet", delete=False) as tmp:
                tmp_name = Path(tmp.name)
            try:
                bars.to_parquet(tmp_name, index=False)
                os.replace(tmp_name, flat_path)
            finally:
                tmp_name.unlink(missing_ok=True)

    return {"partition_path": str(part_path), "flat_path": str(flat_path)}


def record_data_revision(
    domain: str,
    change_type: str,
    summary: dict[str, Any],
    *,
    revision_id: str | None = None,
    root: Path | None = None,
) -> str:
    """Append an immutable revision entry when datasets, auxiliary inputs, or migrations change."""
    import json

    now_iso = datetime.now(UTC).isoformat()
    payload = json.dumps(summary, sort_keys=True, default=str)
    rev_id = revision_id or digest_bytes(f"{domain}|{change_type}|{payload}|{now_iso}".encode())[:24]
    with connect(root) as db:
        db.execute(
            "INSERT OR IGNORE INTO data_revisions VALUES (?, ?, ?, ?, ?)",
            [rev_id, domain, change_type, payload, now_iso],
        )
    return rev_id


def get_data_revision_token(root: Path | None = None) -> str:
    """Compute a deterministic revision token representing current data & auxiliary input state."""
    import json

    with connect(root) as db:
        revs = db.execute(
            "SELECT revision_id, domain, change_type FROM data_revisions ORDER BY created_at, revision_id"
        ).fetchall()
        counts = {
            "fii_cash": db.execute(
                "SELECT count(*), coalesce(max(fetched_at), '') FROM fii_dii_cash_flows"
            ).fetchone(),
            "fii_legacy": db.execute("SELECT count(*) FROM fii_dii_flows").fetchone(),
            "fno_part": db.execute(
                "SELECT count(*), coalesce(max(fetched_at), '') FROM fno_participant_positions"
            ).fetchone(),
            "macro_obs": db.execute(
                "SELECT count(*), coalesce(max(fetched_at), '') FROM macro_observations"
            ).fetchone(),
            "macro_legacy": db.execute("SELECT count(*) FROM macro_series").fetchone(),
            "fno_bhav": db.execute("SELECT count(*) FROM fno_bhav_oi").fetchone(),
            "membership": db.execute(
                "SELECT count(*), coalesce(max(available_at), '') FROM membership_intervals"
            ).fetchone(),
        }
    token_obj = {
        "revisions": [list(r) for r in revs],
        "counts": {k: list(v) if v else [] for k, v in counts.items()},
    }
    return digest_bytes(json.dumps(token_obj, sort_keys=True).encode())[:24]

