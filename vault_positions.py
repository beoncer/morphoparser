"""
On-chain ERC4626 vault positions for the Vaults dashboard (Ethereum mainnet).

Reads balances, asset metadata, convertToAssets, and share price via JSON-RPC
(ETH_RPC_URL). Extend VAULT_ALLOCATIONS to add more rows per category.
"""

from __future__ import annotations

import os
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from typing import Any, Dict, List, Tuple

from eth_abi import decode
from eth_abi.exceptions import DecodingError

from spark_lend import _encode_call, _eth_call, _eth_call_soft


RPC_ENV_BY_CHAIN: Dict[str, str] = {
    "ethereum": "ETH_RPC_URL",
    "base": "BASE_RPC_URL",
    "arbitrum": "ARBITRUM_RPC_URL",
    "optimism": "OPTIMISM_RPC_URL",
}


def _rpc_for_chain(chain: str) -> str:
    env_name = RPC_ENV_BY_CHAIN.get((chain or "ethereum").strip().lower())
    if not env_name:
        return ""
    return (os.environ.get(env_name) or "").strip()


def fetch_position(
    rpc_url: str,
    vault: str,
    holder: str,
    chain: str = "ethereum",
) -> Dict[str, Any]:
    """ERC-4626 on-chain read; attaches the chain label for display."""
    row = fetch_erc4626_position(rpc_url, vault, holder)
    row["chain"] = (chain or "ethereum").strip().lower()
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
        "category": "usdc",
        "vault": "0xc2a119ea6de75e4b1451330321cb2474eb8d82d4",
        "holder": "0x6c441a03b149f4CD73EAeC31F10A0f3C952f0dF2",
    },
    {
        "category": "usdc",
        "vault": "0xaf5372792a29dc6b296d6ffd4aa3386aff8f9bb2",
        "holder": "0x6c441a03b149f4CD73EAeC31F10A0f3C952f0dF2",
    },
    {
        "category": "usdc",
        "vault": "0x43a32d4f6c582f281c52393f8f9e5ace1d4a1e68",
        "holder": "0x6c441a03b149f4CD73EAeC31F10A0f3C952f0dF2",
    },
    {
        "category": "usdc",
        "vault": "0x888e1d3c509c80e24cab8a4872e164b7e5a6eb10",
        "holder": "0x6f0f6dd537250352b3ae1443459a642fc89a0277",
    },
    {
        "category": "usdc",
        "vault": "0xc825779c89120eeef746c51130b362478e181d39",
        "holder": "0x6f0f6dd537250352b3ae1443459a642fc89a0277",
    },
    {
        "category": "eth",
        "vault": "0x378d18EcD80430895Df2c034327edAC16b3f1372",
        "holder": "0x45ad14f314b579560e6d9136f707633d00a88ce0",
    },
    {
        "category": "eth",
        "vault": "0xb8a451107a9f87fde481d4d686247d6e43ed715e",
        "holder": "0x45ad14f314b579560e6d9136f707633d00a88ce0",
    },
    {
        "category": "eth",
        "chain": "base",
        "vault": "0xe883426b4fc84a7f5cc86415cabbef43e73a4cc8",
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
        "assets_redeem_raw": None,
        "assets_redeem_human": None,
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

        # previewRedeem applies any vault-level exit fee (e.g. IPOR off-boarding); if absent
        # or equal to convertToAssets, the vault has no fee and the values stay identical.
        prev_b = _eth_call_soft(
            rpc_url,
            vault,
            _encode_call("previewRedeem(uint256)", ("uint256",), (shares,)),
        )
        if prev_b and len(prev_b) >= 32:
            redeem_assets = _dec_u256(prev_b)
            row["assets_redeem_raw"] = str(redeem_assets)
            row["assets_redeem_human"] = redeem_assets / scale_a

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
    eth_rpc = (os.environ.get("ETH_RPC_URL") or "").strip()
    out: Dict[str, Any] = {
        "rpc_configured": bool(eth_rpc),
        "fetch_error": None,
        "updated_iso": None,
        "usdc_rows": [],
        "eth_rows": [],
        "btc_rows": [],
    }
    if not eth_rpc:
        out["fetch_error"] = "Set ETH_RPC_URL to an Ethereum HTTPS RPC endpoint."
        return out

    missing_chains = sorted({
        (a.get("chain") or "ethereum").lower()
        for a in VAULT_ALLOCATIONS
        if not _rpc_for_chain(a.get("chain") or "ethereum")
    })

    usdc: List[Dict[str, Any]] = []
    eth: List[Dict[str, Any]] = []
    btc: List[Dict[str, Any]] = []
    try:
        n = len(VAULT_ALLOCATIONS)
        with ThreadPoolExecutor(max_workers=max(1, min(n, 8))) as pool:
            futures = []
            for a in VAULT_ALLOCATIONS:
                chain = (a.get("chain") or "ethereum").lower()
                rpc = _rpc_for_chain(chain)
                if not rpc:
                    futures.append(None)
                    continue
                futures.append(pool.submit(
                    fetch_position, rpc, a["vault"], a["holder"], chain
                ))
            rows = []
            for a, fut in zip(VAULT_ALLOCATIONS, futures):
                if fut is None:
                    chain = (a.get("chain") or "ethereum").lower()
                    env_name = RPC_ENV_BY_CHAIN.get(chain, f"{chain.upper()}_RPC_URL")
                    rows.append({
                        "vault": a["vault"], "holder": a["holder"], "chain": chain,
                        "error": f"{env_name} not set",
                    })
                else:
                    rows.append(fut.result())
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
    if missing_chains:
        hint = ", ".join(RPC_ENV_BY_CHAIN.get(c, f"{c.upper()}_RPC_URL") for c in missing_chains)
        msg = f"Missing RPC for chain(s): {hint}"
        out["fetch_error"] = f"{out['fetch_error']} · {msg}" if out.get("fetch_error") else msg
    return out
