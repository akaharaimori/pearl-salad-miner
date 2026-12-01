#!/usr/bin/env python3
"""
SaladCloud Pearl (PRL) Miner Entrypoint + Dynamic Break-Even Auto-Reallocator.

Flow:
  1. Inspect GPU via nvidia-smi (reject missing GPU / Laptop GPU if REJECT_LAPTOP=1).
  2. Compute dynamic minimum profitable TH/s from live Pearl (PRL) market data
     (WhatToMine / Hashrate.no) and HOURLY_COST_USD * MIN_PROFIT_MARGIN.
  3. Launch krig-miner (pre-bundled in image, CUDA-only, local HTTP API enabled).
  4. After WARMUP_SECONDS, sample measured TH/s via local HTTP API + stdout parser.
  5. If below break-even threshold (initial or sustained during operation),
     POST http://169.254.169.254/v1/reallocate (SaladCloud IMDS) to drop the slow node
     and automatically rotate to a new machine.
"""

import json
import os
import re
import shlex
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from collections import deque

IMDS_REALLOCATE_URL = "http://169.254.169.254/v1/reallocate"
UA = {"User-Agent": "Mozilla/5.0 (compatible; PearlSaladAgent/1.0)"}

# Environment configuration
POOL_URL = os.getenv("POOL_URL", "stratum+ssl://prl.kryptex.network:8048").strip()
POOL_BACKUP_URL = os.getenv("POOL_BACKUP_URL", "").strip()
POOL_WALLET = os.getenv("POOL_WALLET", "").strip()
WORKER_PREFIX = os.getenv("WORKER_PREFIX", "salad").strip()
GPU_PROFILE_NAME = os.getenv("GPU_PROFILE_NAME", "gpu").strip()
KRIG_BIN = os.getenv("KRIG_BIN", "/usr/local/bin/krig-miner").strip()
EXTRA_MINER_ARGS = os.getenv("EXTRA_MINER_ARGS", "").strip()
API_PORT = int(os.getenv("MINER_API_PORT", "12000"))

HOURLY_COST_USD = float(os.getenv("HOURLY_COST_USD", "0.080"))
MIN_PROFIT_MARGIN = float(os.getenv("MIN_PROFIT_MARGIN", "1.10"))
NET_PAYOUT_FACTOR = float(os.getenv("NET_PAYOUT_FACTOR", "0.98"))
FIXED_MIN_THS = float(os.getenv("FIXED_MIN_THS", "0"))
FALLBACK_MIN_THS = float(os.getenv("FALLBACK_MIN_THS", "100.0"))

WARMUP_SECONDS = int(os.getenv("WARMUP_SECONDS", "75"))
INITIAL_SAMPLES = int(os.getenv("INITIAL_SAMPLES", "3"))
INITIAL_SAMPLE_GAP = int(os.getenv("INITIAL_SAMPLE_GAP", "10"))
MONITOR_INTERVAL = int(os.getenv("MONITOR_INTERVAL_SECONDS", "60"))
FAIL_STREAK_LIMIT = int(os.getenv("FAIL_STREAK_LIMIT", "3"))
RATE_REFRESH_SECONDS = int(os.getenv("RATE_REFRESH_SECONDS", "1800"))

REJECT_LAPTOP = os.getenv("REJECT_LAPTOP", "1").lower() in ("1", "true", "yes")
DRY_RUN_IMDS = os.getenv("DRY_RUN_IMDS", "0").lower() in ("1", "true", "yes")

# Shared state for stdout hashrate parser
_hr_lock = threading.Lock()
_recent_stdout_ths = deque(maxlen=20)
_last_stdout_ts = 0.0
_stop_event = threading.Event()


def log(msg: str) -> None:
    ts = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime())
    print(f"[{ts} UTC] {msg}", flush=True)


def http_get(url: str, timeout: int = 12) -> str:
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", errors="replace")


def reallocate_and_exit(reason: str, proc: subprocess.Popen | None = None) -> None:
    log(f"REALLOCATE TRIGGERED: {reason}")
    if proc and proc.poll() is None:
        try:
            proc.terminate()
            proc.wait(timeout=5)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass

    if DRY_RUN_IMDS:
        log("[DRY_RUN_IMDS=1] Would POST to Salad IMDS /v1/reallocate and exit.")
        sys.exit(42)

    payload = json.dumps({"reason": reason[:180]}).encode("utf-8")
    req = urllib.request.Request(
        IMDS_REALLOCATE_URL,
        data=payload,
        method="POST",
        headers={"Content-Type": "application/json", "Metadata": "true"},
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            log(f"IMDS reallocate response: HTTP {resp.status}")
    except Exception as e:
        log(f"IMDS reallocate HTTP call failed ({e}); exiting non-zero so Salad reschedules.")
    # Give Salad orchestrator a moment to tear down this replica
    time.sleep(5)
    sys.exit(1)


def inspect_gpu() -> dict:
    try:
        out = subprocess.check_output(
            [
                "nvidia-smi",
                "--query-gpu=name,memory.total,power.limit,driver_version",
                "--format=csv,noheader,nounits",
            ],
            stderr=subprocess.STDOUT,
            text=True,
            timeout=15,
        ).strip()
    except Exception as e:
        log(f"nvidia-smi failed: {e}")
        return {"ok": False, "error": str(e)}

    lines = [ln.strip() for ln in out.splitlines() if ln.strip()]
    if not lines:
        return {"ok": False, "error": "No NVIDIA GPUs detected"}

    parts = [p.strip() for p in lines[0].split(",")]
    info = {
        "ok": True,
        "count": len(lines),
        "name": parts[0] if len(parts) > 0 else "unknown",
        "vram_mb": parts[1] if len(parts) > 1 else "0",
        "power_limit_w": parts[2] if len(parts) > 2 else "unknown",
        "driver": parts[3] if len(parts) > 3 else "unknown",
    }
    return info


def fetch_live_rev_per_th_hr() -> tuple[float | None, str]:
    """
    Returns gross USD revenue per 1 TH/s per hour for Pearl (PRL).
    Tries Hashrate.no first (direct Est. Revenue per TH/s/day),
    then falls back to WhatToMine + HeroMiners.
    """
    # 1. Hashrate.no direct estimate
    try:
        html = http_get("https://hashrate.no/coins/PRL", timeout=12)
        text = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html))
        m = re.search(r"Est\.\s*Revenue\s*Up to date\s*\$([0-9.]+)", text)
        mp = re.search(r"Price\s*Up to date\s*\$([0-9.]+)", text)
        if m:
            rev_day = float(m.group(1))
            if 0.0001 < rev_day < 10.0:
                price_str = f"${mp.group(1)}" if mp else "n/a"
                return rev_day / 24.0, f"hashrate.no (PRL={price_str}, ${rev_day:.4f}/TH/day)"
    except Exception as e:
        log(f"hashrate.no fetch warning: {e}")

    # 2. WhatToMine + 1Click PRL price fallback
    try:
        wtm = json.loads(http_get("https://whattomine.com/coins.json", timeout=12))
        pearl = wtm.get("coins", {}).get("Pearl", {})
        nethash = float(pearl.get("nethash", 0))  # H/s
        reward = float(pearl.get("block_reward", 0))
        btime = float(pearl.get("block_time", 180))
        toks = json.loads(http_get("https://1click.chaindefuser.com/v0/tokens", timeout=12))
        prl_price = 0.0
        for t in toks:
            if t.get("assetId") == "nep141:prl.omft.near":
                prl_price = float(t.get("price", 0))
                break
        if nethash > 0 and reward > 0 and btime > 0 and prl_price > 0:
            daily_prl = reward * (86400.0 / btime)
            daily_usd = daily_prl * prl_price
            net_ths = nethash / 1e12
            rev_day = daily_usd / net_ths
            return rev_day / 24.0, f"wtm+1click (PRL=${prl_price:.3f}, ${rev_day:.4f}/TH/day)"
    except Exception as e:
        log(f"wtm+1click fallback warning: {e}")

    return None, "unavailable"


def compute_min_ths() -> tuple[float, str]:
    if FIXED_MIN_THS > 0:
        return FIXED_MIN_THS, f"fixed FIXED_MIN_THS={FIXED_MIN_THS:.1f}"

    rev_per_th_hr, src = fetch_live_rev_per_th_hr()
    if rev_per_th_hr is None or rev_per_th_hr <= 0:
        return FALLBACK_MIN_THS, f"fallback FALLBACK_MIN_THS={FALLBACK_MIN_THS:.1f}"

    net_rev_per_th_hr = rev_per_th_hr * NET_PAYOUT_FACTOR
    required_ths = (HOURLY_COST_USD * MIN_PROFIT_MARGIN) / net_rev_per_th_hr
    desc = (
        f"dynamic {required_ths:.1f} TH/s "
        f"(cost=${HOURLY_COST_USD:.3f}/hr * margin={MIN_PROFIT_MARGIN:.2f} / "
        f"net=${net_rev_per_th_hr:.5f}/TH/hr via {src})"
    )
    return required_ths, desc


def unit_to_ths(val: float, unit: str) -> float:
    u = unit.upper()
    if u.startswith("PH"):
        return val * 1000.0
    if u.startswith("TH"):
        return val
    if u.startswith("GH"):
        return val / 1000.0
    if u.startswith("MH"):
        return val / 1e6
    if u.startswith("KH"):
        return val / 1e9
    return val / 1e12


def parse_ths_from_line(line: str) -> float | None:
    # Matches total or per-GPU rates like "312.45 TH/s", "168.5 Th/s", "92450 GH/s"
    # Prefer lines mentioning "total" or "speed" or standard summary lines,
    # otherwise take the largest rate on the line (for single-GPU Salad nodes they are identical).
    matches = re.findall(r"([0-9]+(?:\.[0-9]+)?)\s*(PH/s|TH/s|GH/s|MH/s)", line, re.I)
    if not matches:
        return None
    vals = [unit_to_ths(float(v), u) for v, u in matches]
    # Filter absurd outliers (e.g. network hashrate in EH/s or pool diff)
    plausible = [v for v in vals if 0.5 <= v <= 2000.0]
    if not plausible:
        return None
    return max(plausible)


def extract_ths_from_json(obj) -> float | None:
    """Recursively inspect krig-miner HTTP API JSON for hashrate fields."""
    candidates = []

    def walk(node, path=""):
        if isinstance(node, dict):
            for k, v in node.items():
                kl = k.lower()
                if isinstance(v, (int, float)) and any(
                    tok in kl for tok in ("hashrate", "speed", "rate", "ths", "hs")
                ):
                    if v > 1e11:  # raw H/s
                        candidates.append(v / 1e12)
                    elif 1.0 <= v <= 2000.0 and "th" in kl:
                        candidates.append(float(v))
                elif isinstance(v, str) and any(
                    tok in kl for tok in ("hashrate", "speed")
                ):
                    p = parse_ths_from_line(v)
                    if p:
                        candidates.append(p)
                else:
                    walk(v, f"{path}.{k}")
        elif isinstance(node, list):
            for item in node:
                walk(item, path)

    walk(obj)
    plausible = [c for c in candidates if 0.5 <= c <= 2000.0]
    return max(plausible) if plausible else None


def query_miner_api_ths() -> float | None:
    for path in ("/", "/api", "/summary", "/stats", "/v1/summary"):
        try:
            url = f"http://127.0.0.1:{API_PORT}{path}"
            req = urllib.request.Request(url, headers=UA)
            with urllib.request.urlopen(req, timeout=2) as r:
                raw = r.read().decode("utf-8", errors="replace")
            if raw.strip().startswith("{") or raw.strip().startswith("["):
                data = json.loads(raw)
                ths = extract_ths_from_json(data)
                if ths is not None:
                    return ths
        except Exception:
            continue
    return None


def get_current_ths() -> tuple[float | None, str]:
    api_ths = query_miner_api_ths()
    if api_ths is not None:
        return api_ths, "api"
    with _hr_lock:
        if _recent_stdout_ths and (time.time() - _last_stdout_ts) < 120:
            vals = list(_recent_stdout_ths)[-5:]
            return sum(vals) / len(vals), "stdout"
    return None, "none"


def stream_reader(proc: subprocess.Popen) -> None:
    global _last_stdout_ts
    assert proc.stdout is not None
    for raw in iter(proc.stdout.readline, ""):
        if not raw:
            break
        line = raw.rstrip("\r\n")
        print(f"[miner] {line}", flush=True)
        # Skip pool/network hashrate announcements if any
        if "network" in line.lower() and "eh/s" in line.lower():
            continue
        ths = parse_ths_from_line(line)
        if ths is not None:
            with _hr_lock:
                _recent_stdout_ths.append(ths)
                _last_stdout_ts = time.time()


def build_worker_name(gpu_name: str) -> str:
    machine_id = os.getenv("SALAD_MACHINE_ID", "local")[:8]
    clean_gpu = re.sub(r"[^A-Za-z0-9]+", "", GPU_PROFILE_NAME or gpu_name)[:14]
    return f"{WORKER_PREFIX}_{clean_gpu}_{machine_id}"


def main() -> None:
    if not POOL_WALLET:
        log("FATAL: POOL_WALLET environment variable is not set.")
        sys.exit(2)

    machine_id = os.getenv("SALAD_MACHINE_ID", "local")
    log(f"Starting Pearl SaladCloud Agent | machine_id={machine_id} | profile={GPU_PROFILE_NAME}")

    # 1. GPU preflight inspection
    gpu = inspect_gpu()
    if not gpu.get("ok"):
        reallocate_and_exit(f"GPU preflight failed: {gpu.get('error')}")

    log(
        f"GPU detected: {gpu['name']} (count={gpu['count']}, "
        f"vram={gpu['vram_mb']}MB, plimit={gpu['power_limit_w']}W, driver={gpu['driver']})"
    )

    if REJECT_LAPTOP and any(k in gpu["name"].lower() for k in ("laptop", "mobile", "max-q")):
        reallocate_and_exit(f"Rejected Laptop/Mobile GPU: {gpu['name']}")

    # 2. Compute dynamic break-even TH/s
    min_ths, threshold_desc = compute_min_ths()
    last_rate_refresh = time.time()
    log(f"Break-even threshold: {threshold_desc}")

    # 3. Launch krig-miner
    worker = build_worker_name(gpu["name"])
    # 2Miners uses WALLET.WORKER (supports bc1.../TON auto-payout); Kryptex/HeroMiners accept WALLET/WORKER
    default_sep = "." if "2miners.com" in POOL_URL.lower() else "/"
    worker_sep = os.getenv("WORKER_SEP", default_sep)
    user_arg = f"{POOL_WALLET}{worker_sep}{worker}"
    cmd = [
        KRIG_BIN,
        "--coin", "pearl",
        "--url", POOL_URL,
        "--user", user_arg,
        "--no-rocm",
        "--no-intel",
        "--no-tui",
        "--api-port", str(API_PORT),
        "--api-host", "127.0.0.1",
    ]
    if POOL_BACKUP_URL:
        cmd.extend(["--url", POOL_BACKUP_URL])
    if EXTRA_MINER_ARGS:
        cmd.extend(shlex.split(EXTRA_MINER_ARGS))

    log(f"Launching miner: {' '.join(cmd)}")
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
    )

    def handle_sig(signum, _frame):
        log(f"Received signal {signum}, shutting down miner...")
        _stop_event.set()
        if proc.poll() is None:
            proc.terminate()
        sys.exit(0)

    signal.signal(signal.SIGTERM, handle_sig)
    signal.signal(signal.SIGINT, handle_sig)

    reader = threading.Thread(target=stream_reader, args=(proc,), daemon=True)
    reader.start()

    # 4. Warmup phase
    log(f"Warming up for {WARMUP_SECONDS}s before break-even check...")
    for _ in range(WARMUP_SECONDS):
        if proc.poll() is not None:
            reallocate_and_exit(f"Miner exited during warmup (rc={proc.returncode})", proc)
        time.sleep(1)

    # 5. Initial break-even screening
    samples = []
    for idx in range(INITIAL_SAMPLES):
        if proc.poll() is not None:
            reallocate_and_exit(f"Miner exited during screening (rc={proc.returncode})", proc)
        ths, src = get_current_ths()
        log(f"Initial sample {idx + 1}/{INITIAL_SAMPLES}: {ths} TH/s (src={src}) vs min {min_ths:.1f} TH/s")
        if ths is not None:
            samples.append(ths)
        if idx + 1 < INITIAL_SAMPLES:
            time.sleep(INITIAL_SAMPLE_GAP)

    if not samples:
        reallocate_and_exit("No hashrate reported after warmup (driver/CUDA failure)", proc)

    avg_ths = sum(samples) / len(samples)
    if avg_ths < min_ths:
        reallocate_and_exit(
            f"Slow node rejected: {avg_ths:.1f} TH/s < threshold {min_ths:.1f} TH/s "
            f"(gpu={gpu['name']}, pl={gpu['power_limit_w']}W)",
            proc,
        )

    log(f"NODE PASSED SCREENING: {avg_ths:.1f} TH/s >= {min_ths:.1f} TH/s! Entering continuous watch mode.")

    # 6. Continuous runtime watchdog (catches thermal throttling / market drops)
    fail_streak = 0
    while not _stop_event.is_set():
        time.sleep(MONITOR_INTERVAL)
        if proc.poll() is not None:
            reallocate_and_exit(f"Miner crashed during operation (rc={proc.returncode})", proc)

        if time.time() - last_rate_refresh >= RATE_REFRESH_SECONDS:
            new_min, new_desc = compute_min_ths()
            min_ths = new_min
            last_rate_refresh = time.time()
            log(f"Refreshed break-even threshold: {new_desc}")

        ths, src = get_current_ths()
        if ths is None or ths < min_ths:
            fail_streak += 1
            log(
                f"Underperforming check ({fail_streak}/{FAIL_STREAK_LIMIT}): "
                f"measured={ths} TH/s (src={src}) < min={min_ths:.1f} TH/s"
            )
            if fail_streak >= FAIL_STREAK_LIMIT:
                reallocate_and_exit(
                    f"Sustained low hashrate: {ths} TH/s < {min_ths:.1f} TH/s "
                    f"for {fail_streak} consecutive checks",
                    proc,
                )
        else:
            if fail_streak > 0:
                log(f"Recovered: {ths:.1f} TH/s >= {min_ths:.1f} TH/s (resetting fail_streak)")
            fail_streak = 0
            log(f"Healthy: {ths:.1f} TH/s (src={src}) >= {min_ths:.1f} TH/s")


if __name__ == "__main__":
    main()
