#!/usr/bin/env python3
"""
Non-Custodial Pearl (PRL) -> USDC / ETH / BTC Swap Helper via NEAR Intents 1Click API.

Security:
  - Never asks for, reads, or handles private keys or seed phrases.
  - Requests a 1-time PRL deposit address from 1Click API, then you send PRL from
    your local Oyster wallet / oystercli to that deposit address.
  - Automatically logs completed swaps to logs/tax_swaps.jsonl for Japanese tax records.

Examples:
  # 1. Dry-run quote: 100 PRL -> Base USDC
  python tools/pearl_swap_1click.py quote --amount 100 --to usdc-base --recipient 0xYOUR_EVM_ADDR --refund prl1pYOUR_PRL_ADDR

  # 2. Issue live 1-time PRL deposit address (send PRL from Oyster wallet to this address)
  python tools/pearl_swap_1click.py quote --amount 100 --to usdc-base --recipient 0xYOUR_EVM_ADDR --refund prl1pYOUR_PRL_ADDR --execute

  # 3. Check swap status until SUCCESS and save to logs/tax_swaps.jsonl
  python tools/pearl_swap_1click.py status --deposit-address prl1pDEPOSIT_ADDR --watch
"""

from __future__ import annotations

import argparse
import datetime
import json
import os
import sys
import time
import urllib.parse
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import append_jsonl, http_json, load_env  # noqa: E402

API_BASE = "https://1click.chaindefuser.com/v0"
PRL_ASSET_ID = "nep141:prl.omft.near"
PRL_DECIMALS = 8

DEST_ASSETS = {
    "usdc-base": ("nep141:base-0x833589fcd6edb6e08f4c7c32d4f71b54bda02913.omft.near", 6, "USDC (Base)"),
    "usdc-arb":  ("nep141:arb-0xaf88d065e77c8cc2239327c5edb3a432268e5831.omft.near", 6, "USDC (Arbitrum)"),
    "usdc-eth":  ("nep141:eth-0xa0b86991c6218b36c1d19d4a2e9eb0ce3606eb48.omft.near", 6, "USDC (Ethereum)"),
    "usdc-sol":  ("nep141:sol-5ce3bf3a31af18be40ba30f721101b4341690186.omft.near", 6, "USDC (Solana)"),
    "eth-base":  ("nep141:base.omft.near", 18, "ETH (Base)"),
    "eth-arb":   ("nep141:arb.omft.near", 18, "ETH (Arbitrum)"),
    "eth":       ("nep141:eth.omft.near", 18, "ETH (Ethereum)"),
    "btc":       ("nep141:btc.omft.near", 8, "BTC (Bitcoin)"),
}


def api_headers() -> dict[str, str]:
    load_env()
    h: dict[str, str] = {}
    key = os.getenv("NEAR_1CLICK_API_KEY", "").strip()
    if key:
        h["Authorization"] = f"Bearer {key}"
    return h


def cmd_quote(args: argparse.Namespace) -> None:
    if args.to not in DEST_ASSETS:
        raise RuntimeError(f"Unsupported --to '{args.to}'. Choices: {', '.join(DEST_ASSETS.keys())}")
    dest_id, dest_dec, dest_label = DEST_ASSETS[args.to]

    amount_base = int(Decimal(str(args.amount)) * (Decimal(10) ** PRL_DECIMALS))
    if amount_base <= 0:
        raise RuntimeError("--amount must be > 0")

    deadline = (
        datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(minutes=args.deadline_min)
    ).strftime("%Y-%m-%dT%H:%M:%SZ")

    payload = {
        "dry": not args.execute,
        "swapType": "EXACT_INPUT",
        "slippageTolerance": args.slippage_bps,
        "originAsset": PRL_ASSET_ID,
        "depositType": "ORIGIN_CHAIN",
        "destinationAsset": dest_id,
        "amount": str(amount_base),
        "refundTo": args.refund,
        "refundType": "ORIGIN_CHAIN",
        "recipient": args.recipient,
        "recipientType": "DESTINATION_CHAIN",
        "deadline": deadline,
    }

    res = http_json(f"{API_BASE}/quote", method="POST", payload=payload, headers=api_headers(), timeout=20)
    q = res.get("quote", res)

    amt_in = Decimal(q.get("amountIn", amount_base)) / (Decimal(10) ** PRL_DECIMALS)
    amt_out = Decimal(q.get("amountOut", "0")) / (Decimal(10) ** dest_dec)
    min_out = Decimal(q.get("minAmountOut", "0")) / (Decimal(10) ** dest_dec)
    in_usd = q.get("amountInUsd", "?")
    out_usd = q.get("amountOutUsd", "?")

    mode_str = "LIVE DEPOSIT ISSUED" if args.execute else "DRY-RUN QUOTE"
    print(f"=== NEAR Intents 1Click [{mode_str}] ===")
    print(f"  Sell         : {amt_in:.4f} PRL (${in_usd})")
    print(f"  Receive      : {amt_out:.6f} {dest_label} (${out_usd})")
    print(f"  Min Receive  : {min_out:.6f} {dest_label} (slippage={args.slippage_bps} bps)")
    print(f"  Time Est.    : {q.get('timeEstimate', '?')}s | Deadline: {q.get('deadline', deadline)}")

    if in_usd not in ("?", None) and out_usd not in ("?", None):
        try:
            eff_cost = (1.0 - float(out_usd) / float(in_usd)) * 100.0
            print(f"  Total Spread : {eff_cost:.3f}% (incl. solver spread + protocol fee)")
        except Exception:
            pass

    if args.execute:
        dep = q.get("depositAddress")
        print(f"\n  >>> DEPOSIT ADDRESS (PRL): {dep}")
        print(f"  >>> Send EXACTLY {amt_in} PRL from your Oyster wallet to the address above before {q.get('deadline', deadline)}.")
        print(f"  >>> Track status: python tools/pearl_swap_1click.py status --deposit-address {dep} --watch")
        append_jsonl(
            "tax_swaps.jsonl",
            {
                "event": "quote_issued",
                "deposit_address": dep,
                "prl_amount": str(amt_in),
                "amount_in_usd": in_usd,
                "dest_asset": args.to,
                "expected_out": str(amt_out),
                "expected_out_usd": out_usd,
                "recipient": args.recipient,
                "deadline": q.get("deadline", deadline),
            },
        )


def cmd_status(args: argparse.Namespace) -> None:
    url = f"{API_BASE}/status?depositAddress={urllib.parse.quote(args.deposit_address)}"
    while True:
        res = http_json(url, method="GET", headers=api_headers(), timeout=20)
        status = res.get("status", "UNKNOWN")
        ts = time.strftime("%H:%M:%S")
        print(f"[{ts}] status={status}")
        if not args.watch or status in ("SUCCESS", "REFUNDED", "FAILED"):
            print(json.dumps(res, indent=2))
            if status in ("SUCCESS", "REFUNDED", "FAILED"):
                append_jsonl(
                    "tax_swaps.jsonl",
                    {
                        "event": "swap_finalized",
                        "deposit_address": args.deposit_address,
                        "status": status,
                        "details": res.get("swapDetails", res),
                    },
                )
            break
        time.sleep(10)


def main() -> None:
    parser = argparse.ArgumentParser(description="Pearl (PRL) Non-Custodial Swap via NEAR Intents 1Click API")
    sub = parser.add_subparsers(dest="cmd", required=True)

    pq = sub.add_parser("quote", help="Get dry-run quote or issue live 1-time PRL deposit address (--execute)")
    pq.add_argument("--amount", required=True, help="Amount of PRL to swap (e.g. 100)")
    pq.add_argument("--to", default="usdc-base", choices=list(DEST_ASSETS.keys()), help="Destination asset")
    pq.add_argument("--recipient", required=True, help="Your destination wallet address (0x... / bc1... / Sol...)")
    pq.add_argument("--refund", required=True, help="Your PRL Taproot refund address (prl1p...)")
    pq.add_argument("--slippage-bps", type=int, default=100, help="Slippage tolerance in bps (default 100 = 1%)")
    pq.add_argument("--deadline-min", type=int, default=30, help="Quote deadline in minutes (default 30)")
    pq.add_argument("--execute", action="store_true", help="Issue a live deposit address (omit for dry-run)")

    ps = sub.add_parser("status", help="Check status of an issued 1Click swap")
    ps.add_argument("--deposit-address", required=True, help="PRL deposit address returned by quote --execute")
    ps.add_argument("--watch", action="store_true", help="Poll every 10s until finalized")

    args = parser.parse_args()
    if args.cmd == "quote":
        cmd_quote(args)
    elif args.cmd == "status":
        cmd_status(args)


if __name__ == "__main__":
    main()
