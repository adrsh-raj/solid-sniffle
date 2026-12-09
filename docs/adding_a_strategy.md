# Adding a Strategy Plugin (`workstation/signals/`)

Every strategy in QuantDesk implements `StrategyPlugin` (`workstation/signals/base.py`) so Signal Lab diagnostics, Portfolio Construction, Validation, IC Dossiers, and the Terminal UI discover it uniformly without glue code.

## Required Contract Checklist
1. **Metadata**: unique `strategy_id` (`S21+`), `name`, semantic `version`, Pydantic `params_schema`, `ClassVar` `search_space`, `hypothesis`, `economic_rationale`, `formulas`, `required_datasets`, `optional_datasets`, `warmup_bars`, `holding_horizon`, `execution_timing`, `supported_position_modes`, `output_type` (`rank`, `target`, `overlay`, `sleeve`), `failure_conditions`, `capacity_notes`.
2. **Causal Fitting & Missing Data**:
   - `fit` / normalization / regression must strictly use observations with `available_at <= decision_time` (`<= t`).
   - Do **not** replace missing optional data (`fii_dii`, `results_calendar`, `macro`, `open_interest`, historical Nifty constituents) with synthetic stubs; return `available=False` with `"NEEDS DATA: <dataset>"`.
   - Enforce Section 20.1 (`short_leg_policy_applies = True`): clamp negative asset weights in `LONG_ONLY` mode unless explicitly in `FUTURES` or `INTRADAY` mode.
3. **Register & Document**:
   - Export in `workstation/signals/registry.py` (`STRATEGY_REGISTRY`).
   - Write `docs/strategies/Sxx.md` documenting hypothesis, counterparty, formulas, parameters, failure modes, and data needs.
   - Add automated unit tests covering planted effect, multi-seed null behavior, prefix invariance (future-mutation parity), missing data blocking, and API integration.
