#!/usr/bin/env python3
"""
Morpho Borrow Markets CSV Exporter

Fetches markets from Morpho's GraphQL API and exports them to CSV.
Exports markets from specified page ranges, sorted by Total Market Size descending.

Usage:
    python morpho_borrow_pages_to_csv.py --start 1 --end 2 --out markets_p1_p2.csv
"""

import argparse
import csv
import json
import sys
from datetime import datetime, timezone
from typing import Dict, List, Optional, Any, Union
import requests


class MorphoMarketExporter:
    """Exports Morpho markets from GraphQL API to CSV format."""
    
    GRAPHQL_ENDPOINT = "https://api.morpho.org/graphql"
    CHAIN_PATH_MAPPING = {1: "ethereum"}
    
    def __init__(self, page_size: int = 10):
        self.page_size = page_size
        self.session = requests.Session()
        self.session.headers.update({
            'Content-Type': 'application/json',
            'User-Agent': 'Morpho-Market-Exporter/1.0'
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
    
    def fetch_all_markets_for_pages(self, start_page: int, end_page: int) -> List[Dict[str, Any]]:
        """Fetch enough markets to cover the specified page range."""
        required_count = end_page * self.page_size
        all_markets = []
        skip = 0
        batch_size = 200
        
        while len(all_markets) < required_count:
            markets_data = self.fetch_markets(first=batch_size, skip=skip)
            items = markets_data["items"]
            
            if not items:
                break
                
            # Filter for Ethereum markets only (chain ID 1)
            ethereum_markets = [
                market for market in items 
                if market.get("morphoBlue", {}).get("chain", {}).get("id") == 1
            ]
            
            all_markets.extend(ethereum_markets)
            skip += batch_size
            
            # Check if we've reached the end
            page_info = markets_data["pageInfo"]
            if skip >= page_info.get("countTotal", 0):
                break
        
        return all_markets
    
    def slice_markets_by_pages(self, markets: List[Dict[str, Any]], start_page: int, end_page: int) -> List[Dict[str, Any]]:
        """Slice markets to get only those in the specified page range."""
        start_index = (start_page - 1) * self.page_size
        end_index = end_page * self.page_size
        
        return markets[start_index:end_index]
    
    def format_market_row(self, market: Dict[str, Any], rank_global: int, rank_on_page: int, 
                          timestamp_iso: str, page_range: str) -> Dict[str, Any]:
        """Format a single market into a CSV row."""
        # Add safety checks for None values
        if market is None:
            raise ValueError("Market data is None")
            
        state = market.get("state", {}) or {}
        loan_asset = market.get("loanAsset", {}) or {}
        collateral_asset = market.get("collateralAsset", {}) or {}
        morpho_blue = market.get("morphoBlue", {}) or {}
        chain = morpho_blue.get("chain", {}) or {}
        
        # Build app URL
        chain_id = chain.get("id", 1)
        chain_path = self.CHAIN_PATH_MAPPING.get(chain_id, "ethereum")
        app_url = f"https://app.morpho.org/{chain_path}/market/{market.get('uniqueKey', '')}"
        
        # Handle TVL - use sizeUsd as it's the correct field
        tvl_usd = state.get("sizeUsd") or state.get("supplyAssetsUsd")
        
        return {
            "timestampIso": timestamp_iso,
            "pageRange": page_range,
            "rankGlobal": rank_global,
            "rankOnPage": rank_on_page,
            "uniqueKey": market.get("uniqueKey", ""),
            "chainId": chain.get("id", ""),
            "collateralSymbol": collateral_asset.get("symbol", ""),
            "collateralAddress": collateral_asset.get("address", ""),
            "loanSymbol": loan_asset.get("symbol", ""),
            "loanAddress": loan_asset.get("address", ""),
            "lltv": market.get("lltv", ""),
            "supplyApy": state.get("supplyApy", ""),
            "borrowApy": state.get("borrowApy", ""),
            "utilization": state.get("utilization", ""),
            "totalMarketSizeUsd": state.get("supplyAssetsUsd", ""),
            "totalLiquidityAssets": state.get("liquidityAssets", ""),
            "borrowAssetsUsd": state.get("borrowAssetsUsd", ""),
            "tvlUsd": tvl_usd,
            "appUrl": app_url
        }
    
    def export_to_csv(self, markets: List[Dict[str, Any]], start_page: int, end_page: int, 
                      output_path: str) -> None:
        """Export markets to CSV file."""
        timestamp_iso = datetime.now(timezone.utc).isoformat()
        page_range = f"{start_page}-{end_page} (size={self.page_size})"
        
        # Column headers in exact order specified
        fieldnames = [
            "timestampIso", "pageRange", "rankGlobal", "rankOnPage", "uniqueKey",
            "chainId", "collateralSymbol", "collateralAddress", "loanSymbol",
            "loanAddress", "lltv", "supplyApy", "borrowApy", "utilization",
            "totalMarketSizeUsd", "totalLiquidityAssets", "borrowAssetsUsd",
            "tvlUsd", "appUrl"
        ]
        
        try:
            with open(output_path, 'w', newline='', encoding='utf-8') as csvfile:
                writer = csv.DictWriter(csvfile, fieldnames=fieldnames)
                writer.writeheader()
                
                for i, market in enumerate(markets):
                    rank_global = (start_page - 1) * self.page_size + i + 1
                    rank_on_page = (i % self.page_size) + 1
                    
                    row = self.format_market_row(
                        market, rank_global, rank_on_page, timestamp_iso, page_range
                    )
                    writer.writerow(row)
                    
        except IOError as e:
            raise Exception(f"Failed to write CSV file: {e}")
    
    def export_markets(self, start_page: int, end_page: int, output_path: str) -> None:
        """Main method to export markets for the specified page range."""
        print(f"Fetching markets for pages {start_page}-{end_page}...")
        
        # Fetch all markets needed for the page range
        all_markets = self.fetch_all_markets_for_pages(start_page, end_page)
        
        if not all_markets:
            raise Exception("No markets found")
        
        print(f"Found {len(all_markets)} total markets")
        
        # Slice to get only the markets for the specified pages
        page_markets = self.slice_markets_by_pages(all_markets, start_page, end_page)
        
        if not page_markets:
            raise Exception(f"No markets found for pages {start_page}-{end_page}")
        
        print(f"Exporting {len(page_markets)} markets to {output_path}")
        
        # Export to CSV
        self.export_to_csv(page_markets, start_page, end_page, output_path)
        
        print(f"Successfully exported {len(page_markets)} markets to {output_path}")


def main():
    """Main CLI entry point."""
    parser = argparse.ArgumentParser(
        description="Export Morpho borrow markets from specified pages to CSV",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  python morpho_borrow_pages_to_csv.py --start 1 --end 2 --out markets_p1_p2.csv
  python morpho_borrow_pages_to_csv.py --start 1 --end 1 --page-size 12
        """
    )
    
    parser.add_argument(
        "--start", 
        type=int, 
        default=1, 
        help="Start page (1-indexed, default: 1)"
    )
    parser.add_argument(
        "--end", 
        type=int, 
        default=2, 
        help="End page inclusive (default: 2)"
    )
    parser.add_argument(
        "--page-size", 
        type=int, 
        default=10, 
        help="Rows per page (default: 10)"
    )
    parser.add_argument(
        "--out", 
        type=str, 
        default="morpho_borrow_pages.csv",
        help="Output CSV file path (default: morpho_borrow_pages.csv)"
    )
    parser.add_argument(
        "--debug", 
        action="store_true",
        help="Enable debug mode with full error details"
    )
    
    args = parser.parse_args()
    
    # Validate arguments
    if args.start < 1:
        print("Error: Start page must be >= 1", file=sys.stderr)
        sys.exit(1)
    
    if args.end < args.start:
        print("Error: End page must be >= start page", file=sys.stderr)
        sys.exit(1)
    
    if args.page_size < 1:
        print("Error: Page size must be >= 1", file=sys.stderr)
        sys.exit(1)
    
    try:
        exporter = MorphoMarketExporter(page_size=args.page_size)
        exporter.export_markets(args.start, args.end, args.out)
        sys.exit(0)
        
    except Exception as e:
        if args.debug:
            raise
        else:
            print(f"Error: {e}", file=sys.stderr)
            sys.exit(1)


if __name__ == "__main__":
    main()
