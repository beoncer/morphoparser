#!/usr/bin/env python3
"""
Morpho USDC Markets Dashboard

Simple dashboard showing key metrics from the USDC markets CSV.
"""

import csv
import sys
from typing import List, Dict, Any


def load_csv_data(file_path: str) -> List[Dict[str, Any]]:
    """Load data from CSV file."""
    markets = []
    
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
                
    except FileNotFoundError:
        print(f"Error: File '{file_path}' not found.")
        sys.exit(1)
    except Exception as e:
        print(f"Error reading CSV: {e}")
        sys.exit(1)
    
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
        'avg_supply_apy': avg_supply_apy,
        'avg_borrow_apy': avg_borrow_apy,
        'avg_utilization': avg_utilization,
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


def format_percentage(rate: float) -> str:
    """Format APY rates as percentages."""
    # Convert decimal to percentage (multiply by 100)
    percentage = rate * 100
    return f"{percentage:.2f}%"


def display_dashboard(metrics: Dict[str, Any]):
    """Display the dashboard with calculated metrics."""
    print("=" * 60)
    print("           MORPHO USDC MARKETS DASHBOARD")
    print("=" * 60)
    print()
    
    # Market count
    print(f"📊 Total Markets Analyzed: {metrics['market_count']}")
    print()
    
    # Average rates
    print("📈 AVERAGE RATES")
    print("-" * 30)
    print(f"💰 Average Supply APY:    {format_percentage(metrics['avg_supply_apy'])}")
    print(f"💸 Average Borrow APY:    {format_percentage(metrics['avg_borrow_apy'])}")
    print(f"📊 Average Utilization:   {metrics['avg_utilization']:.2%}")
    print()
    
    # Total assets
    print("💵 TOTAL ASSETS (USD)")
    print("-" * 30)
    print(f"📤 Total Supply Assets:   {format_currency(metrics['total_supply_assets'])}")
    print(f"📥 Total Borrow Assets:   {format_currency(metrics['total_borrow_assets'])}")
    print(f"🏦 Total TVL:             {format_currency(metrics['total_tvl'])}")
    print()
    
    # Additional insights
    print("🔍 INSIGHTS")
    print("-" * 30)
    if metrics['avg_supply_apy'] > metrics['avg_borrow_apy']:
        print("✅ Supply rates are higher than borrow rates")
    else:
        print("⚠️  Borrow rates are higher than supply rates")
    
    utilization_avg = metrics['avg_utilization']
    if utilization_avg > 0.8:
        print("🔥 High utilization - markets are well utilized")
    elif utilization_avg > 0.5:
        print("⚡ Moderate utilization - healthy market activity")
    else:
        print("💤 Low utilization - markets have available capacity")
    
    print()
    print("=" * 60)


def main():
    """Main function."""
    if len(sys.argv) != 2:
        print("Usage: python3 morpho_dashboard.py <csv_file>")
        print("Example: python3 morpho_dashboard.py usdc_markets.csv")
        sys.exit(1)
    
    csv_file = sys.argv[1]
    
    print("Loading market data...")
    markets = load_csv_data(csv_file)
    
    if not markets:
        print("No valid market data found.")
        sys.exit(1)
    
    print(f"Loaded {len(markets)} markets from {csv_file}")
    print()
    
    # Calculate metrics
    metrics = calculate_metrics(markets)
    
    # Display dashboard
    display_dashboard(metrics)


if __name__ == "__main__":
    main()
