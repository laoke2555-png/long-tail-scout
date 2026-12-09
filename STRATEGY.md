# Strategy: Solana Long-Tail Scout

## What the scout does

It watches Solana DEX pools through the CoinGecko API and answers one
question a trader actually asks: *of the pools everyone is suddenly
trading, which ones have real depth behind the move — and what could go
wrong?* It never claims a winner. It ranks, it flags risk, it writes a
brief, and it paper-trades its own picks so the calls stay auditable.

Two halves:

1. **Live scan** — the 20 trending Solana pools (CoinGecko onchain
   `trending_pools`, keyless free tier) scored on momentum, liquidity
   depth, turnover, participation breadth and buy pressure, with hard
   risk flags.
2. **Backtest** — the same style of rule (momentum z-score with breadth
   confirmation, the discipline borrowed from the BTC Ledger bot in
   `~/workspace/btc-ledger-entry/`) run on 90 days of daily closes for a
   long-tail universe of listed Solana-ecosystem coins, with fees and
   slippage, against buy-and-hold SOL and an equal-weight hold.

## The live score

For one pool, from its CoinGecko attributes only:

- **Momentum (35%)** — `0.5·h24 + 0.3·h6 + 0.2·h1` price change, each
  capped at [-100%, +300%], then scaled so a +100% blended move scores
  50 and +300% scores 100. The cap matters: one spike cannot carry the
  score alone.
- **Liquidity (20%)** — `log10(reserves)`: $1k scores 0, $1M scores 100.
  Thin books are where longs go to die.
- **Turnover (15%)** — 24h volume / reserves; 10x a day scores 100.
  Volume without depth is wash; depth without volume is a dead pool.
- **Participation (15%)** — `log10(unique 24h traders)`; 10,000 scores 100.
  A move made by ten wallets is not a market.
- **Buy pressure (15%)** — buys / (buys + sells) over 24h.

Total 0–100. **Pick at ≥ 45 with no hard flag.**

Hard flags (exclude from picks, pool still listed): `DISTRESS` (24h <
-50%), `THIN_LIQUIDITY` (reserves < $10k), `NEW_POOL` (created < 24h
ago), `NO_VOLUME` (24h volume < $1k). Warnings (listed, not excluding):
`SUPPLY_OVERHANG` (FDV / market cap > 3 — most of the supply is not
circulating yet), `SELL_PRESSURE` (24h sells > 1.5× buys).

## The backtest rule

Daily, on closes from CoinGecko `market_chart` (90 days, keyless):

- Universe: Solana-ecosystem coins, market cap $1M–$500M, stablecoins
  removed, at most 15 by market cap. Above $500M it is not long-tail;
  below $1M the data is too thin to trust. Removed on principle, not
  on results: BTC-pegged/wrapped tokens (they track BTC) and staked /
  wrapped SOL trackers (they track SOL), plus any coin whose 90-day
  high/low is under 1.10x (pegged-like: no momentum signal to test).
- Signal per coin: `z = log(close / close 7d ago) / (sd of daily log
  returns over 30d × √7)` — a 7-day move in units of that coin's own
  recent noise, exactly the BTC bot's construction with a daily clock.
- Enter the top 3 coins with `z > 1.0` when at least 2 coins have
  `z > 0` (breadth: a lone coin's spike is usually its own noise).
  Exit a coin when its `z < 0`. Equal weight, at most 3 positions.
- Costs: 0.3% fee + 0.5% slippage per fill. Long-tail books are thin;
  pretending fills are free is how backtests lie.
- Warm-up: the rule cannot trade in the first 31 days (30-day
  volatility window). That is the price of a stable estimate.

## The pool backtest (bias-corrected) — keyed, run 2026-12-09

Same rule, same costs, but the prices are pool-level daily closes from
the keyed onchain OHLCV endpoint (`scout.py backtest_pools`). Universe:
pools in the current trending + new-pools lists with at least 40 days
of history (younger pools cannot have a 90-day backtest) — 11 pools on
2026-12-09: CLAUDIA, QI, CATE, MIHAO, BATON, SPCX, AVA, STONK ×2, ACT,
SI. Effective window 46 days (the shortest pool history), 2026-10-25 →
2026-12-09.

**Result: $2,170.14 (+117.0%), max drawdown 55.0%, 8 trades, 1W/2L
round trips; buy-and-hold SOL $588.06; equal-weight universe hold
$10,919.10. Read that number with the fine print:**

- The +117.0% is mostly unrealised: $1,704 of the $2,170 final value
  is two still-open positions (QI $1,241.85, ACT $462.29) — QI itself
  is 86% below its window high. Closed round trips are 1W/2L.
- The equal-weight benchmark is absurd ($10,919) because one pool,
  MIHAO, went **106.9x** in the window — from its launch price. A
  pool's first days of OHLCV are launch noise at near-zero prices;
  the 0.5% slippage assumed here is far too small for what a real
  fill into a just-launched pool would cost. The rule did not beat a
  simple hold of the universe; it caught only part of the one pump
  and lost on two of three closed trades.
- 7 of 11 pools are down > 50% from their 90-day high; none down
  > 90% (MIHAO is down 84% from its own peak and still 106.9x up from
  window start — that is what long-tail volatility looks like).
- The coin backtest on the same day still says $734.83 (−26.5%). The
  two backtests disagree because they test different universes over
  different windows (90d listed coins vs 46d pools), not because one
  is "right". The honest summary: the rule loses on listed coins,
  and on pools its headline gain is one pump, mostly unrealised, with
  two of three closed trades a loss.

**Remaining bias, stated plainly:** the pool universe still conditions
on pools trending or new *right now*. Pools that already vanished from
both lists are not in it either. This backtest corrects the
listed-coins-only bias; it does not eliminate selection bias.

- **No profit claims.** The listing's own words: "You don't need to
  show profits." The report shows the strategy next to buy-and-hold SOL
  and an equal-weight hold, plus a graveyard count (how many universe
  coins are down > 50% from their 90-day high), so the base rate is
  visible.
- **No leverage, no shorting, no stop-loss fitted to the window.** The
  parameters are round numbers chosen for meaning (7-day lookback,
  30-day vol window, z = 1, breadth 2, cap 3 positions). Neighbours
  should behave similarly; if they don't, the rule is overfit and the
  report should say so.
- **No survivorship-bias pretence.** The listed-coins backtest universe
  is listed coins only — dead memecoins never reach `/coins/markets`.
  The pool backtest (above, keyed) corrects the worst of that bias by
  testing on pool closes, including crashed and unlisted tokens — but it
  still conditions on pools trending or new right now, and the report
  says so in both places. The live trending scan is where losers show
  up first (on the first run, the top trending pool was down 73.5% in
  24h), and the briefs say so.

## Keyless limits found while building (2026-12-09, verified live)

- Works without a key: `ping`, `onchain/networks/solana/trending_pools`,
  `coins/markets`, `coins/{id}/market_chart`, `coins/{id}/ohlc`.
- Refuses keyless requests (HTTP 401, "Requests without API key are not
  allowed for this endpoint"): `onchain/.../new_pools`, single-pool
  detail, pool OHLCV, token info, `onchain/search/pools`.
- Keyless `trending_pools` is throttled intermittently: it worked, then
  answered 401 for several minutes, then worked again after a ~60 s
  wait (observed 2026-12-09). The client retries once after 65 s on a
  keyless onchain 401; if that fails too, `fetch` keeps the last cache
  and warns loudly (the report shows the data's fetch time, so staleness
  is visible) instead of inventing prices.
- So the keyless scout scans trending pools and backtests listed coins.
  With an Analyst key it additionally scans new pools and backtests
  pool-level OHLCV including dead pools.

## Keyed mode, verified 2026-12-09 (Analyst key)

- The complimentary Analyst key is a **Pro key**: it only works on
  `pro-api.coingecko.com` with the `x-cg-pro-api-key` header
  (`COINGECKO_API_KEY_TYPE=pro`). On the public host as a demo key it
  fails HTTP 400, error 10010.
- With the Pro host, all four previously blocked endpoints work:
  `new_pools`, pool OHLCV (rows newest-first, `[ts, open, high, low,
  close, volume]` — sort ascending before backtesting; taking the
  first N rows would silently test a stale window months in the past),
  token info (needs the raw mint address; the `solana_` prefix in pool
  relationships 404s), `onchain/search/pools`.
- The `run_backtest` alignment takes the **last** N closes of each
  series, not the first N, so a long-lived pool is truncated at its old
  end. (First version of the pool backtest took the first N and
  produced a nonsense equal-weight benchmark of $16,021 on a stale
  window; fixed before the report was finalised. The listed-coins
  backtest was unaffected: $734.83 before and after the fix.)
