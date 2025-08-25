#!/usr/bin/env python3
"""
Morpho USDC Markets Web Dashboard
Simple Flask frontend for displaying market data
"""

from flask import Flask, render_template
import csv
import os
from typing import List, Dict, Any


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
    markets = load_csv_data()
    metrics = calculate_metrics(markets)
    
    # Format metrics for display
    if metrics:
        metrics['total_supply_assets_formatted'] = format_currency(metrics['total_supply_assets'])
        metrics['total_borrow_assets_formatted'] = format_currency(metrics['total_borrow_assets'])
        metrics['total_tvl_formatted'] = format_currency(metrics['total_tvl'])
    
    return render_template('index.html', markets=markets, metrics=metrics)


@app.route('/update-data')
def update_data():
    """Update data by running the USDC markets script."""
    try:
        import subprocess
        import sys
        
        # Run the USDC markets script to update data
        result = subprocess.run([
            sys.executable, 'morpho_usdc_markets_to_csv.py', 
            '--out', 'usdc_markets.csv'
        ], capture_output=True, text=True, timeout=60)
        
        if result.returncode == 0:
            return {'success': True, 'message': 'Data updated successfully'}
        else:
            return {'success': False, 'error': f'Script error: {result.stderr}'}
            
    except subprocess.TimeoutExpired:
        return {'success': False, 'error': 'Update timed out'}
    except Exception as e:
        return {'success': False, 'error': str(e)}


if __name__ == '__main__':
    print("Starting Morpho USDC Markets Dashboard...")
    print("Open your browser and go to: http://localhost:8080")
    app.run(debug=True, host='0.0.0.0', port=8080)
