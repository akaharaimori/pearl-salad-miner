#!/usr/bin/env python3
"""Fetch recent SaladCloud container logs + 2Miners live account stats."""

import datetime
import json
import os
import sys
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import SaladClient, http_json, load_env  # noqa: E402


def main() -> None:
    load_env()
    wallet = os.getenv("POOL_WALLET", "").strip()
    print(f"=== 2MINERS LIVE ({wallet}) ===")
    u = f"https://prl.2miners.com/api/accounts/{wallet}"
    try:
        req = urllib.request.Request(u, headers={"User-Agent": "Mozilla/5.0"})
        d = json.loads(urllib.request.urlopen(req, timeout=10).read().decode())
        print(json.dumps({k: d.get(k) for k in ["workersOnline", "currentHashrate", "hashrate", "stats", "workers"]}, indent=2))
    except Exception as e:
        print("  2Miners:", e)

    c = SaladClient()
    now = datetime.datetime.now(datetime.timezone.utc)
    start = (now - datetime.timedelta(minutes=10)).strftime("%Y-%m-%dT%H:%M:%SZ")
    end = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    print("\n=== SALADCLOUD CONTAINER LOGS (last 10m) ===")
    try:
        logs = http_json(
            c._org_url("/log-entries"),
            method="POST",
            payload={
                "query": 'resource.labels.project_name="default"',
                "start_time": start,
                "end_time": end,
                "page_size": 50,
                "sort_order": "desc",
            },
            headers=c._headers(),
        )
        items = logs.get("items") or []
        print(f"Fetched {len(items)} log entries:")
        for it in reversed(items):
            ts = (it.get("receive_time") or "")[11:19]
            lbl = (it.get("resource") or {}).get("labels") or {}
            grp = lbl.get("container_group_name", "?")
            mid = (lbl.get("machine_id") or "?")[:8]
            msg = it.get("text_log") or json.dumps(it.get("json_log"))
            print(f"  {ts} [{grp}/{mid}] {msg}")
    except Exception as e:
        print("  Salad logs API err:", e)


if __name__ == "__main__":
    main()
