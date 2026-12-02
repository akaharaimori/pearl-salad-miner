#!/usr/bin/env python3
"""
SaladCloud Fleet Manager for Pearl (PRL) Lowest-Priority Mining.

Commands:
  check-profit      Live Pearl profitability vs SaladCloud Lowest costs & break-even TH/s
  list-gpu-classes  Query live GPU class UUIDs & prices from your SaladCloud org
  quotas            Show your SaladCloud organization replica quota
  deploy            Create Lowest-priority container groups for selected GPUs
  status            List all pearl-* container groups and running/allocating counts
  scale             Change replicas on a GPU container group
  start-all         Start all pearl-* container groups
  stop-all          Stop all pearl-* container groups immediately
  delete-all        Delete all pearl-* container groups (requires --yes)
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import (  # noqa: E402
    ROOT_DIR,
    SaladClient,
    fetch_live_pearl_metrics,
    http_json,
    load_env,
    load_gpu_profiles,
    match_gpu_class_id,
)

GROUP_PREFIX = "pearl-"


def cmd_check_profit(args: argparse.Namespace) -> None:
    load_env()
    m = fetch_live_pearl_metrics()
    profiles = load_gpu_profiles()
    net_factor = float(os.getenv("NET_PAYOUT_FACTOR", "0.98"))
    margin = float(args.margin or os.getenv("MIN_PROFIT_MARGIN", "1.10"))
    eff = float(args.efficiency or os.getenv("EXPECTED_EFFICIENCY", "0.88"))

    rev_th_hr_net = m["rev_per_th_hr_gross"] * net_factor
    print(
        f"Live Pearl (PRL) [{m['source']}]: Price=${m['prl_price_usd'] or 0:.3f} | "
        f"NetHash={m['nethash_ehs'] or 0:.2f} EH/s | "
        f"Gross=${m['rev_per_th_day_gross']:.4f}/TH/day | "
        f"Net(x{net_factor:.2f})=${rev_th_hr_net:.5f}/TH/hr"
    )
    print(f"Screening Margin: {margin:.2f}x | Assumed Home-PC Efficiency: {eff*100:.0f}%\n")
    print(
        f"{'Key':14s} | {'GPU':17s} | {'Lowest':>7s} | {'Std/Krig TH':>11s} | "
        f"{'Net(Std)':>8s} | {'Net(Krig)':>9s} | {'Cut TH/s':>8s} | {'@Eff Profit':>11s} | Verdict"
    )
    print("-" * 114)
    for key, p in sorted(profiles.items(), key=lambda kv: (kv[1]["priority_rank"], kv[0])):
        cost = p["lowest_cost_hr"]
        rev_std = p["std_ths"] * rev_th_hr_net
        rev_krig = p["krig_ths"] * rev_th_hr_net
        cut_ths = (cost * margin) / rev_th_hr_net
        eff_profit = (rev_std * eff) - cost
        roi_std = ((rev_std - cost) / cost) * 100.0
        verdict = "GO" if eff_profit > 0.005 else ("BORDER" if eff_profit > 0 else "STOP")
        print(
            f"{key:14s} | {p['display_name']:17s} | ${cost:6.3f} | "
            f"{p['std_ths']:5.1f}/{p['krig_ths']:5.1f} | "
            f"${rev_std:7.3f} | ${rev_krig:8.3f} | {cut_ths:8.1f} | "
            f"${eff_profit:+10.3f} | {verdict:6s} ({roi_std:+.0f}%)"
        )


def cmd_list_gpu_classes(_args: argparse.Namespace) -> None:
    client = SaladClient()
    profiles = load_gpu_profiles()
    classes = client.list_gpu_classes()
    print(f"Found {len(classes)} GPU classes in org '{client.org}':\n")
    for gc in classes:
        prices = {p.get("priority"): p.get("price") for p in (gc.get("prices") or []) if isinstance(p, dict)}
        batch_p = prices.get("batch") or prices.get("lowest") or "n/a"
        print(
            f"  {gc.get('name', ''):28s} | id={gc.get('id')} | "
            f"batch={batch_p} low={prices.get('low', 'n/a')} high={prices.get('high', 'n/a')}"
        )

    print("\nAuto-matched profiles (config/gpu_profiles.json):")
    for key, p in profiles.items():
        m = match_gpu_class_id(p, classes)
        if m:
            print(f"  {key:14s} -> {m.get('name')} ({m.get('id')})")
        else:
            print(f"  {key:14s} -> NOT FOUND")


def cmd_quotas(_args: argparse.Namespace) -> None:
    client = SaladClient()
    q = client.get_quotas()
    print(json.dumps(q, indent=2))


def cmd_avail(_args: argparse.Namespace) -> None:
    load_env()
    client = SaladClient()
    profiles = load_gpu_profiles()
    classes = client.list_gpu_classes()
    m = fetch_live_pearl_metrics()
    net_factor = float(os.getenv("NET_PAYOUT_FACTOR", "0.98"))
    rev_th_hr = m["rev_per_th_hr_gross"] * net_factor

    print(f"Live Pearl: Price=${m['prl_price_usd'] or 0:.3f} | Net=${rev_th_hr:.5f}/TH/hr\n")
    print(
        f"{'Key':14s} | {'GPU':17s} | {'Batch$':>6s} | {'KrigRev':>7s} | {'ROI':>5s} | "
        f"{'BatchAv':>7s} | {'LowAv':>5s} | {'HighAv':>6s}"
    )
    print("-" * 86)
    tot_b = 0
    for key, p in sorted(profiles.items(), key=lambda kv: (kv[1]["priority_rank"], kv[0])):
        gc = match_gpu_class_id(p, classes)
        if not gc:
            continue
        pr = {x.get("priority"): float(x.get("price")) for x in (gc.get("prices") or []) if x.get("price") is not None}
        bp = pr.get("batch") or p["lowest_cost_hr"]
        av = http_json(
            client._org_url("/availability/sce-gpu-availability"),
            method="POST",
            payload={"gpu_classes": [gc["id"]], "cpu": 1, "memory": 2048},
            headers=client._headers(),
        )
        ba = int(av.get("available_gpu_batch", 0))
        la = int(av.get("available_gpu_low", 0))
        ha = int(av.get("available_gpu_high", 0))
        rev = p["krig_ths"] * rev_th_hr
        roi = ((rev - bp) / bp) * 100.0
        tot_b += ba
        print(f"{key:14s} | {p['display_name']:17s} | ${bp:5.3f} | ${rev:6.3f} | {roi:+4.0f}% | {ba:7d} | {la:5d} | {ha:6d}")
    print("-" * 86)
    print(f"Total immediate Batch(Lowest) available across configured profiles: {tot_b}")


def cmd_deploy(args: argparse.Namespace) -> None:
    load_env()
    profiles = load_gpu_profiles()
    metrics = fetch_live_pearl_metrics()
    net_factor = float(os.getenv("NET_PAYOUT_FACTOR", "0.98"))
    margin = float(os.getenv("MIN_PROFIT_MARGIN", "1.10"))
    rev_th_hr_net = metrics["rev_per_th_hr_gross"] * net_factor

    image = os.getenv("MINER_IMAGE", "").strip()
    wallet = os.getenv("POOL_WALLET", "").strip()
    pool_url = os.getenv("POOL_URL", "stratum+ssl://prl.kryptex.network:8048").strip()
    backup_url = os.getenv("POOL_BACKUP_URL", "").strip()

    if not args.dry_run:
        if not image or "yourdockerhub" in image:
            raise RuntimeError("Set MINER_IMAGE in .env to your pushed Docker image before deploying.")
        if not wallet or "REPLACE_WITH" in wallet:
            raise RuntimeError("Set POOL_WALLET in .env before deploying.")

    gpu_keys = [g.strip().lower() for g in args.gpus.split(",") if g.strip()]
    for gk in gpu_keys:
        if gk not in profiles:
            raise RuntimeError(f"Unknown GPU key '{gk}'. Valid keys: {', '.join(profiles.keys())}")

    gpu_classes = []
    client = None
    if not args.dry_run:
        client = SaladClient()
        gpu_classes = client.list_gpu_classes()

    for gk in gpu_keys:
        p = profiles[gk]
        suffix = f"{args.tag}-{gk}" if args.tag else gk
        group_name = f"{GROUP_PREFIX}{suffix}"
        replicas = args.replicas if args.replicas is not None else p["default_replicas"]
        cost = p["lowest_cost_hr"]
        fallback_min_ths = round((cost * margin) / rev_th_hr_net, 1)

        gpu_class_id = "<AUTO_RESOLVED_UUID_ON_LIVE_RUN>"
        if not args.dry_run:
            matched = match_gpu_class_id(p, gpu_classes)
            if not matched:
                print(f"[SKIP] {gk}: No matching GPU class found in SaladCloud org.")
                continue
            gpu_class_id = matched["id"]
            # Use live batch (Lowest) price from Salad API if returned
            for pr in matched.get("prices") or []:
                if isinstance(pr, dict) and pr.get("priority") in ("batch", "lowest") and pr.get("price"):
                    try:
                        cost = float(pr["price"])
                        fallback_min_ths = round((cost * margin) / rev_th_hr_net, 1)
                    except ValueError:
                        pass

        env_vars = {
            "POOL_URL": pool_url,
            "POOL_BACKUP_URL": backup_url,
            "POOL_WALLET": wallet,
            "GPU_PROFILE_NAME": gk,
            "HOURLY_COST_USD": f"{cost:.4f}",
            "MIN_PROFIT_MARGIN": f"{margin:.2f}",
            "NET_PAYOUT_FACTOR": f"{net_factor:.2f}",
            "FALLBACK_MIN_THS": f"{fallback_min_ths:.1f}",
            "WARMUP_SECONDS": os.getenv("WARMUP_SECONDS", "75"),
            "MONITOR_INTERVAL_SECONDS": os.getenv("MONITOR_INTERVAL_SECONDS", "60"),
            "FAIL_STREAK_LIMIT": os.getenv("FAIL_STREAK_LIMIT", "3"),
            "REJECT_LAPTOP": "1",
        }

        payload = {
            "name": group_name,
            "display_name": f"Pearl Lowest - {p['display_name']}",
            "container": {
                "image": image or "ghcr.io/akaharaimori/pearl-salad-miner:latest",
                "resources": {
                    "cpu": p["recommended_cpu"],
                    "memory": p["recommended_memory_mb"],
                    "gpu_classes": [gpu_class_id],
                    "storage_amount": p["storage_bytes"],
                },
                "priority": "batch",
                "environment_variables": env_vars,
            },
            "autostart_policy": not args.no_autostart,
            "restart_policy": "always",
            "replicas": replicas,
        }

        if args.dry_run:
            print(f"\n=== [DRY-RUN] {group_name} ({p['display_name']} x{replicas}, cost=${cost:.3f}/hr, cut>={fallback_min_ths} TH/s) ===")
            print(json.dumps(payload, indent=2))
        else:
            assert client is not None
            print(f"[DEPLOY] Creating {group_name} ({p['display_name']} x{replicas}, lowest=${cost:.3f}/hr, cut>={fallback_min_ths} TH/s)...")
            res = client.create_container_group(payload)
            print(f"  -> Created! status={res.get('current_state', {}).get('status')} id={res.get('id')}")


def cmd_status(_args: argparse.Namespace) -> None:
    client = SaladClient()
    profiles = load_gpu_profiles()
    groups = [g for g in client.list_container_groups() if (g.get("name") or "").startswith(GROUP_PREFIX)]
    if not groups:
        print("No pearl-* container groups found.")
        return

    total_running = 0
    total_cost_hr = 0.0
    print(f"{'Group':22s} | {'Status':10s} | {'Replicas':>8s} | {'Run':>4s} | {'Alloc':>5s} | {'Est $/hr':>8s}")
    print("-" * 72)
    for g in sorted(groups, key=lambda x: x.get("name", "")):
        name = g.get("name", "")
        st = g.get("current_state") or {}
        status = st.get("status", "unknown")
        summary = st.get("instance_status_counts") or {}
        running = int(summary.get("running_count", 0))
        alloc = int(summary.get("allocating_count", 0)) + int(summary.get("creating_count", 0))
        reps = int(g.get("replicas", 0))
        gk = name.split("-")[-1]
        unit_cost = profiles.get(gk, {}).get("lowest_cost_hr", 0.0)
        est_cost = running * unit_cost
        total_running += running
        total_cost_hr += est_cost
        print(f"{name:22s} | {status:10s} | {reps:8d} | {running:4d} | {alloc:5d} | ${est_cost:7.3f}")
    print("-" * 72)
    print(f"TOTAL RUNNING: {total_running} GPUs | Est. Burn Rate: ${total_cost_hr:.3f}/hr (${total_cost_hr*24:.2f}/day)")


def cmd_scale(args: argparse.Namespace) -> None:
    client = SaladClient()
    name = args.gpu if args.gpu.startswith(GROUP_PREFIX) else f"{GROUP_PREFIX}{args.gpu}"
    res = client.update_container_group(name, {"replicas": args.replicas})
    print(f"Scaled {name} -> replicas={res.get('replicas', args.replicas)}")


def update_env_keys(updates: dict[str, str]) -> None:
    env_path = ROOT_DIR / ".env"
    if not env_path.exists():
        return
    lines = env_path.read_text(encoding="utf-8").splitlines()
    seen = set()
    new_lines = []
    for ln in lines:
        s = ln.strip()
        if s and not s.startswith("#") and "=" in ln:
            k = ln.split("=", 1)[0].strip()
            if k in updates:
                new_lines.append(f"{k}={updates[k]}")
                seen.add(k)
                continue
        new_lines.append(ln)
    for k, v in updates.items():
        if k not in seen:
            new_lines.append(f"{k}={v}")
    env_path.write_text("\n".join(new_lines) + "\n", encoding="utf-8")


def cmd_set_wallet(args: argparse.Namespace) -> None:
    """Update POOL_WALLET (and optional POOL_URL) in .env and PATCH all live groups in-place."""
    updates = {"POOL_WALLET": args.wallet.strip()}
    if args.pool_url:
        updates["POOL_URL"] = args.pool_url.strip()
    update_env_keys(updates)
    client = SaladClient()
    groups = [g for g in client.list_container_groups() if (g.get("name") or "").startswith(GROUP_PREFIX)]
    patched = 0
    for g in groups:
        name = g["name"]
        cur_env = dict((g.get("container") or {}).get("environment_variables") or {})
        cur_env.update(updates)
        client.update_container_group(name, {"container": {"environment_variables": cur_env}})
        print(f"[PATCHED] {name} -> POOL_WALLET={updates['POOL_WALLET']}")
        patched += 1
    print(f"Updated .env and patched {patched} group(s) in-place (zero rebuild).")


def cmd_start_stop(action: str) -> None:
    client = SaladClient()
    groups = [g for g in client.list_container_groups() if (g.get("name") or "").startswith(GROUP_PREFIX)]
    if not groups:
        print("No pearl-* container groups found.")
        return
    for g in groups:
        name = g["name"]
        if action == "start":
            st = (g.get("current_state") or {}).get("status", "")
            if st != "stopped":
                print(f"[SKIP START] {name} (status={st})")
                continue
            client.start_container_group(name)
            print(f"[STARTED] {name}")
        elif action == "stop":
            st = (g.get("current_state") or {}).get("status", "")
            if st in ("stopped", "pending"):
                print(f"[SKIP STOP] {name} (status={st})")
                continue
            client.stop_container_group(name)
            print(f"[STOPPED] {name}")
        elif action == "delete":
            client.delete_container_group(name)
            print(f"[DELETED] {name}")


def main() -> None:
    parser = argparse.ArgumentParser(description="SaladCloud Pearl (PRL) Fleet CLI")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_cp = sub.add_parser("check-profit", help="Show live Pearl profitability vs Salad Lowest costs")
    p_cp.add_argument("--margin", type=float, default=None, help="Override MIN_PROFIT_MARGIN (e.g. 1.10)")
    p_cp.add_argument("--efficiency", type=float, default=None, help="Override EXPECTED_EFFICIENCY (e.g. 0.88)")

    sub.add_parser("list-gpu-classes", help="List live GPU class UUIDs from SaladCloud API")
    sub.add_parser("quotas", help="Show SaladCloud organization replica quotas")
    sub.add_parser("avail", help="Show live Batch(Lowest)/Low/High GPU availability & ROI")

    p_dep = sub.add_parser("deploy", help="Deploy Lowest-priority Pearl container groups")
    p_dep.add_argument(
        "--gpus",
        default="rtx4070ti,rtx4070,rtx3080,rtx4090",
        help="Comma-separated GPU keys from config/gpu_profiles.json",
    )
    p_dep.add_argument("--replicas", type=int, default=None, help="Replicas per GPU group (default: profile value)")
    p_dep.add_argument("--tag", default="", help="Optional tag prefix (e.g. v2 -> pearl-v2-rtx4090)")
    p_dep.add_argument("--no-autostart", action="store_true", help="Create stopped instead of auto-starting")
    p_dep.add_argument("--dry-run", action="store_true", help="Print payloads without calling SaladCloud API")

    sub.add_parser("status", help="Show running/allocating counts and burn rate")

    p_sc = sub.add_parser("scale", help="Scale replicas for one GPU group")
    p_sc.add_argument("--gpu", required=True, help="GPU key (e.g. rtx4070ti) or full group name")
    p_sc.add_argument("--replicas", type=int, required=True, help="New replica count (0-500)")

    p_sw = sub.add_parser("set-wallet", help="Switch POOL_WALLET (e.g. prl1p... or krx...) in-place without rebuild")
    p_sw.add_argument("--wallet", required=True, help="New POOL_WALLET (prl1p... or krxXXXXXX or email)")
    p_sw.add_argument("--pool-url", default="", help="Optional new POOL_URL")

    sub.add_parser("start-all", help="Start all pearl-* container groups")
    sub.add_parser("stop-all", help="Stop all pearl-* container groups")

    p_del = sub.add_parser("delete-all", help="Delete all pearl-* container groups")
    p_del.add_argument("--yes", action="store_true", required=True, help="Confirm deletion")

    args = parser.parse_args()
    if args.cmd == "check-profit":
        cmd_check_profit(args)
    elif args.cmd == "list-gpu-classes":
        cmd_list_gpu_classes(args)
    elif args.cmd == "quotas":
        cmd_quotas(args)
    elif args.cmd == "avail":
        cmd_avail(args)
    elif args.cmd == "deploy":
        cmd_deploy(args)
    elif args.cmd == "status":
        cmd_status(args)
    elif args.cmd == "scale":
        cmd_scale(args)
    elif args.cmd == "set-wallet":
        cmd_set_wallet(args)
    elif args.cmd == "start-all":
        cmd_start_stop("start")
    elif args.cmd == "stop-all":
        cmd_start_stop("stop")
    elif args.cmd == "delete-all":
        cmd_start_stop("delete")


if __name__ == "__main__":
    main()
