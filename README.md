# ATI Local Runtime

Local strategy execution, account and order management, market data, risk controls,
reports and a browser console. Strategy specifications use a shared execution engine.

## Public delivery status

The reviewed public broker profiles are Sim, IBKR Paper, Alpaca Paper, OKX Demo,
and ProjectX dry-run/read-only. Source availability does not enable live execution.

## Source and usage terms

Publication preparation is in progress. Personal use with one's own funds and
accounts is intended to be free. Institutional production use and external
commercial services require a separate license. Final license text and a reviewed
standalone installation guide must be provided before public release.

The web console is maintained in the `frontend` submodule. Local runtime source is
under `src`, container definitions under `docker`, and public user guides under `docs`.

## Development

Python dependencies are declared in `requirements.txt`; the console uses React,
TypeScript and Vite. Broker access and third-party data require the user's own
credentials and applicable permissions. Do not commit credentials or local data.
