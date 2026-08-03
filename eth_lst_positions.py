"""
ETH LST wallet balances — direct on-chain reads of rETH / sfrxETH / ETHx / cbETH
and each token's ETH exchange rate. Used to surface liquid-staking holdings held
directly in a wallet (not through a vault) that would otherwise be missed by our
vault-oriented aggregators.

Chain-aware: Ethereum covers rETH/sfrxETH/frxETH/ETHx; Base covers cbETH. Each call
returns per-token human-scale ETH-equivalent so callers can sum, convert to BTC via
the ETH/BTC price ratio, and display as a single portfolio row.
"""

from __future__ import annotations

import json
import os
import urllib.request
from typing import Dict, List, Optional, Tuple


# balanceOf(address) — ERC20 standard
_BALANCE_OF_SEL = "0x70a08231"

# Rocket Pool rETH (Ethereum) — has its own getExchangeRate() returning ETH per rETH.
_RETH_ADDRESS = "0xae78736Cd615f374D3085123A210448E74Fc6393"
_RETH_RATE_SEL = "0xe6aa216c"  # getExchangeRate()

# Frax sfrxETH (Ethereum) — ERC-4626 wrapper for frxETH. convertToAssets(1e18) returns
# frxETH per share; frxETH itself is ~1:1 with ETH so we treat that as ETH per sfrxETH.
_SFRXETH_ADDRESS = "0xac3E018457B222d93114458476f3E3416Abbe38F"
_FRXETH_ADDRESS = "0x5E8422345238F34275888049021821E8E08CAa1f"  # unstaked, 1:1 ETH
_ERC4626_CONVERT_TO_ASSETS_SEL = "0x07a2d13a"  # convertToAssets(uint256)

# Stader ETHx (Ethereum) — the ETH exchange rate lives on the StaderStakePoolsManager
# contract, not on the ETHx token itself. Same selector name as Rocket Pool.
_ETHX_ADDRESS = "0xA35b1B31Ce002FBF2058D22F30f95D405200A15b"
_STADER_POOLS_MGR = "0xcf5EA1b38380f6aF39068375516Daf40Ed70D299"

# Coinbase cbETH (Base) — the bridged token doesn't expose exchangeRate() on Base;
# the rate lives on the Ethereum mainnet cbETH contract and is the same for the
# bridged Base token (1 cbETH backs the same ETH globally). Read balance on Base,
# rate on Ethereum.
_CBETH_BASE_ADDRESS = "0x2ae3f1ec7f1f5012cfeab0185bfc7aa3cf0dec22"
_CBETH_ETH_ADDRESS = "0xbe9895146f7af43049ca1c1ae358b0541ea49704"
_CBETH_RATE_SEL = "0x3ba0b9a9"  # exchangeRate()

# ETH residual scan: canonical WETH per chain + Lido wstETH (Ethereum-only). The
# stEthPerToken() view returns ETH per wstETH (18 decimals).
_WETH_BY_CHAIN: Dict[str, str] = {
    "ethereum": "0xc02aaa39b223fe8d0a0e5c4f27ead9083c756cc2",
    "base":     "0x4200000000000000000000000000000000000006",
    "unichain": "0x4200000000000000000000000000000000000006",
    "arbitrum": "0x82af49447d8a07e3bd95bd0d56f35241523fbab1",
    "optimism": "0x4200000000000000000000000000000000000006",
}
_WSTETH_ADDRESS = "0x7f39c581f595b53c5cb19bd0b3f8da6c935e2ca0"
_WSTETH_RATE_SEL = "0x035faf82"  # stEthPerToken()


def _rpc_url(chain: str) -> str:
    if chain == "base":
        return (os.environ.get("BASE_RPC_URL") or "https://mainnet.base.org").rstrip("/")
    if chain == "unichain":
        return (os.environ.get("UNICHAIN_RPC_URL") or "https://mainnet.unichain.org").rstrip("/")
    if chain == "arbitrum":
        return (os.environ.get("ARBITRUM_RPC_URL") or "https://arb1.arbitrum.io/rpc").rstrip("/")
    if chain == "optimism":
        return (os.environ.get("OPTIMISM_RPC_URL") or "https://mainnet.optimism.io").rstrip("/")
    return (os.environ.get("ETH_RPC_URL") or "https://eth-mainnet.public.blastapi.io").rstrip("/")


def _eth_get_balance(rpc: str, wallet: str, timeout: float = 10.0) -> int:
    """Native chain-token balance via eth_getBalance. Returns 0 on any failure."""
    payload = json.dumps({
        "jsonrpc": "2.0", "id": 1, "method": "eth_getBalance",
        "params": [wallet, "latest"],
    }).encode()
    req = urllib.request.Request(rpc, data=payload, headers={
        "content-type": "application/json",
        "user-agent": "morpho-parser/1.0",
    })
    try:
        with urllib.request.urlopen(req, timeout=timeout) as f:
            r = json.loads(f.read()).get("result")
        return int(r, 16) if r and r.startswith("0x") else 0
    except Exception:
        return 0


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


def fetch_eth_lst_holdings(wallet: str, chain: str = "ethereum") -> Tuple[List[Dict[str, float]], Optional[str]]:
    """Return `[{symbol, balance, eth_per_token, eth_equivalent}, …]` for the LSTs a
    wallet holds on `chain`. Skips zero balances; returns an empty list — not an error —
    when the wallet holds none of the supported tokens.

    Supported chains: `ethereum` (rETH, sfrxETH, frxETH, ETHx), `base` (cbETH)."""
    rpc = _rpc_url(chain)

    out: List[Dict[str, float]] = []

    if chain == "ethereum":
        # rETH
        reth_bal = _balance_of(rpc, _RETH_ADDRESS, wallet)
        if reth_bal > 0:
            rate = _hex_to_int(_eth_call(rpc, _RETH_ADDRESS, _RETH_RATE_SEL))
            if rate > 0:
                balance = reth_bal / 1e18
                eth_per = rate / 1e18
                out.append({
                    "symbol": "rETH", "token_address": _RETH_ADDRESS.lower(),
                    "balance": balance, "eth_per_token": eth_per,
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
                    "symbol": "sfrxETH", "token_address": _SFRXETH_ADDRESS.lower(),
                    "balance": balance, "eth_per_token": eth_per,
                    "eth_equivalent": balance * eth_per,
                })

        # Unstaked frxETH (1:1 with ETH) — rare, but include for completeness.
        frx_bal = _balance_of(rpc, _FRXETH_ADDRESS, wallet)
        if frx_bal > 0:
            balance = frx_bal / 1e18
            out.append({
                "symbol": "frxETH", "token_address": _FRXETH_ADDRESS.lower(),
                "balance": balance, "eth_per_token": 1.0,
                "eth_equivalent": balance,
            })

        # ETHx — rate on the pools manager, not on the token itself.
        ethx_bal = _balance_of(rpc, _ETHX_ADDRESS, wallet)
        if ethx_bal > 0:
            rate = _hex_to_int(_eth_call(rpc, _STADER_POOLS_MGR, _RETH_RATE_SEL))
            if rate > 0:
                balance = ethx_bal / 1e18
                eth_per = rate / 1e18
                out.append({
                    "symbol": "ETHx", "token_address": _ETHX_ADDRESS.lower(),
                    "balance": balance, "eth_per_token": eth_per,
                    "eth_equivalent": balance * eth_per,
                })

    elif chain == "base":
        # cbETH on Base — balance from Base, rate from Ethereum mainnet cbETH contract
        # (bridged Base token has no exchangeRate() view; rate is the same globally).
        cbeth_bal = _balance_of(rpc, _CBETH_BASE_ADDRESS, wallet)
        if cbeth_bal > 0:
            eth_rpc = _rpc_url("ethereum")
            rate = _hex_to_int(_eth_call(eth_rpc, _CBETH_ETH_ADDRESS, _CBETH_RATE_SEL))
            if rate > 0:
                balance = cbeth_bal / 1e18
                eth_per = rate / 1e18
                out.append({
                    "symbol": "cbETH", "token_address": _CBETH_BASE_ADDRESS.lower(),
                    "balance": balance, "eth_per_token": eth_per,
                    "eth_equivalent": balance * eth_per,
                })

    return out, None


def fetch_eth_dust_holdings(wallet: str, chain: str = "ethereum") -> Tuple[List[Dict[str, float]], Optional[str]]:
    """Return residual ETH-family balances (native ETH, wrapped ETH, and — on Ethereum —
    wstETH) for a wallet on the given chain. Complements `fetch_eth_lst_holdings`, which
    covers the more exotic LST tokens; this catches leftover ETH sitting in a wallet
    that a portfolio isn't otherwise attributing.

    Same row shape: `[{symbol, balance, eth_per_token, eth_equivalent}, …]`. Skips zero
    balances; returns an empty list — not an error — when the wallet holds no residuals."""
    rpc = _rpc_url(chain)
    out: List[Dict[str, float]] = []

    # Native chain token — Unichain/Base/Optimism/Arbitrum all use ETH as native, so
    # this is safe on any chain in `_WETH_BY_CHAIN`. Callers passing a non-ETH chain
    # would need a different aggregator (see avalanche.py for AVAX).
    native_raw = _eth_get_balance(rpc, wallet)
    if native_raw > 0:
        balance = native_raw / 1e18
        out.append({
            "symbol": "ETH", "token_address": "",  # native, no contract address
            "balance": balance, "eth_per_token": 1.0,
            "eth_equivalent": balance,
        })

    # Canonical WETH (18 dec) on this chain — 1:1 with ETH.
    weth_addr = _WETH_BY_CHAIN.get(chain)
    if weth_addr:
        weth_bal = _balance_of(rpc, weth_addr, wallet)
        if weth_bal > 0:
            balance = weth_bal / 1e18
            out.append({
                "symbol": "WETH", "token_address": weth_addr.lower(),
                "balance": balance, "eth_per_token": 1.0,
                "eth_equivalent": balance,
            })

    # wstETH — Lido's wrapped stETH is on Ethereum only in its canonical form. If we
    # start caring about the L2-bridged wstETH tokens (Base, Arbitrum, etc.) we'll need
    # per-chain entries here since the rate view lives on the mainnet contract.
    if chain == "ethereum":
        wsteth_bal = _balance_of(rpc, _WSTETH_ADDRESS, wallet)
        if wsteth_bal > 0:
            rate = _hex_to_int(_eth_call(rpc, _WSTETH_ADDRESS, _WSTETH_RATE_SEL))
            if rate > 0:
                balance = wsteth_bal / 1e18
                eth_per = rate / 1e18
                out.append({
                    "symbol": "wstETH", "token_address": _WSTETH_ADDRESS.lower(),
                    "balance": balance, "eth_per_token": eth_per,
                    "eth_equivalent": balance * eth_per,
                })

    # cbETH on Base — treated as dust when it's a small wallet-held residual (Coinbase
    # yield reward or leftover from unwinding a loop position). Rate lives on the
    # mainnet cbETH contract; the bridged Base token doesn't expose exchangeRate().
    if chain == "base":
        cbeth_bal = _balance_of(rpc, _CBETH_BASE_ADDRESS, wallet)
        if cbeth_bal > 0:
            eth_rpc = _rpc_url("ethereum")
            rate = _hex_to_int(_eth_call(eth_rpc, _CBETH_ETH_ADDRESS, _CBETH_RATE_SEL))
            if rate > 0:
                balance = cbeth_bal / 1e18
                eth_per = rate / 1e18
                out.append({
                    "symbol": "cbETH", "token_address": _CBETH_BASE_ADDRESS.lower(),
                    "balance": balance, "eth_per_token": eth_per,
                    "eth_equivalent": balance * eth_per,
                })

    return out, None
