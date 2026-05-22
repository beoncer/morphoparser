#!/usr/bin/env python3
"""
sync_vault_map_to_s3.py — Mirror vault-map JSON to S3.

Run from inside the Tesseract network (a host that can reach vault-map.tesseract.internal).
The EB-deployed dashboard reads from S3 instead of calling vault-map directly, so this script
is what keeps the deployed share prices fresh. Schedule via cron every 5–15 minutes.

Setup:
  pip install boto3 requests
  aws configure                     # or set AWS_ACCESS_KEY_ID / AWS_SECRET_ACCESS_KEY
  # On EB: set VAULT_MAP_URL=https://<bucket>.s3.<region>.amazonaws.com/<prefix>

Usage:
  python sync_vault_map_to_s3.py --bucket my-bucket --prefix vault-map
  python sync_vault_map_to_s3.py --bucket my-bucket 0x5C51… 0xc825…   # explicit addresses
"""
from __future__ import annotations

import argparse
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from typing import List, Tuple

import requests

VAULT_MAP_BASE = (
    os.environ.get("VAULT_MAP_URL_INTERNAL")
    or "http://vault-map.tesseract.internal:8765"
).rstrip("/")
DEFAULT_DAYS = 30


def fetch_one(addr: str, days: int = DEFAULT_DAYS, attempts: int = 4) -> bytes:
    last_exc: Exception = RuntimeError("no attempt made")
    for i in range(attempts):
        try:
            r = requests.get(
                f"{VAULT_MAP_BASE}/vaults/{addr.lower()}",
                params={"days": days},
                timeout=10,
            )
            r.raise_for_status()
            return r.content
        except requests.RequestException as e:
            last_exc = e
            if i < attempts - 1:
                time.sleep(0.5 * (i + 1))
    raise last_exc


def upload_one(s3, bucket: str, prefix: str, addr: str, body: bytes) -> str:
    key = f"{prefix.rstrip('/')}/vaults/{addr.lower()}"
    s3.put_object(
        Bucket=bucket,
        Key=key,
        Body=body,
        ContentType="application/json",
        CacheControl="public, max-age=60",
    )
    return key


def sync_one(s3, bucket: str, prefix: str, addr: str, days: int) -> Tuple[str, bool, str]:
    try:
        body = fetch_one(addr, days)
        key = upload_one(s3, bucket, prefix, addr, body)
        return addr, True, f"s3://{bucket}/{key} ({len(body)} bytes)"
    except Exception as e:
        return addr, False, str(e)


def collect_addresses() -> List[str]:
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    from vault_positions import VAULT_ALLOCATIONS

    seen = set()
    out: List[str] = []
    for a in VAULT_ALLOCATIONS:
        v = a["vault"].lower()
        if v not in seen:
            seen.add(v)
            out.append(v)
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--bucket", required=True, help="S3 bucket name")
    ap.add_argument("--prefix", default="vault-map", help="Key prefix (default: vault-map)")
    ap.add_argument("--days", type=int, default=DEFAULT_DAYS)
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument(
        "addresses",
        nargs="*",
        help="Vault addresses. Falls back to VAULT_ALLOCATIONS when omitted.",
    )
    args = ap.parse_args()

    addrs = args.addresses or collect_addresses()
    if not addrs:
        print("no addresses to sync", file=sys.stderr)
        return 1

    try:
        import boto3
    except ImportError:
        print("boto3 is required: pip install boto3", file=sys.stderr)
        return 1
    s3 = boto3.client("s3")
    started = time.time()
    failures = 0
    with ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
        futs = [pool.submit(sync_one, s3, args.bucket, args.prefix, a, args.days) for a in addrs]
        for f in futs:
            addr, ok, msg = f.result()
            tag = "ok " if ok else "ERR"
            print(f"[{tag}] {addr}  {msg}")
            if not ok:
                failures += 1
    elapsed = time.time() - started
    print(f"\n{len(addrs) - failures}/{len(addrs)} synced in {elapsed:.2f}s")
    return 0 if failures == 0 else 2


if __name__ == "__main__":
    sys.exit(main())
