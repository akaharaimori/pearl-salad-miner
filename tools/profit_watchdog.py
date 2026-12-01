#!/usr/bin/env python3
"""
Continuous Profitability Watchdog & Kill-Switch for SaladCloud Pearl (PRL) Fleet.

Every WATCHDOG_INTERVAL_SECONDS (default 300s):
  1. Fetch live Pearl (PRL) price & $/TH/hr revenue.
  2. For each existing pearl-<gpu> container group on SaladCloud:
       effective_ratio = (std_ths * EXPECTED_EFFICIENCY * rev_per_th_hr_net) / lowest_cost_hr
     - If running and effective_ratio < STOP_RATIO   -> STOP container group automatically
     - If stopped and effective_ratio >= RESUME_RATIO -> START container group automatically (unless --no-auto-resume)
  3. Append snapshot & actions to logs/watchdog.jsonl and optionally notify Discord/Slack webhook.
"""

from __future__ import annotations

import argparse
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import (  # noqa: E402
    SaladClient,
    append_jsonl,
    fetch_live_pearl_metrics,
    load_env,
    load_gpu_profiles,
    send_webhook,
)

GROUP_PREFIX = "pearl-"


def run_cycle(
    client: SaladClient | None,
    profiles: dict,
    dry_run: bool,
    auto_resume: bool,
) -> None:
    net_factor = float(os.getenv("NET_PAYOUT_FACTOR", "0.98"))
    eff = float(os.getenv("EXPECTED_EFFICIENCY", "0.88"))
    stop_ratio = float(os.getenv("STOP_RATIO", "1.00"))
    resume_ratio = float(os.getenv("RESUME_RATIO", "1.12"))

    m = fetch_live_pearl_metrics()
    rev_th_hr_net = m["rev_per_th_hr_gross"] * net_factor

    groups = []
    if client is not None:
        groups = [g for g in client.list_container_groups() if (g.get("name") or "").startswith(GROUP_PREFIX)]

    ts = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())
    print(
        f"\n[{ts}] PRL=${m['prl_price_usd'] or 0:.3f} | NetHash={m['nethash_ehs'] or 0:.2f} EH/s | "
        f"Net=${rev_th_hr_net:.5f}/TH/hr | groups={len(groups)}"
    )

    actions = []
    group_map = {g["name"]: g for g in groups}

    # If dry-run without API credentials, evaluate all configured profiles
    targets = list(group_map.keys()) if group_map else [f"{GROUP_PREFIX}{k}" for k in profiles.keys()]

    for name in sorted(targets):
        gk = name[len(GROUP_PREFIX):]
        p = profiles.get(gk)
        if not p:
            continue
        cost = p["lowest_cost_hr"]
        est_rev_hr = p["std_ths"] * eff * rev_th_hr_net
        ratio = est_rev_hr / cost
        g = group_map.get(name)
        status = (g.get("current_state") or {}).get("status", "simulated") if g else "simulated"
        running_cnt = int(((g.get("current_state") or {}).get("instance_status_counts") or {}).get("running_count", 0)) if g else 0

        decision = "KEEP"
        if ratio < stop_ratio and status in ("running", "deploying", "pending"):
            decision = "STOP"
            if not dry_run and client is not None:
                client.stop_container_group(name)
            msg = (
                f"[KILL-SWITCH STOP] {name} stopped: est_rev=${est_rev_hr:.3f}/hr < cost=${cost:.3f}/hr "
                f"(ratio={ratio:.2f}x < {stop_ratio:.2f}x, PRL=${m['prl_price_usd'] or 0:.3f})"
            )
            print("  " + msg)
            send_webhook(msg)
            actions.append({"group": name, "action": "STOP", "ratio": round(ratio, 3)})

        elif auto_resume and ratio >= resume_ratio and status == "stopped":
            decision = "START"
            if not dry_run and client is not None:
                client.start_container_group(name)
            msg = (
                f"[AUTO-RESUME] {name} started: est_rev=${est_rev_hr:.3f}/hr >= cost*resume "
                f"(ratio={ratio:.2f}x >= {resume_ratio:.2f}x, PRL=${m['prl_price_usd'] or 0:.3f})"
            )
            print("  " + msg)
            send_webhook(msg)
            actions.append({"group": name, "action": "START", "ratio": round(ratio, 3)})
        else:
            print(
                f"  {name:20s} | status={status:9s} run={running_cnt:3d} | "
                f"est_rev=${est_rev_hr:.3f}/hr vs cost=${cost:.3f}/hr | ratio={ratio:.2f}x | {decision}"
            )

    append_jsonl(
        "watchdog.jsonl",
        {
            "prl_price_usd": m["prl_price_usd"],
            "nethash_ehs": m["nethash_ehs"],
            "rev_per_th_day_gross": m["rev_per_th_day_gross"],
            "dry_run": dry_run,
            "actions": actions,
        },
    )


def main() -> None:
    load_env()
    parser = argparse.ArgumentParser(description="Pearl x SaladCloud Profit Kill-Switch Watchdog")
    parser.add_argument("--interval", type=int, default=int(os.getenv("WATCHDOG_INTERVAL_SECONDS", "300")))
    parser.add_argument("--once", action="store_true", help="Run a single check and exit")
    parser.add_argument("--dry-run", action="store_true", help="Evaluate without calling start/stop API")
    parser.add_argument("--no-auto-resume", action="store_true", help="Only auto-stop on loss; never auto-start")
    args = parser.parse_args()

    profiles = load_gpu_profiles()
    client = None
    try:
        client = SaladClient()
    except RuntimeError as e:
        if args.dry_run:
            print(f"[DRY-RUN] Salad API not configured ({e}); running market-only evaluation.")
        else:
            raise

    while True:
        try:
            run_cycle(client, profiles, dry_run=args.dry_run, auto_resume=not args.no_auto_resume)
        except Exception as e:
            print(f"[ERROR] Watchdog cycle failed: {e}", file=sys.stderr)
            send_webhook(f"[WATCHDOG ERROR] {e}")
        if args.once:
            break
        time.sleep(args.interval)


if __name__ == "__main__":
    main()
