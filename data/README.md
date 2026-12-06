# Nifty 200 watchlist collection

Run from the repository root with Python 3.11 or later.

    export PYTHONPATH=src
    python -m quantdesk.data.universe sync --feed seed
    python -m quantdesk.data.universe export --feed seed > private-data/watchlist.csv
    python -m quantdesk.data.universe sync
    python -m quantdesk.data.universe export > private-data/official-watchlist.csv

The first command initializes private-data/nifty200.sqlite offline from the bundled CSV.
The starter list is a public third-party snapshot from sac-1999/trading, file
ind_nifty200list.csv, Git blob ee0a8df904ff9941b6698834b306dec08abdc650.
Its effective date is unknown. Use it for instrument selection and pipeline testing.

The default sync requests one constituent CSV from the NSE archive. If the request
or validation fails, it tries the Nifty Indices download once and records the
successful source URL. If both fail, it reports the reason for each. Schedule this command daily on your machine to build an
observation history. Successful syncs are cached for 24 hours. Failed attempts
can be retried after an hour. The previous receipt remains available offline.
A successful sync validates 200 unique symbols and ISINs before committing the
raw CSV, its SHA-256 and normalized rows in one database transaction.

Export includes observation time, source URL, industry and Upstox instrument key.
Use the ISIN with quantdesk.data.capture for selected stocks. Export itself
makes zero broker requests. Use export --day YYYY-MM-DD for an observed IST
date. Observation times record receipt and do not establish reconstitution
effective dates. A current snapshot alone cannot supply historical daily
membership, corporate actions or a complete quantdesk research manifest.
