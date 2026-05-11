# Morpho Borrow Markets CSV Exporter

Export Morpho's Borrow markets (Ethereum) from specified pages to CSV format. This tool fetches data directly from Morpho's GraphQL API, ensuring the exported data exactly matches what you see in the web interface.

## Features

- **Direct API Integration**: Uses Morpho's official GraphQL API (`https://api.morpho.org/graphql`)
- **Page-based Export**: Export markets from specific page ranges (e.g., pages 1-2)
- **Accurate Sorting**: Maintains the same ordering as the web UI (Total Market Size descending)
- **Complete Data**: Exports all visible fields including APY rates, utilization, and market URLs
- **Configurable**: Adjustable page size and output file path

## Installation

### Prerequisites

- Python 3.9 or higher
- pip (Python package installer)

### Install Dependencies

```bash
pip install requests
```

Or install from requirements.txt:

```bash
pip install -r requirements.txt
```

## Usage

### Basic Usage (Export pages 1-2)

```bash
python morpho_borrow_pages_to_csv.py
```

This creates `morpho_borrow_pages.csv` with markets from the first two pages.

### Custom Page Range

```bash
# Export only page 1
python morpho_borrow_pages_to_csv.py --start 1 --end 1

# Export pages 3-5
python morpho_borrow_pages_to_csv.py --start 3 --end 5

# Export pages 1-2 with custom output file
python morpho_borrow_pages_to_csv.py --start 1 --end 2 --out markets_p1_p2.csv
```

### Custom Page Size

If the web UI shows a different number of rows per page:

```bash
# If UI shows 12 rows per page
python morpho_borrow_pages_to_csv.py --start 1 --end 2 --page-size 12

# If UI shows 8 rows per page
python morpho_borrow_pages_to_csv.py --start 1 --end 2 --page-size 8
```

### Debug Mode

For troubleshooting, enable debug mode to see full error details:

```bash
python morpho_borrow_pages_to_csv.py --debug
```

## Command Line Arguments

| Argument | Type | Default | Description |
|----------|------|---------|-------------|
| `--start` | int | 1 | Start page (1-indexed) |
| `--end` | int | 2 | End page inclusive |
| `--page-size` | int | 10 | Rows per page |
| `--out` | str | `morpho_borrow_pages.csv` | Output CSV file path |
| `--debug` | flag | False | Enable debug mode with full error details |

## CSV Output Format

The exported CSV contains the following columns in exact order:

| Column | Description | Example |
|--------|-------------|---------|
| `timestampIso` | Export timestamp (UTC, ISO-8601) | `2024-01-15T10:30:00.123456+00:00` |
| `pageRange` | Page range and size | `1-2 (size=10)` |
| `rankGlobal` | Global rank in sorted list | `1`, `2`, `3`... |
| `rankOnPage` | Rank within the page | `1`, `2`, `3`... `10` |
| `uniqueKey` | Unique market identifier | `0x1234...abcd` |
| `chainId` | Blockchain ID | `1` (Ethereum) |
| `collateralSymbol` | Collateral asset symbol | `WETH`, `USDC` |
| `collateralAddress` | Collateral asset contract address | `0x1234...abcd` |
| `loanSymbol` | Loan asset symbol | `USDC`, `DAI` |
| `loanAddress` | Loan asset contract address | `0x5678...efgh` |
| `lltv` | Liquidation Loan-to-Value ratio | `0.8` |
| `supplyApy` | Supply APY (decimal) | `0.1156` (11.56%) |
| `borrowApy` | Borrow APY (decimal) | `0.0850` (8.50%) |
| `utilization` | Market utilization (0-1) | `0.75` (75%) |
| `totalMarketSizeUsd` | Total market size in USD | `15000000.50` |
| `totalLiquidityAssets` | Total liquidity in asset units | `5000000.25` |
| `borrowAssetsUsd` | Borrowed assets in USD | `11250000.38` |
| `tvlUsd` | Total Value Locked in USD | `15000000.50` |
| `appUrl` | Direct link to market in Morpho app | `https://app.morpho.org/ethereum/market/...` |

## Data Source

The script fetches data from Morpho's GraphQL API with the following query:

```graphql
query FetchMarkets($first: Int!, $skip: Int!) {
  markets(
    first: $first
    skip: $skip
    orderBy: SupplyAssetsUsd
    orderDirection: Desc
    where: { chainId_in: [1] }
  ) {
    items {
      uniqueKey
      chainId
      lltv
      loanAsset { symbol address decimals }
      collateralAsset { symbol address decimals }
      state {
        supplyAssetsUsd
        borrowAssetsUsd
        liquidityAssets
        supplyApy
        borrowApy
        utilization
        totalAssetsUsd
      }
    }
    pageInfo { hasNextPage endCursor }
  }
}
```

## How It Works

1. **Fetch Markets**: Retrieves markets from the GraphQL API in batches of 200
2. **Sorting**: Relies on API ordering (SupplyAssetsUsd descending) - no local re-sorting
3. **Pagination**: Calculates required market count and fetches accordingly
4. **Page Slicing**: Extracts markets for the specified page range
5. **CSV Export**: Formats data and writes to CSV with proper encoding

## Troubleshooting

### Common Issues

#### Network Errors
```
Error: Network error: HTTPSConnectionPool...
```
**Solution**: Check your internet connection and try again. The script has a 30-second timeout.

#### No Markets Found
```
Error: No markets found
```
**Solution**: This usually indicates an API change. Check if Morpho's API endpoint is still accessible.

#### Permission Denied
```
Error: Failed to write CSV file: [Errno 13] Permission denied
```
**Solution**: Check file permissions or specify a different output path with `--out`.

#### Invalid Page Range
```
Error: End page must be >= start page
```
**Solution**: Ensure `--end` is greater than or equal to `--start`.

### Debug Mode

Enable debug mode to see full error details:

```bash
python morpho_borrow_pages_to_csv.py --debug
```

This will show the full Python traceback for debugging purposes.

### API Rate Limits

The script is designed to be respectful of API limits:
- Uses reasonable batch sizes (200 markets per request)
- Includes proper User-Agent headers
- Implements timeouts to prevent hanging requests

## Examples

### Export First Two Pages (Default)
```bash
python morpho_borrow_pages_to_csv.py
# Creates: morpho_borrow_pages.csv
# Contains: 20 markets (10 per page × 2 pages)
```

### Export Single Page
```bash
python morpho_borrow_pages_to_csv.py --start 1 --end 1
# Creates: morpho_borrow_pages.csv
# Contains: 10 markets (page 1 only)
```

### Custom Output File
```bash
python morpho_borrow_pages_to_csv.py --out my_markets.csv
# Creates: my_markets.csv
```

### Different Page Size
```bash
python morpho_borrow_pages_to_csv.py --page-size 12
# Creates: morpho_borrow_pages.csv
# Contains: 24 markets (12 per page × 2 pages)
```

## Data Accuracy

The exported data exactly matches what you see in the Morpho web interface because:
- Uses the same GraphQL API that powers the UI
- Maintains the same sorting order (Total Market Size descending)
- No data transformation beyond formatting for CSV
- Real-time data from Morpho's API

## Future Enhancements

- Support for additional chains (Base, Arbitrum)
- Historical data export
- Real-time monitoring mode
- Excel (.xlsx) output format
- Custom field selection

## Support

For issues related to:
- **Script functionality**: Check this README and use `--debug` mode
- **Morpho API**: Visit [Morpho documentation](https://docs.morpho.org/)
- **Data accuracy**: Verify against [app.morpho.org](https://app.morpho.org/)

## Elastic Beanstalk (AWS)

The Flask dashboard (`app.py`) can run on **AWS Elastic Beanstalk** using the included **`Procfile`** and **`.platform/nginx/`** overrides. The **`Procfile`** binds Gunicorn to **port 8000** on purpose: the EB Python image’s nginx proxies to `127.0.0.1:8000`, and the Procfile command is often executed **without a shell**, so using `$PORT` there can fail silently (502 / connection refused).

### One-time setup (local machine)

1. Install the [EB CLI](https://docs.aws.amazon.com/elasticbeanstalk/latest/dg/eb-cli3-install.html).
2. Your IAM user needs Elastic Beanstalk permissions for both **read/list** APIs (for example `elasticbeanstalk:ListPlatformBranches`) and **create/deploy** APIs. The AWS managed policy **`AWSElasticBeanstalkFullAccess`** avoids chasing missing actions one by one. If you still see `NotAuthorizedError` after attaching policies, check **IAM → Users → your user → Permissions boundary** (must allow the same actions) and any **Organization SCP** that might deny `elasticbeanstalk:*`.
3. Confirm the account allows listing platforms (must succeed before `eb init` can finish interactively):

   ```bash
   aws elasticbeanstalk list-platform-branches --region eu-north-1 --max-records 3
   ```

4. From this repo root, either finish init **non-interactively** (uses `.elasticbeanstalk/config.yml` defaults):

   ```bash
   eb init morpho_parser -r eu-north-1 -p "Python 3.12 running on 64bit Amazon Linux 2023"
   ```

   Or run `eb init` interactively and choose region **18** (`eu-north-1`) and the same Python / Amazon Linux **2023** platform.

   Minimal inline policy fragment if you cannot use managed policies (list APIs use `Resource: "*"`):

   ```json
   {
     "Effect": "Allow",
     "Action": "elasticbeanstalk:ListPlatformBranches",
     "Resource": "*"
   }
   ```

5. Create the environment (first deploy):

   ```bash
   eb create morpho-parser-env --instance-type t3.small --single
   ```

   Use a larger instance or load-balanced tier if you expect more traffic.

### Configuration

- **Environment properties** (EB console → Configuration → Software → Environment properties), set as needed:
  - `ETH_RPC_URL` — Spark / on-chain portfolio (if you use those features).
  - `MORPHO_PORTFOLIO_ADDRESS` — optional default wallet for `/portfolio`.
- **`usdc_markets.csv`**: the home page loads this file. Either include it in the bundle when you run `eb deploy` from a tree that contains the file, or hit `/update-data` after deploy (if your EB role allows running the update script), or refresh data in CI and redeploy.

### Deploy updates

```bash
eb deploy
```

### Useful commands

```bash
eb status
eb logs
eb open
```

## License

This tool is provided as-is for educational and data analysis purposes.
