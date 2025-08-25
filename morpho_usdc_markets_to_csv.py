#!/usr/bin/env python3
"""
Morpho USDC Markets CSV Exporter

Fetches markets from Morpho's GraphQL API and exports USDC markets to CSV.
Exports 50 USDC markets, sorted by Total Market Size descending.

Usage:
    python morpho_usdc_markets_to_csv.py --out usdc_markets.csv
"""

import argparse
import csv
import json
import sys
from datetime import datetime, timezone
from typing import Dict, List, Optional, Any, Union
import requests


class MorphoUSDCExporter:
    """Exports Morpho USDC markets from GraphQL API to CSV format."""
    
    GRAPHQL_ENDPOINT = "https://api.morpho.org/graphql"
    CHAIN_PATH_MAPPING = {1: "ethereum"}
    
    def __init__(self):
        self.session = requests.Session()
        self.session.headers.update({
            'Content-Type': 'application/json',
            'User-Agent': 'Morpho-USDC-Exporter/1.0'
        })
    
    def fetch_markets(self, first: int = 200, skip: int = 0) -> Dict[str, Any]:
        """Fetch markets from Morpho GraphQL API."""
        query = """
        query FetchMarkets($first: Int!, $skip: Int!) {
          markets(
            first: $first
            skip: $skip
            orderBy: SupplyAssetsUsd
            orderDirection: Desc
          ) {
            items {
              id
              uniqueKey
              lltv
              loanAsset { symbol address decimals }
              collateralAsset { symbol address decimals }
              morphoBlue {
                chain {
                  id
                  network
                  currency
                }
              }
              state {
                supplyAssetsUsd
                borrowAssetsUsd
                liquidityAssets
                supplyApy
                borrowApy
                utilization
                sizeUsd
              }
            }
            pageInfo { countTotal count limit skip }
          }
        }
        """
        
        variables = {
            "first": first,
            "skip": skip
        }
        
        try:
            response = self.session.post(
                self.GRAPHQL_ENDPOINT,
                json={"query": query, "variables": variables},
                timeout=30
            )
            response.raise_for_status()
            
            data = response.json()
            if "errors" in data:
                raise Exception(f"GraphQL errors: {data['errors']}")
            
            return data["data"]["markets"]
            
        except requests.exceptions.RequestException as e:
            raise Exception(f"Network error: {e}")
        except json.JSONDecodeError as e:
            raise Exception(f"Invalid JSON response: {e}")
        except KeyError as e:
            raise Exception(f"Unexpected response format: {e}")
    
    def fetch_usdc_markets(self, target_count: int = 50) -> List[Dict[str, Any]]:
        """Fetch enough markets to get the target number of USDC markets."""
        usdc_markets = []
        skip = 0
        batch_size = 200
        
        while len(usdc_markets) < target_count:
            markets_data = self.fetch_markets(first=batch_size, skip=skip)
            items = markets_data["items"]
            
            if not items:
                break
                
            # Filter for Ethereum USDC markets only
            ethereum_usdc_markets = [
                market for market in items 
                if (market.get("morphoBlue", {}).get("chain", {}).get("id") == 1 and
                    market.get("loanAsset", {}).get("symbol") == "USDC")
            ]
            
            usdc_markets.extend(ethereum_usdc_markets)
            skip += batch_size
            
            # Check if we've reached the end
            page_info = markets_data["pageInfo"]
            if skip >= page_info.get("countTotal", 0):
                break
        
        # Return only the target count
        return usdc_markets[:target_count]
    
    def format_market_row(self, market: Dict[str, Any], rank: int, timestamp_iso: str) -> Dict[str, Any]:
        """Format a single market into a CSV row with only the required fields."""
        # Add safety checks for None values
        if market is None:
            raise ValueError("Market data is None")
            
        state = market.get("state", {}) or {}
        loan_asset = market.get("loanAsset", {}) or {}
        collateral_asset = market.get("collateralAsset", {}) or {}
        morpho_blue = market.get("morphoBlue", {}) or {}
        chain = morpho_blue.get("chain", {}) or {}
        
        return {
            "timestamp": timestamp_iso,
            "chainId": chain.get("id", ""),
            "collateralSymbol": collateral_asset.get("symbol", ""),
            "loanSymbol": loan_asset.get("symbol", ""),
            "supplyApy": state.get("supplyApy", ""),
            "borrowApy": state.get("borrowApy", ""),
            "utilization": state.get("utilization", ""),
            "supplyAssetsUsd": state.get("supplyAssetsUsd", ""),
            "borrowAssetsUsd": state.get("borrowAssetsUsd", ""),
            "tvlUsd": state.get("sizeUsd", "")
        }
    
    def export_to_csv(self, markets: List[Dict[str, Any]], output_path: str) -> None:
        """Export markets to CSV file with only the required columns."""
        timestamp_iso = datetime.now(timezone.utc).isoformat()
        
        # Column headers in exact order specified
        fieldnames = [
            "timestamp", "chainId", "collateralSymbol", "loanSymbol",
            "supplyApy", "borrowApy", "utilization", "supplyAssetsUsd", 
            "borrowAssetsUsd", "tvlUsd"
        ]
        
        try:
            with open(output_path, 'w', newline='', encoding='utf-8') as csvfile:
                writer = csv.DictWriter(csvfile, fieldnames=fieldnames)
                writer.writeheader()
                
                for i, market in enumerate(markets):
                    row = self.format_market_row(market, i + 1, timestamp_iso)
                    writer.writerow(row)
                    
        except IOError as e:
            raise Exception(f"Failed to write CSV file: {e}")
    
    def export_usdc_markets(self, output_path: str, target_count: int = 50) -> None:
        """Main method to export USDC markets."""
        print(f"Fetching {target_count} USDC markets...")
        
        # Fetch USDC markets
        usdc_markets = self.fetch_usdc_markets(target_count)
        
        if not usdc_markets:
            raise Exception("No USDC markets found")
        
        print(f"Found {len(usdc_markets)} USDC markets")
        
        # Export to CSV
        self.export_to_csv(usdc_markets, output_path)
        
        print(f"Successfully exported {len(usdc_markets)} USDC markets to {output_path}")


def main():
    """Main CLI entry point."""
    parser = argparse.ArgumentParser(
        description="Export Morpho USDC markets to CSV",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  python morpho_usdc_markets_to_csv.py --out usdc_markets.csv
  python morpho_usdc_markets_to_csv.py --count 100 --out large_usdc_export.csv
        """
    )
    
    parser.add_argument(
        "--count", 
        type=int, 
        default=50, 
        help="Number of USDC markets to export (default: 50)"
    )
    parser.add_argument(
        "--out", 
        type=str, 
        default="usdc_markets.csv",
        help="Output CSV file path (default: usdc_markets.csv)"
    )
    parser.add_argument(
        "--debug", 
        action="store_true",
        help="Enable debug mode with full error details"
    )
    
    args = parser.parse_args()
    
    # Validate arguments
    if args.count < 1:
        print("Error: Count must be >= 1", file=sys.stderr)
        sys.exit(1)
    
    try:
        exporter = MorphoUSDCExporter()
        exporter.export_usdc_markets(args.out, args.count)
        sys.exit(0)
        
    except Exception as e:
        if args.debug:
            raise
        else:
            print(f"Error: {e}", file=sys.stderr)
            sys.exit(1)


if __name__ == "__main__":
    main()
