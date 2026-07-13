"""
IPOR Plasma Vault auto-discovery + per-wallet balance reader.

The IPOR team publishes the canonical Plasma Vaults registry on S3 — every Fusion vault
across Ethereum, Arbitrum, Base, Unichain, and Plasma chains appears there with full
metadata: address, underlying asset, decimals, USD price. We pull that list and probe
each portfolio wallet against every vault — any non-zero `balanceOf` becomes an
Evaluations row, routed to the USDC/ETH/BTC group by the underlying asset's symbol.

This means: when Tesseract deploys to a new IPOR vault, it shows up in the dashboard
automatically after the next refresh — no code change, no per-vault config.

Avalanche IPOR vaults aren't in the IPOR registry yet; those stay hardcoded in
`avalanche.py` until IPOR's list catches up.
"""

from __future__ import annotations

import gzip
import json
import os
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any, Dict, List, Optional, Tuple

from eth_abi import decode as abi_decode
from eth_abi import encode as abi_encode

# Multicall3 — canonical deterministic deployment at the same address on every EVM chain
# we target (Ethereum, Arbitrum, Base, Unichain, Plasma). Lets us collapse N per-vault
# RPC calls into a single aggregate3() call per chain, which is the difference between
# the page loading in ~1s vs. timing out at the EB gateway.
MULTICALL3 = "0xca11bde05977b3631167028862be2a173976ca11"
MULTICALL3_AGG3_SELECTOR = "0x82ad56cb"  # aggregate3((address,bool,bytes)[])
_RPC_TIMEOUT_S = 8.0  # per-chain ceiling; if a public RPC stalls, skip it instead of blocking the page

IPOR_REGISTRY_URL = "https://api.ipor.io/dapp/plasma-vaults-list"

# Vaults not (yet) in IPOR's published registry but still scanned by the same code path.
# Add a new entry the moment Tesseract is funded into a new IPOR vault — it'll be picked
# up on the next refresh. When IPOR adds it to the canonical list, dedup happens by address
# in `fetch_registry`, so you can leave the entry here forever or remove it as cleanup.
#
# Required fields per entry: chainId, address, name, assetAddress, assetSymbol, assetDecimals.
# USD pricing is auto-handled by `_to_anchor_units` (it looks up the asset's USD price from
# the group's anchor price map), so `assetUsdPrice_18` is optional here.
EXTRA_VAULTS: List[Dict[str, Any]] = [
    {
        "chainId": 1,
        "address": "0xC19892E2f9403c2B89C9084eCba0a63Eea1b6771",
        "name": "TESS WETH Lending Vault",
        "vaultSymbol": "tessWETHLend",
        "assetAddress": "0xc02aaa39b223fe8d0a0e5c4f27ead9083c756cc2",
        "assetSymbol": "WETH",
        "assetDecimals": 18,
    },
    {
        "chainId": 1,
        "address": "0x888e1d3C509C80e24cAb8A4872E164b7e5A6eB10",
        "name": "TESS USDC Ethena Loop Vault",
        "vaultSymbol": "tessUSDCEthenaLoop",
        "assetAddress": "0xa0b86991c6218b36c1d19d4a2e9eb0ce3606eb48",
        "assetSymbol": "USDC",
        "assetDecimals": 6,
    },
]

# chainId → (env var for RPC override, public fallback RPC, display chain name).
# When adding a new chain, set the env var on EB if you want to use a private RPC.
CHAIN_RPCS: Dict[int, Tuple[str, str, str]] = {
    1:     ("ETH_RPC_URL",       "https://ethereum.publicnode.com", "ethereum"),
    42161: ("ARBITRUM_RPC_URL",  "https://arb1.arbitrum.io/rpc",    "arbitrum"),
    8453:  ("BASE_RPC_URL",      "https://mainnet.base.org",        "base"),
    130:   ("UNICHAIN_RPC_URL",  "https://mainnet.unichain.org",    "unichain"),
    9745:  ("PLASMA_RPC_URL",    "https://rpc.plasma.to",           "plasma"),
}

_REGISTRY_TTL_S = 3600.0  # registry rarely changes; refresh hourly
_POSITION_TTL_S = 300.0   # per-wallet probe results cached 5 min
_REG_LOCK = threading.Lock()
_POS_LOCK = threading.Lock()
_REG_CACHE: Dict[str, Tuple[float, List[Dict[str, Any]]]] = {}
_POS_CACHE: Dict[str, Tuple[float, List[Dict[str, Any]]]] = {}

# Exposed for the /evaluations/refresh handler — clears both registry and per-wallet caches.
class _CombinedCache:
    def clear(self) -> None:
        with _REG_LOCK:
            _REG_CACHE.clear()
        with _POS_LOCK:
            _POS_CACHE.clear()
_CACHE = _CombinedCache()


def fetch_registry() -> Tuple[List[Dict[str, Any]], Optional[str]]:
    """Cached fetch of the IPOR Plasma Vaults registry, with `EXTRA_VAULTS` appended.
    If a vault address appears in both, the public registry entry wins (it has prices)."""
    now = time.time()
    with _REG_LOCK:
        hit = _REG_CACHE.get("registry")
        if hit and (now - hit[0]) < _REGISTRY_TTL_S:
            return hit[1], None

    err: Optional[str] = None
    public_vaults: List[Dict[str, Any]] = []
    try:
        req = urllib.request.Request(IPOR_REGISTRY_URL, headers={
            "accept": "application/json",
            "accept-encoding": "gzip",
        })
        with urllib.request.urlopen(req, timeout=30) as r:
            raw = r.read()
            if (r.headers.get("Content-Encoding") or "").lower() == "gzip" or raw[:2] == b"\x1f\x8b":
                raw = gzip.decompress(raw)
        public_vaults = json.loads(raw).get("plasmaVaults") or []
    except Exception as e:
        err = f"IPOR registry: {e}"

    seen = {(v.get("address") or "").lower() for v in public_vaults if v.get("address")}
    merged = list(public_vaults)
    for extra in EXTRA_VAULTS:
        addr = (extra.get("address") or "").lower()
        if not addr or addr in seen:
            continue
        merged.append(extra)
        seen.add(addr)

    with _REG_LOCK:
        _REG_CACHE["registry"] = (now, merged)
    return merged, err


def _rpc_url_for(chain_id: int) -> Optional[str]:
    cfg = CHAIN_RPCS.get(chain_id)
    if not cfg:
        return None
    env_var, fallback, _name = cfg
    return (os.environ.get(env_var) or fallback).rstrip("/")


def _eth_call(rpc: str, to: str, data: str, timeout: float = _RPC_TIMEOUT_S) -> Optional[str]:
    payload = json.dumps({
        "jsonrpc": "2.0", "id": 1, "method": "eth_call",
        "params": [{"to": to, "data": data}, "latest"],
    }).encode()
    # Some public RPCs (blastapi, ankr) reject requests without a recognizable User-Agent —
    # urllib's default is empty, which gets quietly bounced. Curl gets through because it
    # always sends a UA. Spoof a generic browser UA to stay on the happy path.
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


def _hex_int(h: Optional[str]) -> int:
    if not h or not h.startswith("0x") or len(h) <= 2:
        return 0
    try:
        return int(h, 16)
    except ValueError:
        return 0


def _multicall3(rpc: str, calls: List[Tuple[str, str]]) -> Optional[List[Tuple[bool, bytes]]]:
    """Batch many staticcalls into one RPC via Multicall3.aggregate3.

    `calls` is a list of (target_address, calldata_hex) pairs. Returns a parallel list of
    (success, return_bytes) tuples, or None if the whole multicall failed. Individual call
    failures don't abort the batch (allowFailure=True per call).
    """
    if not calls:
        return []
    encoded = [
        (target, True, bytes.fromhex(data[2:] if data.startswith("0x") else data))
        for target, data in calls
    ]
    try:
        arg = abi_encode(["(address,bool,bytes)[]"], [encoded])
    except Exception:
        return None
    raw = _eth_call(rpc, MULTICALL3, MULTICALL3_AGG3_SELECTOR + arg.hex())
    if not raw or not raw.startswith("0x") or len(raw) <= 2:
        return None
    try:
        return abi_decode(["(bool,bytes)[]"], bytes.fromhex(raw[2:]))[0]
    except Exception:
        return None


def _classify_group(symbol: str) -> Optional[str]:
    """Map an underlying asset's symbol to a portfolio group via the existing hints."""
    from zerion import GROUP_SYMBOL_HINTS
    s = (symbol or "").upper()
    for grp, hints in GROUP_SYMBOL_HINTS.items():
        if any(h in s for h in hints):
            return grp
    return None


def _scan_chain(chain_id: int, chain_vaults: List[Dict[str, Any]], wallet: str) -> List[Dict[str, Any]]:
    """Multicall-batched scan of every vault on a single chain. Two RPC roundtrips total:
    one for all balanceOf calls, one for convertToAssets on the non-zero hits."""
    rpc = _rpc_url_for(chain_id)
    if not rpc or not chain_vaults:
        return []

    wallet_arg = wallet[2:].lower().rjust(64, "0")
    bal_calls = [
        ((v.get("address") or "").strip(), "0x70a08231" + wallet_arg)
        for v in chain_vaults
        if v.get("address")
    ]
    bal_results = _multicall3(rpc, bal_calls)
    if bal_results is None:
        return []

    # Stage 2: convertToAssets only for vaults with non-zero share balance.
    hits: List[Tuple[Dict[str, Any], int]] = []
    for v, (ok, ret_bytes) in zip(chain_vaults, bal_results):
        if not ok or len(ret_bytes) < 32:
            continue
        bal = int.from_bytes(ret_bytes[-32:], "big")
        if bal > 0:
            hits.append((v, bal))
    if not hits:
        return []

    # Stage 2: two calls per hit — convertToAssets(shares) and decimals() — batched into a
    # single multicall. Interleave: [cta, dec, cta, dec, …]. Some IPOR vaults use 8- or
    # 20-decimal shares that don't match their underlying, so we always read them fresh
    # rather than assuming.
    combined_calls: List[Tuple[str, str]] = []
    for v, bal in hits:
        addr = (v.get("address") or "").strip()
        combined_calls.append((addr, "0x07a2d13a" + format(bal, "064x")))  # convertToAssets(bal)
        combined_calls.append((addr, "0x313ce567"))                        # decimals()
    combined_results = _multicall3(rpc, combined_calls)
    if combined_results is None:
        return []

    rows: List[Dict[str, Any]] = []
    for i, (v, bal) in enumerate(hits):
        cta_ok, cta_ret = combined_results[2 * i]
        dec_ok, dec_ret = combined_results[2 * i + 1]
        if not cta_ok or len(cta_ret) < 32:
            continue
        assets = int.from_bytes(cta_ret[-32:], "big")
        if assets == 0:
            continue
        asset_dec = int(v.get("assetDecimals") or 0)
        if asset_dec <= 0:
            continue
        assets_human = assets / (10 ** asset_dec)

        # Share decimals + shares_human — falls back to 18 if the decimals() call failed.
        share_dec = 18
        if dec_ok and len(dec_ret) >= 32:
            share_dec = int.from_bytes(dec_ret[-32:], "big") or 18
        shares_human = bal / (10 ** share_dec)
        share_price: Optional[float] = None
        if shares_human > 0:
            share_price = assets_human / shares_human

        try:
            usd_price = int(v.get("assetUsdPrice_18") or 0) / 1e18
        except (TypeError, ValueError):
            usd_price = 0.0
        value_usd = assets_human * usd_price if usd_price > 0 else None
        group = _classify_group(v.get("assetSymbol"))
        if not group:
            continue
        vault_addr = (v.get("address") or "").strip()
        rows.append({
            "source": "IPOR Fusion",
            "vault": vault_addr.lower(),
            "share_token": vault_addr.lower(),
            "holder": wallet,
            "strategy_name": v.get("name") or v.get("vaultSymbol") or "IPOR Plasma Vault",
            "asset_symbol": v.get("assetSymbol") or "?",
            "asset_address": (v.get("assetAddress") or "").lower(),
            "assets_human": assets_human,
            "value_usd": value_usd,
            "shares_human": shares_human,
            "shares_symbol": v.get("vaultSymbol") or "",
            "share_price": share_price,
            "chain": CHAIN_RPCS[chain_id][2],
            "_group": group,
        })
    return rows


def fetch_ipor_positions(wallet: str) -> Tuple[List[Dict[str, Any]], Optional[str]]:
    """Scan the IPOR registry for any Plasma Vault `wallet` holds shares in. Uses
    Multicall3 to batch per-chain reads and fans chains out in parallel — total wall
    time ≈ slowest single chain's RPC, regardless of vault count."""
    addr = (wallet or "").strip()
    if not addr or not addr.startswith("0x"):
        return [], None  # IPOR registry is EVM-only; silently skip non-EVM wallets

    cache_key = addr.lower()
    now = time.time()
    with _POS_LOCK:
        hit = _POS_CACHE.get(cache_key)
        if hit and (now - hit[0]) < _POSITION_TTL_S:
            return list(hit[1]), None

    vaults, err = fetch_registry()
    if err:
        return [], err

    by_chain: Dict[int, List[Dict[str, Any]]] = {}
    for v in vaults:
        cid = v.get("chainId")
        if cid is None or not _rpc_url_for(cid):
            continue
        by_chain.setdefault(cid, []).append(v)

    rows: List[Dict[str, Any]] = []
    if by_chain:
        with ThreadPoolExecutor(max_workers=len(by_chain)) as ex:
            futures = {ex.submit(_scan_chain, cid, vs, addr): cid for cid, vs in by_chain.items()}
            for fut in as_completed(futures):
                try:
                    rows.extend(fut.result())
                except Exception:
                    # If a chain blows up, drop its results but keep the others.
                    pass

    with _POS_LOCK:
        _POS_CACHE[cache_key] = (now, list(rows))
    return rows, None
