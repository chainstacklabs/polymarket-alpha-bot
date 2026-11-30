# AGENTS.md

> Polymarket alpha detection platform. LLM pipeline groups related markets, extracts logical implications, and builds covering portfolios (hedged positions via contrapositive logic). Next.js dashboard with real-time price tracking and position management.

Trades against Polymarket V2 (pUSD collateral, official `polymarket-client` SDK, EIP-712 domain version "2") via per-user deposit wallets (signature type 3): each user supplies an EOA key + a Relayer API key, the deposit wallet is deployed gaslessly, and the relayer pays gas. Legacy V1 was retired on 2026-04-28; for archaeology see the `v1-final` git tag.

Two market protocols trade side by side (Gamma `version`): **v1** CTF markets (trading IDs `clobTokenIds`, balances on the CTF, orders on CTF Exchange V2, domain "2") and **v2** Polymarket Protocol V2 markets from 2026-11-23 (IDs `positionIds`, balances on the PositionManager, orders on ExchangeV3, domain "3"). The SDK routes orders and split/merge for both; pick IDs with `core/markets.py:outcome_token_ids()` and record each leg's `*_protocol` so balances are read from the right ledger. Positions on the same market share one wallet balance: each leg's `*_shares` decides its part (`allocate_shared` in `core/positions/service.py`). Each position is tagged with the deposit wallet its split filled (`wallet`, read once from the split receipt); only the current wallet's positions are listed or share balances.

Polymarket auto-redeems resolved positions in deposit wallets (SDK `auto_redeem_operator`, seen paying out ~40 s after resolution), so tokens can vanish without the app doing anything. A leg whose market resolved on-chain (`PositionService.leg_payout_rates`; Gamma's `closed` lags) is valued at its payout on the shares the position still claims; `POST /positions/{id}/redeem` covers the case where auto-redeem hasn't run.

## Critical Rules

- **Use `uv` exclusively** — never pip, never conda
- **Use `polars`** — never pandas
- **Experiments are independent** — no imports from `backend/`
- **Run backend Python from `backend/`** — `cd backend && uv run ...`
- **`load_dotenv()` before imports** in `server/main.py` (E402 ignored by ruff for this file)
- **Bump `VALIDATION_PROMPT_VERSION`** in `core/steps/validate.py` when the validation prompt changes, so cached verdicts are re-checked
- **Only parsed LLM replies are cached** (implications and validation verdicts, valid or invalid); a failed call caches nothing, so the next run retries it
- **Portfolio math lives in `core/portfolio_metrics.py`**, shared by the pipeline and the live price path: legs priced at the ask, taker fees per share, tiers by net return after fees plus a liquidity floor

## Hooks

Claude hooks auto-run on every Write/Edit:

- **PreToolUse guard** — blocks edits to `.env`, `data/`, `*.key`, `*.pem`, `*.secret`
- **PostToolUse lint** — ruff format+check (Python), prettier+eslint (TypeScript/CSS). Unfixable errors surface as blocking messages.

## Git

- Format: `<type>: <description>` (feat, fix, docs, refactor, chore)
- Never commit: API keys, `/data` contents, `.env`
