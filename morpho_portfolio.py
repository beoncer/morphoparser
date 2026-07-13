"""
Morpho on-chain portfolio: user positions + market context + prioritized USDC-market ideas.
Uses https://api.morpho.org/graphql (see https://docs.morpho.org/api/morpho).
"""

from __future__ import annotations

import os
import threading
import time
from functools import wraps
from typing import Any, Callable, Dict, List, Optional, Tuple

import requests

from spark_lend import fetch_spark_savings_vault_positions, fetch_spark_supply_positions

GRAPHQL_ENDPOINT = "https://api.morpho.org/graphql"
USDC_ETHEREUM = "0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48"
MAX_SANE_APY = 0.5
# Hide rows that round to $0.0000 at 4 decimals (dust / stale USD fields).
MIN_DISPLAY_SUPPLY_USD = 1e-4


_CACHE_LOCK = threading.Lock()
_CACHE: Dict[Tuple[Any, ...], Tuple[float, Any]] = {}


def _hashable(v: Any) -> Any:
    if isinstance(v, (list, tuple)):
        return tuple(_hashable(x) for x in v)
    if isinstance(v, dict):
        return tuple(sorted((k, _hashable(val)) for k, val in v.items()))
    return v


def _ttl_cache(ttl_seconds: float) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    def decorator(fn: Callable[..., Any]) -> Callable[..., Any]:
        @wraps(fn)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            key = (fn.__name__, _hashable(args), _hashable(tuple(sorted(kwargs.items()))))
            now = time.time()
            with _CACHE_LOCK:
                hit = _CACHE.get(key)
                if hit and (now - hit[0]) < ttl_seconds:
                    return hit[1]
            result = fn(*args, **kwargs)
            with _CACHE_LOCK:
                _CACHE[key] = (now, result)
            return result
        return wrapper
    return decorator


USER_QUERY = """
query UserPortfolio($chainId: Int!, $address: String!) {
  userByAddress(chainId: $chainId, address: $address) {
    address
    marketPositions {
      market {
        marketId
        morphoBlue { chain { id network } }
        loanAsset { symbol address decimals }
        collateralAsset { symbol address decimals }
        lltv
        state {
          supplyApy borrowApy utilization
          supplyAssetsUsd borrowAssetsUsd
          supplyAssets borrowAssets
          liquidityAssets liquidityAssetsUsd sizeUsd
        }
      }
      state {
        supplyShares supplyAssets supplyAssetsUsd
        borrowShares borrowAssets borrowAssetsUsd
        collateral collateralUsd
      }
    }
    vaultPositions {
      vault { address name symbol chain { id network } }
      state { assets assetsUsd shares }
    }
  }
}
"""

MARKETS_PAGE = """
query ListedLoanMarkets($first: Int!, $skip: Int!, $chainId: Int!, $loan: [String!]!) {
  markets(
    first: $first
    skip: $skip
    orderBy: SupplyAssetsUsd
    orderDirection: Desc
    where: { chainId_in: [$chainId], loanAssetAddress_in: $loan, listed: true }
  ) {
    items {
      marketId
      collateralAsset { symbol }
      loanAsset { symbol address decimals }
      state {
        supplyApy borrowApy utilization
        supplyAssetsUsd sizeUsd
        liquidityAssets liquidityAssetsUsd
      }
    }
    pageInfo { countTotal }
  }
}
"""


def _post(query: str, variables: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    session = requests.Session()
    session.headers.update(
        {
            "Content-Type": "application/json",
            "User-Agent": "morpho-parser-portfolio/1.0",
        }
    )
    r = session.post(
        GRAPHQL_ENDPOINT,
        json={"query": query, "variables": variables or {}},
        timeout=45,
    )
    r.raise_for_status()
    data = r.json()
    if data.get("errors"):
        raise RuntimeError(str(data["errors"]))
    return data["data"]


def _lltv_to_pct(lltv_raw: Any) -> Optional[float]:
    if lltv_raw is None:
        return None
    try:
        v = float(lltv_raw)
    except (TypeError, ValueError):
        return None
    return round(v / 1e16, 2)  # 1e18 * 100 => 1e16 for percent


def _morpho_market_url(unique_key: str, chain_id: int = 1) -> str:
    chain = "ethereum" if chain_id == 1 else str(chain_id)
    return f"https://app.morpho.org/{chain}/market/{unique_key}"


def _avg_supply_apy_in_window(
    points: List[Tuple[int, float]],
    now_ts: int,
    days: int,
) -> Optional[float]:
    """Mean of daily supply APY samples with x in [now-days, now] (Morpho historicalState, DAY interval)."""
    if not points or days <= 0:
        return None
    cutoff = now_ts - days * 86400
    ys = [
        y
        for (x, y) in points
        if cutoff <= x <= now_ts + 300
        and y == y
        and -0.05 <= y <= MAX_SANE_APY
    ]
    if not ys:
        return None
    return sum(ys) / len(ys)


def _fetch_history_chunk(
    market_ids: List[str],
    chain_id: int,
    now_ts: int,
) -> Dict[str, List[Tuple[int, float]]]:
    """Batched marketById historical supplyApy series."""
    n = len(market_ids)
    if n == 0:
        return {}
    header = (
        "query("
        + ", ".join(f"$id{i}: String!" for i in range(n))
        + ", $chainId: Int!, $opt: TimeseriesOptions!) {\n"
    )
    blocks = []
    for i in range(n):
        blocks.append(
            f"  m{i}: marketById(marketId: $id{i}, chainId: $chainId) {{\n"
            f"    marketId\n"
            f"    historicalState {{ supplyApy(options: $opt) {{ x y }} }}\n"
            f"  }}"
        )
    query = header + "\n".join(blocks) + "\n}"
    variables: Dict[str, Any] = {
        "chainId": chain_id,
        "opt": {
            "startTimestamp": now_ts - 40 * 86400,
            "endTimestamp": now_ts,
            "interval": "DAY",
        },
    }
    for i, mid in enumerate(market_ids):
        variables[f"id{i}"] = mid
    data = _post(query, variables)
    out: Dict[str, List[Tuple[int, float]]] = {}
    for i, mid in enumerate(market_ids):
        block = data.get(f"m{i}") or {}
        hs = block.get("historicalState") or {}
        series = hs.get("supplyApy") or []
        pts: List[Tuple[int, float]] = []
        for pt in series:
            try:
                pts.append((int(pt["x"]), float(pt["y"])))
            except (KeyError, TypeError, ValueError):
                continue
        pts.sort(key=lambda t: t[0])
        out[mid] = pts
    return out


@_ttl_cache(ttl_seconds=300)
def fetch_historical_supply_apy_by_market(
    market_ids: List[str],
    chain_id: int = 1,
    chunk_size: int = 12,
) -> Tuple[Dict[str, List[Tuple[int, float]]], Optional[str]]:
    """Unique market ids → time series of (timestamp, supplyApy). Chunks to stay under API complexity."""
    uniq: List[str] = []
    seen = set()
    for mid in market_ids:
        if mid and mid not in seen:
            seen.add(mid)
            uniq.append(mid)
    merged: Dict[str, List[Tuple[int, float]]] = {}
    err: Optional[str] = None
    now_ts = int(time.time())
    for off in range(0, len(uniq), chunk_size):
        chunk = uniq[off : off + chunk_size]
        try:
            part = _fetch_history_chunk(chunk, chain_id, now_ts)
            merged.update(part)
        except Exception as e:
            err = str(e)
            break
    return merged, err


def attach_historical_supply_apy_averages(
    positions: List[Dict[str, Any]],
    series_by_market: Dict[str, List[Tuple[int, float]]],
    now_ts: int,
) -> None:
    for p in positions:
        mid = p.get("marketId") or ""
        pts = series_by_market.get(mid, [])
        p["supplyApyAvg3d"] = _avg_supply_apy_in_window(pts, now_ts, 3)
        p["supplyApyAvg7d"] = _avg_supply_apy_in_window(pts, now_ts, 7)
        p["supplyApyAvg30d"] = _avg_supply_apy_in_window(pts, now_ts, 30)


def _filter_visible_supply_positions(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    return [p for p in rows if float(p.get("supplyUsd") or 0) >= MIN_DISPLAY_SUPPLY_USD]


def attach_supply_weights(positions: List[Dict[str, Any]]) -> None:
    """Share of each row's supplied USD vs total supplied USD across positions (percent)."""
    total = sum(float(p.get("supplyUsd") or 0) for p in positions)
    for p in positions:
        if total > 0:
            p["weight_pct"] = 100.0 * float(p.get("supplyUsd") or 0) / total
        else:
            p["weight_pct"] = 0.0


def attach_combined_supply_weights(
    morpho_positions: List[Dict[str, Any]],
    spark_positions: List[Dict[str, Any]],
) -> None:
    """Weight % for each row vs total supplied USD (Morpho + Spark)."""
    total = sum(float(p.get("supplyUsd") or 0) for p in morpho_positions) + sum(
        float(p.get("supplyUsd") or 0) for p in spark_positions
    )
    for p in morpho_positions:
        p["weight_pct"] = 100.0 * float(p.get("supplyUsd") or 0) / total if total > 0 else 0.0
    for p in spark_positions:
        p["weight_pct"] = 100.0 * float(p.get("supplyUsd") or 0) / total if total > 0 else 0.0


@_ttl_cache(ttl_seconds=30)
def fetch_user_portfolio(address: str, chain_id: int = 1) -> Optional[Dict[str, Any]]:
    data = _post(USER_QUERY, {"chainId": chain_id, "address": address})
    return data.get("userByAddress")


USER_V2_VAULT_QUERY = """
query UserVaultV2Positions($chainId: Int!, $address: String!) {
  userByAddress(chainId: $chainId, address: $address) {
    address
    vaultV2Positions {
      shares
      assets
      assetsUsd
      vault {
        address
        name
        symbol
        asset { symbol address decimals }
        sharePrice
      }
    }
  }
}
"""


@_ttl_cache(ttl_seconds=60)
def fetch_user_vault_v2_positions(address: str, chain_id: int = 1) -> List[Dict[str, Any]]:
    """Morpho V2 vault positions (separate API from the legacy `marketPositions` / `vaultPositions`).
    V2 vaults are the new allocator-orchestrated vaults like Hyperithm cbBTC Apex on Monad."""
    try:
        data = _post(USER_V2_VAULT_QUERY, {"chainId": chain_id, "address": address})
    except Exception:
        return []
    user = data.get("userByAddress") if data else None
    if not user:
        return []
    return user.get("vaultV2Positions") or []


@_ttl_cache(ttl_seconds=60)
def fetch_listed_candidates(
    chain_id: int,
    loan_address: str,
    pages: int = 3,
    page_size: int = 100,
) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    skip = 0
    for _ in range(pages):
        data = _post(
            MARKETS_PAGE,
            {
                "first": page_size,
                "skip": skip,
                "chainId": chain_id,
                "loan": [loan_address.lower()],
            },
        )
        block = data.get("markets") or {}
        items = block.get("items") or []
        out.extend(items)
        skip += page_size
        total = (block.get("pageInfo") or {}).get("countTotal") or 0
        if skip >= total or not items:
            break
    sane: List[Dict[str, Any]] = []
    for m in out:
        st = m.get("state") or {}
        apy = float(st.get("supplyApy") or 0)
        if apy <= MAX_SANE_APY:
            sane.append(m)
    return sane


def _normalize_positions(raw: Optional[Dict[str, Any]], chain_id: int) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    if not raw:
        return [], []
    rows: List[Dict[str, Any]] = []
    for mp in raw.get("marketPositions") or []:
        m = mp.get("market") or {}
        st = m.get("state") or {}
        ps = mp.get("state") or {}
        supply_usd = float(ps.get("supplyAssetsUsd") or 0)
        supply_assets = float(ps.get("supplyAssets") or 0)
        if supply_assets <= 0 and supply_usd <= 0:
            continue
        loan = m.get("loanAsset") or {}
        coll = m.get("collateralAsset") or {}
        uk = m.get("uniqueKey") or m.get("marketId") or ""
        supply_apy = float(st.get("supplyApy") or 0)
        borrow_apy = float(st.get("borrowApy") or 0)
        util = float(st.get("utilization") or 0)
        liq_raw = float(st.get("liquidityAssets") or 0)
        liq_usd = float(st.get("liquidityAssetsUsd") or 0)
        try:
            loan_dec = int(loan.get("decimals") if loan.get("decimals") is not None else 6)
        except (TypeError, ValueError):
            loan_dec = 6
        scale = float(10**loan_dec) if loan_dec >= 0 else 1.0
        liquidity_loan_human = liq_raw / scale if scale else 0.0
        loan_sym = (loan.get("symbol") or "").upper()
        rows.append(
            {
                "uniqueKey": uk,
                "marketId": m.get("marketId") or uk,
                "chainId": chain_id,
                "loanSymbol": loan.get("symbol", ""),
                "loanAddress": loan.get("address", ""),
                "loanDecimals": loan_dec,
                "collateralSymbol": coll.get("symbol", ""),
                "supplyUsd": supply_usd,
                "supplyAssets": supply_assets,
                "borrowUsd": float(ps.get("borrowAssetsUsd") or 0),
                "supplyApy": supply_apy,
                "borrowApy": borrow_apy,
                "utilization": util,
                "marketSupplyUsd": float(st.get("supplyAssetsUsd") or 0),
                "marketBorrowUsd": float(st.get("borrowAssetsUsd") or 0),
                "marketTvlUsd": float(st.get("sizeUsd") or st.get("supplyAssetsUsd") or 0),
                "lltvPct": _lltv_to_pct(m.get("lltv")),
                "liquidityLoanHuman": liquidity_loan_human,
                "liquidityAssetsUsd": liq_usd,
                "liquidityUsdc": liquidity_loan_human if loan_sym == "USDC" else None,
                "appUrl": _morpho_market_url(uk, chain_id) if uk else "",
                "supplyApyAvg3d": None,
                "supplyApyAvg7d": None,
                "supplyApyAvg30d": None,
            }
        )
    vault_rows: List[Dict[str, Any]] = []
    for vp in raw.get("vaultPositions") or []:
        v = vp.get("vault") or {}
        vs = vp.get("state") or {}
        assets_usd = float(vs.get("assetsUsd") or 0)
        if float(vs.get("assets") or 0) <= 0 and assets_usd <= 0:
            continue
        ch = (v.get("chain") or {}).get("id", chain_id)
        vault_rows.append(
            {
                "vaultAddress": v.get("address", ""),
                "name": v.get("name", ""),
                "symbol": v.get("symbol", ""),
                "chainId": ch,
                "assetsUsd": assets_usd,
                "shares": vs.get("shares"),
            }
        )
    return rows, vault_rows


def _weighted_supply_apy(positions: List[Dict[str, Any]]) -> Optional[float]:
    num = 0.0
    den = 0.0
    for p in positions:
        w = p["supplyUsd"]
        if w <= 0:
            continue
        apy = p["supplyApy"]
        if apy > MAX_SANE_APY:
            continue
        num += w * apy
        den += w
    if den <= 0:
        return None
    return num / den


def build_usdc_markets_browse(
    candidates: List[Dict[str, Any]],
    chain_id: int = 1,
) -> List[Dict[str, Any]]:
    """All listed USDC-loan markets normalized for the browse / optimizer UI, ranked by liquidity then supply APY."""
    scored: List[Tuple[float, float, str, Dict[str, Any]]] = []
    for m in candidates:
        st = m.get("state") or {}
        apy = float(st.get("supplyApy") or 0)
        if apy != apy or apy > MAX_SANE_APY:
            continue
        uk_raw = str(m.get("uniqueKey") or m.get("marketId") or "")
        if not uk_raw.strip():
            continue
        liq_usd = float(st.get("liquidityAssetsUsd") or 0)
        scored.append((liq_usd, apy, uk_raw, m))

    scored.sort(key=lambda t: (-t[0], -t[1], t[2].lower()))

    out: List[Dict[str, Any]] = []
    for rank, (_liq_usd, _apy, uk_raw, m) in enumerate(scored, start=1):
        st = m.get("state") or {}
        loan = m.get("loanAsset") or {}
        try:
            loan_dec = int(loan.get("decimals") if loan.get("decimals") is not None else 6)
        except (TypeError, ValueError):
            loan_dec = 6
        scale = float(10**loan_dec) if loan_dec >= 0 else 1.0
        liq_raw = float(st.get("liquidityAssets") or 0)
        liq_human = liq_raw / scale if scale else 0.0
        liq_usd = float(st.get("liquidityAssetsUsd") or 0)
        apy = float(st.get("supplyApy") or 0)
        coll = (m.get("collateralAsset") or {}).get("symbol", "?")
        uk = m.get("uniqueKey") or m.get("marketId") or ""
        loan_sym = (loan.get("symbol") or "").upper()
        out.append(
            {
                "rank": rank,
                "collateralSymbol": coll,
                "loanSymbol": loan.get("symbol", ""),
                "supplyApy": apy,
                "liquidityAssetsUsd": liq_usd,
                "liquidityLoanHuman": liq_human,
                "liquidityUsdc": liq_human if loan_sym == "USDC" else None,
                "uniqueKey": str(uk),
                "marketId": str(m.get("marketId") or uk),
                "appUrl": _morpho_market_url(str(uk), chain_id),
            }
        )
    return out


def get_portfolio_page_context(
    address: Optional[str] = None,
    chain_id: int = 1,
) -> Dict[str, Any]:
    addr = (address or os.environ.get("MORPHO_PORTFOLIO_ADDRESS") or "").strip()
    if not addr:
        raise ValueError("Set address or MORPHO_PORTFOLIO_ADDRESS")

    user = fetch_user_portfolio(addr, chain_id)
    positions, vaults = _normalize_positions(user, chain_id)
    positions = _filter_visible_supply_positions(positions)

    # 3d/7d/30d historical supply APYs are lazy-loaded via /lo/positions/history after page paint.
    hist_error: Optional[str] = None

    candidates: List[Dict[str, Any]] = []
    cand_error: Optional[str] = None
    try:
        candidates = fetch_listed_candidates(chain_id, USDC_ETHEREUM)
    except Exception as e:
        cand_error = str(e)

    usdc_markets = build_usdc_markets_browse(candidates, chain_id) if candidates else []

    spark_positions: List[Dict[str, Any]] = []
    spark_err_parts: List[str] = []
    spark_savings: List[Dict[str, Any]] = []
    spark_lend: List[Dict[str, Any]] = []
    try:
        spark_savings, se = fetch_spark_savings_vault_positions(addr)
        if se:
            spark_err_parts.append(se)
    except Exception as e:
        spark_err_parts.append(str(e))
    try:
        spark_lend, le = fetch_spark_supply_positions(addr)
        if le:
            spark_err_parts.append(le)
    except Exception as e:
        spark_err_parts.append(str(e))

    spark_positions = _filter_visible_supply_positions(
        list(spark_savings) + list(spark_lend)
    )
    spark_error = "; ".join(spark_err_parts) if spark_err_parts else None

    morpho_supply = sum(float(p.get("supplyUsd") or 0) for p in positions)
    spark_supply = sum(float(p.get("supplyUsd") or 0) for p in spark_positions)
    total_supply = morpho_supply + spark_supply
    position_count = len(positions) + len(spark_positions)

    all_supply_rows: List[Dict[str, Any]] = list(positions) + list(spark_positions)
    w_apy = _weighted_supply_apy(all_supply_rows)

    attach_combined_supply_weights(positions, spark_positions)

    return {
        "tracked_address": user.get("address", addr) if user else addr,
        "user_found": user is not None,
        "positions": positions,
        "vault_positions": vaults,
        "spark_positions": spark_positions,
        "metrics": {
            "position_count": position_count,
            "vault_count": len(vaults),
            "total_supply_usd": total_supply,
            "weighted_supply_apy_pct": (w_apy * 100) if w_apy is not None else None,
        },
        "usdc_markets": usdc_markets,
        "candidates_error": cand_error,
        "history_error": hist_error,
        "spark_error": spark_error,
    }
