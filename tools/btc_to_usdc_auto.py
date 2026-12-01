#!/usr/bin/env python3
"""
Automatic BTC -> Stablecoin (USDC on Base / Arbitrum / Ethereum / Solana) Converter
via NEAR Intents 1Click API + Native SegWit (P2WPKH / BIP-143) local signing.

Pipeline:
  2Miners (PRL -> BTC every 2h)
    -> Dedicated Private BTC Wallet (state/btc_wallet_pearl.json)
    -> This daemon polls mempool.space for confirmed UTXOs >= MIN_SWAP_SATS (default 35,000 sats ~$21)
    -> Requests 1-time BTC deposit address from NEAR Intents 1Click API (~0.37% total spread)
    -> Signs P2WPKH sweep tx locally (never prints/exposes private keys) & broadcasts to mempool.space
    -> USDC arrives at your STABLECOIN_RECIPIENT address & logs to logs/tax_swaps.jsonl

Usage:
  # Check wallet balance & dry-run quote (no broadcast):
  python tools/btc_to_usdc_auto.py --once --dry-run

  # Run live auto-converter daemon (requires STABLECOIN_RECIPIENT in .env):
  python tools/btc_to_usdc_auto.py --interval 300
"""

from __future__ import annotations

import argparse
import datetime
import hashlib
import hmac
import json
import os
import struct
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import ROOT_DIR, append_jsonl, http_json, load_env, send_webhook  # noqa: E402

MEMPOOL_API = "https://mempool.space/api"
ONECLICK_API = "https://1click.chaindefuser.com/v0"
BTC_ORIGIN_ASSET = "nep141:btc.omft.near"
WALLET_PATH = ROOT_DIR / "state" / "btc_wallet_pearl.json"

DEST_STABLES = {
    "usdc-base": ("nep141:base-0x833589fcd6edb6e08f4c7c32d4f71b54bda02913.omft.near", 6, "USDC (Base)"),
    "usdc-arb":  ("nep141:arb-0xaf88d065e77c8cc2239327c5edb3a432268e5831.omft.near", 6, "USDC (Arbitrum)"),
    "usdc-eth":  ("nep141:eth-0xa0b86991c6218b36c1d19d4a2e9eb0ce3606eb48.omft.near", 6, "USDC (Ethereum)"),
    "usdc-sol":  ("nep141:sol-5ce3bf3a31af18be40ba30f721101b4341690186.omft.near", 6, "USDC (Solana)"),
}

# secp256k1 constants
P = 0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEFFFFFC2F
N = 0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEBAAEDCE6AF48A03BBFD25E8CD0364141
GX = 0x79BE667EF9DCBBAC55A06295CE870B07029BFCDB2DCE28D959F2815B16F81798
GY = 0x483ADA7726A3C4655DA4FBFC0E1108A8FD17B448A68554199C47D08FFB10D4B8
BECH32_CHARSET = "qpzry9x8gf2tvdw0s3jn54khce6mua7l"
BASE58_ALPHABET = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"


def dsha256(b: bytes) -> bytes:
    return hashlib.sha256(hashlib.sha256(b).digest()).digest()


def point_add(p1, p2):
    if p1 is None:
        return p2
    if p2 is None:
        return p1
    x1, y1 = p1
    x2, y2 = p2
    if x1 == x2:
        if (y1 + y2) % P == 0:
            return None
        lam = (3 * x1 * x1) * pow(2 * y1, P - 2, P) % P
    else:
        lam = (y2 - y1) * pow(x2 - x1, P - 2, P) % P
    x3 = (lam * lam - x1 - x2) % P
    y3 = (lam * (x1 - x3) - y1) % P
    return (x3, y3)


def point_mul(k: int, point=(GX, GY)):
    res = None
    addend = point
    while k:
        if k & 1:
            res = point_add(res, addend)
        addend = point_add(addend, addend)
        k >>= 1
    return res


def base58check_decode(s: str) -> bytes:
    n = 0
    for ch in s:
        n = n * 58 + BASE58_ALPHABET.index(ch)
    raw = n.to_bytes((n.bit_length() + 7) // 8, "big") if n else b""
    pad = 0
    for ch in s:
        if ch == "1":
            pad += 1
        else:
            break
    raw = (b"\x00" * pad) + raw
    payload, chk = raw[:-4], raw[-4:]
    if dsha256(payload)[:4] != chk:
        raise ValueError("Invalid Base58Check checksum")
    return payload


def wif_to_priv_and_pub(wif: str) -> tuple[bytes, bytes]:
    payload = base58check_decode(wif)
    if len(payload) != 34 or payload[0] != 0x80 or payload[-1] != 0x01:
        raise ValueError("Expected compressed mainnet WIF")
    priv = payload[1:33]
    k = int.from_bytes(priv, "big")
    x, y = point_mul(k)
    pub = (b"\x02" if (y % 2 == 0) else b"\x03") + x.to_bytes(32, "big")
    return priv, pub


def bech32_polymod(values):
    GEN = [0x3B6A57B2, 0x26508E6D, 0x1EA119FA, 0x3D4233DD, 0x2A1462B3]
    chk = 1
    for v in values:
        b = chk >> 25
        chk = ((chk & 0x1FFFFFF) << 5) ^ v
        for i in range(5):
            chk ^= GEN[i] if ((b >> i) & 1) else 0
    return chk


def decode_segwit_address(addr: str) -> tuple[int, bytes]:
    al = addr.lower()
    pos = al.rfind("1")
    if pos < 1 or pos + 7 > len(al):
        raise ValueError(f"Invalid bech32 address: {addr}")
    hrp = al[:pos]
    data = [BECH32_CHARSET.index(c) for c in al[pos + 1:]]
    hrp_exp = [ord(x) >> 5 for x in hrp] + [0] + [ord(x) & 31 for x in hrp]
    pm = bech32_polymod(hrp_exp + data)
    witver = data[0]
    if witver == 0 and pm != 1:
        raise ValueError("Invalid bech32 checksum")
    if witver != 0 and pm != 0x2BC830A3:
        raise ValueError("Invalid bech32m checksum")
    # Convert 5-bit to 8-bit
    acc = 0
    bits = 0
    ret = []
    for v in data[1:-6]:
        acc = (acc << 5) | v
        bits += 5
        while bits >= 8:
            bits -= 8
            ret.append((acc >> bits) & 255)
    if bits >= 5 or ((acc << (8 - bits)) & 255):
        raise ValueError("Invalid bech32 padding")
    return witver, bytes(ret)


def address_to_script_pubkey(addr: str) -> bytes:
    if addr.lower().startswith("bc1"):
        witver, prog = decode_segwit_address(addr)
        op_ver = 0x00 if witver == 0 else (0x50 + witver)
        return bytes([op_ver, len(prog)]) + prog
    payload = base58check_decode(addr)
    ver, h = payload[0], payload[1:]
    if ver == 0x00 and len(h) == 20:  # P2PKH
        return b"\x76\xa9\x14" + h + b"\x88\xac"
    if ver == 0x05 and len(h) == 20:  # P2SH
        return b"\xa9\x14" + h + b"\x87"
    raise ValueError(f"Unsupported BTC address format: {addr}")


def rfc6979_sign_der(priv_bytes: bytes, z_bytes: bytes) -> bytes:
    x = int.from_bytes(priv_bytes, "big")
    h1 = int.from_bytes(z_bytes, "big")
    bx = priv_bytes + (h1 % N).to_bytes(32, "big")
    v = b"\x01" * 32
    k = b"\x00" * 32
    k = hmac.new(k, v + b"\x00" + bx, hashlib.sha256).digest()
    v = hmac.new(k, v, hashlib.sha256).digest()
    k = hmac.new(k, v + b"\x01" + bx, hashlib.sha256).digest()
    v = hmac.new(k, v, hashlib.sha256).digest()
    while True:
        v = hmac.new(k, v, hashlib.sha256).digest()
        cand = int.from_bytes(v, "big")
        if 1 <= cand < N:
            r = point_mul(cand)[0] % N
            if r != 0:
                s = (pow(cand, N - 2, N) * (h1 + r * x)) % N
                if s != 0:
                    if s > N // 2:
                        s = N - s  # Low-S canonical (BIP-62)
                    break
        k = hmac.new(k, v + b"\x00", hashlib.sha256).digest()
        v = hmac.new(k, v, hashlib.sha256).digest()

    def der_int(val: int) -> bytes:
        b = val.to_bytes((val.bit_length() + 7) // 8 or 1, "big")
        if b[0] & 0x80:
            b = b"\x00" + b
        return b"\x02" + bytes([len(b)]) + b

    rb, sb = der_int(r), der_int(s)
    return b"\x30" + bytes([len(rb) + len(sb)]) + rb + sb


def varint(n: int) -> bytes:
    if n < 0xFD:
        return bytes([n])
    if n <= 0xFFFF:
        return b"\xfd" + struct.pack("<H", n)
    if n <= 0xFFFFFFFF:
        return b"\xfe" + struct.pack("<I", n)
    return b"\xff" + struct.pack("<Q", n)


def build_signed_p2wpkh_sweep_tx(
    utxos: list[dict],
    dest_address: str,
    fee_sats: int,
    priv_bytes: bytes,
    pub_bytes: bytes,
    own_address: str,
) -> tuple[bytes, int]:
    """Build & sign a BIP-143 P2WPKH sweep transaction sending (total_in - fee_sats) to dest_address."""
    total_in = sum(int(u["value"]) for u in utxos)
    send_sats = total_in - fee_sats
    if send_sats < 546:
        raise ValueError(f"Output below dust after fee: {send_sats} sats")

    _, own_prog = decode_segwit_address(own_address)
    assert len(own_prog) == 20
    script_code = b"\x19\x76\xa9\x14" + own_prog + b"\x88\xac"
    dest_spk = address_to_script_pubkey(dest_address)

    version = struct.pack("<I", 2)
    locktime = struct.pack("<I", 0)
    seq = struct.pack("<I", 0xFFFFFFFD)  # RBF-enabled

    outpoints = b"".join(bytes.fromhex(u["txid"])[::-1] + struct.pack("<I", int(u["vout"])) for u in utxos)
    sequences = seq * len(utxos)
    outputs_bytes = struct.pack("<Q", send_sats) + varint(len(dest_spk)) + dest_spk

    hash_prevouts = dsha256(outpoints)
    hash_sequence = dsha256(sequences)
    hash_outputs = dsha256(outputs_bytes)

    witnesses = []
    for u in utxos:
        outpoint = bytes.fromhex(u["txid"])[::-1] + struct.pack("<I", int(u["vout"]))
        preimage = (
            version
            + hash_prevouts
            + hash_sequence
            + outpoint
            + script_code
            + struct.pack("<Q", int(u["value"]))
            + seq
            + hash_outputs
            + locktime
            + struct.pack("<I", 1)  # SIGHASH_ALL
        )
        sig = rfc6979_sign_der(priv_bytes, dsha256(preimage)) + b"\x01"
        witnesses.append(b"\x02" + varint(len(sig)) + sig + varint(len(pub_bytes)) + pub_bytes)

    raw_tx = (
        version
        + b"\x00\x01"  # segwit marker + flag
        + varint(len(utxos))
        + b"".join(
            bytes.fromhex(u["txid"])[::-1] + struct.pack("<I", int(u["vout"])) + b"\x00" + seq
            for u in utxos
        )
        + varint(1)
        + outputs_bytes
        + b"".join(witnesses)
        + locktime
    )
    return raw_tx, send_sats


def broadcast_btc_tx(raw_hex: str) -> str:
    req = urllib.request.Request(
        f"{MEMPOOL_API}/tx",
        data=raw_hex.encode("ascii"),
        headers={"Content-Type": "text/plain", "User-Agent": "PearlAutoStable/1.0"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return r.read().decode("utf-8").strip()
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"Broadcast HTTP {e.code}: {e.read().decode('utf-8', errors='replace')[:300]}") from e


def run_cycle(args: argparse.Namespace) -> None:
    load_env()
    if not WALLET_PATH.exists():
        raise RuntimeError(f"Dedicated BTC wallet file not found: {WALLET_PATH}")

    w = json.loads(WALLET_PATH.read_text(encoding="utf-8"))
    btc_addr = w["address"]
    dest_key = (args.to or os.getenv("STABLECOIN_ASSET", "usdc-base")).strip().lower()
    recipient = (args.recipient or os.getenv("STABLECOIN_RECIPIENT", "")).strip()
    min_sats = int(args.min_sats or os.getenv("MIN_SWAP_SATS", "35000"))

    if dest_key not in DEST_STABLES:
        raise RuntimeError(f"Unsupported --to '{dest_key}'. Choices: {', '.join(DEST_STABLES.keys())}")
    dest_id, dest_dec, dest_label = DEST_STABLES[dest_key]

    utxos = http_json(f"{MEMPOOL_API}/address/{btc_addr}/utxo", timeout=15)
    confirmed = [u for u in utxos if (u.get("status") or {}).get("confirmed")]
    unconfirmed = [u for u in utxos if not (u.get("status") or {}).get("confirmed")]
    conf_sats = sum(int(u["value"]) for u in confirmed)
    unconf_sats = sum(int(u["value"]) for u in unconfirmed)

    ts = time.strftime("%Y-%m-%d %H:%M:%S")
    print(
        f"[{ts}] Wallet {btc_addr} | confirmed={conf_sats} sats ({len(confirmed)} UTXOs) "
        f"| unconfirmed={unconf_sats} sats | threshold={min_sats} sats"
    )

    if conf_sats < min_sats:
        print(f"  -> Waiting until confirmed balance >= {min_sats} sats.")
        return

    if not recipient and not args.dry_run:
        raise RuntimeError("Set STABLECOIN_RECIPIENT in .env (or pass --recipient 0x...) before live swapping.")
    quote_recipient = recipient or "0x1111111111111111111111111111111111111111"

    # Estimate vbytes for P2WPKH sweep: ~10.5 + 68*n_in + 31 (or 43 for P2TR/P2WSH)
    fees = http_json(f"{MEMPOOL_API}/v1/fees/recommended", timeout=15)
    sat_per_vb = max(1, min(int(fees.get("halfHourFee", 3)), int(args.max_fee_rate)))
    est_vbytes = 12 + 68 * len(confirmed) + 43
    fee_sats = est_vbytes * sat_per_vb
    swap_sats = conf_sats - fee_sats
    if swap_sats < 30000:
        print(f"  -> Net amount after BTC fee ({swap_sats} sats) < 30,000 sats minimum; waiting.")
        return

    deadline = (datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(minutes=45)).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )
    headers = {}
    api_key = os.getenv("NEAR_1CLICK_API_KEY", "").strip()
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    payload = {
        "dry": args.dry_run,
        "swapType": "EXACT_INPUT",
        "slippageTolerance": args.slippage_bps,
        "originAsset": BTC_ORIGIN_ASSET,
        "depositType": "ORIGIN_CHAIN",
        "destinationAsset": dest_id,
        "amount": str(swap_sats),
        "refundTo": btc_addr,
        "refundType": "ORIGIN_CHAIN",
        "recipient": quote_recipient,
        "recipientType": "DESTINATION_CHAIN",
        "deadline": deadline,
    }
    res = http_json(f"{ONECLICK_API}/quote", method="POST", payload=payload, headers=headers, timeout=20)
    q = res.get("quote", res)
    in_usd = float(q.get("amountInUsd", 0))
    out_usd = float(q.get("amountOutUsd", 0))
    out_amt = int(q.get("amountOut", 0)) / (10 ** dest_dec)
    spread_pct = ((1.0 - out_usd / in_usd) * 100.0) if in_usd > 0 else 0.0

    print(
        f"  -> Quote: {swap_sats} sats (${in_usd:.2f}) -> {out_amt:.4f} {dest_label} "
        f"(${out_usd:.2f}, spread={spread_pct:.2f}%, btc_fee={fee_sats} sats @ {sat_per_vb} sat/vB)"
    )

    if spread_pct > args.max_spread_pct:
        print(f"  -> SKIP: spread {spread_pct:.2f}% > max {args.max_spread_pct:.2f}%")
        return

    if args.dry_run:
        print("  -> [DRY-RUN] No transaction signed or broadcast.")
        return

    deposit_addr = q.get("depositAddress")
    if not deposit_addr:
        raise RuntimeError("1Click API did not return depositAddress")

    priv_bytes, pub_bytes = wif_to_priv_and_pub(w["wif_compressed"])
    raw_tx, sent_sats = build_signed_p2wpkh_sweep_tx(
        confirmed, deposit_addr, fee_sats, priv_bytes, pub_bytes, btc_addr
    )
    assert sent_sats == swap_sats
    txid = broadcast_btc_tx(raw_tx.hex())
    msg = (
        f"[BTC->STABLE] Swept {sent_sats} sats (${in_usd:.2f}) -> ~{out_amt:.2f} {dest_label} "
        f"| txid={txid} | deposit={deposit_addr}"
    )
    print("  -> " + msg)
    send_webhook(msg)
    append_jsonl(
        "tax_swaps.jsonl",
        {
            "event": "btc_to_stable_broadcast",
            "txid": txid,
            "deposit_address": deposit_addr,
            "sats_sent": sent_sats,
            "btc_fee_sats": fee_sats,
            "amount_in_usd": in_usd,
            "dest_asset": dest_key,
            "expected_out": out_amt,
            "expected_out_usd": out_usd,
            "recipient": recipient,
        },
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="Auto-convert incoming BTC payouts to USDC via NEAR 1Click")
    parser.add_argument("--to", default=None, choices=list(DEST_STABLES.keys()), help="Target stablecoin (default usdc-base)")
    parser.add_argument("--recipient", default=None, help="Your EVM/Solana recipient address for USDC")
    parser.add_argument("--min-sats", type=int, default=None, help="Minimum confirmed sats before swapping (default 35000)")
    parser.add_argument("--max-fee-rate", type=int, default=20, help="Max BTC fee rate in sat/vB (default 20)")
    parser.add_argument("--max-spread-pct", type=float, default=2.0, help="Skip swap if spread exceeds this % (default 2.0)")
    parser.add_argument("--slippage-bps", type=int, default=100, help="Slippage tolerance bps (default 100)")
    parser.add_argument("--interval", type=int, default=300, help="Poll interval seconds (default 300)")
    parser.add_argument("--once", action="store_true", help="Run once and exit")
    parser.add_argument("--dry-run", action="store_true", help="Check balance and quote without broadcasting")
    args = parser.parse_args()

    while True:
        try:
            run_cycle(args)
        except Exception as e:
            print(f"[ERROR] {e}", file=sys.stderr)
        if args.once:
            break
        time.sleep(args.interval)


if __name__ == "__main__":
    main()
