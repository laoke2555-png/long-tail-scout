# Solana Long-Tail Scout

An AI research agent for Solana DEX pools, built for the Superteam ×
CoinGecko **Long Tail** hackathon (AI Agents track).

It scans Solana trending pools via the CoinGecko API, scores them on
momentum + liquidity depth + turnover + participation, flags the risks
(new pool, thin liquidity, distress, supply overhang, sell pressure),
writes a research brief per pick, paper-trades the picks in a local
ledger, and backtests the same scoring rule on 90 days of real prices —
with fees, slippage, and the losers left in.

## Run it

```bash
python3 scout.py all        # fetch + score + brief + backtest + ledger + report
```

Or step by step: `fetch`, `score`, `brief`, `ledger`, `backtest`,
`backtest_pools` (needs an API key), `report`. Python 3.12+ (no
3.13-only syntax), standard library only — no dependencies to install.

Outputs: `out/scores.json`, `out/briefs/*.md`, `out/backtest.json`,
`out/backtest_pools.json` (keyed), `out/report.html` (self-contained,
open it in a browser), `data/ledger.json`. Every API response is
cached under `data/` with its fetch time, so every number in the
report can be traced to a response.

## Optional API key

Without a key the scout runs in keyless mode (trending pools +
market data). With a CoinGecko API key it also scans new pools and can
use pool-level OHLCV and token info:

```bash
export COINGECKO_API_KEY=your_key_here   # demo key by default
# export COINGECKO_API_KEY_TYPE=pro     # for a Pro/Analyst plan key
python3 scout.py all
```

Never commit a key: `.env.example` shows the variable name only, and
the key is never written to any cache file.

**Keyed mode verified 2026-12-09 with a complimentary Analyst key.**
The Analyst key is a **Pro key**: it must be used on the Pro host
(`pro-api.coingecko.com`, header `x-cg-pro-api-key`,
`COINGECKO_API_KEY_TYPE=pro`). Sent to the public host as a demo key
it is rejected with HTTP 400, error 10010 ("change your root URL …
to pro-api.coingecko.com"). With the Pro host, all four previously
blocked endpoints work: `new_pools` (20 pools), pool OHLCV
(`/onchain/networks/solana/pools/{address}/ohlcv/day`, rows newest-first
as `[ts, open, high, low, close, volume]`), token info (needs the raw
mint address — the `solana_` prefix in pool relationships 404s), and
`onchain/search/pools`.

## How CoinGecko API is used

- **Live scan:** `GET /onchain/networks/solana/trending_pools` — the
  20 pools with the most momentum on Solana right now; price changes
  (1h/6h/24h), 24h volume, reserves, buy/sell counts and unique
  traders drive the score. With a key, `new_pools` joins the universe.
- **Backtest:** `GET /coins/markets?category=solana-ecosystem` builds
  the long-tail universe ($1M–$500M market cap); `GET
  /coins/{id}/market_chart?days=90` supplies the daily closes the rule
  is tested on. **Backtest 2 (keyed):** `GET
  /onchain/networks/solana/pools/{address}/ohlcv/day` supplies
  pool-level daily closes, so the same rule is also tested on pools —
  including tokens that never got listed and pools that crashed 90%+,
  the losers the listed-coins backtest cannot see. Latest run
  (2026-12-09, 46-day effective window): listed-coins backtest $734.83
  (−26.5%, max drawdown 26.5%, 5 trades, 0W/2L) vs buy-and-hold SOL
  $603.62; pool backtest $2,170.14 (+117.0%) — read the fine print in
  STRATEGY.md before quoting that number: the gain is mostly
  unrealised mark-to-market on two open positions (QI $1,241.85, ACT
  $462.29 of the $2,170 final value), closed round trips are 1W/2L, and
  the window is dominated by one pool that went 106.9x from its launch
  price. No profit is claimed anywhere.
- **Attribution:** data is CoinGecko API data; the report footer and
  every brief say so, with a link to coingecko.com/api.
- Rate limits are respected (2.1 s between calls keyless, one retry on
  429). The free tier is enough for the whole pipeline: ~20 calls.

## How Solana is used

- The entire product is about Solana: its DEX pools (Raydium, Orca,
  PumpSwap, …), its tokens, its onchain liquidity. Pool identity is
  the Solana pool address; prices are quoted in SOL and USD; the
  paper ledger tracks positions by Solana pool address.
- The scout's Solana integration is data-level (onchain pool and token
  data) rather than transaction-level: it is a research agent, and the
  competition's own FAQ says paper trading is fine. A wallet-connected
  execution step is a future extension, not a pretence in this build.

## Files

- `scout.py` — the whole agent (stdlib only, deterministic on cache)
- `STRATEGY.md` — scoring rules, backtest design, honest limits
- `data/` — cached CoinGecko responses with fetch times
- `out/` — scores, briefs, backtest result, HTML report

## Status

Working end-to-end with the Analyst API key (verified 2026-12-09, live
CoinGecko data, Pro host). Latest keyed scan (2026-12-09 23:19 UTC):
20 trending pools, 13 picks; paper ledger $2,300 in, marked −2.9%
(−$66.77; RUMORS fell 77% in hours). Demo video (`demo-video.mp4`)
and screenshots (`out/screenshots/`) are ready locally; still to do:
the Superteam submission itself (deadline 2026-12-15 23:59 UTC).
