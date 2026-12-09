# Statistical Validation & Anti-Overfitting Framework

QuantDesk treats backtests with default skepticism. Every run and parameter search enters the persistent global DuckDB trial registry (`trial_registry`), independent of UI workspaces.

## Mathematical Definitions (`workstation/validation/statistics.py`)

### Non-Annualised Sharpe
$$\widehat{SR} = \frac{\bar{r}}{s_r}$$
All deflation, PSR, and PBO formulas operate on non-annualised per-bar Sharpe ratios before scaling by $\sqrt{252}$ for display.

### Probabilistic Sharpe Ratio (PSR)
$$\widehat{PSR}(SR^*) = \Phi\left(\frac{(\widehat{SR} - SR^*) \sqrt{T - 1}}{\sqrt{1 - \hat{\gamma}_3 \widehat{SR} + \frac{\hat{\gamma}_4 - 1}{4} \widehat{SR}^2}}\right)$$
- Uses **non-excess Pearson kurtosis** $\hat{\gamma}_4$ (`kurtosis(..., fisher=False)` = `3.0` for Normal) so $(\hat{\gamma}_4 - 1)/4 = 0.5$ under Gaussian returns.

### Deflated Sharpe Ratio (DSR)
Accounts for the total trial budget $N$ (with eigenvalue effective trial correction):
$$SR^* = \sigma_{SR}\left[(1 - \gamma)\Phi^{-1}\left(1 - \frac{1}{N}\right) + \gamma\Phi^{-1}\left(1 - \frac{1}{N e}\right)\right], \quad \gamma \approx 0.5772$$

### Probability of Backtest Overfitting (CSCV PBO)
Combinatorially Symmetric Cross-Validation partitions returns into an even number of chronological blocks $S$, selects the in-sample optimal candidate on every $\binom{S}{S/2}$ training half, computes its out-of-sample logit $\lambda_c = \ln\left(\frac{r_c}{1 - r_c}\right)$, and reports $P(\lambda_c \le 0)$.

## Leakage Controls
- **Purged & Embargoed K-Fold / CPCV (`cv.py`)**: removes training samples whose `[i, i + label_horizon]` overlaps test bounds, plus post-test `embargo_bars`. All feature scaling and Ridge/PCA fits execute strictly inside each training fold.
- **Locked Final Holdout (`holdout.py`)**: reserves chronological tail rows in DuckDB `holdout_registry`. Endpoints refuse `include_holdout=true` before an audited unlock (`POST /api/validation/holdout/unlock`) and surface `HOLDOUT USED N TIMES` + `HOLDOUT_CONTAMINATION` warnings.
- **Monte Carlo & Placebos (`monte_carlo.py`)**: stationary Politis-Romano block bootstrap, trade P&L reshuffle, matched-exposure random timing, signal permutation, time-shift, and sector-label scrambling.
