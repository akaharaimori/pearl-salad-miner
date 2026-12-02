#!/usr/bin/env python3
"""Shared utilities for Pearl x SaladCloud tooling (stdlib only)."""

from __future__ import annotations

import json
import os
import re
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

ROOT_DIR = Path(__file__).resolve().parent.parent
PROFILES_PATH = ROOT_DIR / "config" / "gpu_profiles.json"
LOGS_DIR = ROOT_DIR / "logs"

SALAD_API_BASE = "https://api.salad.com/api/public"
UA = {"User-Agent": "Mozilla/5.0 (compatible; PearlSaladFleet/1.0)"}


def load_env(env_path: Path | None = None) -> dict[str, str]:
    path = env_path or (ROOT_DIR / ".env")
    loaded: dict[str, str] = {}
    if path.exists():
        for raw in path.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k = k.strip()
            v = v.strip().strip('"').strip("'")
            loaded[k] = v
            if k not in os.environ:
                os.environ[k] = v
    return loaded


def load_gpu_profiles() -> dict[str, dict[str, Any]]:
    data = json.loads(PROFILES_PATH.read_text(encoding="utf-8"))
    return data["gpus"]


def append_jsonl(filename: str, record: dict[str, Any]) -> Path:
    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    p = LOGS_DIR / filename
    rec = {"ts_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), **record}
    with p.open("a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    return p


def http_json(
    url: str,
    method: str = "GET",
    payload: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
    timeout: int = 20,
) -> Any:
    h = dict(UA)
    h["Accept"] = "application/json"
    data = None
    if payload is not None:
        h["Content-Type"] = "application/json"
        data = json.dumps(payload).encode("utf-8")
    if headers:
        h.update(headers)
    req = urllib.request.Request(url, data=data, headers=h, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            body = r.read().decode("utf-8", errors="replace").strip()
            return json.loads(body) if body else {}
    except urllib.error.HTTPError as e:
        err_body = e.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"HTTP {e.code} {method} {url}: {err_body[:400]}") from e


def http_text(url: str, timeout: int = 15) -> str:
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", errors="replace")


def fetch_live_pearl_metrics() -> dict[str, Any]:
    """
    Fetch live Pearl (PRL) price, network hashrate, and gross $/TH/day & $/TH/hr.
    Primary: Kryptex Pool PPS+ real difficulty-based `estimated_profit_day` x live PRL price
             (immune to short-term block-time luck spikes that distort hashrate.no).
    Fallback: Hashrate.no, then WhatToMine + NEAR 1Click.
    """
    result: dict[str, Any] = {
        "prl_price_usd": None,
        "rev_per_th_day_gross": None,
        "rev_per_th_hr_gross": None,
        "nethash_ehs": None,
        "source": None,
    }

    # Primary: Kryptex Pool real PPS+ payout rate (PRL/H/day) x Kryptex live PRL USD price
    try:
        kx = http_json("https://pool.kryptex.com/prl/api/v1/pool/stats", timeout=12)
        est_prl_h_day = float(kx.get("estimated_profit_day") or 0.0)
        nh_eh = float(kx.get("net_hashrate") or 0.0) / 1e18
        pchart = http_json("https://pool.kryptex.com/api/v1/coin/prl/price/chart?time_range=day", timeout=12)
        prl_price = float(pchart[-1]["price"]) if isinstance(pchart, list) and pchart else 0.0
        if est_prl_h_day > 0 and prl_price > 0:
            rev_day = (est_prl_h_day * 1e12) * prl_price
            result["prl_price_usd"] = round(prl_price, 4)
            result["rev_per_th_day_gross"] = round(rev_day, 5)
            result["rev_per_th_hr_gross"] = rev_day / 24.0
            result["nethash_ehs"] = round(nh_eh, 2) if nh_eh > 0 else None
            result["source"] = "kryptex-pps"
    except Exception:
        pass

    # Fallback 1: Hashrate.no live page
    if result["rev_per_th_hr_gross"] is None:
        try:
            html = http_text("https://hashrate.no/coins/PRL", timeout=15)
            text = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html))
            mp = re.search(r"Price\s*Up to date\s*\$([0-9.]+)", text)
            mr = re.search(r"Est\.\s*Revenue\s*Up to date\s*\$([0-9.]+)", text)
            mh = re.search(r"Hashrate\s*([0-9.]+)\s*Eh/s", text, re.I)
            if mr:
                rev_day = float(mr.group(1))
                result["rev_per_th_day_gross"] = rev_day
                result["rev_per_th_hr_gross"] = rev_day / 24.0
                result["source"] = "hashrate.no"
            if mp:
                result["prl_price_usd"] = float(mp.group(1))
            if mh:
                result["nethash_ehs"] = float(mh.group(1))
        except Exception:
            pass

    # Fallback / cross-check: WhatToMine + 1Click
    if result["rev_per_th_hr_gross"] is None:
        wtm = http_json("https://whattomine.com/coins.json", timeout=15)
        pearl = wtm.get("coins", {}).get("Pearl", {})
        nethash = float(pearl.get("nethash", 0))
        reward = float(pearl.get("block_reward", 0))
        btime = float(pearl.get("block_time", 180))

        toks = http_json("https://1click.chaindefuser.com/v0/tokens", timeout=15)
        price = 0.0
        for t in toks:
            if t.get("assetId") == "nep141:prl.omft.near":
                price = float(t.get("price", 0))
                break
        if nethash > 0 and reward > 0 and btime > 0 and price > 0:
            daily_usd = reward * (86400.0 / btime) * price
            rev_day = daily_usd / (nethash / 1e12)
            result["prl_price_usd"] = price
            result["nethash_ehs"] = nethash / 1e18
            result["rev_per_th_day_gross"] = rev_day
            result["rev_per_th_hr_gross"] = rev_day / 24.0
            result["source"] = "whattomine+1click"

    if result["rev_per_th_hr_gross"] is None:
        raise RuntimeError("Failed to fetch live Pearl (PRL) profitability from all sources.")
    return result


class SaladClient:
    """Thin client for SaladCloud Public REST API v1."""

    def __init__(self, api_key: str | None = None, org: str | None = None, project: str | None = None):
        load_env()
        self.api_key = (api_key or os.getenv("SALAD_API_KEY", "")).strip()
        self.org = (org or os.getenv("SALAD_ORG_NAME", "")).strip()
        self.project = (project or os.getenv("SALAD_PROJECT_NAME", "default")).strip()
        if not self.api_key or "xxxx" in self.api_key:
            raise RuntimeError("SALAD_API_KEY is not configured in .env")
        if not self.org or self.org == "your-org-name":
            raise RuntimeError("SALAD_ORG_NAME is not configured in .env")

    def _headers(self) -> dict[str, str]:
        return {"Salad-Api-Key": self.api_key}

    def _org_url(self, path: str) -> str:
        return f"{SALAD_API_BASE}/organizations/{self.org}{path}"

    def _proj_url(self, path: str) -> str:
        return f"{SALAD_API_BASE}/organizations/{self.org}/projects/{self.project}{path}"

    def list_gpu_classes(self) -> list[dict[str, Any]]:
        res = http_json(self._org_url("/gpu-classes"), headers=self._headers())
        return res.get("items", res) if isinstance(res, dict) else res

    def get_quotas(self) -> dict[str, Any]:
        return http_json(self._org_url("/quotas"), headers=self._headers())

    def list_container_groups(self) -> list[dict[str, Any]]:
        res = http_json(self._proj_url("/containers"), headers=self._headers())
        return res.get("items", res) if isinstance(res, dict) else res

    def get_container_group(self, name: str) -> dict[str, Any]:
        return http_json(self._proj_url(f"/containers/{name}"), headers=self._headers())

    def create_container_group(self, body: dict[str, Any]) -> dict[str, Any]:
        return http_json(self._proj_url("/containers"), method="POST", payload=body, headers=self._headers())

    def update_container_group(self, name: str, body: dict[str, Any]) -> dict[str, Any]:
        h = self._headers()
        h["Content-Type"] = "application/merge-patch+json"
        return http_json(self._proj_url(f"/containers/{name}"), method="PATCH", payload=body, headers=h)

    def start_container_group(self, name: str) -> dict[str, Any]:
        return http_json(self._proj_url(f"/containers/{name}/start"), method="POST", payload={}, headers=self._headers())

    def stop_container_group(self, name: str) -> dict[str, Any]:
        return http_json(self._proj_url(f"/containers/{name}/stop"), method="POST", payload={}, headers=self._headers())

    def delete_container_group(self, name: str) -> dict[str, Any]:
        return http_json(self._proj_url(f"/containers/{name}"), method="DELETE", headers=self._headers())


def match_gpu_class_id(profile: dict[str, Any], gpu_classes: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Find matching SaladCloud GPU class object for a profile."""
    excludes = [e.lower() for e in profile.get("exclude_substrings", [])]
    targets = [m.lower() for m in profile.get("match_names", [])]
    disp = profile["display_name"].lower()

    # Exact or strong prefix match first
    for gc in gpu_classes:
        name = (gc.get("name") or "").strip()
        nl = name.lower()
        if any(ex in nl for ex in excludes):
            continue
        if nl in targets or nl == disp:
            return gc

    # Substring match fallback (longest token)
    for gc in gpu_classes:
        name = (gc.get("name") or "").strip()
        nl = name.lower()
        if any(ex in nl for ex in excludes):
            continue
        if disp in nl:
            return gc
    return None


def send_webhook(msg: str) -> None:
    url = os.getenv("NOTIFY_WEBHOOK_URL", "").strip()
    if not url:
        return
    try:
        # Works for both Discord (content) and Slack (text)
        http_json(url, method="POST", payload={"content": msg, "text": msg}, timeout=10)
    except Exception:
        pass
