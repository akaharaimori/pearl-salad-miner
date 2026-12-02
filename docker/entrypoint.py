#!/usr/bin/env python3
"""
SaladCloud Pearl (PRL) Dual-Engine Miner Entrypoint + Dynamic Break-Even Auto-Reallocator.

Engines:
  - auto (default): uses SRBMiner-MULTI for 2Miners (official compatible, avoids cert_version/diff mismatch),
                    and krig-miner for Kryptex (0% dev fee) & other pools.
  - Optional non-fatal memory clock lock attempt (TRY_MCLOCK_LOCK=1) to free TDP headroom for Tensor Cores.
  - Dynamic break-even screening via live Pearl metrics + IMDS /v1/reallocate for slow/throttled nodes.
  - Share reject guard: catches 100% reject anomalies (accepted==0 & rejected>=4).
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
UA = {"User-Agent": "Mozilla/5.0 (compatible; PearlSaladAgent/2.0)"}

# Environment configuration
POOL_URL = os.getenv("POOL_URL", "stratum+ssl://prl.kryptex.network:8048").strip()
POOL_BACKUP_URL = os.getenv("POOL_BACKUP_URL", "").strip()
POOL_WALLET = os.getenv("POOL_WALLET", "").strip()
WORKER_PREFIX = os.getenv("WORKER_PREFIX", "salad").strip()
GPU_PROFILE_NAME = os.getenv("GPU_PROFILE_NAME", "gpu").strip()
MINER_ENGINE = os.getenv("MINER_ENGINE", "auto").strip().lower()  # auto | srb | krig
KRIG_BIN = os.getenv("KRIG_BIN", "/usr/local/bin/krig-miner").strip()
SRB_BIN = os.getenv("SRB_BIN", "/usr/local/bin/SRBMiner-MULTI").strip()
EXTRA_MINER_ARGS = os.getenv("EXTRA_MINER_ARGS", "").strip()
API_PORT = int(os.getenv("MINER_API_PORT", "12000"))

TRY_MCLOCK_LOCK = os.getenv("TRY_MCLOCK_LOCK", "1").lower() in ("1", "true", "yes")
MCLOCK_TARGET = os.getenv("MCLOCK_TARGET", "405").strip()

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

# Shared state for stdout hashrate & share parser
_hr_lock = threading.Lock()
_recent_stdout_ths = deque(maxlen=20)
_last_stdout_ts = 0.0
_shares_accepted = 0
_shares_rejected = 0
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
    return {
        "ok": True,
        "count": len(lines),
        "name": parts[0] if len(parts) > 0 else "unknown",
        "vram_mb": parts[1] if len(parts) > 1 else "0",
        "power_limit_w": parts[2] if len(parts) > 2 else "unknown",
        "driver": parts[3] if len(parts) > 3 else "unknown",
    }


def try_lock_memory_clock(gpu_name: str) -> None:
    """Non-fatal attempt to lock GDDR memory clock low so more TDP goes to Tensor Cores."""
    if not TRY_MCLOCK_LOCK:
        return
    # RTX 40-series works great at 810 or 405; try MCLOCK_TARGET first then 810
    targets = [MCLOCK_TARGET]
    if MCLOCK_TARGET == "405" and "40" in gpu_name:
        targets.append("810")
    for mclk in targets:
        try:
            r = subprocess.run(
                ["nvidia-smi", "-i", "0", "-lmc", f"{mclk},{mclk}"],
                capture_output=True,
                text=True,
                timeout=8,
            )
            if r.returncode == 0:
                log(f"Memory clock locked to {mclk} MHz successfully (TDP headroom boosted)!")
                return
        except Exception:
            pass
    log("Memory clock lock not permitted by host/container (normal on Windows/WSL2 nodes); continuing at stock clocks.")


def fetch_live_rev_per_th_hr() -> tuple[float | None, str]:
    # Primary: Kryptex Pool PPS+ real difficulty-based payout rate (immune to short-term block-luck spikes!)
    try:
        kx = json.loads(http_get("https://pool.kryptex.com/prl/api/v1/pool/stats", timeout=12))
        est_prl_h_day = float(kx.get("estimated_profit_day") or 0.0)
        pchart = json.loads(http_get("https://pool.kryptex.com/api/v1/coin/prl/price/chart?time_range=day", timeout=12))
        prl_price = float(pchart[-1]["price"]) if isinstance(pchart, list) and pchart else 0.0
        if est_prl_h_day > 0 and prl_price > 0:
            rev_day = (est_prl_h_day * 1e12) * prl_price
            if 0.0001 < rev_day < 10.0:
                return rev_day / 24.0, f"kryptex-pps (PRL=${prl_price:.3f}, ${rev_day:.4f}/TH/day)"
    except Exception as e:
        log(f"kryptex-pps fetch warning: {e}")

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

    try:
        wtm = json.loads(http_get("https://whattomine.com/coins.json", timeout=12))
        pearl = wtm.get("coins", {}).get("Pearl", {})
        nethash = float(pearl.get("nethash", 0))
        reward = float(pearl.get("block_reward", 0))
        btime = float(pearl.get("block_time", 180))
        toks = json.loads(http_get("https://1click.chaindefuser.com/v0/tokens", timeout=12))
        prl_price = 0.0
        for t in toks:
            if t.get("assetId") == "nep141:prl.omft.near":
                prl_price = float(t.get("price", 0))
                break
        if nethash > 0 and reward > 0 and btime > 0 and prl_price > 0:
            daily_usd = reward * (86400.0 / btime) * prl_price
            rev_day = daily_usd / (nethash / 1e12)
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
    matches = re.findall(r"([0-9]+(?:\.[0-9]+)?)\s*(PH/s|TH/s|GH/s|MH/s)", line, re.I)
    if not matches:
        return None
    vals = [unit_to_ths(float(v), u) for v, u in matches]
    plausible = [v for v in vals if 0.5 <= v <= 2000.0]
    return max(plausible) if plausible else None


def extract_metrics_from_json(obj) -> tuple[float | None, int | None, int | None]:
    """Extract (ths, accepted, rejected) from either krig-miner or SRBMiner-MULTI HTTP JSON."""
    candidates = []
    acc_vals = []
    rej_vals = []

    def walk(node):
        if isinstance(node, dict):
            for k, v in node.items():
                kl = k.lower()
                if isinstance(v, (int, float)):
                    if kl in ("h/s", "hashrate", "total_hashrate", "speed") or "hashrate" in kl:
                        if v > 1e11:
                            candidates.append(v / 1e12)
                        elif 1.0 <= v <= 2000.0 and "th" in kl:
                            candidates.append(float(v))
                    elif kl in ("accepted", "shares_accepted"):
                        acc_vals.append(int(v))
                    elif kl in ("rejected", "shares_rejected"):
                        rej_vals.append(int(v))
                elif isinstance(v, str) and kl in ("h/s_string", "hashrate", "speed"):
                    p = parse_ths_from_line(v)
                    if p:
                        candidates.append(p)
                else:
                    walk(v)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    walk(obj)
    plausible = [c for c in candidates if 0.5 <= c <= 2000.0]
    ths = max(plausible) if plausible else None
    acc = max(acc_vals) if acc_vals else None
    rej = max(rej_vals) if rej_vals else None
    return ths, acc, rej


def query_miner_api() -> tuple[float | None, int | None, int | None]:
    for path in ("/", "/api", "/summary", "/stats"):
        try:
            url = f"http://127.0.0.1:{API_PORT}{path}"
            req = urllib.request.Request(url, headers=UA)
            with urllib.request.urlopen(req, timeout=2) as r:
                raw = r.read().decode("utf-8", errors="replace")
            if raw.strip().startswith("{") or raw.strip().startswith("["):
                data = json.loads(raw)
                ths, acc, rej = extract_metrics_from_json(data)
                if ths is not None or acc is not None:
                    return ths, acc, rej
        except Exception:
            continue
    return None, None, None


def get_current_metrics() -> tuple[float | None, str, int, int]:
    api_ths, api_acc, api_rej = query_miner_api()
    with _hr_lock:
        acc = api_acc if api_acc is not None else _shares_accepted
        rej = api_rej if api_rej is not None else _shares_rejected
        if api_ths is not None:
            return api_ths, "api", acc, rej
        if _recent_stdout_ths and (time.time() - _last_stdout_ts) < 120:
            vals = list(_recent_stdout_ths)[-5:]
            return sum(vals) / len(vals), "stdout", acc, rej
    return None, "none", acc, rej


def stream_reader(proc: subprocess.Popen) -> None:
    global _last_stdout_ts, _shares_accepted, _shares_rejected
    assert proc.stdout is not None
    for raw in iter(proc.stdout.readline, ""):
        if not raw:
            break
        line = raw.rstrip("\r\n")
        print(f"[miner] {line}", flush=True)
        low = line.lower()
        if "network" in low and "eh/s" in low:
            continue
        if "share accepted" in low or "result accepted" in low:
            with _hr_lock:
                _shares_accepted += 1
        elif "share rejected" in low or "result rejected" in low:
            with _hr_lock:
                _shares_rejected += 1
        ths = parse_ths_from_line(line)
        if ths is not None:
            with _hr_lock:
                _recent_stdout_ths.append(ths)
                _last_stdout_ts = time.time()


def build_worker_name(gpu_name: str) -> str:
    machine_id = os.getenv("SALAD_MACHINE_ID", "local")[:8]
    clean_gpu = re.sub(r"[^A-Za-z0-9]+", "", GPU_PROFILE_NAME or gpu_name)[:14]
    return f"{WORKER_PREFIX}_{clean_gpu}_{machine_id}"


def choose_engine() -> str:
    if MINER_ENGINE in ("srb", "krig"):
        return MINER_ENGINE
    if "2miners.com" in POOL_URL.lower():
        return "srb"
    return "krig"


def build_miner_cmd(engine: str, worker: str) -> list[str]:
    if engine == "srb":
        # Strip stratum+tcp:// or stratum+ssl:// for SRBMiner --pool, and detect --tls
        use_tls = POOL_URL.lower().startswith(("stratum+ssl://", "ssl://", "tls://"))
        clean_pool = re.sub(r"^[a-zA-Z0-9+]+://", "", POOL_URL)
        cmd = [
            SRB_BIN,
            "--disable-cpu",
            "--disable-gpu-amd",
            "--disable-gpu-intel",
            "--algorithm", "pearlhash",
            "--pool", clean_pool,
            "--wallet", f"{POOL_WALLET}.{worker}",
            "--password", "x",
            "--api-enable",
            "--api-port", str(API_PORT),
            "--api-rig-name", worker,
        ]
        if use_tls:
            cmd.extend(["--tls", "true"])
    else:
        default_sep = "." if "2miners.com" in POOL_URL.lower() else "/"
        worker_sep = os.getenv("WORKER_SEP", default_sep)
        cmd = [
            KRIG_BIN,
            "--coin", "pearl",
            "--url", POOL_URL,
            "--user", f"{POOL_WALLET}{worker_sep}{worker}",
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
    return cmd


def main() -> None:
    if not POOL_WALLET:
        log("FATAL: POOL_WALLET environment variable is not set.")
        sys.exit(2)

    machine_id = os.getenv("SALAD_MACHINE_ID", "local")
    engine = choose_engine()
    log(f"Starting Pearl SaladCloud Agent v2 | engine={engine} | machine_id={machine_id} | profile={GPU_PROFILE_NAME}")

    # 1. GPU preflight
    gpu = inspect_gpu()
    if not gpu.get("ok"):
        reallocate_and_exit(f"GPU preflight failed: {gpu.get('error')}")

    log(
        f"GPU detected: {gpu['name']} (count={gpu['count']}, "
        f"vram={gpu['vram_mb']}MB, plimit={gpu['power_limit_w']}W, driver={gpu['driver']})"
    )

    if REJECT_LAPTOP and any(k in gpu["name"].lower() for k in ("laptop", "mobile", "max-q")):
        reallocate_and_exit(f"Rejected Laptop/Mobile GPU: {gpu['name']}")

    # 2. Optional memory clock lock (non-fatal if host disallows)
    try_lock_memory_clock(gpu["name"])

    # 3. Dynamic break-even threshold
    min_ths, threshold_desc = compute_min_ths()
    last_rate_refresh = time.time()
    log(f"Break-even threshold: {threshold_desc}")

    # 4. Launch miner
    worker = build_worker_name(gpu["name"])
    cmd = build_miner_cmd(engine, worker)
    log(f"Launching miner ({engine}): {' '.join(cmd)}")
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

    # 5. Warmup
    log(f"Warming up for {WARMUP_SECONDS}s before break-even check...")
    for _ in range(WARMUP_SECONDS):
        if proc.poll() is not None:
            reallocate_and_exit(f"Miner exited during warmup (rc={proc.returncode})", proc)
        time.sleep(1)

    # 6. Initial screening
    samples = []
    for idx in range(INITIAL_SAMPLES):
        if proc.poll() is not None:
            reallocate_and_exit(f"Miner exited during screening (rc={proc.returncode})", proc)
        ths, src, acc, rej = get_current_metrics()
        log(f"Initial sample {idx + 1}/{INITIAL_SAMPLES}: {ths} TH/s (src={src}, shares={acc}/{rej}) vs min {min_ths:.1f} TH/s")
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

    # 7. Continuous runtime watchdog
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

        ths, src, acc, rej = get_current_metrics()
        # Reject-only protection: if 4+ shares rejected with 0 accepted, alert & reallocate
        if acc == 0 and rej >= 4:
            reallocate_and_exit(f"100% share reject anomaly detected (accepted=0, rejected={rej})", proc)

        if ths is None or ths < min_ths:
            fail_streak += 1
            log(
                f"Underperforming ({fail_streak}/{FAIL_STREAK_LIMIT}): "
                f"measured={ths} TH/s (src={src}, shares={acc}/{rej}) < min={min_ths:.1f} TH/s"
            )
            if fail_streak >= FAIL_STREAK_LIMIT:
                reallocate_and_exit(
                    f"Sustained low hashrate: {ths} TH/s < {min_ths:.1f} TH/s for {fail_streak} checks",
                    proc,
                )
        else:
            fail_streak = 0
            log(f"Healthy: {ths:.1f} TH/s (src={src}, shares={acc}/{rej}) >= {min_ths:.1f} TH/s")


if __name__ == "__main__":
    main()
