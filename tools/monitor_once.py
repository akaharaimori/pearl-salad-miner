#!/usr/bin/env python3
"""One-shot status monitor: SaladCloud container groups/instances + 2Miners live workers/balance."""

import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import SaladClient, fetch_live_pearl_metrics, http_json, load_env, load_gpu_profiles  # noqa: E402


def main() -> None:
    load_env()
    c = SaladClient()
    profiles = load_gpu_profiles()
    wallet = os.getenv("POOL_WALLET", "").strip()
    m = fetch_live_pearl_metrics()
    net_factor = float(os.getenv("NET_PAYOUT_FACTOR", "0.98"))
    rev_th_hr = m["rev_per_th_hr_gross"] * net_factor

    ts = time.strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{ts}] PRL=${m['prl_price_usd'] or 0:.3f} | NetHash={m['nethash_ehs'] or 0:.2f} EH/s | Net=${rev_th_hr:.5f}/TH/hr\n")

    print("=== 1. SALADCLOUD CONTAINER GROUPS & INSTANCES ===")
    groups = [g for g in c.list_container_groups() if (g.get("name") or "").startswith("pearl-")]
    total_run = 0
    total_cost_hr = 0.0
    for g in sorted(groups, key=lambda x: x["name"]):
        name = g["name"]
        st = g.get("current_state") or {}
        cnt = st.get("instance_status_counts") or {}
        run_c = int(cnt.get("running_count", 0))
        alloc_c = int(cnt.get("allocating_count", 0))
        create_c = int(cnt.get("creating_count", 0))
        gk = name.split("-")[-1]
        unit_cost = profiles.get(gk, {}).get("lowest_cost_hr", 0.0)
        total_run += run_c
        total_cost_hr += run_c * unit_cost
        img_size_mb = (g.get("container", {}).get("size") or 0) / (1024 * 1024)
        print(
            f"  {name:20s} | status={st.get('status','?'):10s} | pend_chg={str(g.get('pending_change')):5s} "
            f"| img={img_size_mb:6.0f}MB | run={run_c} create={create_c} alloc={alloc_c} | ${run_c*unit_cost:.3f}/hr"
        )
        # Check system events / instances
        try:
            insts = http_json(c._proj_url(f"/containers/{name}/instances"), headers=c._headers())
            items = insts.get("instances", insts.get("items", []))
            for it in items:
                iid = str(it.get("id", "?"))[:8]
                mid = str(it.get("machine_id", "?"))[:8]
                print(
                    f"      inst={iid} machine={mid} state={it.get('state')} "
                    f"started={it.get('started')} ready={it.get('ready')} upd={it.get('update_time','')}"
                )
        except Exception as e:
            print(f"      instances err: {str(e)[:120]}")

    print(f"  -> TOTAL RUNNING: {total_run} GPUs | Burn: ${total_cost_hr:.3f}/hr (${total_cost_hr*24:.2f}/day)")

    print(f"\n=== 2. 2MINERS LIVE ACCOUNT ({wallet}) ===")
    u = f"https://prl.2miners.com/api/accounts/{wallet}"
    try:
        req = urllib.request.Request(u, headers={"User-Agent": "Mozilla/5.0"})
        d = json.loads(urllib.request.urlopen(req, timeout=12).read().decode("utf-8", errors="replace"))
        cur_th = (d.get("currentHashrate") or 0) / 1e12
        avg_th = (d.get("hashrate") or 0) / 1e12
        stats = d.get("stats") or {}
        bal_prl = (stats.get("balance") or 0) / 1e8
        imm_prl = (stats.get("immature") or 0) / 1e8
        paid_prl = (stats.get("paid") or 0) / 1e8
        est_rev_hr = cur_th * rev_th_hr
        net_hr = est_rev_hr - total_cost_hr
        print(
            f"  workersOnline={d.get('workersOnline', 0)} | curHash={cur_th:.1f} TH/s | avgHash={avg_th:.1f} TH/s\n"
            f"  balance={bal_prl:.4f} PRL | immature={imm_prl:.4f} PRL | paid={paid_prl:.4f} PRL\n"
            f"  est_rev=${est_rev_hr:.3f}/hr vs burn=${total_cost_hr:.3f}/hr => NET=${net_hr:+.3f}/hr (${net_hr*24:+.2f}/day)"
        )
        workers = d.get("workers") or {}
        for wk, wv in workers.items():
            w_cur = (wv.get("hr") or 0) / 1e12
            w_avg = (wv.get("hr2") or 0) / 1e12
            print(f"      worker {wk:28s}: cur={w_cur:6.1f} TH/s | avg3h={w_avg:6.1f} TH/s | offline={wv.get('offline')}")
    except urllib.error.HTTPError as e:
        print(f"  2Miners HTTP {e.code} (no shares submitted yet for this address)")
    except Exception as e:
        print(f"  2Miners err: {e}")


if __name__ == "__main__":
    main()
