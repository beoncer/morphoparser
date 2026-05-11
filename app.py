#!/usr/bin/env python3
"""
Morpho USDC Markets Web Dashboard
Simple Flask frontend for displaying market data
"""

from flask import Flask, render_template, request

import csv
import os
from typing import Any, Dict, List, Optional

from morpho_portfolio import get_portfolio_page_context

DEFAULT_PORTFOLIO_ADDRESS = "0x4c1b607cb6e1df0541368fda667ab673cd0602fe"

# Preset lending portfolios (Ethereum); switch via portfolio page dropdown.
PORTFOLIO_VAULTS: List[Dict[str, str]] = [
    {
        "address": "0xc2a119ea6de75e4b1451330321cb2474eb8d82d4",
        "label": "Tesseract & TAU",
    },
    {
        "address": "0xc825779C89120eeEf746C51130B362478E181d39",
        "label": "Tesseract LO Vault",
    },
    {
        "address": "0x4c1b607cb6e1df0541368fda667ab673cd0602fe",
        "label": "21S Test",
    },
]


def _portfolio_preset_for_address(addr: str) -> Optional[Dict[str, str]]:
    a = (addr or "").strip().lower()
    for v in PORTFOLIO_VAULTS:
        if v["address"].lower() == a:
            return v
    return None


def _attach_portfolio_vault_context(ctx: Dict[str, Any], addr: str) -> None:
    ctx["portfolio_vaults"] = PORTFOLIO_VAULTS
    tracked = str(ctx.get("tracked_address") or addr).strip()
    ctx["portfolio_preset_match"] = _portfolio_preset_for_address(tracked)


def load_csv_data(file_path: str = "usdc_markets.csv") -> List[Dict[str, Any]]:
    """Load data from CSV file."""
    markets = []
    
    if not os.path.exists(file_path):
        return markets
    
    try:
        with open(file_path, 'r', encoding='utf-8') as csvfile:
            reader = csv.DictReader(csvfile)
            for row in reader:
                # Convert numeric fields
                try:
                    row['supplyApy'] = float(row['supplyApy']) if row['supplyApy'] else 0.0
                    row['borrowApy'] = float(row['borrowApy']) if row['borrowApy'] else 0.0
                    row['utilization'] = float(row['utilization']) if row['utilization'] else 0.0
                    row['supplyAssetsUsd'] = float(row['supplyAssetsUsd']) if row['supplyAssetsUsd'] else 0.0
                    row['borrowAssetsUsd'] = float(row['borrowAssetsUsd']) if row['borrowAssetsUsd'] else 0.0
                    row['tvlUsd'] = float(row['tvlUsd']) if row['tvlUsd'] else 0.0
                    
                    # Filter out outlier markets with extremely high APY (>50% or >0.5 in decimal)
                    if row['supplyApy'] > 0.5 or row['borrowApy'] > 0.5:
                        continue
                        
                except (ValueError, TypeError):
                    # Skip rows with invalid data
                    continue
                markets.append(row)
                
    except Exception as e:
        print(f"Error reading CSV: {e}")
    
    return markets


def calculate_metrics(markets: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Calculate key metrics from market data."""
    if not markets:
        return {}
    
    # Calculate averages
    total_supply_apy = sum(market['supplyApy'] for market in markets)
    total_borrow_apy = sum(market['borrowApy'] for market in markets)
    total_utilization = sum(market['utilization'] for market in markets)
    
    avg_supply_apy = total_supply_apy / len(markets)
    avg_borrow_apy = total_borrow_apy / len(markets)
    avg_utilization = total_utilization / len(markets)
    
    # Calculate totals
    total_supply_assets = sum(market['supplyAssetsUsd'] for market in markets)
    total_borrow_assets = sum(market['borrowAssetsUsd'] for market in markets)
    total_tvl = sum(market['tvlUsd'] for market in markets)
    
    return {
        'market_count': len(markets),
        'avg_supply_apy': avg_supply_apy * 100,  # Convert to percentage
        'avg_borrow_apy': avg_borrow_apy * 100,  # Convert to percentage
        'avg_utilization': avg_utilization * 100,  # Convert to percentage
        'total_supply_assets': total_supply_assets,
        'total_borrow_assets': total_borrow_assets,
        'total_tvl': total_tvl
    }


def format_currency(amount: float) -> str:
    """Format USD amounts with appropriate suffixes."""
    if amount >= 1e9:
        return f"${amount/1e9:.2f}B"
    elif amount >= 1e6:
        return f"${amount/1e6:.2f}M"
    elif amount >= 1e3:
        return f"${amount/1e3:.2f}K"
    else:
        return f"${amount:.2f}"


app = Flask(__name__)


@app.route('/')
def index():
    """Main dashboard page."""
    morpho_markets = load_csv_data()
    morpho_metrics = calculate_metrics(morpho_markets)

    if morpho_metrics:
        morpho_metrics['total_supply_assets_formatted'] = format_currency(morpho_metrics['total_supply_assets'])
        morpho_metrics['total_borrow_assets_formatted'] = format_currency(morpho_metrics['total_borrow_assets'])
        morpho_metrics['total_tvl_formatted'] = format_currency(morpho_metrics['total_tvl'])

    return render_template(
        'index.html',
        morpho_markets=morpho_markets,
        morpho_metrics=morpho_metrics,
    )


@app.route("/portfolio")
def portfolio():
    """Morpho + Spark portfolio view and prioritized USDC markets for a wallet or contract."""
    addr = (
        request.args.get("address")
        or os.environ.get("MORPHO_PORTFOLIO_ADDRESS")
        or DEFAULT_PORTFOLIO_ADDRESS
    ).strip()
    try:
        ctx = get_portfolio_page_context(addr)
        ctx["load_error"] = None
    except Exception as e:
        ctx = {
            "tracked_address": addr,
            "user_found": False,
            "positions": [],
            "vault_positions": [],
            "metrics": {
                "position_count": 0,
                "vault_count": 0,
                "total_supply_usd": 0.0,
                "weighted_supply_apy_pct": None,
            },
            "rebalance_markets": [],
            "candidates_error": None,
            "history_error": None,
            "spark_positions": [],
            "spark_error": None,
            "load_error": str(e),
        }
    _attach_portfolio_vault_context(ctx, addr)
    return render_template("portfolio.html", **ctx)


@app.route('/update-data')
def update_data():
    """Update data by running the USDC markets script."""
    try:
        import subprocess
        import sys
        
        # Run the Morpho USDC markets script to update data
        morpho_result = subprocess.run([
            sys.executable, 'morpho_usdc_markets_to_csv.py',
            '--out', 'usdc_markets.csv'
        ], capture_output=True, text=True, timeout=60)

        if morpho_result.returncode == 0:
            return {'success': True, 'message': 'Morpho data updated successfully'}

        error_msg = f"Morpho error: {morpho_result.stderr.strip()}"
        return {'success': False, 'error': error_msg}
            
    except subprocess.TimeoutExpired:
        return {'success': False, 'error': 'Update timed out'}
    except Exception as e:
        return {'success': False, 'error': str(e)}


if __name__ == '__main__':
    print("Starting Morpho USDC Markets Dashboard...")
    print("Open your browser and go to: http://localhost:8080")
    print("Portfolio / optimizer view: http://localhost:8080/portfolio")
    app.run(debug=True, host='0.0.0.0', port=8080)
