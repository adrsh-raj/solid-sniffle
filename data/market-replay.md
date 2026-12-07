# Historical market replay

From the repository root run the following with Python 3.11+. The archive mode downloads three pinned public mirrors, verifies their Git object digests, and keeps raw bytes and UTC receipt times locally. A cached rerun needs no network.

    export PYTHONPATH=src
    python3 -m quantdesk.market_replay archive > gold-and-usdinr.json
    python3 tests/market/check_archive.py

The report uses the December 2025 MCX GOLD contract and two archived NSE settlement files for the August 2026 USDINR contract. USDINR uses 1,000 USD per lot. The settlement difference measures the cumulative change between observations. Gold counts sessions with a prior five-observation upward price change and measures the next observed traded session's open-to-close move. A recorded zero-volume session resets the signal window. Missing calendar sessions remain unverified. Interpret reported price points as a historical diagnostic. Execution, spreads, tender cutoffs, rolls, margin, fees and a validated trading edge require further evidence.

## Upstox daily replay

Set UPSTOX_ACCESS_TOKEN locally, then select completed dates and exact keys. Use keys for contracts valid in the window from a dated instrument master. V3 coverage for an expired contract can be unavailable. The collector reports failure when the provider rejects the range or returns no usable data. Use one supported date window per run.

    python3 -m quantdesk.market_replay upstox 2025-01-01 2025-01-31 'NSE_EQ|INE009A01021'
    python3 -m quantdesk.market_replay upstox 2025-01-01 2025-01-31 --industry 'Financial Services'

Supply multiple explicit keys for a custom group across supported segments. Use --nifty200 for the full latest official snapshot; both snapshot selectors require a successful official universe sync. These are fixed-basket price diagnostics. A historical universe study requires membership and classifications known on every decision date. Replay uses unadjusted provider values as delivered and makes no dividend or split correction. Requests are sequential. Successful completed ranges persist across failures, so retrying the same range reuses prior receipts. Never commit the private SQLite cache or access token.

Archive sources: [MCX GOLD mirrored bhavcopy](https://github.com/kunalAgarwal35/mcx-gold-backtest/blob/53eab6e0f7bc628dd1817f1d6f08a2358960a828/gold_bhavcopy.csv), [2 July currency settlement archive](https://github.com/LodhaJay/web-scraping-project/tree/2e764d07ce0d0d507e07ee9ad61f1608a2e4b734/data/raw/nse_reports), [29 July currency settlement archive](https://github.com/prakharyadav128/FNO-Research/tree/92fe2127f4070f6e489f794b6799ed205cc31d77/data/raw/settlement), [NSE currency contract specifications](https://www.nseindia.com/static/products-services/currency-derivatives-contract-specification-inr).
