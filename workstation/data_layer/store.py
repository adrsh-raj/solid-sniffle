"""DuckDB transactional store, schema migrations, raw receipts, and partitioned Parquet snapshots."""
from __future__ import annotations

import hashlib
import importlib.metadata
import os
import sys
import tempfile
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
]


def apply_migrations(db: duckdb.DuckDBPyConnection) -> list[str]:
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
