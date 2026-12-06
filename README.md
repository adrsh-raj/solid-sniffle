# Quantdesk

A daily NSE equity research platform under development. The initial mandate is long-only historical Nifty 200 equities with weekly rebalancing. Upstox is the market-data provider.

- [Architecture and acceptance milestones](ARCHITECTURE.md)
- [Quant strategy design brief](docs/design/Astra_Design_Brief_Quant_Strategy.pdf)
- [Hedge fund system design guide](docs/design/Astra_Hedge_Fund_System_Design_Guide.pdf)
- [Research mandate](configs/mandate.toml)

## First data-layer check

Requires Python 3.11 or newer; the initial module uses only the standard library.

    PYTHONPATH=src python -m unittest discover -s tests -v

To inspect an Upstox daily response saved outside Git, supply the time the response was received, including a UTC offset:

    PYTHONPATH=src python -m quantdesk.data.upstox response.json --received-at 2026-12-06T12:00:00+05:30

The command reports observed sessions, duplicate checks and a source fingerprint. A later historical download establishes its own receipt time; historical decision-time availability needs separate evidence.
