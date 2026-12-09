# Solana Long-Tail Scout — a CoinGecko-driven research agent for Solana DEX pools.
#
# What it does (see STRATEGY.md for the reasoning):
#   scan   - pull the live Solana trending-pool list from the CoinGecko API
#            (keyless free tier) plus the Solana-ecosystem market list.
#   score  - rank those pools on momentum + liquidity depth + turnover +
#            participation breadth, with hard risk flags (new pool, thin
#            liquidity, distress, supply overhang, sell pressure).
#   brief  - write one markdown research brief per pick, numbers with
#            sources, risk section up front, no hype.
#   ledger - paper-trade the picks ($100 notional each) in a local JSON
#            ledger so every call stays auditable.
#   backtest - run the same scoring rule on 90 days of daily closes for a
#            long-tail universe (CoinGecko market_chart, keyless), with
#            0.3% fee + 0.5% slippage per trade, and compare against
#            buy-and-hold SOL and an equal-weight hold of the universe.
#   report - render a self-contained HTML report (inline CSS + SVG equity
#            curve, no external assets) from the cached data.
#
# Rules that matter:
#   - Standard library only. Deterministic: scores and backtests are pure
#     functions of the cached data; two runs on the same cache agree.
#   - Every number comes from a real CoinGecko response, cached under
#     data/ with the fetch time recorded. Nothing is fabricated. If the
#     API is unreachable the command fails loudly instead of inventing
#     prices.
#   - Rate limits are respected: 2.1 s between calls on the keyless tier
#     (~30 calls/min), one retry on 429 with backoff.
#   - Optional API key (COINGECKO_API_KEY env, never committed) unlocks
#     the onchain endpoints that need a key (new pools, pool OHLCV, token
#     info). Verified 2026-12-09 with a complimentary Analyst key, which
#     is a PRO key: it only works on pro-api.coingecko.com with
#     COINGECKO_API_KEY_TYPE=pro (the public host rejects it, HTTP 400
#     error 10010). Token info needs the raw mint address, not the
#     "solana_"-prefixed id from pool relationships. OHLCV rows arrive
#     newest-first; the backtest sorts them ascending and aligns on the
#     LAST n closes (see run_backtest).
#
# Usage:
#   python3 scout.py all            # fetch + score + brief + backtest + report
#   python3 scout.py fetch|score|brief|ledger|backtest|report
#   python3 scout.py --help
#
# Python 3.12+ (no 3.13-only syntax; runs unchanged on 3.13).

import argparse
import html
import json
import math
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

BASE_URL = "https://api.coingecko.com/api/v3"
PRO_URL = "https://pro-api.coingecko.com/api/v3"
RATE_SLEEP = 2.1            # seconds between calls (keyless tier ~30/min)
RETRY_SLEEP = 65            # seconds to wait after a 429 before one retry

HERE = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(HERE, "data")
OUT_DIR = os.path.join(HERE, "out")
BRIEF_DIR = os.path.join(OUT_DIR, "briefs")

NETWORK = "solana"
PAPER_NOTIONAL_USD = 100.0  # paper size per pick in the ledger
FEE_PCT = 0.003             # 0.3% fee per trade
SLIPPAGE_PCT = 0.005        # 0.5% slippage per fill (long-tail books are thin)

# Backtest constants (round numbers chosen for their meaning, not tuned).
BT_DAYS = 90                # days of daily closes fetched
BT_VOL_WINDOW = 30          # days of daily returns for the volatility estimate
BT_LOOKBACK = 7             # 7-day move for the momentum z-score
BT_Z_ENTER = 1.0            # enter when the 7d move exceeds 1 sd of its noise
BT_Z_EXIT = 0.0             # exit when the 7d move turns negative
BT_BREADTH = 2              # enter only when at least this many coins have z > 0
BT_MAX_POSITIONS = 3        # never hold more than this many coins
BT_MAX_MC_USD = 500_000_000  # long-tail ceiling: above this it is not long-tail
BT_MIN_MC_USD = 1_000_000    # below this the data is too thin to trust
BT_MAX_UNIVERSE = 15

STABLE_SYMBOLS = {"usdt", "usdc", "usd1", "dai", "usde", "usds", "fdusd",
                  "tusd", "busd", "pyusd", "usdd", "frax", "usdb", "eurs"}


def utcnow_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_float(v, default=None):
    try:
        if v is None:
            return default
        return float(v)
    except (TypeError, ValueError):
        return default


def _parse_int(v, default=0):
    try:
        if v is None:
            return default
        return int(v)
    except (TypeError, ValueError):
        return default


def _clamp(x, lo, hi):
    return lo if x < lo else hi if x > hi else x


def fmt_price(p):
    """Human price: $132.14, $0.014136, $0.00009172 — never 9.1e-05."""
    if p is None:
        return "n/a"
    if p == 0:
        return "$0"
    if p < 0.01:
        return "$" + f"{p:.10f}".rstrip("0").rstrip(".")
    if p < 1:
        return f"${p:.6f}".rstrip("0").rstrip(".")
    return f"${p:,.4f}".rstrip("0").rstrip(".")


class ApiClient:
    """Minimal CoinGecko client: keyless by default, keyed when a key is set.

    Key handling: COINGECKO_API_KEY in the environment (or --api-key).
    COINGECKO_API_KEY_TYPE=pro selects the pro host + pro header; anything
    else uses the demo header on the public host. The key is never logged
    or written to any cache file.
    """

    def __init__(self, api_key=None, key_type=None):
        self.api_key = api_key or os.environ.get("COINGECKO_API_KEY") or None
        self.key_type = (key_type or os.environ.get("COINGECKO_API_KEY_TYPE")
                         or "demo").lower()
        self.base = PRO_URL if self.key_type == "pro" else BASE_URL
        self.last_call = 0.0

    @property
    def keyed(self):
        return self.api_key is not None

    def _headers(self):
        h = {"User-Agent": "solana-long-tail-scout/0.1 (+https://github.com/laoke2555-png)"}
        if self.api_key:
            name = ("x-cg-pro-api-key" if self.key_type == "pro"
                    else "x-cg-demo-api-key")
            h[name] = self.api_key
        return h

    def get(self, path, params=None):
        """GET one endpoint, honouring the rate limit. Returns parsed JSON.

        Raises RuntimeError on HTTP errors (after one retry on 429) so a
        failed fetch is loud, never silently replaced with made-up data.
        """
        url = self.base + path
        if params:
            from urllib.parse import urlencode
            url += "?" + urlencode(params)
        wait = RATE_SLEEP - (time.time() - self.last_call)
        if wait > 0:
            time.sleep(wait)
        req = urllib.request.Request(url, headers=self._headers())
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                self.last_call = time.time()
                return json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", "replace")[:300]
            # Keyless onchain calls are throttled intermittently: the API
            # answers 401 ("without API key not allowed") for a while,
            # then works again after ~60 s (observed 2026-12-09). A bad
            # key is different: when keyed, a 401 fails at once.
            retryable = (e.code == 429 or
                         (e.code == 401 and not self.keyed
                          and path.startswith("/onchain/")))
            if retryable:
                print(f"  {e.code} on {path}; waiting {RETRY_SLEEP}s once…",
                      file=sys.stderr)
                time.sleep(RETRY_SLEEP)
                req = urllib.request.Request(url, headers=self._headers())
                try:
                    with urllib.request.urlopen(req, timeout=30) as r:
                        self.last_call = time.time()
                        return json.loads(r.read().decode("utf-8"))
                except urllib.error.HTTPError as e2:
                    body2 = e2.read().decode("utf-8", "replace")[:300]
                    raise RuntimeError(
                        f"GET {path} failed twice: HTTP {e2.code}: {body2}")
            raise RuntimeError(f"GET {path} failed: HTTP {e.code}: {body}")
        except urllib.error.URLError as e:
            raise RuntimeError(f"GET {path} failed: network error: {e}")


def cache_write(name, url, data):
    os.makedirs(DATA_DIR, exist_ok=True)
    rec = {"fetched_at": utcnow_iso(), "url": url, "data": data}
    with open(os.path.join(DATA_DIR, name), "w") as f:
        json.dump(rec, f)
    return rec


def cache_read(name):
    p = os.path.join(DATA_DIR, name)
    if not os.path.exists(p):
        return None
    with open(p) as f:
        return json.load(f)


def log_returns(closes):
    out = []
    for a, b in zip(closes, closes[1:]):
        if a > 0 and b > 0:
            out.append(math.log(b / a))
    return out


def mean(xs):
    return sum(xs) / len(xs) if xs else 0.0


def stdev(xs):
    if len(xs) < 2:
        return 0.0
    m = mean(xs)
    return math.sqrt(sum((x - m) ** 2 for x in xs) / (len(xs) - 1))


# ---------------------------------------------------------------- fetch

def cmd_fetch(client):
    """Pull the live scan universe and cache every response with its time."""
    print(f"fetching (keyed={client.keyed}) …")
    try:
        trending = client.get(f"/onchain/networks/{NETWORK}/trending_pools",
                              {"page": 1})
    except RuntimeError as e:
        rec = cache_read("trending_pools.json")
        if rec is None:
            raise
        print(f"  WARNING: live trending fetch failed ({e}); keeping "
              f"cached data from {rec['fetched_at']} — the report will "
              f"show that time. Re-run later for fresh data.",
              file=sys.stderr)
        trending = rec["data"]
        # NOTE: the old cache file is left untouched on purpose, so its
        # fetched_at stays honest about how old this data is.
        n = len(trending.get("data", []))
        print(f"  trending pools: {n} pools (CACHED, not fresh)")
        markets = client.get("/coins/markets", {
            "vs_currency": "usd", "category": "solana-ecosystem",
            "order": "market_cap_desc", "per_page": 100, "page": 1,
            "price_change_percentage": "1h,24h,7d"})
        cache_write("markets_solana_ecosystem.json",
                    f"{client.base}/coins/markets?category=solana-ecosystem",
                    markets)
        print(f"  solana-ecosystem markets: {len(markets)} coins cached")
        print("done (trending data is cached, see warning above).")
        return
    cache_write("trending_pools.json",
                f"{client.base}/onchain/networks/{NETWORK}/trending_pools?page=1",
                trending)
    n = len(trending.get("data", []))
    print(f"  trending pools: {n} pools cached")

    markets = client.get("/coins/markets", {
        "vs_currency": "usd", "category": "solana-ecosystem",
        "order": "market_cap_desc", "per_page": 100, "page": 1,
        "price_change_percentage": "1h,24h,7d"})
    cache_write("markets_solana_ecosystem.json",
                f"{client.base}/coins/markets?category=solana-ecosystem",
                markets)
    print(f"  solana-ecosystem markets: {len(markets)} coins cached")

    if client.keyed:
        # These endpoints refuse keyless requests (401); with a key they
        # widen the universe to freshly created pools. Verified 2026-12-09
        # with the Analyst (Pro) key — see README.
        try:
            new = client.get(f"/onchain/networks/{NETWORK}/new_pools",
                             {"page": 1})
            cache_write("new_pools.json",
                        f"{client.base}/onchain/networks/{NETWORK}/new_pools",
                        new)
            print(f"  new pools: {len(new.get('data', []))} pools cached")
        except RuntimeError as e:
            print(f"  new pools unavailable with this key: {e}", file=sys.stderr)
    else:
        print("  (keyless mode: new_pools / pool OHLCV / token info need an "
              "API key — see README. Trending + markets are the universe.)")
    print("done. Cache in data/ with fetched_at on every file.")


# ---------------------------------------------------------------- score

def pool_age_hours(pool):
    created = pool["attributes"].get("pool_created_at")
    if not created:
        return None
    try:
        dt = datetime.strptime(created, "%Y-%m-%dT%H:%M:%SZ")
        dt = dt.replace(tzinfo=timezone.utc)
        return (datetime.now(timezone.utc) - dt).total_seconds() / 3600.0
    except ValueError:
        return None


def score_pool(pool):
    """Score one trending pool. Pure function of the pool attributes.

    Components (0-100 each), weights chosen for meaning not tuned:
      momentum 35% — h24/h6/h1 price change, capped so one spike cannot
                      dominate; a pool up 300% in a day scores high here
                      and pays for it in the risk flags.
      liquidity 20% — log10 of reserves; $1k scores 0, $1M scores 100.
      turnover 15% — 24h volume / reserves; 10x a day scores 100.
      participation 15% — log10 of unique 24h traders; 10k scores 100.
      buy pressure 15% — share of 24h transactions that are buys.
    Hard flags exclude a pool from picks (it is still listed):
      DISTRESS (24h < -50%), THIN_LIQUIDITY (reserves < $10k),
      NEW_POOL (created < 24h ago), NO_VOLUME (24h volume < $1k).
    Warnings (listed, not excluding): SUPPLY_OVERHANG (fdv/mcap > 3),
      SELL_PRESSURE (sells > 1.5x buys in 24h).
    """
    a = pool["attributes"]
    chg = a.get("price_change_percentage") or {}
    vol = a.get("volume_usd") or {}
    tx = (a.get("transactions") or {}).get("h24") or {}
    h24 = _parse_float(chg.get("h24"), 0.0)
    h6 = _parse_float(chg.get("h6"), 0.0)
    h1 = _parse_float(chg.get("h1"), 0.0)
    reserve = _parse_float(a.get("reserve_in_usd"), 0.0)
    vol24 = _parse_float(vol.get("h24"), 0.0)
    buys = _parse_int(tx.get("buys"), 0)
    sells = _parse_int(tx.get("sells"), 0)
    traders = _parse_int(tx.get("unique_traders"), 0)
    mcap = _parse_float(a.get("market_cap_usd"), 0.0)
    fdv = _parse_float(a.get("fdv_usd"), 0.0)

    mom_raw = (0.5 * _clamp(h24, -100, 300) + 0.3 * _clamp(h6, -100, 300)
               + 0.2 * _clamp(h1, -100, 200))
    mom = _clamp((mom_raw / 100.0 + 1.0) / 4.0, 0, 1) * 100
    liq = _clamp((math.log10(max(reserve, 1.0)) - 3.0) / 3.0, 0, 1) * 100
    turn = _clamp((vol24 / max(reserve, 1.0)) / 10.0, 0, 1) * 100
    part = _clamp(math.log10(max(traders, 1)) / 4.0, 0, 1) * 100
    bp = (buys / (buys + sells) * 100) if (buys + sells) > 0 else 50.0

    score = 0.35 * mom + 0.20 * liq + 0.15 * turn + 0.15 * part + 0.15 * bp

    flags, warnings = [], []
    age = pool_age_hours(pool)
    if h24 <= -50:
        flags.append("DISTRESS")
    if reserve < 10_000:
        flags.append("THIN_LIQUIDITY")
    if age is not None and age < 24:
        flags.append("NEW_POOL")
    if vol24 < 1_000:
        flags.append("NO_VOLUME")
    if mcap > 0 and fdv > 0 and fdv / mcap > 3:
        warnings.append("SUPPLY_OVERHANG")
    if sells > 0 and buys > 0 and sells > buys * 1.5:
        warnings.append("SELL_PRESSURE")

    base_id = ((pool.get("relationships") or {}).get("base_token") or {}
               .get("data") or {}).get("id", "")
    return {
        "pool_address": pool["id"].replace("solana_", ""),
        "pool_id": pool["id"],
        "name": a.get("name", "?"),
        "base_token_id": base_id,
        "price_usd": _parse_float(a.get("base_token_price_usd")),
        "market_cap_usd": mcap,
        "fdv_usd": fdv,
        "reserve_usd": reserve,
        "volume_24h_usd": vol24,
        "price_change_24h_pct": h24,
        "price_change_6h_pct": h6,
        "price_change_1h_pct": h1,
        "buys_24h": buys, "sells_24h": sells,
        "unique_traders_24h": traders,
        "pool_created_at": a.get("pool_created_at"),
        "pool_age_hours": round(age, 1) if age is not None else None,
        "score": round(score, 1),
        "components": {"momentum": round(mom, 1), "liquidity": round(liq, 1),
                       "turnover": round(turn, 1),
                       "participation": round(part, 1),
                       "buy_pressure": round(bp, 1)},
        "flags": flags, "warnings": warnings,
        "pick": (score >= 45 and not flags),
        "geckoterminal_url":
            "https://www.geckoterminal.com/solana/pools/"
            + pool["id"].replace("solana_", ""),
    }


def cmd_score():
    rec = cache_read("trending_pools.json")
    if rec is None:
        print("no cache: run `python3 scout.py fetch` first", file=sys.stderr)
        return 1
    pools = rec["data"].get("data", [])
    scored = [score_pool(p) for p in pools]
    scored.sort(key=lambda s: s["score"], reverse=True)
    out = {"scored_at": utcnow_iso(),
           "source_fetched_at": rec["fetched_at"],
           "source": "CoinGecko API trending pools (solana)",
           "pools": scored,
           "picks": [s for s in scored if s["pick"]]}
    os.makedirs(OUT_DIR, exist_ok=True)
    with open(os.path.join(OUT_DIR, "scores.json"), "w") as f:
        json.dump(out, f, indent=2)
    print(f"scored {len(scored)} pools (data fetched {rec['fetched_at']})")
    print(f"{'rank':>4} {'score':>5} {'token':<22} {'24h%':>7} "
          f"{'liq $':>10} {'vol24 $':>11}  flags")
    for i, s in enumerate(scored, 1):
        name = s["name"].split(" / ")[0][:20]
        print(f"{i:>4} {s['score']:>5.1f} {name:<22} "
              f"{s['price_change_24h_pct']:>7.1f} "
              f"{s['reserve_usd']:>10,.0f} {s['volume_24h_usd']:>11,.0f}  "
              f"{','.join(s['flags'] + s['warnings']) or '-'}"
              f"{'  <-- PICK' if s['pick'] else ''}")
    print(f"\npicks: {len(out['picks'])}")
    return 0


# ---------------------------------------------------------------- brief

def brief_text(s, scored_at, source_fetched_at):
    lines = []
    lines.append(f"# Scout brief: {s['name']}")
    lines.append("")
    lines.append(f"Scored {scored_at} from CoinGecko data fetched "
                 f"{source_fetched_at}. Score **{s['score']}/100** "
                 f"({'PICK' if s['pick'] else 'not a pick — see risks'}).")
    lines.append("")
    lines.append("## Numbers (source: CoinGecko API, trending pools)")
    lines.append("")
    lines.append(f"- Price: {fmt_price(s['price_usd'])} USD" if s["price_usd"]
                 else "- Price: n/a")
    lines.append(f"- Market cap: ${s['market_cap_usd']:,.0f}; "
                 f"FDV: ${s['fdv_usd']:,.0f}")
    lines.append(f"- Liquidity (reserves): ${s['reserve_usd']:,.0f}; "
                 f"24h volume: ${s['volume_24h_usd']:,.0f}")
    lines.append(f"- Price change: 1h {s['price_change_1h_pct']:+.1f}%, "
                 f"6h {s['price_change_6h_pct']:+.1f}%, "
                 f"24h {s['price_change_24h_pct']:+.1f}%")
    lines.append(f"- 24h transactions: {s['buys_24h']} buys / "
                 f"{s['sells_24h']} sells, "
                 f"{s['unique_traders_24h']} unique traders")
    lines.append(f"- Pool age: {s['pool_age_hours']}h "
                 f"(created {s['pool_created_at']})")
    lines.append(f"- Score components: momentum {s['components']['momentum']}, "
                 f"liquidity {s['components']['liquidity']}, "
                 f"turnover {s['components']['turnover']}, "
                 f"participation {s['components']['participation']}, "
                 f"buy pressure {s['components']['buy_pressure']}")
    lines.append(f"- Pool: {s['geckoterminal_url']}")
    lines.append("")
    lines.append("## Why it scored this way")
    lines.append("")
    top = sorted(s["components"].items(), key=lambda kv: -kv[1])[:2]
    lines.append(f"Strongest components: {top[0][0]} ({top[0][1]}), "
                 f"{top[1][0]} ({top[1][1]}). "
                 "Momentum is capped, so a single-day spike cannot carry "
                 "the score alone; liquidity and participation have to "
                 "agree with it.")
    lines.append("")
    lines.append("## Risks — read before acting")
    lines.append("")
    if s["flags"] or s["warnings"]:
        for fl in s["flags"] + s["warnings"]:
            lines.append(f"- **{fl}**")
    else:
        lines.append("- No hard risk flags on this snapshot.")
    lines.append("- Trending pools are mostly new, volatile memecoins. "
                 "A high score is a signal to look, not a recommendation. "
                 "Most long-tail tokens lose most of their value; the "
                 "backtest in this repo shows the base rate.")
    lines.append("- Liquidity can vanish: reserves are small and a single "
                 "large sell can move the price far. Slippage on entry and "
                 "exit is real — the backtest assumes 0.5% per fill.")
    lines.append("- This brief is a snapshot. Re-run the scout; a pool "
                 "that stops trending has usually already turned.")
    lines.append("")
    lines.append("_Generated by Solana Long-Tail Scout from CoinGecko API "
                 "data. Not financial advice._")
    return "\n".join(lines) + "\n"


def cmd_brief():
    p = os.path.join(OUT_DIR, "scores.json")
    if not os.path.exists(p):
        print("no scores: run `python3 scout.py score` first", file=sys.stderr)
        return 1
    with open(p) as f:
        scored = json.load(f)
    os.makedirs(BRIEF_DIR, exist_ok=True)
    picks = scored["picks"]
    targets = picks if picks else scored["pools"][:3]
    for s in targets:
        slug = "".join(c if c.isalnum() else "-" for c in s["name"])[:40]
        slug += "-" + s["pool_address"][:8]  # two pools can share a name
        fn = os.path.join(BRIEF_DIR, f"{slug}.md")
        with open(fn, "w") as f:
            f.write(brief_text(s, scored["scored_at"],
                               scored["source_fetched_at"]))
        print(f"  brief: {fn} ({'PICK' if s['pick'] else 'top-3, not a pick'})")
    print(f"wrote {len(targets)} brief(s)")
    return 0


# ---------------------------------------------------------------- backtest

def build_universe(client):
    """Long-tail universe from the cached market list, else fetch it.

    Top 50 Solana-ecosystem coins by market cap, filtered to the long
    tail ($1M-$500M), stablecoins removed, at most 15. SOL is added as
    the benchmark (not a candidate position). Also removed on principle,
    not on results: BTC-pegged/wrapped tokens (they track BTC, not
    Solana long-tail momentum) and staked/wrapped SOL trackers (they
    track SOL). A second, data-driven filter runs after the charts are
    fetched (see cmd_backtest): coins whose 90-day high/low is under
    1.10x behave like pegs, not tradeable momentum names, and are
    dropped.
    """
    rec = cache_read("markets_solana_ecosystem.json")
    if rec is None:
        print("  fetching market list for the universe…")
        markets = client.get("/coins/markets", {
            "vs_currency": "usd", "category": "solana-ecosystem",
            "order": "market_cap_desc", "per_page": 100, "page": 1,
            "price_change_percentage": "1h,24h,7d"})
        cache_write("markets_solana_ecosystem.json",
                    f"{client.base}/coins/markets?category=solana-ecosystem",
                    markets)
    else:
        markets = rec["data"]
    uni = []
    for c in markets:
        mc = _parse_float(c.get("market_cap"))
        if mc is None or not (BT_MIN_MC_USD <= mc <= BT_MAX_MC_USD):
            continue
        sym = (c.get("symbol") or "").lower()
        name = (c.get("name") or "").lower()
        if sym in STABLE_SYMBOLS or "stable" in name or "usd" in sym:
            continue
        if sym.endswith("btc") or "wrapped" in name or "staked" in name:
            continue  # tracks BTC/SOL; not a long-tail Solana name
        uni.append({"id": c["id"], "symbol": c["symbol"].upper(),
                    "name": c["name"], "market_cap_usd": mc})
        if len(uni) >= BT_MAX_UNIVERSE:
            break
    return uni


def run_backtest(closes_by_id, universe):
    """Daily simulation of the scoring rule. Pure function of the closes.

    closes_by_id: coin id -> list of (timestamp_ms, close) sorted ascending.
    Returns (result dict, equity series list of (date_iso, portfolio, sol, ew)).
    """
    ids = [u["id"] for u in universe]
    # Align on the common date axis (daily closes, all series same length).
    # Take the LAST n closes of each series: the most recent window, so a
    # series longer than the shortest one is truncated at its old end,
    # never at the recent end. (Taking the first n would silently test a
    # stale window months in the past for long-lived pools.)
    n = min(len(closes_by_id[i]) for i in ids)
    dates = [closes_by_id[ids[0]][k][0] for k in range(len(closes_by_id[ids[0]]) - n, len(closes_by_id[ids[0]]))]
    closes = {i: [c[1] for c in closes_by_id[i][-n:]] for i in ids}
    rets = {i: log_returns(closes[i]) for i in ids}

    # Benchmarks, computed on the same axis.
    sol = closes_by_id.get("solana")
    sol_series = [c[1] for c in sol[-n:]] if sol else None

    cash = 1000.0
    qty = {}           # coin id -> units held
    trades = []        # (date, side, coin, usd, price)
    wins = losses = 0
    equity_curve = []
    peak = 1000.0
    max_dd = 0.0
    warm = max(BT_VOL_WINDOW, BT_LOOKBACK) + 1

    def equity_at(k):
        v = cash
        for cid, q in qty.items():
            v += q * closes[cid][k]
        return v

    for k in range(n):
        if k >= warm:
            z = {}
            for cid in ids:
                if k < BT_LOOKBACK or k < BT_VOL_WINDOW:
                    continue
                r7 = math.log(closes[cid][k] / closes[cid][k - BT_LOOKBACK])
                sd = stdev(rets[cid][k - BT_VOL_WINDOW:k])
                z[cid] = r7 / (sd * math.sqrt(BT_LOOKBACK)) if sd > 0 else 0.0
            breadth = sum(1 for v in z.values() if v > 0)
            # Exits first: any held coin whose z turned negative is sold.
            for cid in list(qty):
                if z.get(cid, 0.0) < BT_Z_EXIT:
                    px = closes[cid][k] * (1 - SLIPPAGE_PCT)
                    proceeds = qty[cid] * px * (1 - FEE_PCT)
                    cash += proceeds
                    trades.append((dates[k], "SELL", cid, proceeds, px))
                    del qty[cid]
            # Entries: top scorers above threshold, if breadth confirms.
            if breadth >= BT_BREADTH:
                cands = sorted((cid for cid in ids
                                if cid not in qty and z.get(cid, 0.0) > BT_Z_ENTER),
                               key=lambda c: -z[c])
                room = BT_MAX_POSITIONS - len(qty)
                for cid in cands[:room]:
                    px = closes[cid][k] * (1 + SLIPPAGE_PCT)
                    budget = cash / max(room, 1)
                    spend = min(budget, cash)
                    if spend < 10:
                        continue
                    q = (spend * (1 - FEE_PCT)) / px
                    qty[cid] = qty.get(cid, 0.0) + q
                    cash -= spend
                    trades.append((dates[k], "BUY", cid, spend, px))
        eq = equity_at(k)
        peak = max(peak, eq)
        max_dd = max(max_dd, (peak - eq) / peak if peak > 0 else 0.0)
        equity_curve.append((dates[k], eq))

    # Final mark: close everything at the last close.
    final = equity_at(n - 1)
    for t in trades:
        pass
    # Win/loss from round trips: pair BUY/SELL per coin in order.
    open_buys = {}
    for date, side, cid, usd, px in trades:
        if side == "BUY":
            open_buys.setdefault(cid, []).append(usd)
        elif side == "SELL" and open_buys.get(cid):
            cost = open_buys[cid].pop(0)
            if usd > cost:
                wins += 1
            else:
                losses += 1
    open_positions = {cid: qty[cid] * closes[cid][n - 1]
                      for cid in qty if qty[cid] > 0}

    # Benchmarks: buy-and-hold SOL and equal-weight universe hold.
    def bnh(series):
        return 1000.0 * series[-1] / series[0] if series and series[0] else None
    sol_final = bnh(sol_series) if sol_series else None
    ew_final = None
    if ids:
        ew_final = 1000.0 * mean([closes[cid][-1] / closes[cid][0]
                                  for cid in ids if closes[cid][0] > 0])

    # Graveyard: share of the universe down >50% from its 90-day high.
    grave = 0
    for cid in ids:
        hi = max(closes[cid])
        if closes[cid][-1] < 0.5 * hi:
            grave += 1

    result = {
        "run_at": utcnow_iso(),
        "window_days": BT_DAYS,
        "universe": universe,
        "universe_size": len(ids),
        "benchmark_sol_final_usd": round(sol_final, 2) if sol_final else None,
        "benchmark_equal_weight_final_usd": (round(ew_final, 2)
                                             if ew_final else None),
        "strategy_final_usd": round(final, 2),
        "strategy_total_return_pct": round((final / 1000.0 - 1) * 100, 2),
        "max_drawdown_pct": round(max_dd * 100, 2),
        "trades": len(trades),
        "round_trips_won": wins,
        "round_trips_lost": losses,
        "open_positions_usd": {k: round(v, 2)
                               for k, v in open_positions.items()},
        "graveyard_down_over_50pct_from_90d_high": grave,
        "fees_pct_per_trade": FEE_PCT * 100,
        "slippage_pct_per_fill": SLIPPAGE_PCT * 100,
        "note": ("Paper simulation on daily closes from CoinGecko "
                 "market_chart. Fees 0.3% + slippage 0.5% per fill. "
                 "Universe is listed coins only — dead memecoins never "
                 "reach /coins/markets, so this backtest has survivorship "
                 "bias; the live trending scan is where losers show up."),
    }
    return result, equity_curve, sol_series, dates


def cmd_backtest(client):
    print("building backtest universe…")
    universe = build_universe(client)
    print(f"  universe: {len(universe)} coins: "
          + ", ".join(u["symbol"] for u in universe))
    closes_by_id = {}
    for u in universe:
        rec = cache_read(f"market_chart_{u['id']}.json")
        if rec is None:
            print(f"  fetching 90d chart for {u['id']}…")
            d = client.get(f"/coins/{u['id']}/market_chart",
                           {"vs_currency": "usd", "days": BT_DAYS,
                            "interval": "daily"})
            rec = cache_write(f"market_chart_{u['id']}.json",
                              f"{client.base}/coins/{u['id']}/market_chart",
                              d)
        closes_by_id[u["id"]] = [(p[0], p[1]) for p in
                                 rec["data"].get("prices", [])]
    # SOL benchmark chart.
    rec = cache_read("market_chart_solana.json")
    if rec is None:
        print("  fetching 90d chart for solana (benchmark)…")
        d = client.get("/coins/solana/market_chart",
                       {"vs_currency": "usd", "days": BT_DAYS,
                        "interval": "daily"})
        rec = cache_write("market_chart_solana.json",
                          f"{client.base}/coins/solana/market_chart", d)
    closes_by_id["solana"] = [(p[0], p[1]) for p in
                              rec["data"].get("prices", [])]

    thin = [u["id"] for u in universe
            if len(closes_by_id[u["id"]]) < 40]
    if thin:
        print(f"  dropping thin histories (<40 points): {thin}",
              file=sys.stderr)
        universe = [u for u in universe if u["id"] not in thin]
        for t in thin:
            closes_by_id.pop(t, None)
    # Pegged-like names: a coin whose 90-day high/low is under 1.10x
    # barely moves, so there is no momentum signal to test. Drop it.
    pegged = []
    for u in universe:
        cs = [c for _, c in closes_by_id[u["id"]]]
        if cs and max(cs) / min(cs) < 1.10:
            pegged.append(u["id"])
    if pegged:
        print(f"  dropping pegged-like names (90d high/low < 1.10x): {pegged}",
              file=sys.stderr)
        universe = [u for u in universe if u["id"] not in pegged]
        for t in pegged:
            closes_by_id.pop(t, None)

    result, curve, sol_series, dates = run_backtest(closes_by_id, universe)
    os.makedirs(OUT_DIR, exist_ok=True)
    with open(os.path.join(OUT_DIR, "backtest.json"), "w") as f:
        json.dump({"result": result,
                   "equity_curve": [[d, round(v, 2)] for d, v in curve],
                   "sol_bnh_curve": ([round(1000.0 * v / sol_series[0], 2)
                                      for v in sol_series]
                                     if sol_series else None),
                   "dates": dates}, f, indent=2)
    print(f"\nbacktest ({BT_DAYS}d, ${1000:.0f} paper, "
          f"fee {FEE_PCT*100:.1f}% + slip {SLIPPAGE_PCT*100:.1f}%):")
    print(f"  strategy final: ${result['strategy_final_usd']:,.2f} "
          f"({result['strategy_total_return_pct']:+.1f}%)  "
          f"max DD {result['max_drawdown_pct']:.1f}%  "
          f"trades {result['trades']}  "
          f"round trips {result['round_trips_won']}W/"
          f"{result['round_trips_lost']}L")
    print(f"  buy-and-hold SOL: "
          f"${result['benchmark_sol_final_usd']:,.2f}")
    print(f"  equal-weight universe hold: "
          f"${result['benchmark_equal_weight_final_usd']:,.2f}")
    print(f"  graveyard: {result['graveyard_down_over_50pct_from_90d_high']}/"
          f"{result['universe_size']} universe coins are down >50% from "
          f"their 90d high")
    return 0


# ---------------------------------------------------------------- pool backtest

def fetch_pool_ohlcv(client, pool_address):
    """Daily closes for one pool from the keyed onchain OHLCV endpoint.

    Returns [(timestamp_ms, close)] sorted ascending. The API returns
    rows newest-first as [ts_seconds, open, high, low, close, volume];
    rows with a zero/None close (a dead pool's flat tail) are dropped.
    Cached under data/pool_ohlcv_<address>.json.
    """
    fn = f"pool_ohlcv_{pool_address}.json"
    rec = cache_read(fn)
    if rec is None:
        d = client.get(f"/onchain/networks/{NETWORK}/pools/{pool_address}/ohlcv/day",
                       {"aggregate": 1, "limit": 100, "currency": "usd"})
        rec = cache_write(fn,
                          f"{client.base}/onchain/networks/{NETWORK}/pools/{pool_address}/ohlcv/day",
                          d)
    rows = (rec["data"].get("data") or {}).get("attributes", {}).get("ohlcv_list") or []
    closes = sorted((r[0] * 1000, r[4]) for r in rows if r[4] and r[4] > 0)
    return closes


def cmd_backtest_pools(client):
    """Same scoring rule, but on pool-level daily closes (keyed OHLCV).

    The coin backtest can only see listed coins: a memecoin that died
    never reaches /coins/markets, so the coin backtest is
    survivorship-biased. Pool OHLCV covers any pool, including tokens
    that never got listed and pools that crashed 90%+ — the losers the
    coin backtest cannot see. Universe: pools in the current trending +
    new-pools lists with at least 40 days of history (younger pools
    cannot have a 90-day backtest). Honest limit, stated in the result:
    this still conditions on pools that are trending or new *right now*;
    pools that already vanished from both lists are not in it either.
    """
    print("building pool backtest universe (trending + new pools)…")
    seen = {}
    for fn in ("trending_pools.json", "new_pools.json"):
        rec = cache_read(fn)
        if rec is None:
            continue
        for p in rec["data"].get("data", []):
            seen[p["id"]] = p
    universe = []
    closes_by_id = {}
    for pid, p in seen.items():
        a = p["attributes"]
        age = pool_age_hours(p)
        if age is not None and age < 40 * 24:
            continue  # too young for a 90-day backtest
        addr = pid.replace("solana_", "")
        try:
            closes = fetch_pool_ohlcv(client, addr)
        except RuntimeError as e:
            print(f"  skipping {a.get('name')}: OHLCV failed ({e})",
                  file=sys.stderr)
            continue
        if len(closes) < 40:
            continue
        cs = [c for _, c in closes]
        if max(cs) / min(cs) < 1.10:
            continue  # pegged-like: no momentum signal to test
        sym = (a.get("name") or "?").split(" / ")[0][:12].upper()
        universe.append({"id": pid, "symbol": sym, "name": a.get("name", "?"),
                         "market_cap_usd": _parse_float(a.get("market_cap_usd"), 0.0),
                         "pool_age_days": round(age / 24, 1) if age else None})
        closes_by_id[pid] = closes
    # SOL benchmark closes (cached market_chart, same as the coin backtest).
    rec = cache_read("market_chart_solana.json")
    if rec is None:
        print("  fetching 90d chart for solana (benchmark)…")
        d = client.get("/coins/solana/market_chart",
                       {"vs_currency": "usd", "days": BT_DAYS, "interval": "daily"})
        rec = cache_write("market_chart_solana.json",
                          f"{client.base}/coins/solana/market_chart", d)
    closes_by_id["solana"] = [(p[0], p[1]) for p in rec["data"].get("prices", [])]
    print(f"  pool universe: {len(universe)} pools: "
          + ", ".join(u["symbol"] for u in universe))
    if not universe:
        print("  no pools with 40+ days of history — pool backtest skipped",
              file=sys.stderr)
        return 0
    result, curve, sol_series, dates = run_backtest(closes_by_id, universe)
    # The effective window is the shortest pool history, not 90 days.
    result["window_days"] = len(dates)
    # Dead-pool accounting on the pool universe itself.
    dead50 = dead90 = 0
    for u in universe:
        cs = [c for _, c in closes_by_id[u["id"]]]
        hi = max(cs)
        if cs[-1] < 0.5 * hi:
            dead50 += 1
        if cs[-1] < 0.1 * hi:
            dead90 += 1
    result["universe_kind"] = ("solana dex pools from the current trending + "
                               "new-pools lists, 40+ days of history")
    result["dead_down_over_50pct_from_90d_high"] = dead50
    result["dead_down_over_90pct_from_90d_high"] = dead90
    result["note"] = ("Paper simulation on pool-level daily closes from the "
                      "keyed CoinGecko onchain OHLCV endpoint. Same rule, "
                      "fees and slippage as the coin backtest. This universe "
                      "includes tokens that never got listed and pools that "
                      "crashed 90%+ — the losers the listed-coins backtest "
                      "cannot see. Remaining bias, stated plainly: it still "
                      "conditions on pools trending or new right now; pools "
                      "that already vanished from both lists are not in it. "
                      "The window is the shortest pool history in the "
                      "universe, not a full 90 days.")
    os.makedirs(OUT_DIR, exist_ok=True)
    with open(os.path.join(OUT_DIR, "backtest_pools.json"), "w") as f:
        json.dump({"result": result,
                   "equity_curve": [[d, round(v, 2)] for d, v in curve],
                   "sol_bnh_curve": ([round(1000.0 * v / sol_series[0], 2)
                                      for v in sol_series]
                                     if sol_series else None),
                   "dates": dates}, f, indent=2)
    print(f"\npool backtest ({result['window_days']}d effective, "
          f"${1000:.0f} paper, "
          f"fee {FEE_PCT*100:.1f}% + slip {SLIPPAGE_PCT*100:.1f}%):")
    print(f"  strategy final: ${result['strategy_final_usd']:,.2f} "
          f"({result['strategy_total_return_pct']:+.1f}%)  "
          f"max DD {result['max_drawdown_pct']:.1f}%  "
          f"trades {result['trades']}  "
          f"round trips {result['round_trips_won']}W/"
          f"{result['round_trips_lost']}L")
    print(f"  buy-and-hold SOL: ${result['benchmark_sol_final_usd']:,.2f}")
    print(f"  equal-weight universe hold: "
          f"${result['benchmark_equal_weight_final_usd']:,.2f}")
    print(f"  dead pools: {dead50}/{len(universe)} down >50% from 90d high, "
          f"{dead90}/{len(universe)} down >90%")
    return 0


# ---------------------------------------------------------------- ledger

def load_ledger():
    p = os.path.join(DATA_DIR, "ledger.json")
    if not os.path.exists(p):
        return {"created": utcnow_iso(), "positions": []}
    with open(p) as f:
        return json.load(f)


def save_ledger(led):
    with open(os.path.join(DATA_DIR, "ledger.json"), "w") as f:
        json.dump(led, f, indent=2)


def cmd_ledger():
    p = os.path.join(OUT_DIR, "scores.json")
    if not os.path.exists(p):
        print("no scores: run `python3 scout.py score` first", file=sys.stderr)
        return 1
    with open(p) as f:
        scored = json.load(f)
    led = load_ledger()
    open_pools = {pos["pool_id"] for pos in led["positions"]
                  if pos["status"] == "open"}
    added = 0
    for s in scored["picks"]:
        if s["pool_id"] in open_pools:
            continue
        led["positions"].append({
            "opened_at": scored["scored_at"], "pool_id": s["pool_id"],
            "pool_address": s["pool_address"], "name": s["name"],
            "entry_price_usd": s["price_usd"], "notional_usd": PAPER_NOTIONAL_USD,
            "score_at_entry": s["score"], "status": "open",
            "last_price_usd": s["price_usd"],
            "last_seen_at": scored["scored_at"]})
        added += 1
    # Re-mark open positions against the fresh scan.
    by_pool = {s["pool_id"]: s for s in scored["pools"]}
    for pos in led["positions"]:
        if pos["status"] != "open":
            continue
        s = by_pool.get(pos["pool_id"])
        if s is None:
            pos["status"] = "unlisted"
            continue
        pos["last_price_usd"] = s["price_usd"]
        pos["last_seen_at"] = scored["scored_at"]
        if s["flags"]:
            pos["status"] = "flagged"
            pos["flags"] = s["flags"]
    save_ledger(led)
    print(f"ledger: {added} new paper position(s) opened "
          f"(${PAPER_NOTIONAL_USD:.0f} each)")
    tot_in = tot_now = 0.0
    for pos in led["positions"]:
        if pos["status"] in ("open", "flagged", "unlisted"):
            tot_in += pos["notional_usd"]
            if pos.get("last_price_usd") and pos.get("entry_price_usd"):
                tot_now += (pos["notional_usd"] * pos["last_price_usd"]
                            / pos["entry_price_usd"])
    print(f"  paper book: ${tot_in:,.0f} in, marked ${tot_now:,.2f} "
          f"({(tot_now / tot_in - 1) * 100:+.1f}%)" if tot_in else
          "  paper book is empty")
    for pos in led["positions"]:
        if pos["status"] in ("open", "flagged", "unlisted"):
            pnl = ""
            if pos.get("last_price_usd") and pos.get("entry_price_usd"):
                pnl = f" {(pos['last_price_usd'] / pos['entry_price_usd'] - 1) * 100:+.1f}%"
            print(f"  {pos['status']:>8}  {pos['name'][:28]:<28} "
                  f"entry {fmt_price(pos['entry_price_usd'])}{pnl}")
    return 0


# ---------------------------------------------------------------- report

def _svg_curve(curve, sol_curve, dates, w=760, h=220):
    if not curve:
        return "<p>No equity curve.</p>"
    vals = [v for _, v in curve]
    if sol_curve:
        vals += sol_curve
    lo, hi = min(vals), max(vals)
    if hi == lo:
        hi = lo + 1
    def xy(i, v):
        x = 40 + (w - 50) * i / max(len(curve) - 1, 1)
        y = h - 25 - (h - 40) * (v - lo) / (hi - lo)
        return x, y
    def path(series):
        pts = " ".join(f"{xy(i, v)[0]:.1f},{xy(i, v)[1]:.1f}"
                       for i, v in enumerate(series))
        return pts
    strat = path([v for _, v in curve])
    sol = path(sol_curve) if sol_curve else ""
    d0 = datetime.fromtimestamp(dates[0] / 1000, tz=timezone.utc).strftime("%Y-%m-%d")
    d1 = datetime.fromtimestamp(dates[-1] / 1000, tz=timezone.utc).strftime("%Y-%m-%d")
    return f"""<svg viewBox="0 0 {w} {h}" width="100%" role="img"
  aria-label="Equity curve, strategy vs buy-and-hold SOL">
<rect x="0" y="0" width="{w}" height="{h}" fill="#f7f7f2"/>
<line x1="40" y1="{h-25}" x2="{w-10}" y2="{h-25}" stroke="#999"/>
<line x1="40" y1="15" x2="40" y2="{h-25}" stroke="#999"/>
<polyline points="{sol}" fill="none" stroke="#888" stroke-width="1.5"/>
<polyline points="{strat}" fill="none" stroke="#0b5fff" stroke-width="2"/>
<text x="40" y="12" font-size="11" fill="#333">paper equity, $1,000 start
 — blue: scout strategy, grey: buy-and-hold SOL</text>
<text x="40" y="{h-8}" font-size="11" fill="#333">{d0}</text>
<text x="{w-90}" y="{h-8}" font-size="11" fill="#333">{d1}</text>
<text x="{w-10}" y="20" font-size="11" fill="#333" text-anchor="end">
max ${hi:,.0f} / min ${lo:,.0f}</text>
</svg>"""


def cmd_report():
    scores_p = os.path.join(OUT_DIR, "scores.json")
    bt_p = os.path.join(OUT_DIR, "backtest.json")
    if not os.path.exists(scores_p):
        print("no scores: run `python3 scout.py score` first", file=sys.stderr)
        return 1
    with open(scores_p) as f:
        scored = json.load(f)
    bt = None
    if os.path.exists(bt_p):
        with open(bt_p) as f:
            bt = json.load(f)
    led = load_ledger()
    esc = html.escape

    rows = []
    for i, s in enumerate(scored["pools"], 1):
        fl = ",".join(s["flags"] + s["warnings"]) or "-"
        rows.append(
            f"<tr><td>{i}</td><td>{esc(s['name'])}</td>"
            f"<td>{s['score']:.1f}</td><td>{s['components']['momentum']:.0f}</td>"
            f"<td>{s['components']['liquidity']:.0f}</td>"
            f"<td>{s['components']['turnover']:.0f}</td>"
            f"<td>{s['components']['participation']:.0f}</td>"
            f"<td>{s['components']['buy_pressure']:.0f}</td>"
            f"<td>{s['price_change_24h_pct']:+.1f}%</td>"
            f"<td>${s['reserve_usd']:,.0f}</td>"
            f"<td>${s['volume_24h_usd']:,.0f}</td>"
            f"<td>{esc(fl)}</td>"
            f"<td>{'PICK' if s['pick'] else ''}</td>"
            f"<td><a href=\"{esc(s['geckoterminal_url'])}\">pool</a></td></tr>")

    bt_html = "<p>Backtest not run yet — run <code>python3 scout.py backtest</code>.</p>"
    if bt:
        r = bt["result"]
        bt_html = f"""
<h2>Backtest — the scoring rule on 90 days of real prices</h2>
<p>$1,000 paper, fee 0.3% + slippage 0.5% per fill, universe
{esc(str(r['universe_size']))} long-tail Solana coins
(${BT_MIN_MC_USD:,.0f}–${BT_MAX_MC_USD:,.0f} market cap). Rule: enter the top
3 coins by 7-day momentum z-score when z &gt; 1 and at least 2 coins have
z &gt; 0; exit when z &lt; 0.</p>
<table><tr><th>Strategy final</th><th>Return</th><th>Max drawdown</th>
<th>Trades</th><th>Round trips</th><th>Buy-and-hold SOL</th>
<th>Equal-weight hold</th></tr>
<tr><td>${r['strategy_final_usd']:,.2f}</td>
<td>{r['strategy_total_return_pct']:+.1f}%</td>
<td>{r['max_drawdown_pct']:.1f}%</td><td>{r['trades']}</td>
<td>{r['round_trips_won']}W / {r['round_trips_lost']}L</td>
<td>${r['benchmark_sol_final_usd']:,.2f}</td>
<td>${r['benchmark_equal_weight_final_usd']:,.2f}</td></tr></table>
{_svg_curve(bt["equity_curve"], bt.get("sol_bnh_curve"), bt["dates"])}
<p><b>Graveyard check:</b> {r['graveyard_down_over_50pct_from_90d_high']} of
{r['universe_size']} universe coins are down more than 50% from their 90-day
high. Long-tail means most names lose — the rule's job is to avoid them,
not to find a guaranteed winner.</p>
<p><i>{esc(r['note'])}</i></p>"""

    led_rows = ""
    for pos in led["positions"]:
        pnl = ""
        if pos.get("last_price_usd") and pos.get("entry_price_usd"):
            pnl = f"{(pos['last_price_usd'] / pos['entry_price_usd'] - 1) * 100:+.1f}%"
        led_rows += (f"<tr><td>{esc(pos['name'])}</td>"
                     f"<td>{esc(pos['status'])}</td>"
                     f"<td>{esc(fmt_price(pos['entry_price_usd']))}</td>"
                     f"<td>{esc(fmt_price(pos.get('last_price_usd')))}</td>"
                     f"<td>{esc(pnl)}</td>"
                     f"<td>{esc(pos['opened_at'])}</td></tr>")

    pool_bt_html = ""
    pb_p = os.path.join(OUT_DIR, "backtest_pools.json")
    if os.path.exists(pb_p):
        with open(pb_p) as f:
            pb = json.load(f)
        r = pb["result"]
        pool_bt_html = f"""
<h2>Backtest 2 — the same rule on pool closes (bias-corrected)</h2>
<p>$1,000 paper, fee 0.3% + slippage 0.5% per fill, universe
{esc(str(r['universe_size']))} Solana DEX pools
({esc(r.get('universe_kind', ''))}), effective window
{esc(str(r['window_days']))} days. Same 7-day momentum z-score rule as
above — but the prices are pool-level daily closes from the keyed
CoinGecko onchain OHLCV endpoint, so crashed and unlisted tokens are in
the universe instead of being invisible.</p>
<table><tr><th>Strategy final</th><th>Return</th><th>Max drawdown</th>
<th>Trades</th><th>Round trips</th><th>Buy-and-hold SOL</th>
<th>Equal-weight hold</th></tr>
<tr><td>${r['strategy_final_usd']:,.2f}</td>
<td>{r['strategy_total_return_pct']:+.1f}%</td>
<td>{r['max_drawdown_pct']:.1f}%</td><td>{r['trades']}</td>
<td>{r['round_trips_won']}W / {r['round_trips_lost']}L</td>
<td>${r['benchmark_sol_final_usd']:,.2f}</td>
<td>${r['benchmark_equal_weight_final_usd']:,.2f}</td></tr></table>
{_svg_curve(pb["equity_curve"], pb.get("sol_bnh_curve"), pb["dates"])}
<p><b>Dead pools:</b> {r['dead_down_over_50pct_from_90d_high']} of
{r['universe_size']} pools are down more than 50% from their 90-day high,
{r['dead_down_over_90pct_from_90d_high']} of them down more than 90%.</p>
<p><i>{esc(r['note'])}</i></p>"""

    doc = f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<title>Solana Long-Tail Scout — report</title>
<style>
body{{font-family:system-ui,-apple-system,sans-serif;max-width:960px;
margin:2em auto;padding:0 1em;color:#222;line-height:1.5}}
table{{border-collapse:collapse;width:100%;font-size:13px}}
th,td{{border:1px solid #ccc;padding:4px 6px;text-align:right}}
th:first-child,td:first-child,th:nth-child(2),td:nth-child(2)
{{text-align:left}}
h1{{font-size:22px}} h2{{font-size:18px;margin-top:1.5em}}
code{{background:#eee;padding:0 3px}}
</style></head><body>
<h1>Solana Long-Tail Scout</h1>
<p>Scored {esc(scored['scored_at'])} from CoinGecko data fetched
{esc(scored['source_fetched_at'])}. Picks: {len(scored['picks'])} of
{len(scored['pools'])} trending pools. Data: CoinGecko API
(<a href="https://www.coingecko.com/en/api">coingecko.com/api</a>).
Not financial advice.</p>
<h2>Live scan — Solana trending pools</h2>
<table><tr><th>#</th><th>Pool</th><th>Score</th><th>Mom</th><th>Liq</th>
<th>Turn</th><th>Part</th><th>Buys</th><th>24h</th><th>Reserves</th>
<th>Vol 24h</th><th>Flags</th><th></th><th>Link</th></tr>
{''.join(rows)}</table>
<p>Score = 0.35·momentum + 0.20·liquidity + 0.15·turnover +
0.15·participation + 0.15·buy pressure. A pool becomes a pick at score
≥ 45 with no hard flag (DISTRESS, THIN_LIQUIDITY, NEW_POOL, NO_VOLUME).
See STRATEGY.md for the full rules.</p>
{bt_html}
{pool_bt_html}
<h2>Paper ledger</h2>
<table><tr><th>Pool</th><th>Status</th><th>Entry</th><th>Last</th>
<th>P&amp;L</th><th>Opened</th></tr>{led_rows or
'<tr><td colspan="6">No paper positions yet.</td></tr>'}</table>
<p>Paper positions are $100 notional each, opened when a pool becomes a
pick. They are marked against the latest scan; a pool that stops trending
is marked <i>unlisted</i>, a pool that trips a flag is marked
<i>flagged</i>.</p>
<p><i>Method and limits: STRATEGY.md in the repo. Every number above comes
from a cached CoinGecko API response under data/; nothing is invented.</i></p>
</body></html>"""
    os.makedirs(OUT_DIR, exist_ok=True)
    with open(os.path.join(OUT_DIR, "report.html"), "w") as f:
        f.write(doc)
    print(f"report: {os.path.join(OUT_DIR, 'report.html')}")
    return 0


# ---------------------------------------------------------------- main

def main(argv=None):
    ap = argparse.ArgumentParser(
        description="Solana Long-Tail Scout: CoinGecko-driven research "
                    "agent for Solana DEX pools.")
    ap.add_argument("command", choices=["fetch", "score", "brief", "ledger",
                                        "backtest", "backtest_pools", "report",
                                        "all"],
                    help="fetch: pull live data; score: rank pools; brief: "
                         "write research briefs; ledger: paper-trade picks; "
                         "backtest: 90d rule test on listed coins; "
                         "backtest_pools: same rule on pool OHLCV closes "
                         "(needs API key); report: HTML report; "
                         "all: run the full pipeline")
    ap.add_argument("--api-key", default=None,
                    help="CoinGecko API key (or COINGECKO_API_KEY env). "
                         "Unlocks new pools / pool OHLCV / token info.")
    ap.add_argument("--api-key-type", default=None, choices=["demo", "pro"],
                    help="demo (default) or pro key type")
    args = ap.parse_args(argv)
    client = ApiClient(api_key=args.api_key, key_type=args.api_key_type)
    order = {"fetch": ["fetch"], "score": ["score"], "brief": ["brief"],
             "ledger": ["ledger"], "backtest": ["backtest"],
             "backtest_pools": ["backtest_pools"], "report": ["report"],
             "all": ["fetch", "score", "brief", "backtest", "backtest_pools",
                     "ledger", "report"]}[args.command]
    for cmd in order:
        if cmd == "fetch":
            cmd_fetch(client)
        elif cmd == "score":
            if cmd_score():
                return 1
        elif cmd == "brief":
            if cmd_brief():
                return 1
        elif cmd == "ledger":
            if cmd_ledger():
                return 1
        elif cmd == "backtest":
            if cmd_backtest(client):
                return 1
        elif cmd == "backtest_pools":
            if cmd_backtest_pools(client):
                return 1
        elif cmd == "report":
            if cmd_report():
                return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
