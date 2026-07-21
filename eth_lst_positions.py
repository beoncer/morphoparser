"""
ETH LST wallet balances — direct on-chain reads of rETH / sfrxETH / ETHx and their
per-token ETH exchange rate. Used to surface Ethereum liquid-staking holdings held
directly in a wallet (not through a vault) that would otherwise be missed by our
vault-oriented aggregators.

Each function returns per-token human-scale ETH-equivalent so callers can sum, convert
to BTC via the ETH/BTC price ratio, and display as a single portfolio row.
"""

from __future__ import annotations

import json
import os
import urllib.request
from typing import Dict, List, Optional, Tuple


# balanceOf(address) — ERC20 standard
_BALANCE_OF_SEL = "0x70a08231"

# Rocket Pool rETH — has its own getExchangeRate() returning ETH per rETH (18 decimals)
_RETH_ADDRESS = "0xae78736Cd615f374D3085123A210448E74Fc6393"
_RETH_RATE_SEL = "0xe6aa216c"  # getExchangeRate()

# Frax sfrxETH — ERC-4626 wrapper for frxETH. convertToAssets(1e18) returns frxETH
# per share; frxETH itself is ~1:1 with ETH so we treat that ratio as ETH per sfrxETH.
_SFRXETH_ADDRESS = "0xac3E018457B222d93114458476f3E3416Abbe38F"
_FRXETH_ADDRESS = "0x5E8422345238F34275888049021821E8E08CAa1f"  # unstaked, 1:1 ETH
_ERC4626_CONVERT_TO_ASSETS_SEL = "0x07a2d13a"  # convertToAssets(uint256)

# Stader ETHx — the ETH exchange rate lives on the StaderStakePoolsManager contract,
# not on the ETHx token itself. Same selector name (getExchangeRate) as Rocket Pool.
_ETHX_ADDRESS = "0xA35b1B31Ce002FBF2058D22F30f95D405200A15b"
_STADER_POOLS_MGR = "0xcf5EA1b38380f6aF39068375516Daf40Ed70D299"


def _eth_rpc_url() -> str:
    return (os.environ.get("ETH_RPC_URL") or "https://eth-mainnet.public.blastapi.io").rstrip("/")


def _eth_call(rpc: str, to: str, data: str, timeout: float = 10.0) -> Optional[str]:
    payload = json.dumps({
        "jsonrpc": "2.0", "id": 1, "method": "eth_call",
        "params": [{"to": to, "data": data}, "latest"],
    }).encode()
    req = urllib.request.Request(rpc, data=payload, headers={
        "content-type": "application/json",
        "user-agent": "morpho-parser/1.0",
    })
    try:
        with urllib.request.urlopen(req, timeout=timeout) as f:
            return json.loads(f.read()).get("result")
    except Exception:
        return None


def _hex_to_int(h: Optional[str]) -> int:
    if not h or h == "0x":
        return 0
    try:
        return int(h, 16)
    except (TypeError, ValueError):
        return 0


def _balance_of(rpc: str, token: str, wallet: str) -> int:
    data = _BALANCE_OF_SEL + wallet.lower().replace("0x", "").rjust(64, "0")
    return _hex_to_int(_eth_call(rpc, token, data))


def fetch_eth_lst_holdings(wallet: str) -> Tuple[List[Dict[str, float]], Optional[str]]:
    """For an Ethereum wallet, return `[{symbol, balance, eth_per_token, eth_equivalent}, …]`
    for rETH, sfrxETH, and ETHx (skipping any with zero balance).

    `eth_per_token` uses each protocol's canonical exchange-rate view. Returns an empty
    list — not an error — when the wallet holds none of the three tokens."""
    rpc = _eth_rpc_url()

    out: List[Dict[str, float]] = []

    # rETH
    reth_bal = _balance_of(rpc, _RETH_ADDRESS, wallet)
    if reth_bal > 0:
        rate = _hex_to_int(_eth_call(rpc, _RETH_ADDRESS, _RETH_RATE_SEL))
        if rate > 0:
            balance = reth_bal / 1e18
            eth_per = rate / 1e18
            out.append({
                "symbol": "rETH",
                "token_address": _RETH_ADDRESS.lower(),
                "balance": balance,
                "eth_per_token": eth_per,
                "eth_equivalent": balance * eth_per,
            })

    # sfrxETH — convertToAssets returns frxETH per share (frxETH ≈ 1:1 ETH)
    sfrx_bal = _balance_of(rpc, _SFRXETH_ADDRESS, wallet)
    if sfrx_bal > 0:
        one_share = format(int(1e18), "064x")
        rate = _hex_to_int(_eth_call(rpc, _SFRXETH_ADDRESS,
                                     _ERC4626_CONVERT_TO_ASSETS_SEL + one_share))
        if rate > 0:
            balance = sfrx_bal / 1e18
            eth_per = rate / 1e18
            out.append({
                "symbol": "sfrxETH",
                "token_address": _SFRXETH_ADDRESS.lower(),
                "balance": balance,
                "eth_per_token": eth_per,
                "eth_equivalent": balance * eth_per,
            })

    # Also count unstaked frxETH (1:1 with ETH) — rare to hold, but include for completeness
    frx_bal = _balance_of(rpc, _FRXETH_ADDRESS, wallet)
    if frx_bal > 0:
        balance = frx_bal / 1e18
        out.append({
            "symbol": "frxETH",
            "token_address": _FRXETH_ADDRESS.lower(),
            "balance": balance,
            "eth_per_token": 1.0,
            "eth_equivalent": balance,
        })

    # ETHx — rate on the pools manager, not on the token itself
    ethx_bal = _balance_of(rpc, _ETHX_ADDRESS, wallet)
    if ethx_bal > 0:
        rate = _hex_to_int(_eth_call(rpc, _STADER_POOLS_MGR, _RETH_RATE_SEL))
        if rate > 0:
            balance = ethx_bal / 1e18
            eth_per = rate / 1e18
            out.append({
                "symbol": "ETHx",
                "token_address": _ETHX_ADDRESS.lower(),
                "balance": balance,
                "eth_per_token": eth_per,
                "eth_equivalent": balance * eth_per,
            })

    return out, None
