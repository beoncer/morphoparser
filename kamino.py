"""
Kamino Finance API client (Solana).

Currently exposes KVault positions: for each vault a Solana wallet holds, returns the
USD-equivalent assets value computed from on-chain shares × Kamino-reported share price
× underlying token price. All three figures come straight from api.kamino.finance.
"""

from __future__ import annotations

import threading
import time
from typing import Any, Dict, List, Optional, Tuple

import requests

KAMINO_BASE = "https://api.kamino.finance"
KAMINO_TIMEOUT_S = 10.0
_TTL_S = 120.0
_CACHE_LOCK = threading.Lock()
_CACHE: Dict[str, Tuple[float, List[Dict[str, Any]], Optional[str]]] = {}


def _get_json(url: str) -> Optional[Any]:
    try:
        r = requests.get(
            url, timeout=KAMINO_TIMEOUT_S, headers={"accept": "application/json"}
        )
    except requests.RequestException:
        return None
    if r.status_code != 200:
        return None
    try:
        return r.json()
    except ValueError:
        return None


KAMINO_REWARD_MINT_SYMBOLS: Dict[str, str] = {
    # Kamino's rewards API stopped including token symbols and prices in late 2026.
    # We resolve symbols via this map (extend as needed) and prices via Jupiter.
    "2b1kV6DkPAnxd5ixfnxCpjxmKwqjjaYmCZfHsFu24GXo": "PYUSD",
}

# Manual overrides for pending Kamino KVault farm rewards. Kamino's REST API only exposes
# tiny direct-lending farm rewards; the meaningful KVault farm rewards live in delegated
# on-chain farm state that requires custom account decoding + proportional-share math to
# read (Kamino's frontend does this via their TS SDK). Until we add that reader, paste
# the amounts you see in Kamino's UI here and update as they accumulate/get claimed.
#
# Shape: wallet_address (case-insensitive) → { reward_mint_symbol → token_amount }.
# For each entry, we look up USD price via Jupiter using the corresponding mint from
# KAMINO_REWARD_MINT_SYMBOLS.
#
# HOUSEKEEPING: when a reward is claimed/swapped, either delete the mint entry from the
# wallet's map or set it to 0 — otherwise the dashboard will keep reporting the stale
# amount indefinitely.
KAMINO_FARM_REWARD_OVERRIDES: Dict[str, Dict[str, float]] = {
    # Cleared 2026-07-13: PYUSD rewards swapped out and position exited. Keep the wallet
    # entry as an empty dict so we know it was tracked; delete entirely if you don't want
    # to re-add rewards for this wallet going forward.
    "7aTY6W9KH31D8b8ysEupzuQsw48NWG6NuFVFVuV5BFsh": {},
}


def _symbol_to_mint(symbol: str) -> Optional[str]:
    for mint, sym in KAMINO_REWARD_MINT_SYMBOLS.items():
        if sym == symbol:
            return mint
    return None


def fetch_portfolio_rewards(wallet: str) -> Tuple[List[Dict[str, Any]], Optional[float], Optional[str]]:
    """Pending farm rewards across all Kamino positions for a wallet.

    Returns (per_token_rows, total_usd, error). Each row aggregates a single mint
    across all farms (so we don't render per-farm duplicates). Token symbols come from
    KAMINO_REWARD_MINT_SYMBOLS; USD prices via Jupiter (Solana's primary price source)."""
    w = (wallet or "").strip()
    if not w:
        return [], None, "wallet required"

    cache_key = f"rewards|{w}"
    now = time.time()
    with _CACHE_LOCK:
        hit = _CACHE.get(cache_key)
        if hit and (now - hit[0]) < _TTL_S:
            return list(hit[1]), hit[2], hit[3] if len(hit) > 3 else None

    data = _get_json(f"{KAMINO_BASE}/portfolio/{w}/rewards")
    if not isinstance(data, dict):
        return [], None, "Kamino: rewards fetch failed"

    # Step 1: sum amounts per mint across farms. Kamino's response uses key `mint`; the
    # older schema had `rewardMint`, so we try both. `amount` is a decimal-string in human
    # units — no `claimed`/`pending`/`value`/`price`/`symbol` fields anymore.
    amounts_by_mint: Dict[str, float] = {}
    for farm in data.get("farms") or []:
        for rw in farm.get("rewards") or []:
            mint = rw.get("mint") or rw.get("rewardMint")
            if not mint:
                continue
            try:
                amt = float(rw.get("amount") or 0)
            except (TypeError, ValueError):
                continue
            if amt <= 0:
                continue
            amounts_by_mint[mint] = amounts_by_mint.get(mint, 0.0) + amt

    # Merge in manual overrides (Kamino UI-sourced KVault farm rewards we can't yet read
    # via API). These add to any API-returned amounts for the same mint.
    manual = KAMINO_FARM_REWARD_OVERRIDES.get(w) or KAMINO_FARM_REWARD_OVERRIDES.get(w.lower()) or {}
    for sym, amt in manual.items():
        if amt is None or amt <= 0:
            continue
        mint = _symbol_to_mint(sym)
        if not mint:
            continue
        amounts_by_mint[mint] = amounts_by_mint.get(mint, 0.0) + float(amt)

    if not amounts_by_mint:
        with _CACHE_LOCK:
            _CACHE[cache_key] = (now, [], 0.0, None)
        return [], 0.0, None

    # Step 2: batch-fetch USD prices for each unique mint via Jupiter.
    from zerion import _solana_jupiter_prices
    try:
        prices = _solana_jupiter_prices(list(amounts_by_mint.keys()))
    except Exception:
        prices = {}

    rows: List[Dict[str, Any]] = []
    for mint, amt in amounts_by_mint.items():
        price = float(prices.get(mint, 0.0))
        rows.append({
            "symbol": KAMINO_REWARD_MINT_SYMBOLS.get(mint, mint[:6]),
            "mint": mint,
            "amount": amt,
            "price_usd": price,
            "value_usd": amt * price,
        })
    total_usd = sum(r["value_usd"] for r in rows)

    with _CACHE_LOCK:
        _CACHE[cache_key] = (now, rows, total_usd, None)
    return rows, total_usd, None


def fetch_kvault_positions(wallet: str) -> Tuple[List[Dict[str, Any]], Optional[str]]:
    """Returns (positions, error). Each row carries `asset_usd` for evaluations rollup."""
    w = (wallet or "").strip()
    if not w:
        return [], "wallet required"

    cache_key = f"kvault|{w}"
    now = time.time()
    with _CACHE_LOCK:
        hit = _CACHE.get(cache_key)
        if hit and (now - hit[0]) < _TTL_S:
            return list(hit[1]), hit[2]

    positions = _get_json(f"{KAMINO_BASE}/kvaults/users/{w}/positions")
    if positions is None:
        return [], "Kamino: positions fetch failed"
    if not isinstance(positions, list):
        return [], "Kamino: unexpected positions shape"

    rows: List[Dict[str, Any]] = []
    for p in positions:
        vault_addr = p.get("vaultAddress") or ""
        try:
            shares = float(p.get("totalShares") or 0)
        except (TypeError, ValueError):
            shares = 0.0
        if shares <= 0 or not vault_addr:
            continue

        metrics = _get_json(f"{KAMINO_BASE}/kvaults/vaults/{vault_addr}/metrics")
        if not isinstance(metrics, dict):
            continue
        try:
            share_price = float(metrics.get("sharePrice") or 0)
            token_price = float(metrics.get("tokenPrice") or 0)
        except (TypeError, ValueError):
            continue
        if share_price <= 0:
            continue

        asset_amount = shares * share_price
        usd_value = asset_amount * token_price if token_price > 0 else 0.0

        # Get the human-friendly vault name + symbol via the shares-mint metadata endpoint
        # (this is what shows up in wallets / explorers).
        vault_meta = _get_json(f"{KAMINO_BASE}/kvaults/vaults/{vault_addr}")
        shares_mint = None
        token_mint = None
        if isinstance(vault_meta, dict):
            state = vault_meta.get("state") or {}
            shares_mint = state.get("sharesMint")
            token_mint = state.get("tokenMint")

        vault_name = ""
        token_symbol = ""
        if shares_mint:
            sm = _get_json(f"{KAMINO_BASE}/kvaults/mints/{shares_mint}/metadata")
            if isinstance(sm, dict):
                vault_name = sm.get("name") or ""
                # symbol is e.g. "kV-PYUSD" — extract the underlying after "kV-"
                ss = sm.get("symbol") or ""
                if ss.lower().startswith("kv-"):
                    token_symbol = ss[3:]
                else:
                    token_symbol = ss

        rows.append({
            "vault_address": vault_addr,
            "vault_name": vault_name or "Kamino KVault",
            "shares_human": shares,
            "share_price": share_price,
            "token_price": token_price,
            "token_mint": token_mint,
            "token_symbol": token_symbol,
            "asset_amount": asset_amount,
            "asset_usd": usd_value,
        })

    with _CACHE_LOCK:
        _CACHE[cache_key] = (now, rows, None)
    return rows, None
