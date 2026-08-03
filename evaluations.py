"""
Portfolio evaluations: aggregated positions grouped by USDC, ETH, BTC.

Currently sourced from on-chain vault positions (same set as the Vaults page).
A daily snapshot is persisted at 00:00:00 UTC to EVALUATIONS_SNAPSHOTS_PATH.
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

from aave import fetch_aave_v3_debt
from auto_vault import discover_vault_rows
from avalanche import fetch_avalanche_evaluations_rows
from bitcoin import fetch_bitcoin_balance
from dinero import fetch_pending_redemption as fetch_dinero_pending_redemption
from ipor import fetch_ipor_positions
from monad import fetch_monad_evaluations_rows
from flare import fetch_flare_evaluations_rows
from kamino import fetch_kvault_positions, fetch_portfolio_rewards
from morpho_portfolio import fetch_user_vault_v2_positions
from lst_rates import get_lst_eth_rate
from merkl import fetch_merkl_rewards
from morpho_portfolio import fetch_user_portfolio
from vault_positions import get_vaults_page_context
from zerion import fetch_token_price_usd, fetch_wallet_positions, positions_for_group

SNAPSHOTS_PATH = os.environ.get(
    "EVALUATIONS_SNAPSHOTS_PATH",
    "/tmp/morpho_evaluations_snapshots.json",
)

# Wallets whose Zerion-reported holdings should populate a specific portfolio group.
# Add more here as portfolios expand.
PORTFOLIO_WALLETS: List[Dict[str, Any]] = [
    {"holder": "0x45ad14f314b579560e6d9136f707633d00a88ce0", "group": "eth"},
    {"holder": "0x45ad14f314b579560e6d9136f707633d00a88ce0", "group": "eth", "chain": "base"},
    {"holder": "0xde0AEe03678b7B1b886c501A1B647C7cAf0Cd5e3", "group": "eth"},
    {"holder": "0xde0AEe03678b7B1b886c501A1B647C7cAf0Cd5e3", "group": "eth", "chain": "base"},
    {"holder": "0x6c441a03b149f4cd73eaec31f10a0f3c952f0df2", "group": "usdc"},
    {"holder": "0x6f0f6dd537250352b3ae1443459a642fc89a0277", "group": "usdc"},
    {"holder": "0xbb8de087dd10e68af0249fc4ad83e31a78e7100d", "group": "usdc", "rflr_locked_discount": 0.95},
    {"holder": "0x99ad5b1f77c4652fba35f9de8fa13dfd331e64e4", "group": "usdc", "rflr_locked_discount": 0.95},
    {"holder": "7aTY6W9KH31D8b8ysEupzuQsw48NWG6NuFVFVuV5BFsh", "group": "usdc", "chain": "solana"},
    {"holder": "Yzv1NVLwB872iAaQ41praQWypy7FZAZKqZnh12aGC7w", "group": "btc", "chain": "solana"},
    {"holder": "bc1qnj3cpj53r8pm7tx492rekd2thawrn07gjus5wz", "group": "btc", "chain": "bitcoin"},
    {"holder": "bc1q4fp72cjl7trumga4jq4funjrefagg94pjrr20g", "group": "btc", "chain": "bitcoin"},
    {"holder": "0x46B48240f61C831B85fCf4c198C98028Ab8EE68d", "group": "btc"},
    {"holder": "0x46B48240f61C831B85fCf4c198C98028Ab8EE68d", "group": "btc", "chain": "avalanche"},
    {"holder": "0x804145cEC2eA05e53874a382bdB6EaD1451c1D40", "group": "btc"},
    {"holder": "0x804145cEC2eA05e53874a382bdB6EaD1451c1D40", "group": "btc", "chain": "avalanche"},
    {"holder": "0x804145cEC2eA05e53874a382bdB6EaD1451c1D40", "group": "btc", "chain": "base"},
    {"holder": "0x30C6a0D4c26e883A873852fdE2475A90EE7Dbfcf", "group": "btc"},
]

_SNAPSHOTS_LOCK = threading.Lock()

# Wallets running the leveraged-BTC strategy:
#   1. Supply WBTC to Aave (→ aEthWBTC row shows in BTC portfolio)
#   2. Borrow WETH against it (Aave variableDebtWETH)
#   3. Deposit borrowed WETH into an IPOR stETH-looping vault
#
# For these wallets we AGGREGATE the strategy into the BTC portfolio: the aWBTC row's
# displayed value becomes `aWBTC + (stETH_position − WETH_debt) × ETH/BTC price ratio`
# — the ETH leg's yield spread converted to BTC. The stETH row and the WETH debt are
# absorbed (they don't appear in the ETH portfolio) because economically they're just
# tools for a BTC-denominated play.
#
# Set `stETH_underlying` if you want to restrict aggregation to a specific IPOR row.
# When omitted, the aggregator uses the wallet's unique stETH-underlying IPOR row.
LEVERAGED_BTC_STRATEGY_WALLETS: Dict[str, Dict[str, Any]] = {
    "0x804145cec2ea05e53874a382bdb6ead1451c1d40": {},
    "0x30c6a0d4c26e883a873852fde2475a90ee7dbfcf": {},
}

# Wallets whose directly-held ETH LSTs (rETH / sfrxETH / frxETH / ETHx on Ethereum,
# cbETH on Base) should be aggregated into a BTC-portfolio row, valued in BTC via the
# ETH/BTC price ratio. One row per (wallet, chain). Separate from
# LEVERAGED_BTC_STRATEGY_WALLETS because these are plain wallet balances, not part of
# the stETH+WETH_debt looping strategy.
ETH_LSTS_TO_BTC_WALLETS: Dict[str, List[str]] = {
    "0x30c6a0d4c26e883a873852fde2475a90ee7dbfcf": ["ethereum"],
    # 0x804145's Base cbETH is a small residual — routed via ETH_DUST_TO_BTC_WALLETS
    # (Rewards/dust) instead of ETH LSTs. Kept here as a comment so a future rebalance
    # that leaves a larger, non-dust cbETH position knows to reinstate this entry.
}

# Wallets whose residual ETH-family balances (native ETH / WETH / wstETH) should be
# aggregated into a `Rewards/dust` BTC-portfolio row per (wallet, chain), valued in
# BTC via the ETH/BTC price ratio. Distinct from ETH_LSTS_TO_BTC_WALLETS because these
# are pure residual balances — not intentional yield-bearing positions — and land
# under the "Rewards/dust" concentration bucket rather than "ETH LSTs".
ETH_DUST_TO_BTC_WALLETS: Dict[str, List[str]] = {
    "0x3122d26bc093712b6941e413b575e14c6c721b6a": ["ethereum"],
    "0x46b48240f61c831b85fcf4c198c98028ab8ee68d": ["ethereum", "base"],
    "0x804145cec2ea05e53874a382bdb6ead1451c1d40": ["ethereum", "base"],
    "0x30c6a0d4c26e883a873852fde2475a90ee7dbfcf": ["unichain"],
}

# Aave V3 Ethereum aWBTC receipt token — routes to BTC group via BTC_GROUP_TOKENS
# allowlist. We identify the aWBTC row for a strategy wallet by matching this address.
_AWBTC_ETH_ADDRESS = "0x5ee5bf7ae06d1be5997a1a72006fe6c607ec6de8"

# Claimable-reward rows that are economically part of a "parent" position (rewards earned
# FROM that position). Each rule folds the reward row's balance into the parent row and
# removes the standalone reward row — the parent then displays as
# `position + claimable rewards` with a tooltip breakdown.
#
# Matching: {reward_match, parent_match} where each is a dict of row fields to compare.
# `strategy_contains` does a case-insensitive substring match on `strategy_name`; every
# other key is exact-equality (lowercased). Both rows must exist in the same page render
# for the merge to fire — if the reward is already claimed (row absent) or the parent
# position was closed, the other row is left untouched.
REWARD_ATTRIBUTIONS: List[Dict[str, Any]] = [
    # Merkl rewards on 0x6c44…0dF2 are earned from that wallet's EVK Vault eRLUSD-7
    # position (Euler collateral incentive).
    {
        "reward_match": {
            "source": "Merkl",
            "holder": "0x6c441a03b149f4cd73eaec31f10a0f3c952f0df2",
        },
        "parent_match": {
            "source": "Vault",
            "holder": "0x6c441a03b149f4cd73eaec31f10a0f3c952f0df2",
            "strategy_contains": "EVK Vault eRLUSD-7",
        },
    },
    # Kamino farm rewards on the Solana wallet are earned from the kVault PYUSD Sentora
    # position.
    {
        "reward_match": {
            "source": "Kamino",
            "holder": "7aTY6W9KH31D8b8ysEupzuQsw48NWG6NuFVFVuV5BFsh",
            "strategy_contains": "Kamino farm rewards",
        },
        "parent_match": {
            "source": "Kamino",
            "holder": "7aTY6W9KH31D8b8ysEupzuQsw48NWG6NuFVFVuV5BFsh",
            "strategy_contains": "kVault PYUSD Sentora",
        },
    },
]

GROUP_META = {
    "usdc": {
        "title": "USDC portfolio", "subtitle": "Stablecoin-denominated positions",
        "unit": "USDC", "code": "USDC",
        "anchor_address": "0xa0b86991c6218b36c1d19d4a2e9eb0ce3606eb48",  # USDC
    },
    "eth": {
        "title": "ETH portfolio", "subtitle": "Ether-denominated positions",
        "unit": "ETH", "code": "ETH",
        "anchor_address": "0xc02aaa39b223fe8d0a0e5c4f27ead9083c756cc2",  # WETH as ETH proxy
    },
    "btc": {
        "title": "BTC portfolio", "subtitle": "Bitcoin-denominated positions",
        "unit": "BTC", "code": "BTC",
        "anchor_address": "0x2260fac5e5542a773aa44fbcfedf7c193bc2c599",  # WBTC as BTC proxy
    },
}


def _group_total(rows: List[Dict[str, Any]]) -> Optional[float]:
    total = 0.0
    has_any = False
    for r in rows:
        if r.get("error"):
            continue
        v = r.get("assets_human")
        if v is None:
            continue
        try:
            total += float(v)
            has_any = True
        except (TypeError, ValueError):
            continue
    return total if has_any else None


def _build_price_map(wallet_data: Dict[str, Any]) -> Dict[str, float]:
    """Collect {ethereum_address.lower(): usd_price} from all Zerion wallet responses."""
    pmap: Dict[str, float] = {}
    for rows, _err in wallet_data.values():
        for r in rows or []:
            addr = (r.get("vault") or "").lower()
            price = r.get("share_price")
            if not addr or price is None:
                continue
            try:
                pmap[addr] = float(price)
            except (TypeError, ValueError):
                continue
    return pmap


def _row_token_address(r: Dict[str, Any]) -> str:
    """For vault rows the underlying is `asset_address`; for Zerion wallet rows it's
    `vault` (which stores the token's Ethereum implementation address)."""
    a = (r.get("asset_address") or "").lower()
    if a:
        return a
    return (r.get("vault") or "").lower()


def _to_anchor_units(
    rows: List[Dict[str, Any]],
    anchor_addr: str,
    anchor_unit: str,
    price_map: Dict[str, float],
    rpc_url: str = "",
) -> List[Dict[str, Any]]:
    """Re-denominate each row's asset value into the group's anchor token.

    For the ETH group, the preferred conversion path is the LST's own redemption rate
    read on-chain (`wstETH.stEthPerToken()`, `rETH.getExchangeRate()`, etc.) — this
    matches Debank's valuation methodology and is independent of DEX spot prices.

    Fallback path uses Zerion USD prices: amount × usd_price ÷ anchor_usd_price.
    Rows missing pricing data pass through unchanged.
    """
    anchor_price_usd = price_map.get((anchor_addr or "").lower())
    out: List[Dict[str, Any]] = []
    for r in rows:
        if r.get("error"):
            out.append(r)
            continue
        amount = r.get("assets_human")
        if amount is None:
            out.append(r)
            continue
        token_addr = _row_token_address(r)
        anchor_equiv: Optional[float] = None
        usd: Optional[float] = None

        # Path 1: on-chain LST redemption rate (ETH group only).
        if anchor_unit == "ETH" and rpc_url and token_addr:
            rate = get_lst_eth_rate(token_addr, rpc_url)
            if rate is not None:
                try:
                    anchor_equiv = float(amount) * float(rate)
                    if anchor_price_usd is not None:
                        usd = anchor_equiv * float(anchor_price_usd)
                except (TypeError, ValueError):
                    anchor_equiv = None

        # Path 2: Zerion USD prices.
        if anchor_equiv is None and anchor_price_usd:
            row_usd = r.get("value_usd")
            if row_usd is None and token_addr:
                asset_price = price_map.get(token_addr)
                if asset_price is not None:
                    try:
                        row_usd = float(amount) * float(asset_price)
                    except (TypeError, ValueError):
                        row_usd = None
            if row_usd is not None:
                try:
                    anchor_equiv = float(row_usd) / float(anchor_price_usd)
                    usd = float(row_usd)
                except (TypeError, ValueError, ZeroDivisionError):
                    anchor_equiv = None

        if anchor_equiv is None:
            out.append(r)
            continue

        r2 = dict(r)
        # Only stash the pre-conversion amount/symbol into `assets_native` when the row
        # didn't already provide them. Rows from ONCHAIN_RATE_OVERRIDES pre-set these
        # (e.g. sentBTC pre-sets 19.5617 sentBTC) — we don't want to overwrite that with
        # the ref-token-equivalent amount the override put into assets_human.
        if r.get("assets_native") is None:
            r2["assets_native"] = r.get("assets_human")
        if not r.get("assets_native_symbol"):
            r2["assets_native_symbol"] = r.get("asset_symbol")
        r2["assets_human"] = anchor_equiv
        r2["asset_symbol"] = anchor_unit
        if usd is not None:
            r2["value_usd"] = float(usd)
        out.append(r2)
    return out


def _annotate_source(rows: List[Dict[str, Any]], source: str) -> List[Dict[str, Any]]:
    """Tag each row with its source kind and a unified strategy_name.

    For vaults the strategy name is the vault's name (ERC4626 name()). When other
    sources (Morpho/Spark positions) are added later, give them their own label.
    """
    for r in rows:
        r.setdefault("source", source)
        if "strategy_name" not in r:
            r["strategy_name"] = r.get("vault_name") or ""
    return rows


def _apply_redeem_haircut(rows: List[Dict[str, Any]]) -> None:
    """Swap `assets_human` to `previewRedeem`-based value (after off-boarding fee).

    For vaults where the contract reports an exit fee, ERC-4626 `previewRedeem` returns
    less than `convertToAssets`. We use the lower value here so the Evaluations totals
    reflect the realistic exit amount. Vaults with no fee are left untouched.
    """
    for r in rows:
        redeem = r.get("assets_redeem_human")
        fair = r.get("assets_human")
        if redeem is None or fair is None:
            continue
        try:
            redeem_f = float(redeem)
            fair_f = float(fair)
        except (TypeError, ValueError):
            continue
        if redeem_f >= fair_f - 1e-12:
            continue
        r["assets_human_fair"] = fair_f
        r["assets_human"] = redeem_f
        try:
            r["offboarding_fee_pct"] = (1.0 - redeem_f / fair_f) * 100.0
        except ZeroDivisionError:
            r["offboarding_fee_pct"] = None


_MORPHO_V2_CHAINS = [1, 143, 8453]  # Ethereum, Monad, Base — Morpho V2 supported chains
_MORPHO_V2_CHAIN_NAMES = {1: "ethereum", 143: "monad", 8453: "base"}


def _fetch_morpho_v2_rows(holder: str) -> List[Dict[str, Any]]:
    """Morpho V2 vault positions across all supported chains. One row per position, routed
    to the appropriate group by the underlying asset's symbol."""
    from zerion import GROUP_SYMBOL_HINTS

    def _classify(sym: str) -> Optional[str]:
        s = (sym or "").upper()
        for grp, hints in GROUP_SYMBOL_HINTS.items():
            if any(h in s for h in hints):
                return grp
        return None

    rows: List[Dict[str, Any]] = []
    for chain_id in _MORPHO_V2_CHAINS:
        try:
            positions = fetch_user_vault_v2_positions(holder, chain_id=chain_id)
        except Exception:
            continue
        for p in positions:
            usd = float(p.get("assetsUsd") or 0)
            if usd < 0.5:
                continue
            v = p.get("vault") or {}
            a = v.get("asset") or {}
            grp = _classify(a.get("symbol"))
            if not grp:
                continue
            try:
                native_dec = int(a.get("decimals") or 0)
                native_amount = int(p.get("assets") or 0) / (10 ** native_dec) if native_dec > 0 else 0
            except (TypeError, ValueError):
                native_amount = 0
            rows.append({
                "source": "Morpho V2",
                "vault": f"morpho-v2:{(v.get('address') or '').lower()}:{holder.lower()}",
                "share_token": (v.get("address") or "").lower(),
                "holder": holder,
                "strategy_name": v.get("name") or f"Morpho V2 vault ({a.get('symbol')})",
                "asset_symbol": a.get("symbol") or "?",
                "asset_address": (a.get("address") or "").lower(),
                "assets_human": native_amount,
                "value_usd": usd,
                "chain": _MORPHO_V2_CHAIN_NAMES.get(chain_id, f"chain-{chain_id}"),
                "_group": grp,
            })
    return rows


def _fetch_dinero_row(holder: str, chain: str = "ethereum") -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """Dinero / Pirex ETH pending-redemption row (Ethereum only). 1 upxETH = 1 ETH."""
    if (chain or "").lower() != "ethereum":
        return None, None
    try:
        upx_amount, err = fetch_dinero_pending_redemption(holder)
    except Exception as e:
        return None, str(e)
    if err or upx_amount is None or upx_amount < 1e-8:
        return None, err
    return {
        "source": "Dinero",
        "vault": f"dinero-upxeth:{holder.lower()}",
        "share_token": f"dinero-upxeth:{holder.lower()}",
        "holder": holder,
        "strategy_name": "Pirex ETH pending withdrawal",
        "asset_symbol": "ETH",
        "asset_address": "",
        "assets_human": upx_amount,
        "chain": "ethereum",
        "_group": "eth",
    }, None


def _fetch_kamino_rows(holder: str, chain: str = "solana") -> Tuple[List[Dict[str, Any]], Optional[str]]:
    """Kamino KVault positions as Evaluations rows (USD-denominated). Solana only for now."""
    if (chain or "").lower() != "solana":
        return [], None
    positions, err = fetch_kvault_positions(holder)
    if err:
        return [], err
    rows: List[Dict[str, Any]] = []
    for p in positions:
        usd = float(p.get("asset_usd") or 0)
        if usd < 0.01:
            continue
        tok = p.get("token_symbol") or "?"
        rows.append({
            "source": "Kamino",
            "vault": p["vault_address"],
            "share_token": p["vault_address"],
            "holder": holder,
            "strategy_name": p.get("vault_name") or "Kamino KVault",
            "asset_symbol": tok or "USD",
            "asset_address": "",
            "assets_human": usd,
            "value_usd": usd,
            "chain": "solana",
        })
    return rows, None


def _fetch_merkl_aggregated_row(holder: str, chain_id: int = 1) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """One aggregated Evaluations row summing all claimable Merkl rewards for the wallet.
    Tooltip-friendly breakdown is stashed on `rewards_breakdown`."""
    rewards, err = fetch_merkl_rewards(holder, chain_id)
    if err:
        return None, err
    if not rewards:
        return None, None
    total_usd = sum(float(r.get("usd_value") or 0) for r in rewards)
    if total_usd < 0.01:
        return None, None
    parts = []
    for r in sorted(rewards, key=lambda x: -float(x.get("usd_value") or 0)):
        v = float(r.get("usd_value") or 0)
        if v < 0.01:
            continue
        parts.append(f"{r['unclaimed_human']:,.4f} {r['symbol']} (${v:,.2f})")
    return {
        "source": "Merkl",
        "vault": f"merkl:{holder.lower()}",
        "share_token": f"merkl:{holder.lower()}",
        "holder": holder,
        "strategy_name": "Merkl claimable rewards",
        "asset_symbol": "USD",
        "asset_address": "",
        "assets_human": total_usd,
        "value_usd": total_usd,
        "rewards_breakdown": " · ".join(parts),
    }, None


def _fetch_kamino_rewards_row(holder: str, chain: str = "solana") -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """One aggregated Kamino farm-rewards row per wallet (Solana only)."""
    if (chain or "").lower() != "solana":
        return None, None
    rows, total_usd, err = fetch_portfolio_rewards(holder)
    if err:
        return None, err
    if not rows:
        return None, None
    # Show the row as long as any reward mint has a non-zero token balance — even for dust
    # amounts. The user wants to see PYUSD / other reward accruals as they build up, not
    # wait for them to cross a USD threshold.
    if not any(float(r.get("amount") or 0) > 0 for r in rows):
        return None, None
    total_usd = total_usd or 0.0
    parts = []
    for r in sorted(rows, key=lambda x: -float(x.get("value_usd") or 0)):
        amt = float(r.get("amount") or 0)
        v = float(r.get("value_usd") or 0)
        if amt <= 0:
            continue
        # Format tiny amounts with more precision so 0.000001 PYUSD reads correctly.
        amt_str = f"{amt:,.6f}" if amt < 1 else f"{amt:,.4f}"
        usd_str = f"${v:,.2f}" if v >= 0.01 else "$<0.01"
        parts.append(f"{amt_str} {r['symbol']} ({usd_str})")
    return {
        "source": "Kamino",
        "vault": f"kamino-rewards:{holder.lower()}",
        "share_token": f"kamino-rewards:{holder.lower()}",
        "holder": holder,
        "strategy_name": "Kamino farm rewards (claimable)",
        "asset_symbol": "USD",
        "asset_address": "",
        "assets_human": total_usd,
        "value_usd": total_usd,
        "rewards_breakdown": " · ".join(parts),
        "chain": "solana",
    }, None


def _fetch_morpho_borrow_rows(holder: str, chain_id: int = 1) -> List[Dict[str, Any]]:
    """Morpho borrow positions (collateral + debt) as Evaluations rows, grouped by loan asset.

    `_normalize_positions` in morpho_portfolio skips borrow-only positions because it's a
    lender-side normalizer; here we emit a row per market with non-zero collateral or debt,
    using net value (collateralUsd − borrowAssetsUsd) as the position's assets_human / value_usd.
    """
    try:
        user = fetch_user_portfolio(holder, chain_id)
    except Exception:
        return []
    if not user:
        return []
    rows: List[Dict[str, Any]] = []
    for mp in user.get("marketPositions") or []:
        m = mp.get("market") or {}
        st = mp.get("state") or {}
        coll_usd = float(st.get("collateralUsd") or 0)
        borrow_usd = float(st.get("borrowAssetsUsd") or 0)
        if coll_usd <= 0 and borrow_usd <= 0:
            continue
        net_usd = coll_usd - borrow_usd
        if abs(net_usd) < 0.01:
            continue
        loan = m.get("loanAsset") or {}
        coll = m.get("collateralAsset") or {}
        loan_sym = (loan.get("symbol") or "")
        loan_addr = (loan.get("address") or "").lower()
        coll_sym = (coll.get("symbol") or "")
        uk = m.get("uniqueKey") or m.get("marketId") or ""
        rows.append({
            "source": "Morpho",
            "vault": uk,
            "share_token": uk,
            "holder": holder,
            "strategy_name": f"Morpho {coll_sym}/{loan_sym}",
            "asset_symbol": loan_sym,
            "asset_address": loan_addr,
            # `assets_human` carries the net USD value; for stable loans (USDC/USDT) it's ≈ same
            # as the anchor unit. For non-stable loans `_to_anchor_units` converts via value_usd.
            "assets_human": net_usd,
            "value_usd": net_usd,
            "collateral_usd": coll_usd,
            "borrow_usd": borrow_usd,
            "loan_address": loan_addr,
        })
    return rows


def _vault_dedup_keys(vault_rows: List[Dict[str, Any]]) -> set:
    """(vault_or_share_token, holder) tuples already shown as curated Vault rows.

    The dedup MUST be holder-scoped: a vault held by wallet A and by wallet B is two
    positions, not one. Earlier revisions used vault-only keys, which erroneously
    suppressed wallet B's Zerion/IPOR row whenever wallet A had the same vault in
    VAULT_ALLOCATIONS."""
    keys = set()
    for r in vault_rows:
        holder = (r.get("holder") or "").lower()
        for k in ("share_token", "vault"):
            v = (r.get(k) or "")
            if isinstance(v, str) and v:
                keys.add((v.lower(), holder))
    return keys


def get_evaluations_page_context() -> Dict[str, Any]:
    """Build context for the Evaluations page. Vaults + Zerion-enriched wallet holdings,
    all re-denominated into the group's anchor unit (ETH / BTC / USDC) when prices are
    available."""
    vctx = get_vaults_page_context()
    fetch_errors: List[str] = []
    if vctx.get("fetch_error"):
        fetch_errors.append(vctx["fetch_error"])

    # Fetch each (holder, chain) Zerion position set once; reuse for pricing + rows. A wallet
    # with positions on multiple chains gets one entry per chain. Parallelized via thread
    # pool — but concurrency capped at 3 because Zerion's rate limit returns HTTP 429 when
    # 10+ requests burst simultaneously (faster individual call ≠ faster total when retries
    # back off). Bitcoin-chain wallets skip Zerion entirely (bitcoin.py handles them).
    from concurrent.futures import ThreadPoolExecutor as _TPE, as_completed as _ac
    wallet_data: Dict[Tuple[str, str], Tuple[List[Dict[str, Any]], Optional[str]]] = {}
    _zerion_keys = []
    _seen_keys = set()
    for pw in PORTFOLIO_WALLETS:
        holder = pw["holder"]
        chain = (pw.get("chain") or "ethereum").lower()
        if chain == "bitcoin":
            continue  # Zerion's /positions endpoint doesn't return Bitcoin chain data
        key = (holder, chain)
        if key in _seen_keys:
            continue
        _seen_keys.add(key)
        _zerion_keys.append(key)
    if _zerion_keys:
        with _TPE(max_workers=3) as _ex:
            _futs = {_ex.submit(fetch_wallet_positions, h, chain=c): (h, c) for (h, c) in _zerion_keys}
            for _fut in _ac(_futs):
                _h, _c = _futs[_fut]
                try:
                    wallet_data[(_h, _c)] = _fut.result()
                except Exception as _e:
                    wallet_data[(_h, _c)] = ([], str(_e))
                _, err = wallet_data[(_h, _c)]
                if err:
                    fetch_errors.append(f"Zerion · {_c} · {_h[:6]}…{_h[-4:]}: {err}")

    # Morpho + Merkl enrichment are Ethereum-only; Kamino is Solana-only; Flare positions
    # are read on the Flare RPC for any EVM holder.
    morpho_borrow_data: Dict[str, List[Dict[str, Any]]] = {}
    merkl_rows_by_holder: Dict[str, Optional[Dict[str, Any]]] = {}
    kamino_rows_by_holder: Dict[str, List[Dict[str, Any]]] = {}
    kamino_rewards_by_holder: Dict[str, Optional[Dict[str, Any]]] = {}
    flare_rows_by_holder: Dict[str, List[Dict[str, Any]]] = {}
    dinero_rows_by_holder: Dict[str, Optional[Dict[str, Any]]] = {}
    morpho_v2_by_holder: Dict[str, List[Dict[str, Any]]] = {}
    avalanche_rows_by_holder: Dict[str, List[Dict[str, Any]]] = {}
    bitcoin_rows_by_holder: Dict[str, Optional[Dict[str, Any]]] = {}
    ipor_rows_by_holder: Dict[str, List[Dict[str, Any]]] = {}
    monad_rows_by_holder: Dict[str, List[Dict[str, Any]]] = {}
    auto_vault_rows_by_holder: Dict[str, List[Dict[str, Any]]] = {}

    # Pre-fetch every per-wallet source in parallel. Without this, the per-holder loop
    # below runs each wallet's sources sequentially (Flare alone is ~2s/wallet × 9 wallets =
    # 18s) and the EB gateway times out at 30s. Fanning out across (source × wallet) tasks
    # collapses the total to ≈ the single slowest task.
    from concurrent.futures import ThreadPoolExecutor, as_completed

    def _wallet_pw(pw: Dict[str, Any]) -> Dict[str, Any]:
        return pw

    # Pre-resolve per-wallet config so each task can be defined as a self-contained lambda.
    _ethereum_pws = [pw for pw in PORTFOLIO_WALLETS if (pw.get("chain") or "ethereum").lower() == "ethereum"]
    _solana_pws = [pw for pw in PORTFOLIO_WALLETS if (pw.get("chain") or "").lower() == "solana"]
    _evm_pws = [pw for pw in PORTFOLIO_WALLETS if (pw.get("chain") or "ethereum").lower() not in ("solana", "bitcoin")]

    tasks = []  # (kind, holder, callable)
    seen = set()
    for pw in _ethereum_pws:
        h = pw["holder"]
        if ("flare", h) not in seen:
            seen.add(("flare", h))
            disc = float(pw.get("rflr_locked_discount", 0.85))
            grp = (pw.get("group") or "eth").lower()
            tasks.append(("flare", h, lambda h=h, disc=disc, grp=grp: fetch_flare_evaluations_rows(h, rflr_locked_discount=disc, flr_rewards_group=grp)))
        if ("morpho_borrow", h) not in seen:
            seen.add(("morpho_borrow", h))
            tasks.append(("morpho_borrow", h, lambda h=h: _fetch_morpho_borrow_rows(h, chain_id=1)))
        if ("merkl", h) not in seen:
            seen.add(("merkl", h))
            tasks.append(("merkl", h, lambda h=h: _fetch_merkl_aggregated_row(h, chain_id=1)))
        if ("dinero", h) not in seen:
            seen.add(("dinero", h))
            tasks.append(("dinero", h, lambda h=h: _fetch_dinero_row(h, chain="ethereum")))
    for pw in _evm_pws:
        h = pw["holder"]
        if ("morpho_v2", h) not in seen:
            seen.add(("morpho_v2", h))
            tasks.append(("morpho_v2", h, lambda h=h: _fetch_morpho_v2_rows(h)))
        if ("avalanche", h) not in seen:
            seen.add(("avalanche", h))
            tasks.append(("avalanche", h, lambda h=h: fetch_avalanche_evaluations_rows(h)))
        if ("ipor", h) not in seen:
            seen.add(("ipor", h))
            tasks.append(("ipor", h, lambda h=h: fetch_ipor_positions(h)))
        if ("monad", h) not in seen:
            seen.add(("monad", h))
            tasks.append(("monad", h, lambda h=h: fetch_monad_evaluations_rows(h)))
    for pw in _solana_pws:
        h = pw["holder"]
        if ("kamino", h) not in seen:
            seen.add(("kamino", h))
            tasks.append(("kamino", h, lambda h=h: _fetch_kamino_rows(h, chain="solana")))
        if ("kamino_rewards", h) not in seen:
            seen.add(("kamino_rewards", h))
            tasks.append(("kamino_rewards", h, lambda h=h: _fetch_kamino_rewards_row(h, chain="solana")))

    if tasks:
        with ThreadPoolExecutor(max_workers=min(len(tasks), 16)) as ex:
            future_map = {ex.submit(fn): (kind, h) for (kind, h, fn) in tasks}
            for fut in as_completed(future_map):
                kind, h = future_map[fut]
                try:
                    result = fut.result()
                except Exception as e:
                    fetch_errors.append(f"{kind} · {h[:6]}…{h[-4:]}: {e}")
                    result = ([], None) if kind in ("flare", "morpho_v2", "avalanche", "ipor", "kamino") else (None, None) if kind in ("merkl", "dinero", "kamino_rewards") else None

                if kind == "flare":
                    rows_, err_ = result
                    flare_rows_by_holder[h] = rows_
                    if err_:
                        fetch_errors.append(f"Flare · {h[:6]}…{h[-4:]}: {err_}")
                elif kind == "morpho_borrow":
                    morpho_borrow_data[h] = result or []
                elif kind == "merkl":
                    row_, err_ = result
                    merkl_rows_by_holder[h] = row_
                    if err_:
                        fetch_errors.append(f"Merkl · {h[:6]}…{h[-4:]}: {err_}")
                elif kind == "dinero":
                    row_, err_ = result
                    dinero_rows_by_holder[h] = row_
                    if err_:
                        fetch_errors.append(f"Dinero · {h[:6]}…{h[-4:]}: {err_}")
                elif kind == "morpho_v2":
                    morpho_v2_by_holder[h] = result or []
                elif kind == "avalanche":
                    rows_, err_ = result
                    avalanche_rows_by_holder[h] = rows_
                    if err_:
                        fetch_errors.append(f"Avalanche · {h[:6]}…{h[-4:]}: {err_}")
                elif kind == "ipor":
                    rows_, err_ = result
                    ipor_rows_by_holder[h] = rows_
                    if err_:
                        fetch_errors.append(f"IPOR · {h[:6]}…{h[-4:]}: {err_}")
                elif kind == "monad":
                    rows_, err_ = result
                    monad_rows_by_holder[h] = rows_
                    if err_:
                        fetch_errors.append(f"Monad · {h[:6]}…{h[-4:]}: {err_}")
                elif kind == "kamino":
                    rows_, err_ = result
                    kamino_rows_by_holder[h] = rows_
                    if err_:
                        fetch_errors.append(f"Kamino · {h[:6]}…{h[-4:]}: {err_}")
                elif kind == "kamino_rewards":
                    row_, err_ = result
                    kamino_rewards_by_holder[h] = row_
                    if err_:
                        fetch_errors.append(f"Kamino rewards · {h[:6]}…{h[-4:]}: {err_}")

    for pw in PORTFOLIO_WALLETS:
        holder = pw["holder"]
        chain = (pw.get("chain") or "ethereum").lower()
        if chain == "ethereum":
            kamino_rows_by_holder.setdefault(holder, [])
            kamino_rewards_by_holder.setdefault(holder, None)
            if holder not in flare_rows_by_holder:
                discount = float(pw.get("rflr_locked_discount", 0.85))
                wallet_group = (pw.get("group") or "eth").lower()
                try:
                    f_rows, f_err = fetch_flare_evaluations_rows(
                        holder,
                        rflr_locked_discount=discount,
                        flr_rewards_group=wallet_group,
                    )
                except Exception as e:
                    f_rows, f_err = [], str(e)
                flare_rows_by_holder[holder] = f_rows
                if f_err:
                    fetch_errors.append(f"Flare · {holder[:6]}…{holder[-4:]}: {f_err}")
            if holder not in morpho_borrow_data:
                try:
                    morpho_borrow_data[holder] = _fetch_morpho_borrow_rows(holder, chain_id=1)
                except Exception as e:
                    morpho_borrow_data[holder] = []
                    fetch_errors.append(f"Morpho · {holder[:6]}…{holder[-4:]}: {e}")
            if holder not in merkl_rows_by_holder:
                try:
                    row, m_err = _fetch_merkl_aggregated_row(holder, chain_id=1)
                except Exception as e:
                    row, m_err = None, str(e)
                merkl_rows_by_holder[holder] = row
                if m_err:
                    fetch_errors.append(f"Merkl · {holder[:6]}…{holder[-4:]}: {m_err}")
            if holder not in dinero_rows_by_holder:
                try:
                    row, d_err = _fetch_dinero_row(holder, chain="ethereum")
                except Exception as e:
                    row, d_err = None, str(e)
                dinero_rows_by_holder[holder] = row
                if d_err:
                    fetch_errors.append(f"Dinero · {holder[:6]}…{holder[-4:]}: {d_err}")
            if holder not in morpho_v2_by_holder:
                try:
                    morpho_v2_by_holder[holder] = _fetch_morpho_v2_rows(holder)
                except Exception as e:
                    morpho_v2_by_holder[holder] = []
                    fetch_errors.append(f"Morpho V2 · {holder[:6]}…{holder[-4:]}: {e}")
            if holder not in avalanche_rows_by_holder:
                try:
                    av_rows, av_err = fetch_avalanche_evaluations_rows(holder)
                except Exception as e:
                    av_rows, av_err = [], str(e)
                avalanche_rows_by_holder[holder] = av_rows
                if av_err:
                    fetch_errors.append(f"Avalanche · {holder[:6]}…{holder[-4:]}: {av_err}")
            if holder not in ipor_rows_by_holder:
                try:
                    ip_rows, ip_err = fetch_ipor_positions(holder)
                except Exception as e:
                    ip_rows, ip_err = [], str(e)
                ipor_rows_by_holder[holder] = ip_rows
                if ip_err:
                    fetch_errors.append(f"IPOR · {holder[:6]}…{holder[-4:]}: {ip_err}")
            if holder not in monad_rows_by_holder:
                try:
                    mn_rows, mn_err = fetch_monad_evaluations_rows(holder)
                except Exception as e:
                    mn_rows, mn_err = [], str(e)
                monad_rows_by_holder[holder] = mn_rows
                if mn_err:
                    fetch_errors.append(f"Monad · {holder[:6]}…{holder[-4:]}: {mn_err}")
            bitcoin_rows_by_holder.setdefault(holder, None)
        elif chain == "bitcoin":
            # Native Bitcoin wallet: balance comes from Blockstream / static overrides via
            # `fetch_bitcoin_balance` (Zerion's positions API doesn't return Bitcoin chain
            # results, even when their UI shows attributed balances). Every EVM/Solana/Morpho
            # source is irrelevant — register empty defaults so per-group merges find keys.
            morpho_borrow_data.setdefault(holder, [])
            merkl_rows_by_holder.setdefault(holder, None)
            kamino_rows_by_holder.setdefault(holder, [])
            kamino_rewards_by_holder.setdefault(holder, None)
            flare_rows_by_holder.setdefault(holder, [])
            dinero_rows_by_holder.setdefault(holder, None)
            morpho_v2_by_holder.setdefault(holder, [])
            avalanche_rows_by_holder.setdefault(holder, [])
            ipor_rows_by_holder.setdefault(holder, [])
            monad_rows_by_holder.setdefault(holder, [])
            if holder not in bitcoin_rows_by_holder:
                try:
                    btc, b_err = fetch_bitcoin_balance(holder)
                except Exception as e:
                    btc, b_err = 0.0, str(e)
                if b_err:
                    fetch_errors.append(f"Bitcoin · {holder[:6]}…{holder[-4:]}: {b_err}")
                    bitcoin_rows_by_holder[holder] = None
                elif btc and btc > 0:
                    bitcoin_rows_by_holder[holder] = {
                        "source": "Wallet",
                        "vault": f"btc-native:{holder}",
                        "share_token": f"btc-native:{holder}",
                        "holder": holder,
                        "strategy_name": "Bitcoin (native)",
                        # asset_address points at WBTC ETH so `_to_anchor_units` uses the same
                        # USD price for numerator and denominator → exact 1:1 BTC conversion
                        # with no drift (same trick as the Avalanche rows).
                        "asset_address": "0x2260fac5e5542a773aa44fbcfedf7c193bc2c599",
                        "asset_symbol": "BTC",
                        "assets_human": btc,
                        "chain": "bitcoin",
                        "_group": "btc",
                    }
                else:
                    bitcoin_rows_by_holder[holder] = None
        elif chain == "solana":
            morpho_borrow_data.setdefault(holder, [])
            merkl_rows_by_holder.setdefault(holder, None)
            flare_rows_by_holder.setdefault(holder, [])
            dinero_rows_by_holder.setdefault(holder, None)
            morpho_v2_by_holder.setdefault(holder, [])
            avalanche_rows_by_holder.setdefault(holder, [])
            ipor_rows_by_holder.setdefault(holder, [])
            monad_rows_by_holder.setdefault(holder, [])
            bitcoin_rows_by_holder.setdefault(holder, None)
            if holder not in kamino_rows_by_holder:
                try:
                    rows_k, k_err = _fetch_kamino_rows(holder, chain="solana")
                except Exception as e:
                    rows_k, k_err = [], str(e)
                kamino_rows_by_holder[holder] = rows_k
                if k_err:
                    fetch_errors.append(f"Kamino · {holder[:6]}…{holder[-4:]}: {k_err}")
            if holder not in kamino_rewards_by_holder:
                try:
                    row, kr_err = _fetch_kamino_rewards_row(holder, chain="solana")
                except Exception as e:
                    row, kr_err = None, str(e)
                kamino_rewards_by_holder[holder] = row
                if kr_err:
                    fetch_errors.append(f"Kamino rewards · {holder[:6]}…{holder[-4:]}: {kr_err}")
        else:
            # Non-Ethereum EVM chain (e.g. Avalanche). Morpho V2 still runs across all its
            # supported chains internally — fetch once per holder regardless of the wallet's
            # assigned chain so we don't miss Monad positions for an Avalanche-tagged wallet.
            morpho_borrow_data.setdefault(holder, [])
            merkl_rows_by_holder.setdefault(holder, None)
            kamino_rows_by_holder.setdefault(holder, [])
            kamino_rewards_by_holder.setdefault(holder, None)
            flare_rows_by_holder.setdefault(holder, [])
            dinero_rows_by_holder.setdefault(holder, None)
            if holder not in morpho_v2_by_holder:
                try:
                    morpho_v2_by_holder[holder] = _fetch_morpho_v2_rows(holder)
                except Exception as e:
                    morpho_v2_by_holder[holder] = []
                    fetch_errors.append(f"Morpho V2 · {holder[:6]}…{holder[-4:]}: {e}")
            if holder not in avalanche_rows_by_holder:
                try:
                    av_rows, av_err = fetch_avalanche_evaluations_rows(holder)
                except Exception as e:
                    av_rows, av_err = [], str(e)
                avalanche_rows_by_holder[holder] = av_rows
                if av_err:
                    fetch_errors.append(f"Avalanche · {holder[:6]}…{holder[-4:]}: {av_err}")
            if holder not in ipor_rows_by_holder:
                try:
                    ip_rows, ip_err = fetch_ipor_positions(holder)
                except Exception as e:
                    ip_rows, ip_err = [], str(e)
                ipor_rows_by_holder[holder] = ip_rows
                if ip_err:
                    fetch_errors.append(f"IPOR · {holder[:6]}…{holder[-4:]}: {ip_err}")
            if holder not in monad_rows_by_holder:
                try:
                    mn_rows, mn_err = fetch_monad_evaluations_rows(holder)
                except Exception as e:
                    mn_rows, mn_err = [], str(e)
                monad_rows_by_holder[holder] = mn_rows
                if mn_err:
                    fetch_errors.append(f"Monad · {holder[:6]}…{holder[-4:]}: {mn_err}")
            bitcoin_rows_by_holder.setdefault(holder, None)

    # Auto-discover ERC-4626 vault tokens in wallet holdings that aren't already classified.
    # Picks up brand-new IPOR vaults (and any other 4626 wrapping a known group asset) the
    # moment Zerion reports the share token in a wallet — no need to wait for IPOR's
    # registry or to manually edit EXTRA_VAULTS. Per-chain multicall, parallelized.
    from zerion import GROUP_TOKENS as _GROUP_TOKENS
    _known_addrs: set = set()
    for _grp_set in _GROUP_TOKENS.values():
        _known_addrs.update(_grp_set)
    # Also exclude IPOR registry vault addresses — those flow through ipor.py already.
    try:
        from ipor import fetch_registry as _ipor_reg
        _reg_vaults, _ = _ipor_reg()
        for _v in _reg_vaults:
            _a = (_v.get("address") or "").lower()
            if _a:
                _known_addrs.add(_a)
    except Exception:
        pass
    # And curated VAULT_ALLOCATIONS entries already shown as Vault rows.
    for _code in ("usdc", "eth", "btc"):
        for _r in (vctx.get(f"{_code}_rows") or []):
            for _k in ("vault", "share_token"):
                _a = (_r.get(_k) or "").lower()
                if _a:
                    _known_addrs.add(_a)

    _auto_tasks = []
    for (_h, _c), (_rows, _err) in wallet_data.items():
        if _err or _c not in ("ethereum", "base", "arbitrum"):
            continue
        if not _h.startswith("0x"):
            continue
        _auto_tasks.append((_h, _c, _rows))
    if _auto_tasks:
        with ThreadPoolExecutor(max_workers=min(len(_auto_tasks), 8)) as _ex:
            _futs = {
                _ex.submit(discover_vault_rows, _rows, _c, _h, _known_addrs): (_h, _c)
                for (_h, _c, _rows) in _auto_tasks
            }
            for _fut in as_completed(_futs):
                _h, _c = _futs[_fut]
                try:
                    _disc = _fut.result()
                except Exception as _e:
                    fetch_errors.append(f"AutoVault · {_c} · {_h[:6]}…{_h[-4:]}: {_e}")
                    _disc = []
                if _disc:
                    auto_vault_rows_by_holder.setdefault(_h, []).extend(_disc)

    price_map = _build_price_map(wallet_data)
    # Make sure each group's anchor token has a USD price even if no wallet holds it.
    for meta in GROUP_META.values():
        addr = (meta.get("anchor_address") or "").lower()
        if not addr or addr in price_map:
            continue
        p = fetch_token_price_usd(addr)
        if p is not None:
            price_map[addr] = p
    # Vault rows are on-chain reads with no value_usd attached; backfill the underlying-asset
    # USD price so `_to_anchor_units` can convert (e.g. RLUSD-denominated vaults → USDC).
    # `asset_price_chain` lets a row hint which chain Zerion should look the token up on
    # (e.g. WAVAX on Avalanche); defaults to Ethereum, matching Zerion's default.
    underlying_prices_to_fetch: Dict[str, str] = {}  # addr → chain
    for code in ("usdc", "eth", "btc"):
        for r in (vctx.get(f"{code}_rows") or []):
            a = (r.get("asset_address") or "").lower()
            if a:
                underlying_prices_to_fetch.setdefault(a, r.get("asset_price_chain") or "ethereum")
    for addr, price_chain in underlying_prices_to_fetch.items():
        if addr in price_map:
            continue
        p = fetch_token_price_usd(addr, chain=price_chain)
        if p is not None:
            price_map[addr] = p

    groups = []
    for code in ("usdc", "eth", "btc"):
        meta = GROUP_META[code]
        vault_rows = [dict(r) for r in (vctx.get(f"{code}_rows") or [])]
        vault_rows = _annotate_source(vault_rows, "Vault")
        _apply_redeem_haircut(vault_rows)
        dedup = _vault_dedup_keys(vault_rows)

        wallet_rows: List[Dict[str, Any]] = []
        for pw in PORTFOLIO_WALLETS:
            if (pw.get("group") or "").lower() != code:
                continue
            chain = (pw.get("chain") or "ethereum").lower()
            raw, err = wallet_data.get((pw["holder"], chain), ([], None))
            if err:
                continue
            pw_h = pw["holder"].lower()
            for r in positions_for_group(raw, code):
                if ((r.get("vault") or "").lower(), pw_h) in dedup:
                    continue
                wallet_rows.append(r)
        wallet_rows = _annotate_source(wallet_rows, "Wallet")

        # Per-holder sources are stored once per holder regardless of how many
        # (holder, chain) entries that holder has in PORTFOLIO_WALLETS. We dedup by
        # holder when merging so a wallet that appears under multiple chains doesn't
        # double-count its Flare / Merkl / Dinero / Morpho-borrow / Bitcoin rows.
        holders_in_group: List[str] = []
        holders_any: List[str] = []
        _seen_g, _seen_a = set(), set()
        for pw in PORTFOLIO_WALLETS:
            h = pw["holder"]
            if h not in _seen_a:
                _seen_a.add(h)
                holders_any.append(h)
            if (pw.get("group") or "").lower() == code and h not in _seen_g:
                _seen_g.add(h)
                holders_in_group.append(h)

        # Morpho borrow rows where the loan asset matches this group's anchor.
        anchor_addr = (meta.get("anchor_address") or "").lower()
        morpho_rows: List[Dict[str, Any]] = []
        for h in holders_any:
            hl = h.lower()
            for mr in morpho_borrow_data.get(h, []):
                if (mr.get("loan_address") or "").lower() != anchor_addr:
                    continue
                if ((mr.get("vault") or "").lower(), hl) in dedup:
                    continue
                morpho_rows.append(dict(mr))

        # Merkl rewards: one aggregated row per wallet assigned to this group.
        merkl_rows: List[Dict[str, Any]] = []
        for h in holders_in_group:
            row = merkl_rows_by_holder.get(h)
            if row:
                merkl_rows.append(dict(row))

        # Kamino KVault positions + farm rewards for Solana wallets assigned to this group.
        kamino_rows: List[Dict[str, Any]] = []
        for h in holders_in_group:
            hl = h.lower()
            for kr in kamino_rows_by_holder.get(h, []):
                if ((kr.get("vault") or "").lower(), hl) in dedup:
                    continue
                kamino_rows.append(dict(kr))
            rewards_row = kamino_rewards_by_holder.get(h)
            if rewards_row:
                kamino_rows.append(dict(rewards_row))

        # Flare positions route by row-level `_group` (a single wallet can produce rows
        # in multiple groups: WETH supply → ETH, USDC.e supply → USDC).
        flare_rows: List[Dict[str, Any]] = []
        for h in holders_any:
            for fr in flare_rows_by_holder.get(h, []):
                if (fr.get("_group") or "").lower() != code:
                    continue
                flare_rows.append(dict(fr))

        # Dinero pending redemptions (Pirex ETH upxETH) — always ETH group.
        dinero_rows: List[Dict[str, Any]] = []
        for h in holders_any:
            dr = dinero_rows_by_holder.get(h)
            if dr and (dr.get("_group") or "").lower() == code:
                dinero_rows.append(dict(dr))

        # Morpho V2 vault positions (multi-chain: Ethereum/Monad/Base). Route by row-level
        # `_group`. Dedup by (vault, holder) so the same wallet doesn't double-count if it
        # appears under multiple chains in PORTFOLIO_WALLETS — but keep separate rows when
        # a vault is genuinely held by multiple different wallets.
        morpho_v2_rows: List[Dict[str, Any]] = []
        seen_v2_keys: set = set()
        for h in holders_any:
            hl = h.lower()
            for mv in morpho_v2_by_holder.get(h, []):
                if (mv.get("_group") or "").lower() != code:
                    continue
                if ((mv.get("share_token") or "").lower(), hl) in dedup:
                    continue
                key = ((mv.get("vault") or "").lower(), hl)
                if key in seen_v2_keys:
                    continue
                seen_v2_keys.add(key)
                morpho_v2_rows.append(dict(mv))

        # Avalanche on-chain reads (IPOR Fusion + Avant). Fetched per-holder regardless of
        # the wallet's primary chain. Dedup against vault rows by vault address.
        avalanche_rows: List[Dict[str, Any]] = []
        seen_avax_keys: set = set()
        for h in holders_any:
            hl = h.lower()
            for ar in avalanche_rows_by_holder.get(h, []):
                if (ar.get("_group") or "").lower() != code:
                    continue
                if ((ar.get("vault") or "").lower(), hl) in dedup:
                    continue
                key = ((ar.get("vault") or "").lower(), hl)
                if key in seen_avax_keys:
                    continue
                seen_avax_keys.add(key)
                avalanche_rows.append(dict(ar))

        # Native Bitcoin wallets — one row per holder if the fetch returned a balance.
        bitcoin_rows: List[Dict[str, Any]] = []
        for h in holders_any:
            br = bitcoin_rows_by_holder.get(h)
            if br and (br.get("_group") or "").lower() == code:
                bitcoin_rows.append(dict(br))

        # Monad on-chain reads — plain ERC-20 balances (e.g. cbBTC) that Zerion doesn't
        # index on Monad. Dedup against curated Vault rows by (vault, holder).
        monad_rows: List[Dict[str, Any]] = []
        seen_monad_keys: set = set()
        for h in holders_any:
            hl = h.lower()
            for mn in monad_rows_by_holder.get(h, []):
                if (mn.get("_group") or "").lower() != code:
                    continue
                if ((mn.get("vault") or "").lower(), hl) in dedup:
                    continue
                key = ((mn.get("vault") or "").lower(), hl)
                if key in seen_monad_keys:
                    continue
                seen_monad_keys.add(key)
                monad_rows.append(dict(mn))

        # IPOR Plasma Vaults (auto-discovered via IPOR's S3 registry).
        avax_share_keys = {
            ((ar.get("share_token") or "").lower(), h.lower())
            for h in holders_any
            for ar in avalanche_rows_by_holder.get(h, [])
        }
        ipor_rows: List[Dict[str, Any]] = []
        seen_ipor_keys: set = set()
        for h in holders_any:
            hl = h.lower()
            for ir in ipor_rows_by_holder.get(h, []):
                if (ir.get("_group") or "").lower() != code:
                    continue
                share_key = (ir.get("share_token") or "").lower()
                tk = (share_key, hl)
                if tk in dedup or tk in avax_share_keys:
                    continue
                if tk in seen_ipor_keys:
                    continue
                seen_ipor_keys.add(tk)
                ipor_rows.append(dict(ir))

        # Auto-discovered ERC-4626 vault tokens.
        ipor_share_keys = {((r.get("share_token") or "").lower(), (r.get("holder") or "").lower()) for r in ipor_rows}
        auto_rows: List[Dict[str, Any]] = []
        seen_auto: set = set()
        for h in holders_any:
            hl = h.lower()
            for ar in auto_vault_rows_by_holder.get(h, []):
                if (ar.get("_group") or "").lower() != code:
                    continue
                share_key = (ar.get("share_token") or "").lower()
                tk = (share_key, hl)
                if tk in dedup or tk in avax_share_keys or tk in ipor_share_keys:
                    continue
                if tk in seen_auto:
                    continue
                seen_auto.add(tk)
                auto_rows.append(dict(ar))

        rows = vault_rows + wallet_rows + morpho_rows + merkl_rows + kamino_rows + flare_rows + dinero_rows + morpho_v2_rows + avalanche_rows + bitcoin_rows + monad_rows + ipor_rows + auto_rows
        rows = _to_anchor_units(
            rows,
            meta["anchor_address"],
            meta["unit"],
            price_map,
            rpc_url=os.environ.get("ETH_RPC_URL") or "",
        )
        # Attach realized-APY (1D/7D/30D) using persisted snapshots — computed on the
        # final per-group rows so amounts are already in anchor units.
        _compute_realized_apys(rows)
        # Attach per-row provenance so auditors can trace where each number came from.
        _annotate_provenance(rows)

        group = {
            "code": meta["code"],
            "title": meta["title"],
            "subtitle": meta["subtitle"],
            "unit": meta["unit"],
            "rows": rows,
            "total_assets": _group_total(rows),
        }
        groups.append(group)

    # Post-processing that spans multiple groups: absorb the leveraged BTC strategies
    # (WBTC collateral + WETH debt + stETH looping) into the aWBTC row so the BTC row
    # shows the strategy's actual BTC-denominated position value. Must run after ALL
    # groups exist because it mutates rows across BTC and ETH portfolios.
    _apply_leveraged_btc_strategies(groups, price_map, fetch_errors)

    # Aggregate directly-held ETH LSTs (rETH + sfrxETH + ETHx) into a single BTC-portfolio
    # row for the strategy wallet — plain wallet holdings, not part of the stETH loop.
    _apply_eth_lst_to_btc(groups, price_map, fetch_errors)

    # Aggregate residual ETH-family balances (native ETH / WETH / wstETH) into a
    # `Rewards/dust` row per (wallet, chain) in the BTC portfolio. Distinct from the
    # LST aggregator so intentional LST positions and pure residuals stay separately
    # attributable in the concentration view.
    _apply_eth_dust_to_btc(groups, price_map, fetch_errors)

    # Fold claimable-reward rows (Merkl, Kamino farm rewards) into their parent
    # positions so auditors don't see the reward as a separate row from the position
    # that earned it. Idempotent and safe if either side is missing.
    _apply_reward_attributions(groups)

    # Re-total each group since row removals could have changed row counts.
    for group in groups:
        group["total_assets"] = _group_total(group.get("rows") or [])

    # Group-level APYs computed AFTER aggregation so they reflect the final displayed
    # values (post-absorption). Row-level APYs are unchanged (they were computed against
    # pre-aggregation snapshot data — that's OK; future snapshots will capture the
    # aggregated values and APYs converge within a day/week/month).
    for group in groups:
        _compute_group_level_apys(group)
        # Concentration breakdowns (chain + protocol) for the Portfolio Overview page.
        group["concentration"] = _compute_group_concentrations(group)

    snap_meta = _read_snapshot_meta()
    return {
        "rpc_configured": vctx.get("rpc_configured", False),
        "fetch_error": " · ".join(fetch_errors) if fetch_errors else None,
        "updated_iso": vctx.get("updated_iso"),
        "groups": groups,
        "last_snapshot_iso": snap_meta.get("last_iso"),
        "snapshot_count": snap_meta.get("count", 0),
        "snapshot_oldest_date": snap_meta.get("oldest_date"),
        "snapshot_oldest_iso": snap_meta.get("oldest_iso"),
        "snapshot_storage_path": snap_meta.get("storage_path"),
        # Newest first, capped at 60 for a manageable UI list.
        "snapshot_dates": list(reversed(snap_meta.get("dates", [])))[:60],
    }


def _read_store() -> Dict[str, Any]:
    """Caller must hold _SNAPSHOTS_LOCK."""
    if not os.path.exists(SNAPSHOTS_PATH):
        return {"snapshots": []}
    try:
        with open(SNAPSHOTS_PATH, "r") as f:
            data = json.load(f)
    except (OSError, json.JSONDecodeError):
        return {"snapshots": []}
    if not isinstance(data, dict) or not isinstance(data.get("snapshots"), list):
        return {"snapshots": []}
    return data


def _write_store(data: Dict[str, Any]) -> None:
    """Caller must hold _SNAPSHOTS_LOCK."""
    dir_name = os.path.dirname(SNAPSHOTS_PATH) or "."
    fd, tmp_path = tempfile.mkstemp(prefix="morpho_eval_", dir=dir_name)
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(data, f)
        os.replace(tmp_path, SNAPSHOTS_PATH)
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def _read_snapshot_meta() -> Dict[str, Any]:
    with _SNAPSHOTS_LOCK:
        store = _read_store()
    snaps = store.get("snapshots", [])
    last_iso = snaps[-1]["captured_iso"] if snaps else None
    oldest_iso = snaps[0]["captured_iso"] if snaps else None
    oldest_date = snaps[0].get("date") if snaps else None
    dates = [s.get("date") for s in snaps if s.get("date")]
    return {
        "count": len(snaps),
        "last_iso": last_iso,
        "oldest_iso": oldest_iso,
        "oldest_date": oldest_date,
        "storage_path": SNAPSHOTS_PATH,
        "dates": dates,
    }


def get_snapshot_ctx_by_date(date_str: str) -> Optional[Dict[str, Any]]:
    """Reconstruct an evaluations-page-style ctx from a persisted snapshot for `date_str`
    (YYYY-MM-DD). Returns None if no snapshot exists for that date. Realized-APY / prior
    valuations get re-computed using OTHER snapshots relative to the target date, so a
    historical export shows the APY as it would have looked ON that day."""
    with _SNAPSHOTS_LOCK:
        store = _read_store()
    snap = next((s for s in store.get("snapshots", []) if s.get("date") == date_str), None)
    if not snap:
        return None

    # Groups in the snapshot are the trimmed dicts from `_row_to_snapshot`. Rehydrate
    # into the same shape `get_evaluations_page_context` produces so the exporter can
    # be reused unchanged.
    groups: List[Dict[str, Any]] = []
    for g in snap.get("groups") or []:
        code = (g.get("code") or "").lower()
        meta = GROUP_META.get(code, {})
        rows = [dict(r) for r in (g.get("rows") or [])]
        groups.append({
            "code": g.get("code") or code.upper(),
            "title": meta.get("title") or g.get("code"),
            "subtitle": meta.get("subtitle") or "",
            "unit": g.get("unit") or meta.get("unit") or "",
            "rows": rows,
            "total_assets": g.get("total_assets"),
        })

    # Historical APY calc: use the snapshot's date at midnight UTC as the reference.
    try:
        ref_dt = datetime.strptime(date_str, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    except ValueError:
        ref_dt = datetime.now(timezone.utc)
    for g in groups:
        _compute_realized_apys(g["rows"], ref_dt=ref_dt)
        _annotate_provenance(g["rows"])
    # Fold reward rows into their parent positions (same as live path).
    _apply_reward_attributions(groups)
    # Re-total after row removals, then compute group APYs on the merged rows.
    for g in groups:
        g["total_assets"] = _group_total(g.get("rows") or [])
        _compute_group_level_apys(g, ref_dt=ref_dt)

    return {
        "groups": groups,
        "updated_iso": snap.get("captured_iso"),
        "snapshot_date": date_str,
        "snapshot_captured_iso": snap.get("captured_iso"),
    }


def _row_to_snapshot(r: Dict[str, Any]) -> Dict[str, Any]:
    """Trim a vault row to the fields we want to keep in long-term snapshots.

    `share_token` is included specifically so future snapshots can match rows
    stably across time (a vault held by two wallets or a wallet's position
    across two chains gets a unique (source, share_token, holder) key)."""
    if r.get("error"):
        return {"vault": r.get("vault"), "holder": r.get("holder"), "error": r["error"]}
    vmap = r.get("vmap") or {}
    return {
        "source": r.get("source"),
        "vault": r.get("vault"),
        "share_token": r.get("share_token"),
        "holder": r.get("holder"),
        "strategy_name": r.get("strategy_name"),
        "asset_symbol": r.get("asset_symbol"),
        "assets_human": r.get("assets_human"),
        "assets_native": r.get("assets_native"),
        "assets_native_symbol": r.get("assets_native_symbol"),
        "value_usd": r.get("value_usd"),
        "chain": r.get("chain"),
        "apy_net": vmap.get("apy_net"),
        "apy_supply": vmap.get("apy_supply"),
        "apy_borrow": vmap.get("apy_borrow"),
        "apy_dest": vmap.get("apy_dest"),
    }


# Block explorer roots per chain. Used to build the audit "verify this number" link for
# each row's provenance. Auditors follow the link to independently reproduce the balance
# via the explorer's UI (no keys required).
_EXPLORERS: Dict[str, str] = {
    "ethereum":  "https://etherscan.io",
    "base":      "https://basescan.org",
    "arbitrum":  "https://arbiscan.io",
    "avalanche": "https://snowtrace.io",
    "monad":     "https://monadscan.com",
    "unichain":  "https://uniscan.xyz",
    "solana":    "https://solscan.io",
    "bitcoin":   "https://mempool.space",
    "flare":     "https://flare-explorer.flare.network",
}


def _explorer_link(chain: str, token: Optional[str], holder: Optional[str]) -> Optional[str]:
    """URL where an auditor can look up the row's on-chain state. EVM chains use the
    `token?a=holder` pattern (shows the holder's balance of that token); Solana uses
    /token/{mint}; Bitcoin uses /address/{holder}."""
    chain = (chain or "").lower()
    base = _EXPLORERS.get(chain)
    if not base:
        return None
    if chain == "solana":
        if token:
            return f"{base}/token/{token}"
        if holder:
            return f"{base}/account/{holder}"
        return None
    if chain == "bitcoin":
        return f"{base}/address/{holder}" if holder else None
    # EVM chains
    if token and holder and str(token).startswith("0x") and len(str(token)) == 42:
        return f"{base}/token/{token}?a={holder}"
    if token and str(token).startswith("0x") and len(str(token)) == 42:
        return f"{base}/token/{token}"
    if holder and holder.startswith("0x"):
        return f"{base}/address/{holder}"
    return None


def _row_provenance(r: Dict[str, Any]) -> Dict[str, Optional[str]]:
    """Assemble a plain-English 'where does this number come from' explanation per row.

    Every row gets a `provenance` text (multi-sentence) and a `provenance_url` pointing
    at the block explorer or API where the number can be independently verified. Nothing
    external is called — this is pure metadata derived from what's already on the row."""
    source = (r.get("source") or "").strip()
    chain = (r.get("chain") or "ethereum").lower()
    holder = r.get("holder") or ""
    vault = r.get("share_token") or r.get("vault") or ""
    strategy = (r.get("strategy_name") or "").lower()
    native_amt = r.get("assets_native")
    native_sym = r.get("assets_native_symbol")

    parts: List[str] = []
    if source == "Wallet" and chain == "bitcoin":
        parts.append(f"Bitcoin balance read from Blockstream API (blockstream.info/api/address/{holder})")
        parts.append("Falls back to a manually-maintained BITCOIN_OVERRIDES value when the on-chain UTXO sum doesn't match tracked balance")
    elif source == "Wallet":
        parts.append(f"Zerion API: GET /wallets/{holder}/positions?filter[chain_ids]={chain}")
        if native_amt is not None and native_sym:
            parts.append(f"Zerion-reported balance: {native_amt:,.6f} {native_sym}")
    elif source == "Vault":
        parts.append(f"On-chain ERC-4626 read via {chain} RPC")
        if vault:
            parts.append(f"Call: {vault}.balanceOf({holder}) → convertToAssets(shares)")
    elif source == "Vault (auto)":
        parts.append(f"Auto-discovered ERC-4626 vault (via {chain} Multicall3 asset() probe on wallet-held tokens)")
        if vault:
            parts.append(f"Call: {vault}.balanceOf({holder}) → convertToAssets(shares)")
    elif source == "IPOR Fusion":
        parts.append("Vault sourced from IPOR Plasma Vaults registry (api.ipor.io/dapp/plasma-vaults-list) or local EXTRA_VAULTS")
        parts.append(f"Balance read via Multicall3 on {chain}: {vault}.balanceOf({holder}) → convertToAssets(shares)")
    elif source == "Morpho V2":
        parts.append("Morpho GraphQL API (blue-api.morpho.org): query userByAddress { vaultV2Positions { shares assets assetsUsd } }")
        parts.append(f"Chain: {chain} · vault: {vault}")
    elif source == "Morpho":
        parts.append("Morpho GraphQL API: query userByAddress { marketPositions { state { collateralUsd borrowAssetsUsd } } }")
        parts.append(f"Chain: {chain}")
    elif source == "Merkl":
        parts.append("Merkl API: GET api.merkl.xyz/v4/users/{holder}/rewards?chainId=<chain_id> (Ethereum-only in our setup)")
        rb = r.get("rewards_breakdown")
        if rb:
            parts.append(f"Aggregated tokens: {rb}")
    elif source == "Kamino":
        if "rewards" in strategy or "farm" in strategy:
            parts.append(f"Kamino REST API: GET api.kamino.finance/portfolio/{holder}/rewards")
            parts.append("Prices resolved via Jupiter (lite-api.jup.ag/price/v3)")
            parts.append("May include manual KAMINO_FARM_REWARD_OVERRIDES for on-chain farm rewards Kamino's REST doesn't expose")
        else:
            parts.append(f"Kamino REST API: GET api.kamino.finance/kvaults/users/{holder}/positions")
            parts.append(f"Vault metrics (tokensPerShare, sharePrice) from /kvaults/vaults/{vault}/metrics")
    elif source == "Flare":
        parts.append("Flare Network RPC: on-chain read of RNat.getBalancesOf({holder}) for rFLR (claimable = wNat - locked)")
    elif source == "Kinetic":
        parts.append(f"Flare Network RPC: Kinetic (Compound V2 fork) — {vault}.balanceOfUnderlying({holder})")
    elif source == "Dinero":
        parts.append("Ethereum RPC: PirexEth.batchId() + upxETH ERC-1155 balanceOfBatch across last 200 batches")
        parts.append("1 upxETH = 1 pending ETH")
    elif source == "Avant":
        parts.append(f"Avalanche RPC: ERC-4626 savBTC → {vault}.balanceOf({holder}) → convertToAssets(shares) = avBTC (1:1 BTC-backed)")
    else:
        parts.append(f"Source: {source}")

    # Whenever the row's amount was converted through an ONCHAIN_RATE_OVERRIDES rule,
    # `assets_native_symbol` still names the raw token (e.g. sentBTC) and `assets_native`
    # is the pre-conversion count. Attach the transformation so auditors see the exact
    # arithmetic behind the displayed anchor-unit amount.
    if native_amt is not None and native_sym and native_sym != (r.get("asset_symbol") or ""):
        try:
            final = r.get("assets_human")
            if final is not None and float(native_amt) > 0:
                rate = float(final) / float(native_amt)
                parts.append(
                    f"Rate transformation: {native_amt:,.8f} {native_sym} × {rate:.8f} "
                    f"= {float(final):,.8f} {r.get('asset_symbol') or ''}"
                )
        except (TypeError, ValueError, ZeroDivisionError):
            pass

    link = _explorer_link(chain, vault, holder)
    if link:
        parts.append(f"Verify on block explorer: {link}")

    return {
        "text": " · ".join(parts),
        "url": link,
    }


def _annotate_provenance(rows: List[Dict[str, Any]]) -> None:
    """Attach `provenance` (text) + `provenance_url` (explorer link) to each row in-place."""
    for r in rows:
        if r.get("error"):
            continue
        p = _row_provenance(r)
        r["provenance"] = p["text"]
        r["provenance_url"] = p["url"]


def _row_matches(row: Dict[str, Any], match: Dict[str, Any]) -> bool:
    """Helper for REWARD_ATTRIBUTIONS. Every key in `match` must be present on `row`.
    Exact-equality on lowercased strings, except `strategy_contains` which does a
    case-insensitive substring match against `strategy_name`."""
    for key, expected in match.items():
        if key == "strategy_contains":
            if (expected or "").lower() not in (row.get("strategy_name") or "").lower():
                return False
        else:
            if (row.get(key) or "").lower() != (expected or "").lower():
                return False
    return True


def _apply_reward_attributions(groups: List[Dict[str, Any]]) -> None:
    """For each rule in REWARD_ATTRIBUTIONS, fold the reward row's assets/USD into the
    parent position row (if both exist in this render) and drop the standalone reward row.
    A tooltip breakdown notes the merged amount. Idempotent — if a rule can't be matched
    (reward already claimed, parent position closed), the rows are left as-is."""
    for rule in REWARD_ATTRIBUTIONS:
        rm = rule.get("reward_match") or {}
        pm = rule.get("parent_match") or {}

        # Find the reward row (with its group + index for removal).
        reward_group = None
        reward_idx = None
        reward_row = None
        for g in groups:
            for i, r in enumerate(g.get("rows") or []):
                if _row_matches(r, rm):
                    reward_group = g
                    reward_idx = i
                    reward_row = r
                    break
            if reward_row is not None:
                break

        # Find the parent row.
        parent_row = None
        for g in groups:
            for r in g.get("rows") or []:
                if _row_matches(r, pm):
                    parent_row = r
                    break
            if parent_row is not None:
                break

        if reward_row is None or parent_row is None:
            continue

        # Merge assets_human + value_usd into the parent.
        try:
            reward_amt = float(reward_row.get("assets_human") or 0)
        except (TypeError, ValueError):
            reward_amt = 0.0
        try:
            reward_usd = float(reward_row.get("value_usd") or 0)
        except (TypeError, ValueError):
            reward_usd = 0.0
        try:
            parent_row["assets_human"] = float(parent_row.get("assets_human") or 0) + reward_amt
        except (TypeError, ValueError):
            pass
        if reward_usd > 0:
            try:
                parent_row["value_usd"] = float(parent_row.get("value_usd") or 0) + reward_usd
            except (TypeError, ValueError):
                pass

        # Preserve the reward-source breakdown in the parent's tooltip.
        reward_source = reward_row.get("source") or "reward"
        reward_symbol = reward_row.get("asset_symbol") or ""
        reward_note = f"Includes {reward_source} claimable rewards: {reward_amt:,.6f} {reward_symbol}".rstrip()
        original_breakdown = reward_row.get("rewards_breakdown")
        if original_breakdown:
            reward_note = f"{reward_note} ({original_breakdown})"
        existing = parent_row.get("rewards_breakdown") or ""
        parent_row["rewards_breakdown"] = (existing + " · " if existing else "") + reward_note

        # Remove the standalone reward row.
        reward_group["rows"].pop(reward_idx)


def _apply_leveraged_btc_strategies(
    groups: List[Dict[str, Any]],
    price_map: Dict[str, float],
    fetch_errors: List[str],
) -> None:
    """For each wallet in `LEVERAGED_BTC_STRATEGY_WALLETS`, absorb the strategy's ETH leg
    (IPOR stETH position + Aave WETH debt) into that wallet's aWBTC row in the BTC
    portfolio. The stETH row is removed from the ETH portfolio. Formula matches the
    strategy accountant view:

        display_aWBTC = raw_aWBTC + (stETH_amount − WETH_debt) × WETH_price / WBTC_price

    Called after all rows are populated but before `_compute_group_level_apys`, so APYs
    reflect the post-aggregation numbers."""
    btc_group = next((g for g in groups if (g.get("code") or "").upper() == "BTC"), None)
    eth_group = next((g for g in groups if (g.get("code") or "").upper() == "ETH"), None)
    if not btc_group or not eth_group:
        return

    weth_addr = "0xc02aaa39b223fe8d0a0e5c4f27ead9083c756cc2"
    wbtc_addr = "0x2260fac5e5542a773aa44fbcfedf7c193bc2c599"
    weth_usd = price_map.get(weth_addr)
    wbtc_usd = price_map.get(wbtc_addr)
    if not weth_usd or not wbtc_usd or wbtc_usd <= 0:
        return  # Can't compute price ratio without both anchors

    for wallet, cfg in LEVERAGED_BTC_STRATEGY_WALLETS.items():
        w = wallet.lower()
        # 1. Find the wallet's aWBTC row in the BTC portfolio.
        awbtc_row = next(
            (r for r in btc_group.get("rows") or []
             if (r.get("holder") or "").lower() == w
                and (r.get("vault") or "").lower() == _AWBTC_ETH_ADDRESS),
            None,
        )
        if not awbtc_row:
            continue

        # 2. Find the wallet's stETH-underlying IPOR row in the ETH portfolio. Match on
        #    holder + native symbol (assets_native_symbol == "stETH"). If a specific
        #    IPOR vault address was configured, prefer that.
        eth_rows = eth_group.get("rows") or []
        want_vault = (cfg.get("stETH_underlying") or "").lower()
        steth_idx: Optional[int] = None
        for i, r in enumerate(eth_rows):
            if (r.get("holder") or "").lower() != w:
                continue
            if want_vault and (r.get("share_token") or "").lower() != want_vault:
                continue
            if (r.get("assets_native_symbol") or "").lower() != "steth":
                continue
            steth_idx = i
            break
        if steth_idx is None:
            fetch_errors.append(
                f"Leveraged BTC strategy · {wallet[:6]}…{wallet[-4:]}: "
                f"no stETH IPOR row found for aggregation"
            )
            continue
        steth_row = eth_rows[steth_idx]
        try:
            steth_amount = float(steth_row.get("assets_native") or 0)
        except (TypeError, ValueError):
            steth_amount = 0.0

        # 3. Fetch Aave WETH debt for this wallet.
        weth_debt, err = fetch_aave_v3_debt(wallet, "WETH")
        if err or weth_debt is None:
            fetch_errors.append(
                f"Leveraged BTC strategy · {wallet[:6]}…{wallet[-4:]}: {err or 'no debt data'}"
            )
            continue

        # 4. Compute the ETH-leg residual and convert to BTC.
        spread_eth = steth_amount - float(weth_debt)
        spread_btc = spread_eth * (weth_usd / wbtc_usd)

        # 5. Adjust the aWBTC row's displayed value.
        try:
            original_awbtc = float(awbtc_row.get("assets_human") or 0)
        except (TypeError, ValueError):
            original_awbtc = 0.0
        awbtc_row["assets_human"] = original_awbtc + spread_btc
        awbtc_row["strategy_name"] = "Aave Ethereum WBTC (leveraged stETH strategy)"
        # Tooltip breakdown — reuses `rewards_breakdown` which the template already renders.
        awbtc_row["rewards_breakdown"] = (
            f"aWBTC: {original_awbtc:,.6f} BTC · "
            f"stETH: {steth_amount:,.6f} · "
            f"WETH debt: −{float(weth_debt):,.6f} · "
            f"ETH residual: {spread_eth:+,.6f} → {spread_btc:+,.6f} BTC "
            f"@ ETH/BTC {weth_usd/wbtc_usd:.6f}"
        )

        # 6. Remove the IPOR stETH row from the ETH portfolio (absorbed by the strategy).
        eth_rows.pop(steth_idx)

    # Recompute totals after mutation.
    btc_group["total_assets"] = _group_total(btc_group.get("rows") or [])
    eth_group["total_assets"] = _group_total(eth_group.get("rows") or [])


def _apply_eth_lst_to_btc(
    groups: List[Dict[str, Any]],
    price_map: Dict[str, float],
    fetch_errors: List[str],
) -> None:
    """For each wallet in `ETH_LSTS_TO_BTC_WALLETS`, read its rETH/sfrxETH/frxETH/ETHx
    balances via direct on-chain calls, sum to ETH-equivalent, convert to BTC via the
    ETH/BTC price ratio, and append a SINGLE aggregated row to the BTC portfolio.

    Kept separate from the stETH+WETH_debt absorption (which produces no new row —
    it mutates the aWBTC row) because these are plain wallet balances that shouldn't
    be netted against debt or fused into another position. Called after leveraged-BTC
    absorption so the new row appears alongside the (already-adjusted) aWBTC row."""
    btc_group = next((g for g in groups if (g.get("code") or "").upper() == "BTC"), None)
    if not btc_group:
        return

    weth_addr = "0xc02aaa39b223fe8d0a0e5c4f27ead9083c756cc2"
    wbtc_addr = "0x2260fac5e5542a773aa44fbcfedf7c193bc2c599"
    weth_usd = price_map.get(weth_addr)
    wbtc_usd = price_map.get(wbtc_addr)
    if not weth_usd or not wbtc_usd or wbtc_usd <= 0:
        return

    try:
        from eth_lst_positions import fetch_eth_lst_holdings
    except Exception as exc:
        fetch_errors.append(f"ETH LST aggregation import: {exc}")
        return

    for wallet, chains in ETH_LSTS_TO_BTC_WALLETS.items():
        for chain in chains:
            try:
                holdings, err = fetch_eth_lst_holdings(wallet, chain=chain)
            except Exception as exc:
                fetch_errors.append(f"ETH LST · {wallet[:6]}…{wallet[-4:]} on {chain}: {exc}")
                continue
            if err:
                fetch_errors.append(f"ETH LST · {wallet[:6]}…{wallet[-4:]} on {chain}: {err}")
                continue
            if not holdings:
                continue

            total_eth = sum(h["eth_equivalent"] for h in holdings)
            if total_eth <= 0:
                continue
            eth_btc = weth_usd / wbtc_usd
            total_btc = total_eth * eth_btc

            breakdown_parts = [
                f"{h['symbol']}: {h['balance']:,.6f} × {h['eth_per_token']:.6f} = {h['eth_equivalent']:,.6f} ETH"
                for h in holdings
            ]
            symbols = " + ".join(h["symbol"] for h in holdings)
            row = {
                "source": "Wallet",
                "holder": wallet.lower(),
                "chain": chain,
                "strategy_name": f"ETH LSTs ({symbols}) — wallet",
                "assets_human": total_btc,
                "assets_human_unit": "BTC",
                "share_token": f"eth-lst-agg:{chain}:{wallet.lower()}",
                "vault": "",
                "onchain_read": True,
                "rewards_breakdown": (
                    " · ".join(breakdown_parts)
                    + f" · Total: {total_eth:,.6f} ETH × {eth_btc:.6f} ETH/BTC = {total_btc:,.6f} BTC"
                ),
            }
            btc_group.setdefault("rows", []).append(row)

    btc_group["total_assets"] = _group_total(btc_group.get("rows") or [])


def _apply_eth_dust_to_btc(
    groups: List[Dict[str, Any]],
    price_map: Dict[str, float],
    fetch_errors: List[str],
) -> None:
    """For each (wallet, chain) in `ETH_DUST_TO_BTC_WALLETS`, read residual ETH-family
    balances (native ETH, WETH, wstETH) on-chain, sum to ETH-equivalent, convert to BTC
    via the ETH/BTC price ratio, and append ONE `Rewards/dust` row per (wallet, chain)
    to the BTC portfolio. Parallels `_apply_eth_lst_to_btc` but for pure residuals."""
    btc_group = next((g for g in groups if (g.get("code") or "").upper() == "BTC"), None)
    if not btc_group:
        return

    weth_addr = "0xc02aaa39b223fe8d0a0e5c4f27ead9083c756cc2"
    wbtc_addr = "0x2260fac5e5542a773aa44fbcfedf7c193bc2c599"
    weth_usd = price_map.get(weth_addr)
    wbtc_usd = price_map.get(wbtc_addr)
    if not weth_usd or not wbtc_usd or wbtc_usd <= 0:
        return

    try:
        from eth_lst_positions import fetch_eth_dust_holdings
    except Exception as exc:
        fetch_errors.append(f"ETH dust aggregation import: {exc}")
        return

    for wallet, chains in ETH_DUST_TO_BTC_WALLETS.items():
        for chain in chains:
            try:
                holdings, err = fetch_eth_dust_holdings(wallet, chain=chain)
            except Exception as exc:
                fetch_errors.append(f"ETH dust · {wallet[:6]}…{wallet[-4:]} on {chain}: {exc}")
                continue
            if err:
                fetch_errors.append(f"ETH dust · {wallet[:6]}…{wallet[-4:]} on {chain}: {err}")
                continue
            if not holdings:
                continue

            total_eth = sum(h["eth_equivalent"] for h in holdings)
            if total_eth <= 0:
                continue
            eth_btc = weth_usd / wbtc_usd
            total_btc = total_eth * eth_btc

            breakdown_parts = [
                f"{h['symbol']}: {h['balance']:,.6f}"
                + (f" × {h['eth_per_token']:.6f} = {h['eth_equivalent']:,.6f} ETH" if h["eth_per_token"] != 1.0 else f" = {h['eth_equivalent']:,.6f} ETH")
                for h in holdings
            ]
            symbols = " + ".join(h["symbol"] for h in holdings)
            row = {
                "source": "Wallet",
                "holder": wallet.lower(),
                "chain": chain,
                "strategy_name": f"Rewards/dust ({symbols}) — {chain} residual",
                "assets_human": total_btc,
                "assets_human_unit": "BTC",
                "share_token": f"eth-dust:{chain}:{wallet.lower()}",
                "vault": "",
                "onchain_read": True,
                "rewards_breakdown": (
                    " · ".join(breakdown_parts)
                    + f" · Total: {total_eth:,.6f} ETH × {eth_btc:.6f} ETH/BTC = {total_btc:,.6f} BTC"
                ),
            }
            btc_group.setdefault("rows", []).append(row)

    btc_group["total_assets"] = _group_total(btc_group.get("rows") or [])


# Protocol classification: from a row's (source, strategy_name), decide which single
# protocol/strategy bucket it should attribute to for concentration breakdowns. Falls
# back to `source` when nothing specific matches. Order matters — first match wins.
def _row_protocol(r: Dict[str, Any]) -> str:
    src = (r.get("source") or "").strip()
    strat = (r.get("strategy_name") or "").lower()

    # ─── Strategy-name overrides (highest priority) ──────────────────────────────
    if "aave" in strat:
        return "Aave"
    if "hyperithm" in strat:
        return "Morpho V2"
    if "sentora" in strat or "sentbtc" in strat:
        return "Upshift (Sentora)"
    if "gauntlet" in strat or "gtbtc" in strat:
        return "Gauntlet"
    if "avant" in strat or "savbtc" in strat or "avbtc" in strat:
        return "Avant"
    if "flare)" in strat or "rflr" in strat or "wflr" in strat:
        return "Flare (FLR/rFLR)"
    if "kinetic" in strat:
        return "Kinetic (Flare)"
    if "pirex" in strat or "dinero" in src.lower():
        return "Dinero (Pirex)"

    # Directly-held ETH LSTs (aggregated wallet row): rETH / sfrxETH / frxETH / ETHx.
    # Match on strategy_name, not source, so the classification is stable regardless of
    # whether the row came from a wallet read or a downstream aggregator.
    if "eth lsts" in strat or " reth " in f" {strat} " or "sfrxeth" in strat or "ethx" in strat:
        return "ETH LSTs (Lido / cbETH / rETH)"

    # Reward/dust rows (native AVAX residual, etc.) — keep them in their own concentration
    # bucket so they don't skew "Liquidity" upward.
    if "rewards/dust" in strat or "reward/dust" in strat:
        return "Rewards/dust"

    # Plain wallet holdings of base assets — count as liquidity, not exposure.
    if "bitcoin (native)" in strat:
        return "Liquidity"
    # Direct cbBTC / WBTC / WETH etc. wallet balances have the token's plain name and
    # come via source=Wallet without any strategy indicator.
    if src.lower() == "wallet" and _looks_like_liquid_wallet_row(strat):
        return "Liquidity"

    # ─── IPOR / curated Vault rows: decompose by underlying strategy/asset ──────
    key = src.lower()
    if key in ("ipor fusion", "vault", "vault (auto)"):
        return _ipor_protocol_from_name(strat, key)

    # ─── Source-level fallbacks ─────────────────────────────────────────────────
    if key == "morpho v2":
        return "Morpho V2"
    if key == "morpho":
        return "Morpho"
    if key == "kamino":
        return "Kamino"
    if key == "merkl":
        return "Merkl"
    if key == "flare":
        return "Flare"
    if key == "kinetic":
        return "Kinetic (Flare)"
    if key == "avant":
        return "Avant"
    if key == "dinero":
        return "Dinero (Pirex)"
    if key == "wallet":
        return "Liquidity"
    return src or "Unknown"


# Heuristic: does this wallet-source strategy_name look like a plain-token holding
# (USDC / Tether / cbBTC / WETH / Coinbase Wrapped BTC etc.) rather than a protocol
# position? Used to route base-asset balances to the "Liquidity" bucket.
_LIQUID_TOKEN_HINTS = (
    "usdc", "usdt", "tether", "dai", "pyusd", "usde", "rlusd", "usds", "frax",
    "weth", "wrapped ether", "ethereum",
    "wbtc", "wrapped btc", "wrapped bitcoin", "cbbtc", "coinbase wrapped btc",
    "coinbase wrapped bitcoin", "tbtc", "btc.b", "bitcoin",
)


def _looks_like_liquid_wallet_row(strat: str) -> bool:
    s = (strat or "").lower().strip()
    if not s:
        return False
    # Any strategy_name that literally IS or CONTAINS a base token name (no vault /
    # loop / lending / debt qualifier) is a plain wallet balance.
    if any(word in s for word in ("vault", "loop", "lending", "debt", "supply", "farm",
                                   "reward", "borrow", "position", "strategy")):
        return False
    return any(hint in s for hint in _LIQUID_TOKEN_HINTS)


def _ipor_protocol_from_name(strat: str, source_key: str) -> str:
    """Decompose an IPOR Fusion / Tesseract-curated vault row into a finer bucket based
    on the underlying strategy hint in its name (Ethena / stETH looping / Euler / etc.).

    IPOR vaults are typically multi-market wrappers over Aave/Compound/Euler/Morpho —
    the vault NAME usually names the dominant underlying asset or strategy, which is a
    better risk-attribution signal than lumping every IPOR position into one bucket."""
    s = (strat or "").lower()
    # Ethena family — sUSDe / USDe / any "ethena" mention
    if "ethena" in s or "susde" in s or "usde" in s:
        return "Ethena"
    # Superstate wsrUSD family
    if "wsr" in s:
        return "Superstate (wsrUSD)"
    # Maple / Syrup
    if "syrup" in s or "maple" in s:
        return "Maple (Syrup)"
    # Reservoir
    if "reservoir" in s:
        return "Reservoir"
    # Elixir / eRLUSD
    if "erlusd" in s or "elixir" in s:
        return "Elixir (eRLUSD)"
    # PayPal PYUSD
    if "pyusd" in s:
        return "PayPal (PYUSD)"
    # ETH LSTs — Lido, Coinbase, Rocket, ether.fi, etc.
    if any(t in s for t in ("steth", "wsteth", "cbeth", " reth", "reth ", "weeth", "rseth")):
        return "ETH LSTs (Lido / cbETH / rETH)"
    # Explicit protocol names in the vault name
    if "euler" in s or "evk" in s:
        return "Euler"
    if "compound" in s:
        return "Compound"
    if "morpho" in s:
        return "Morpho (via IPOR)"
    if "curve" in s:
        return "Curve"
    # IPOR-specific asset strategies
    if "yield bond" in s:
        return "IPOR Yield Bond"
    # Default when we can't extract a specific signal — most likely a broad USDC/WBTC/WETH
    # lending optimizer allocating across Aave/Compound/Euler/Morpho concurrently.
    if source_key == "vault":
        return "IPOR Fusion (multi-market)"
    return "IPOR Fusion (multi-market)"


def _pretty_chain_display(c: Optional[str]) -> str:
    if not c:
        return "Ethereum"
    return c.replace("_", " ").title()


def _protocol_splits_for_row(r: Dict[str, Any]) -> Dict[str, float]:
    """Return `{protocol_label: fraction}` for this row, summing to 1.0. For IPOR/Vault
    rows we consult the on-chain composition of the underlying PlasmaVault and split
    the row across the underlying markets (Aave/Compound/Euler/Morpho/…). For all
    other rows it's a single-bucket `{_row_protocol(r): 1.0}`."""
    src = (r.get("source") or "").strip().lower()
    fallback_label = _row_protocol(r)
    # Only decompose IPOR-flavored rows. Aave/Morpho/Kamino/etc. are already single-protocol.
    if src not in ("ipor fusion", "vault", "vault (auto)"):
        return {fallback_label: 1.0}

    # Skip rows whose classifier already found a specific strategy (Ethena/Superstate/
    # ETH LSTs/etc.) — those names ARE the risk exposure; further decomposition would
    # give a false sense of protocol diversification for a single-asset strategy.
    specific_strategy_labels = {
        "Ethena", "Superstate (wsrUSD)", "Maple (Syrup)", "Reservoir", "Elixir (eRLUSD)",
        "PayPal (PYUSD)", "ETH LSTs (Lido / cbETH / rETH)", "Euler", "Compound",
        "Morpho (via IPOR)", "Curve", "IPOR Yield Bond",
    }
    if fallback_label in specific_strategy_labels:
        return {fallback_label: 1.0}

    # Multi-market vault — look up composition via the IPOR registry when available,
    # otherwise probe the vault directly (curated Tesseract PlasmaVault clones aren't in
    # IPOR's registry but still expose totalAssetsInMarket).
    vault_addr = (r.get("share_token") or r.get("vault") or "").lower()
    if not vault_addr:
        return {fallback_label: 1.0}
    try:
        from ipor import fetch_registry
        from ipor_composition import fetch_vault_composition
    except Exception:
        return {fallback_label: 1.0}

    market_ids: List[int] = []
    chain_id: Optional[int] = None
    try:
        registry, _ = fetch_registry()
        vault_entry = next((v for v in registry if (v.get("address") or "").lower() == vault_addr), None)
    except Exception:
        vault_entry = None
    if vault_entry:
        try:
            market_ids = [int(m) for m in (vault_entry.get("marketIds") or [])]
        except (TypeError, ValueError):
            market_ids = []
        chain_id = vault_entry.get("chainId")

    # Fallback for rows not in the registry: derive chain_id from the row's `chain`.
    if chain_id is None:
        chain_id = _CHAIN_NAME_TO_ID.get((r.get("chain") or "ethereum").lower())
    if chain_id is None:
        return {fallback_label: 1.0}

    try:
        composition = fetch_vault_composition(vault_addr, int(chain_id), market_ids)
    except Exception:
        composition = {}
    if not composition:
        return {fallback_label: 1.0}
    return composition


# Chain name → chainId for the IPOR composition reader. Only chains we actually query
# for IPOR PlasmaVault positions need entries; unknown chains skip decomposition.
_CHAIN_NAME_TO_ID: Dict[str, int] = {
    "ethereum": 1, "mainnet": 1,
    "arbitrum": 42161,
    "base": 8453,
    "unichain": 130,
    "plasma": 9745,
}


def _compute_group_concentrations(group: Dict[str, Any]) -> Dict[str, Any]:
    """Aggregate a group's rows into chain-level and protocol-level concentration
    breakdowns. Returns a dict with `chains` and `protocols` — each is a list of
    `{label, amount, pct}` sorted by amount desc.

    Protocol attribution: single-protocol rows contribute their full amount to their
    protocol bucket. IPOR multi-market vault rows are SPLIT across the underlying
    protocols they deploy to (Aave/Compound/Euler/Morpho/…) using each vault's live
    on-chain allocation via `totalAssetsInMarket`."""
    rows = group.get("rows") or []
    total = 0.0
    by_chain: Dict[str, float] = {}
    by_protocol: Dict[str, float] = {}
    for r in rows:
        if r.get("error"):
            continue
        try:
            amt = float(r.get("assets_human") or 0)
        except (TypeError, ValueError):
            continue
        if amt <= 0:
            continue
        total += amt
        chain_label = _pretty_chain_display(r.get("chain"))
        by_chain[chain_label] = by_chain.get(chain_label, 0.0) + amt
        # Split into underlying protocols (either {label: 1.0} or the IPOR composition).
        splits = _protocol_splits_for_row(r)
        for label, frac in splits.items():
            by_protocol[label] = by_protocol.get(label, 0.0) + amt * frac

    def _mk_list(d: Dict[str, float]) -> List[Dict[str, Any]]:
        items = [
            {"label": k, "amount": v, "pct": (100.0 * v / total) if total > 0 else 0.0}
            for k, v in d.items()
        ]
        items.sort(key=lambda x: -x["amount"])
        return items

    return {"chains": _mk_list(by_chain), "protocols": _mk_list(by_protocol), "total": total}


def _compute_group_level_apys(group: Dict[str, Any], ref_dt: Optional[datetime] = None) -> None:
    """Attach `apy_1d`/`apy_7d`/`apy_30d`/`apy_mtd` + matching `prior_total_*` fields
    (plus `mtd_days` for the fractional-year denominator) to a group dict.

    Method: compare the group's CURRENT `total_assets` against the persisted snapshot's
    `total_assets` from ~N days ago (or, for MTD, against the latest snapshot at or
    before midnight on the 1st of the current month). Formula:

        group_apy_Nd = (total_now / total_prior − 1) × (365 / N)

    This is robust to internal row reshuffles (reward-attribution merges, dedup fixes,
    row splits) because the portfolio total is invariant to how positions are grouped —
    only actual inflows/outflows move it. Flow guard: |apy| > 300% is treated as a
    deposit or withdrawal to the group and the APY is skipped.

    Historical/backfill callers can pass `ref_dt` to compute APY as it would have looked
    on that past date (same semantics as `_compute_realized_apys`)."""
    curr_total = group.get("total_assets")
    if curr_total is None or curr_total <= 0:
        return
    code = (group.get("code") or "").upper()

    with _SNAPSHOTS_LOCK:
        store = _read_store()
    snaps = store.get("snapshots", [])
    if not snaps:
        return

    # Build (date, group_total) list for this specific group across all snapshots.
    totals_by_date: List[Tuple[datetime, float]] = []
    for snap in snaps:
        date_str = snap.get("date")
        if not date_str:
            continue
        try:
            d = datetime.strptime(date_str, "%Y-%m-%d").replace(tzinfo=timezone.utc)
        except ValueError:
            continue
        for g in snap.get("groups") or []:
            if (g.get("code") or "").upper() == code:
                total = g.get("total_assets")
                try:
                    t = float(total or 0)
                except (TypeError, ValueError):
                    t = 0.0
                if t > 0:
                    totals_by_date.append((d, t))
                break
    totals_by_date.sort(key=lambda x: x[0])
    if not totals_by_date:
        return

    ref = ref_dt or datetime.now(timezone.utc)
    for days, apy_field, prior_field in [
        (1,  "apy_1d",  "prior_total_1d"),
        (7,  "apy_7d",  "prior_total_7d"),
        (30, "apy_30d", "prior_total_30d"),
    ]:
        cutoff = ref - timedelta(days=days)
        past_total: Optional[float] = None
        for d, t in reversed(totals_by_date):
            if d <= cutoff:
                past_total = t
                break
        if past_total is None or past_total <= 0:
            continue
        group[prior_field] = past_total
        try:
            apy = (float(curr_total) / float(past_total) - 1.0) * (365.0 / days)
        except ZeroDivisionError:
            continue
        if abs(apy) > _APY_FLOW_THRESHOLD:
            continue  # deposit or withdrawal to the group — skip
        group[apy_field] = apy

    # Month-to-date: compare current total against the latest snapshot AT OR BEFORE
    # midnight on the 1st of the current month. Annualized by days elapsed since then.
    mtd_ref_dt = ref.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    days_elapsed = (ref - mtd_ref_dt).total_seconds() / 86400.0
    if days_elapsed >= 1.0:  # skip on day 1 of the month (nothing to annualize yet)
        mtd_prior: Optional[float] = None
        for d, t in reversed(totals_by_date):
            if d <= mtd_ref_dt:
                mtd_prior = t
                break
        if mtd_prior and mtd_prior > 0:
            group["prior_total_mtd"] = mtd_prior
            group["mtd_days"] = days_elapsed
            try:
                mtd_apy = (float(curr_total) / float(mtd_prior) - 1.0) * (365.0 / days_elapsed)
                if abs(mtd_apy) <= _APY_FLOW_THRESHOLD:
                    group["apy_mtd"] = mtd_apy
            except ZeroDivisionError:
                pass


def _snapshot_row_key(r: Dict[str, Any]) -> Tuple[str, str, str]:
    """Stable identity for a row across snapshots: (source, share_token_or_vault, holder)."""
    src = (r.get("source") or "").lower()
    tok = (r.get("share_token") or r.get("vault") or "").lower()
    holder = (r.get("holder") or "").lower()
    return (src, tok, holder)


# Sanity bound: if the naive annualized rate would exceed this, we assume the balance
# change came from a deposit/withdrawal rather than yield and skip the calc.
_APY_FLOW_THRESHOLD = 3.0  # 300%


def _compute_realized_apys(rows: List[Dict[str, Any]], ref_dt: Optional[datetime] = None) -> None:
    """Attach realized_apy_1d/7d/30d + prior_1d/7d/30d to each row in-place.

    `ref_dt` is the "current" moment used as the numerator's timestamp — defaults to
    `now()`. For historical exports (downloading yesterday's snapshot as an .xlsx), pass
    the snapshot's date so the APY math looks at snapshots N days BEFORE that date.

    Match rule: rows across snapshots share the same (source, share_token, holder) key.
    Skip rule: if the implied annualized rate exceeds ±_APY_FLOW_THRESHOLD, we treat
    that as a deposit/withdrawal event (not organic yield) and leave the APY blank.
    A row is also skipped for a window if the current or prior balance is ≤ 0."""
    with _SNAPSHOTS_LOCK:
        store = _read_store()
    snaps = store.get("snapshots", [])
    if not snaps:
        return

    # Index snapshot rows by (row_key, date). We consider only rows with a positive
    # assets_human so we can compute ratios cleanly.
    snap_index: List[Tuple[datetime, Dict[Tuple[str, str, str], float]]] = []
    for snap in snaps:
        date_str = snap.get("date")
        if not date_str:
            continue
        try:
            d = datetime.strptime(date_str, "%Y-%m-%d").replace(tzinfo=timezone.utc)
        except ValueError:
            continue
        row_map: Dict[Tuple[str, str, str], float] = {}
        for g in snap.get("groups") or []:
            for r in g.get("rows") or []:
                if r.get("error"):
                    continue
                try:
                    v = float(r.get("assets_human") or 0)
                except (TypeError, ValueError):
                    continue
                if v <= 0:
                    continue
                row_map[_snapshot_row_key(r)] = v
        if row_map:
            snap_index.append((d, row_map))
    snap_index.sort(key=lambda x: x[0])
    if not snap_index:
        return

    ref = ref_dt or datetime.now(timezone.utc)
    windows = [
        (1,  "realized_apy_1d",  "prior_1d"),
        (7,  "realized_apy_7d",  "prior_7d"),
        (30, "realized_apy_30d", "prior_30d"),
    ]

    # For each window, pick the newest snapshot at or before (ref - N days). We attach
    # the prior anchor-unit balance (D-1 / D-7 / D-30) even when the APY itself gets
    # skipped due to the flow threshold — that way the row makes clear WHY it was
    # skipped (a huge delta reveals the deposit/withdrawal).
    for days, apy_field, prior_field in windows:
        cutoff = ref - timedelta(days=days)
        past_map: Optional[Dict[Tuple[str, str, str], float]] = None
        for d, m in reversed(snap_index):
            if d <= cutoff:
                past_map = m
                break
        if past_map is None:
            continue

        for r in rows:
            if r.get("error"):
                continue
            try:
                curr = float(r.get("assets_human") or 0)
            except (TypeError, ValueError):
                continue
            if curr <= 0:
                continue
            prior = past_map.get(_snapshot_row_key(r))
            if prior is None or prior <= 0:
                continue
            r[prior_field] = prior
            try:
                apy = (curr / prior - 1.0) * (365.0 / days)
            except ZeroDivisionError:
                continue
            if abs(apy) > _APY_FLOW_THRESHOLD:
                # Likely a deposit or withdrawal — leave APY unset for this window
                # (the D-N valuation column will still show the prior for context).
                continue
            r[apy_field] = apy


def capture_snapshot(force: bool = False) -> Dict[str, Any]:
    """Capture a snapshot of current evaluations. Idempotent per UTC date unless force=True.

    Returns a small status dict with keys: written (bool), reason (str), date (YYYY-MM-DD).
    """
    now = datetime.now(timezone.utc)
    today = now.strftime("%Y-%m-%d")

    with _SNAPSHOTS_LOCK:
        store = _read_store()
        if not force:
            for s in store["snapshots"]:
                if s.get("date") == today:
                    return {"written": False, "reason": "already_captured", "date": today}

    ctx = get_evaluations_page_context()
    snapshot = {
        "date": today,
        "captured_iso": now.strftime("%Y-%m-%d %H:%M:%S UTC"),
        "captured_ts": int(now.timestamp()),
        "fetch_error": ctx.get("fetch_error"),
        "groups": [
            {
                "code": g["code"],
                "unit": g["unit"],
                "total_assets": g["total_assets"],
                "rows": [_row_to_snapshot(r) for r in g["rows"]],
            }
            for g in ctx["groups"]
        ],
    }

    with _SNAPSHOTS_LOCK:
        store = _read_store()
        if not force:
            for s in store["snapshots"]:
                if s.get("date") == today:
                    return {"written": False, "reason": "already_captured", "date": today}
        store["snapshots"].append(snapshot)
        _write_store(store)

    return {"written": True, "reason": "captured", "date": today}
