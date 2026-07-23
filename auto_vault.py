"""
Auto-classify wallet-held ERC-4626 tokens by their underlying asset.

When a wallet holds a token that:
 - isn't in any of our group allowlists (USDC/ETH/BTC),
 - isn't tagged by Zerion's protocol heuristic,
 - is a standard ERC-4626 wrapping a known group anchor (USDC, WBTC, cbBTC, WETH, etc.),

we want it to appear in the right portfolio anyway. This is the safety net for vaults
that are too new for IPOR's published registry (or any other curated source) — the same
class of problem we saw with TESS WETH Lending Vault and the new cbBTC IPOR vaults.

The flow: take a wallet's Zerion-reported token list, multicall `asset()` on every
unknown token, then `balanceOf` + `convertToAssets` on the ones whose `asset()` matches
a known group anchor. Emit a row per match. Two RPC roundtrips per chain regardless of
how many candidates exist.
"""

from __future__ import annotations

import json
import os
import threading
import time
import urllib.request
from typing import Any, Dict, List, Optional, Set, Tuple

from eth_abi import decode as abi_decode
from eth_abi import encode as abi_encode

MULTICALL3 = "0xca11bde05977b3631167028862be2a173976ca11"

# chain_name (matches `chain` field on wallet rows) → {underlying_asset_addr: group}.
# When a wallet's unknown token has asset() == one of these addresses, route it to the
# named group. Add entries when a new underlying needs to count toward a portfolio.
GROUP_ASSETS_BY_CHAIN: Dict[str, Dict[str, str]] = {
    "ethereum": {
        "0xa0b86991c6218b36c1d19d4a2e9eb0ce3606eb48": "usdc",  # USDC
        "0xdac17f958d2ee523a2206206994597c13d831ec7": "usdc",  # USDT
        "0x6b175474e89094c44da98b954eedeac495271d0f": "usdc",  # DAI
        "0x4c9edd5852cd905f086c759e8383e09bff1e68b3": "usdc",  # USDe
        "0x83f20f44975d03b1b09e64809b757c47f942beea": "usdc",  # sDAI
        "0x8292bb45bf1ee4d140127049757c2e0ff06317ed": "usdc",  # RLUSD
        "0xc02aaa39b223fe8d0a0e5c4f27ead9083c756cc2": "eth",   # WETH
        "0x7f39c581f595b53c5cb19bd0b3f8da6c935e2ca0": "eth",   # wstETH
        "0xae7ab96520de3a18e5e111b5eaab095312d7fe84": "eth",   # stETH
        "0xae78736cd615f374d3085123a210448e74fc6393": "eth",   # rETH
        "0xbe9895146f7af43049ca1c1ae358b0541ea49704": "eth",   # cbETH (Ethereum)
        "0xcd5fe23c85820f7b72d0926fc9b05b43e359b7ee": "eth",   # weETH
        "0xa1290d69c65a6fe4df752f95823fae25cb99e5a7": "eth",   # rsETH
        "0x2260fac5e5542a773aa44fbcfedf7c193bc2c599": "btc",   # WBTC
        "0xcbb7c0000ab88b473b1f5afd9ef808440eed33bf": "btc",   # cbBTC
        "0x18084fba666a33d37592fa2633fd49a74dd93a88": "btc",   # tBTC
    },
    "base": {
        "0x833589fcd6edb6e08f4c7c32d4f71b54bda02913": "usdc",  # USDC native on Base
        "0xcbb7c0000ab88b473b1f5afd9ef808440eed33bf": "btc",   # cbBTC on Base
        "0x4200000000000000000000000000000000000006": "eth",   # WETH on Base
        "0x2ae3f1ec7f1f5012cfeab0185bfc7aa3cf0dec22": "eth",   # cbETH on Base
        "0xb6fe221fe9eef5aba221c348ba20a1bf5e73624c": "eth",   # rETH on Base
        "0xc1cba3fcea344f92d9239c08c0568f6f2f0ee452": "eth",   # wstETH on Base
        "0x04c0599ae5a44757c0af6f9ec3b93da8976c150a": "eth",   # weETH on Base
    },
    "arbitrum": {
        "0xaf88d065e77c8cc2239327c5edb3a432268e5831": "usdc",  # USDC native on Arbitrum
        "0xff970a61a04b1ca14834a43f5de4533ebddb5cc8": "usdc",  # USDC.e on Arbitrum
        "0x82af49447d8a07e3bd95bd0d56f35241523fbab1": "eth",   # WETH on Arbitrum
        "0x5979d7b546e38e414f7e9822514be443a4800529": "eth",   # wstETH on Arbitrum
        "0xec70dcb4a1efa46b8f2d97c310c9c4790ba5ffa8": "eth",   # rETH on Arbitrum
        "0x35751007a407ca6feffe80b3cb397736d2cf4dbe": "eth",   # weETH on Arbitrum
        "0x2f2a2543b76a4166549f7aab2e75bef0aefc5b0f": "btc",   # WBTC on Arbitrum
    },
}

# Underlying asset → ERC-20 decimals. Hardcoded for the assets above; lets us convert
# raw `convertToAssets` output to a human number without an extra `decimals()` RPC call.
ASSET_DECIMALS: Dict[str, int] = {
    # USD stables (6 dec native, 18 dec yield variants)
    "0xa0b86991c6218b36c1d19d4a2e9eb0ce3606eb48": 6,
    "0xdac17f958d2ee523a2206206994597c13d831ec7": 6,
    "0x833589fcd6edb6e08f4c7c32d4f71b54bda02913": 6,
    "0xaf88d065e77c8cc2239327c5edb3a432268e5831": 6,
    "0xff970a61a04b1ca14834a43f5de4533ebddb5cc8": 6,
    "0x6b175474e89094c44da98b954eedeac495271d0f": 18,
    "0x4c9edd5852cd905f086c759e8383e09bff1e68b3": 18,
    "0x83f20f44975d03b1b09e64809b757c47f942beea": 18,
    "0x8292bb45bf1ee4d140127049757c2e0ff06317ed": 18,
    # ETH and LSTs (all 18 dec)
    "0xc02aaa39b223fe8d0a0e5c4f27ead9083c756cc2": 18,
    "0x4200000000000000000000000000000000000006": 18,
    "0x82af49447d8a07e3bd95bd0d56f35241523fbab1": 18,
    "0x7f39c581f595b53c5cb19bd0b3f8da6c935e2ca0": 18,
    "0xae7ab96520de3a18e5e111b5eaab095312d7fe84": 18,
    "0xae78736cd615f374d3085123a210448e74fc6393": 18,
    "0xbe9895146f7af43049ca1c1ae358b0541ea49704": 18,
    "0xcd5fe23c85820f7b72d0926fc9b05b43e359b7ee": 18,
    "0xa1290d69c65a6fe4df752f95823fae25cb99e5a7": 18,
    "0x2ae3f1ec7f1f5012cfeab0185bfc7aa3cf0dec22": 18,
    "0xb6fe221fe9eef5aba221c348ba20a1bf5e73624c": 18,
    "0xc1cba3fcea344f92d9239c08c0568f6f2f0ee452": 18,
    "0x04c0599ae5a44757c0af6f9ec3b93da8976c150a": 18,
    "0x5979d7b546e38e414f7e9822514be443a4800529": 18,
    "0xec70dcb4a1efa46b8f2d97c310c9c4790ba5ffa8": 18,
    "0x35751007a407ca6feffe80b3cb397736d2cf4dbe": 18,
    # BTC variants (8 dec, except tBTC which is 18)
    "0x2260fac5e5542a773aa44fbcfedf7c193bc2c599": 8,
    "0xcbb7c0000ab88b473b1f5afd9ef808440eed33bf": 8,
    "0x18084fba666a33d37592fa2633fd49a74dd93a88": 18,
    "0x2f2a2543b76a4166549f7aab2e75bef0aefc5b0f": 8,
}

# Underlying asset → canonical symbol. Auto-discovered rows have `assets_human` in
# UNDERLYING units (via convertToAssets), so `asset_symbol` must name the underlying
# too — otherwise the row's "Native" tooltip mixes an underlying amount with a share
# symbol (e.g. "5.682792 tesscbBTCcbETH" when the number is actually cbBTC).
ASSET_SYMBOL: Dict[str, str] = {
    # USD stables
    "0xa0b86991c6218b36c1d19d4a2e9eb0ce3606eb48": "USDC",
    "0xdac17f958d2ee523a2206206994597c13d831ec7": "USDT",
    "0x833589fcd6edb6e08f4c7c32d4f71b54bda02913": "USDC",
    "0xaf88d065e77c8cc2239327c5edb3a432268e5831": "USDC",
    "0xff970a61a04b1ca14834a43f5de4533ebddb5cc8": "USDC.e",
    "0x6b175474e89094c44da98b954eedeac495271d0f": "DAI",
    "0x4c9edd5852cd905f086c759e8383e09bff1e68b3": "USDe",
    "0x83f20f44975d03b1b09e64809b757c47f942beea": "sDAI",
    "0x8292bb45bf1ee4d140127049757c2e0ff06317ed": "sUSDe",
    # ETH & LSTs
    "0xc02aaa39b223fe8d0a0e5c4f27ead9083c756cc2": "WETH",
    "0x4200000000000000000000000000000000000006": "WETH",
    "0x82af49447d8a07e3bd95bd0d56f35241523fbab1": "WETH",
    "0x7f39c581f595b53c5cb19bd0b3f8da6c935e2ca0": "wstETH",
    "0xae7ab96520de3a18e5e111b5eaab095312d7fe84": "stETH",
    "0xae78736cd615f374d3085123a210448e74fc6393": "rETH",
    # BTC variants
    "0x2260fac5e5542a773aa44fbcfedf7c193bc2c599": "WBTC",
    "0xcbb7c0000ab88b473b1f5afd9ef808440eed33bf": "cbBTC",
    "0x18084fba666a33d37592fa2633fd49a74dd93a88": "tBTC",
    "0x2f2a2543b76a4166549f7aab2e75bef0aefc5b0f": "LBTC",
}

# Chain-name → (env var, public fallback RPC). Mirrors ipor.py.
CHAIN_RPCS: Dict[str, Tuple[str, str]] = {
    "ethereum": ("ETH_RPC_URL",      "https://ethereum.publicnode.com"),
    "base":     ("BASE_RPC_URL",     "https://mainnet.base.org"),
    "arbitrum": ("ARBITRUM_RPC_URL", "https://arb1.arbitrum.io/rpc"),
}

_TTL_S = 300.0
_CACHE_LOCK = threading.Lock()
_CACHE: Dict[Tuple[str, str], Tuple[float, List[Dict[str, Any]]]] = {}


def _rpc_url(chain: str) -> Optional[str]:
    cfg = CHAIN_RPCS.get(chain)
    if not cfg:
        return None
    env, fallback = cfg
    return (os.environ.get(env) or fallback).rstrip("/")


def _eth_call(rpc: str, to: str, data: str, timeout: float = 10.0) -> Optional[str]:
    payload = json.dumps({
        "jsonrpc": "2.0", "id": 1, "method": "eth_call",
        "params": [{"to": to, "data": data}, "latest"],
    }).encode()
    req = urllib.request.Request(rpc, data=payload, headers={
        "content-type": "application/json",
        "accept": "application/json",
        "user-agent": "morpho-parser/1.0",
    })
    try:
        with urllib.request.urlopen(req, timeout=timeout) as f:
            return json.loads(f.read()).get("result")
    except Exception:
        return None


def _multicall3(rpc: str, calls: List[Tuple[str, str]]) -> Optional[List[Tuple[bool, bytes]]]:
    if not calls:
        return []
    encoded = [
        (t, True, bytes.fromhex(d[2:] if d.startswith("0x") else d))
        for t, d in calls
    ]
    try:
        arg = abi_encode(["(address,bool,bytes)[]"], [encoded])
    except Exception:
        return None
    raw = _eth_call(rpc, MULTICALL3, "0x82ad56cb" + arg.hex())
    if not raw or not raw.startswith("0x") or len(raw) <= 2:
        return None
    try:
        return abi_decode(["(bool,bytes)[]"], bytes.fromhex(raw[2:]))[0]
    except Exception:
        return None


def discover_vault_rows(
    wallet_rows: List[Dict[str, Any]],
    chain: str,
    wallet: str,
    exclude_addrs: Set[str],
) -> List[Dict[str, Any]]:
    """For each wallet-held token NOT in `exclude_addrs`, check if it's a 4626 vault
    wrapping a known group anchor. If yes, emit an Evaluations row routed to that
    group with the convertToAssets-derived underlying amount."""
    rpc = _rpc_url(chain)
    assets_map = GROUP_ASSETS_BY_CHAIN.get(chain) or {}
    if not rpc or not assets_map or not wallet_rows:
        return []

    cache_key = (wallet.lower(), chain)
    now = time.time()
    with _CACHE_LOCK:
        hit = _CACHE.get(cache_key)
        if hit and (now - hit[0]) < _TTL_S:
            return list(hit[1])

    # Candidates: rows with a non-empty token address not already classified, positive amount.
    #
    # Zerion tags tokens sitting inside DeFi protocols (Morpho supplies, Aave aTokens,
    # Compound cTokens, etc.) with a `protocol` field. Those rows have a dedicated code
    # path in this repo:
    #   - Morpho supply/borrow → `_fetch_morpho_borrow_rows` (uses net = collateral - debt)
    #   - Aave aTokens          → allowlisted in USDC_/BTC_/ETH_GROUP_TOKENS
    #   - IPOR Fusion           → the IPOR registry probe in ipor.py
    #   - Compound / Spark / …  → the protocol classifier in `positions_for_group`
    #
    # If we ALSO auto-classify these via asset() → known-underlying, we double-count.
    # Concretely: a Morpho wsrUSD supply of $236K would land in USDC portfolio alongside
    # our Morpho fetcher's $53K net row, inflating the total. So auto-discovery skips
    # rows Zerion already tags with a known DeFi protocol.
    from zerion import KNOWN_DEFI_PROTOCOLS
    candidates: List[Tuple[str, Dict[str, Any]]] = []
    seen: Set[str] = set()
    for r in wallet_rows:
        addr = (r.get("vault") or "").lower()
        if not addr or addr in exclude_addrs or addr in seen:
            continue
        protocol = (r.get("protocol") or "").lower()
        if protocol and any(p in protocol for p in KNOWN_DEFI_PROTOCOLS):
            continue
        amt = r.get("assets_human")
        try:
            if amt is None or float(amt) <= 0:
                continue
        except (TypeError, ValueError):
            continue
        seen.add(addr)
        candidates.append((addr, r))

    if not candidates:
        with _CACHE_LOCK:
            _CACHE[cache_key] = (now, [])
        return []

    # Stage 1: batch asset() across all candidates. Tokens that aren't 4626 vaults
    # silently fail (the call reverts) — they get dropped, no harm done.
    asset_results = _multicall3(rpc, [(addr, "0x38d52e0f") for addr, _ in candidates])
    if asset_results is None:
        return []

    matches: List[Tuple[str, Dict[str, Any], str, str]] = []
    for (addr, row), (ok, ret) in zip(candidates, asset_results):
        if not ok or len(ret) < 32:
            continue
        asset_addr = ("0x" + ret[-20:].hex()).lower()
        if asset_addr in (None, "", "0x" + "0" * 40):
            continue
        group = assets_map.get(asset_addr)
        if not group:
            continue
        matches.append((addr, row, asset_addr, group))

    if not matches:
        with _CACHE_LOCK:
            _CACHE[cache_key] = (now, [])
        return []

    # Stage 2: balanceOf for each match (don't trust Zerion's amount — it may be at a
    # different decimal precision than the vault's actual shares value).
    wallet_arg = wallet[2:].lower().rjust(64, "0")
    bal_results = _multicall3(rpc, [(addr, "0x70a08231" + wallet_arg) for addr, _, _, _ in matches])
    if bal_results is None:
        return []
    bals: List[int] = []
    for (ok, ret) in bal_results:
        bals.append(int.from_bytes(ret[-32:], "big") if ok and len(ret) >= 32 else 0)

    # Stage 3: convertToAssets(balance) for each non-zero match.
    cta_calls = []
    cta_index = []  # parallel index into matches
    for i, (addr, _row, _asset, _grp) in enumerate(matches):
        if bals[i] == 0:
            continue
        cta_calls.append((addr, "0x07a2d13a" + format(bals[i], "064x")))
        cta_index.append(i)
    cta_results = _multicall3(rpc, cta_calls) if cta_calls else []
    if cta_results is None:
        cta_results = []

    rows: List[Dict[str, Any]] = []
    for idx, (ok, ret) in zip(cta_index, cta_results):
        if not ok or len(ret) < 32:
            continue
        addr, row, asset_addr, group = matches[idx]
        assets_raw = int.from_bytes(ret[-32:], "big")
        if assets_raw == 0:
            continue
        dec = ASSET_DECIMALS.get(asset_addr, 18)
        assets_human = assets_raw / (10 ** dec)
        share_sym = row.get("symbol") or "?"
        rows.append({
            "source": "Vault (auto)",
            "vault": addr,
            "share_token": addr,
            "holder": wallet,
            "strategy_name": row.get("vault_name") or row.get("strategy_name") or share_sym,
            # `assets_human` is in UNDERLYING units (convertToAssets output), so
            # `asset_symbol` must name the underlying — not the share token — otherwise
            # the anchor-unit conversion tooltip mislabels the number.
            "asset_symbol": ASSET_SYMBOL.get(asset_addr, share_sym),
            "shares_symbol": share_sym,
            "asset_address": asset_addr,
            "assets_human": assets_human,
            "chain": chain,
            "_group": group,
        })

    with _CACHE_LOCK:
        _CACHE[cache_key] = (now, list(rows))
    return rows
