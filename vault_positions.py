"""
On-chain ERC4626 vault positions for the Vaults dashboard (Ethereum mainnet).

Reads balances, asset metadata, convertToAssets, and share price via JSON-RPC
(ETH_RPC_URL). Extend VAULT_ALLOCATIONS to add more rows per category.
"""

from __future__ import annotations

import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

import requests
from eth_abi import decode
from eth_abi.exceptions import DecodingError

from spark_lend import _encode_call, _eth_call, _eth_call_soft

VAULT_MAP_BASE = (os.environ.get("VAULT_MAP_URL") or "http://vault-map.tesseract.internal:8765").rstrip("/")
VAULT_MAP_TIMEOUT_S = 5.0
_VMAP_TTL_S = 60.0
_VMAP_CACHE_LOCK = threading.Lock()
_VMAP_CACHE: Dict[str, Tuple[float, Optional[Dict[str, Any]]]] = {}


def _fetch_vault_map(vault_address: str, days: int = 30) -> Optional[Dict[str, Any]]:
    """Tesseract vault-map service: latest share price + hourly APY/realized series. None on any failure."""
    addr = (vault_address or "").strip().lower()
    if not addr:
        return None
    key = f"{addr}:{days}"
    now = time.time()
    with _VMAP_CACHE_LOCK:
        hit = _VMAP_CACHE.get(key)
        if hit and (now - hit[0]) < _VMAP_TTL_S:
            return hit[1]
    try:
        r = requests.get(
            f"{VAULT_MAP_BASE}/vaults/{addr}",
            params={"days": days},
            timeout=VAULT_MAP_TIMEOUT_S,
        )
        r.raise_for_status()
        data = r.json()
    except (requests.RequestException, ValueError):
        data = None
    with _VMAP_CACHE_LOCK:
        _VMAP_CACHE[key] = (now, data)
    return data


def _avg_realized_apy(snaps: List[Dict[str, Any]], days: int) -> Optional[float]:
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    vals: List[float] = []
    for s in snaps:
        ts = s.get("blockTimestamp")
        if not ts:
            continue
        try:
            dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        except ValueError:
            continue
        if dt < cutoff:
            continue
        raw = s.get("realized_apy_annualized")
        if raw is None:
            continue
        try:
            vals.append(float(raw))
        except (TypeError, ValueError):
            continue
    if not vals:
        return None
    return sum(vals) / len(vals)


def _vmap_summary(vmap: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    out: Dict[str, Any] = {
        "available": False,
        "share_price": None,
        "apy_net": None,
        "apy_borrow": None,
        "apy_dest": None,
        "apy_supply": None,
        "realized_apy_7d": None,
        "realized_apy_30d": None,
        "latest_hour": None,
        "snapshot_count": 0,
        "name": None,
        "strategy_type": None,
    }
    if not vmap:
        return out
    out["available"] = True
    snaps = vmap.get("snapshots") or []
    out["snapshot_count"] = len(snaps)
    meta = vmap.get("vault") or {}
    out["name"] = meta.get("name")
    out["strategy_type"] = meta.get("strategy_type")
    if not snaps:
        return out

    def _latest_non_null(field: str) -> Tuple[Optional[float], Optional[str]]:
        for s in reversed(snaps):
            raw = s.get(field)
            if raw is None:
                continue
            try:
                return float(raw), s.get("hour")
            except (TypeError, ValueError):
                continue
        return None, None

    sp, sp_hour = _latest_non_null("share_price")
    out["share_price"] = sp
    out["latest_hour"] = sp_hour or snaps[-1].get("hour")
    out["apy_net"], _ = _latest_non_null("apy_net")
    out["apy_borrow"], _ = _latest_non_null("apy_borrow")
    out["apy_dest"], _ = _latest_non_null("apy_dest")
    out["apy_supply"], _ = _latest_non_null("apy_supply")
    out["realized_apy_7d"] = _avg_realized_apy(snaps, 7)
    out["realized_apy_30d"] = _avg_realized_apy(snaps, 30)
    return out


def fetch_position_with_vault_map(rpc_url: str, vault: str, holder: str) -> Dict[str, Any]:
    """ERC-4626 on-chain read + vault-map enrichment. Share price comes from vault-map when available."""
    with ThreadPoolExecutor(max_workers=2) as pool:
        f_chain = pool.submit(fetch_erc4626_position, rpc_url, vault, holder)
        f_vmap = pool.submit(_fetch_vault_map, vault)
        row = f_chain.result()
        vmap = f_vmap.result()
    summary = _vmap_summary(vmap)
    if (
        summary["share_price"] is not None
        and row.get("error") is None
        and row.get("shares_human") is not None
    ):
        try:
            sp = float(summary["share_price"])
            sh = float(row["shares_human"])
            row["share_price"] = sp
            row["assets_human"] = sp * sh
            row["share_price_source"] = "vault_map"
        except (TypeError, ValueError):
            row["share_price_source"] = "on_chain"
    else:
        row["share_price_source"] = "on_chain"
    row["vmap"] = summary
    return row

# category: usdc | eth | btc (display grouping only)
VAULT_ALLOCATIONS: List[Dict[str, str]] = [
    {
        "category": "usdc",
        "vault": "0xc825779C89120eeEf746C51130B362478E181d39",
        "holder": "0x6c441a03b149f4CD73EAeC31F10A0f3C952f0dF2",
    },
    {
        "category": "usdc",
        "vault": "0x32F07401EB177F2c0FC4F95f3928050d88dAe7Ed",
        "holder": "0x6c441a03b149f4CD73EAeC31F10A0f3C952f0dF2",
    },
    {
        "category": "usdc",
        "vault": "0xeef16982403A89BcbF16dff050A5BA5b86a02C8A",
        "holder": "0x6c441a03b149f4CD73EAeC31F10A0f3C952f0dF2",
    },
    {
        "category": "eth",
        "vault": "0x378d18EcD80430895Df2c034327edAC16b3f1372",
        "holder": "0x45ad14f314b579560e6d9136f707633d00a88ce0",
    },
    {
        "category": "btc",
        "vault": "0x5C51Fa43608A140E4510f676d36188ba1Cd1fcae",
        "holder": "0x30C6a0D4c26e883A873852fdE2475A90EE7Dbfcf",
    },
    {
        "category": "btc",
        "vault": "0x61b1EB620613890Daa2763A4F59dF38e46832EF4",
        "holder": "0x804145cec2ea05e53874a382bdb6ead1451c1d40",
    },
    {
        "category": "btc",
        "vault": "0xA9555B1036a090b69BAD3006Ac44c45147C8ec56",
        "holder": "0x804145cec2ea05e53874a382bdb6ead1451c1d40",
    },
    {
        "category": "btc",
        "vault": "0x5C51Fa43608A140E4510f676d36188ba1Cd1fcae",
        "holder": "0x804145cec2ea05e53874a382bdb6ead1451c1d40",
    },
]


def _dec_u256(b: bytes) -> int:
    if not b or len(b) < 32:
        return 0
    return int.from_bytes(b[-32:], "big")


def _dec_string(b: bytes) -> str:
    if not b:
        return ""
    try:
        return decode(["string"], b)[0]
    except DecodingError:
        return ""


def _dec_addr(b: bytes) -> str:
    if not b or len(b) < 32:
        return ""
    try:
        x = decode(["address"], b)[0]
        if isinstance(x, str):
            return x
        return "0x" + bytes(x[-20:]).hex()
    except (DecodingError, TypeError, ValueError):
        return ""


def _call_u256(rpc_url: str, to: str, sig: str, types: Tuple[str, ...], args: Tuple[Any, ...]) -> int:
    data = _encode_call(sig, types, args)
    raw = _eth_call(rpc_url, to, data)
    return _dec_u256(raw)


def _call_str_soft(rpc_url: str, to: str, sig: str, types: Tuple[str, ...], args: Tuple[Any, ...]) -> str:
    data = _encode_call(sig, types, args)
    raw = _eth_call_soft(rpc_url, to, data)
    if not raw:
        return ""
    s = _dec_string(raw)
    return s.strip() if s else ""


def fetch_erc4626_position(rpc_url: str, vault: str, holder: str) -> Dict[str, Any]:
    vault = vault.strip()
    holder = holder.strip()
    row: Dict[str, Any] = {
        "vault": vault,
        "holder": holder,
        "share_token": vault,
        "shares_raw": None,
        "shares_human": None,
        "vault_name": "",
        "symbol": "",
        "share_price": None,
        "assets_raw": None,
        "assets_human": None,
        "asset_address": "",
        "asset_symbol": "",
        "error": None,
    }
    try:
        share_dec = int(_call_u256(rpc_url, vault, "decimals()", (), ()))
        if share_dec < 0 or share_dec > 36:
            share_dec = 18

        shares = int(_call_u256(rpc_url, vault, "balanceOf(address)", ("address",), (holder,)))
        row["shares_raw"] = str(shares)
        scale_s = float(10**share_dec) if share_dec else 1.0
        row["shares_human"] = shares / scale_s

        asset_raw = _eth_call(rpc_url, vault, _encode_call("asset()", (), ()))
        asset_addr = _dec_addr(asset_raw)
        if not asset_addr:
            raise RuntimeError("asset() returned empty address (not ERC4626?)")
        row["asset_address"] = asset_addr

        asset_dec = int(_call_u256(rpc_url, asset_addr, "decimals()", (), ()))
        if asset_dec < 0 or asset_dec > 36:
            asset_dec = 18

        row["asset_symbol"] = _call_str_soft(rpc_url, asset_addr, "symbol()", (), ())

        conv_b = _eth_call(
            rpc_url,
            vault,
            _encode_call("convertToAssets(uint256)", ("uint256",), (shares,)),
        )
        assets = int(_dec_u256(conv_b))
        row["assets_raw"] = str(assets)
        scale_a = float(10**asset_dec) if asset_dec else 1.0
        row["assets_human"] = assets / scale_a

        one_share = 10**share_dec
        conv_1_b = _eth_call(
            rpc_url,
            vault,
            _encode_call("convertToAssets(uint256)", ("uint256",), (one_share,)),
        )
        per_share_assets = int(_dec_u256(conv_1_b))
        row["share_price"] = per_share_assets / scale_a

        row["vault_name"] = _call_str_soft(rpc_url, vault, "name()", (), ())
        sym = ""
        sym_raw = _eth_call_soft(rpc_url, vault, _encode_call("getSymbol()", (), ()))
        if sym_raw:
            sym = _dec_string(sym_raw).strip()
        if not sym:
            sym = _call_str_soft(rpc_url, vault, "symbol()", (), ())
        row["symbol"] = sym
    except Exception as e:
        row["error"] = str(e)
    return row


def get_vaults_page_context() -> Dict[str, Any]:
    rpc = (os.environ.get("ETH_RPC_URL") or "").strip()
    out: Dict[str, Any] = {
        "rpc_configured": bool(rpc),
        "fetch_error": None,
        "updated_iso": None,
        "usdc_rows": [],
        "eth_rows": [],
        "btc_rows": [],
    }
    if not rpc:
        out["fetch_error"] = "Set ETH_RPC_URL to an Ethereum HTTPS RPC endpoint."
        return out

    usdc: List[Dict[str, Any]] = []
    eth: List[Dict[str, Any]] = []
    btc: List[Dict[str, Any]] = []
    try:
        n = len(VAULT_ALLOCATIONS)
        with ThreadPoolExecutor(max_workers=max(1, min(n, 8))) as pool:
            futures = [
                pool.submit(fetch_position_with_vault_map, rpc, a["vault"], a["holder"])
                for a in VAULT_ALLOCATIONS
            ]
            rows = [f.result() for f in futures]
        for alloc, row in zip(VAULT_ALLOCATIONS, rows):
            cat = (alloc.get("category") or "").strip().lower()
            if cat == "usdc":
                usdc.append(row)
            elif cat == "eth":
                eth.append(row)
            elif cat == "btc":
                btc.append(row)
        out["usdc_rows"] = usdc
        out["eth_rows"] = eth
        out["btc_rows"] = btc
        out["updated_iso"] = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    except Exception as e:
        out["fetch_error"] = str(e)
    return out
