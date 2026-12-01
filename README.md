# Pearl (PRL) × SaladCloud `Lowest` 自動選別＆換金ツール一式

SaladCloud の `Lowest`（旧 Batch）ティアで GPU を大量に借り、**損益分岐 TH/s に達しないハズレ個体をコンテナ内から IMDS (`/v1/reallocate`) で即座に自動排除**しつつ、**PRL 相場下落時は外部キルスイッチで自動停止**するための運用パッケージです（Python 3 標準ライブラリのみ・`pip install` 不要）。

---

## ファイル構成

- `docker/Dockerfile` — `nvidia/cuda:12.6.3-runtime` + `krig-miner v1.8.2` を事前同梱（起動時のDLロスゼロ）
- `docker/entrypoint.py` — コンテナ内エージェント。GPU検証（Laptop自動除外）→ リアルタイム相場から損益分岐TH/s算出 → 75秒ウォームアップ＋30秒実測 → 未満なら即 `POST http://169.254.169.254/v1/reallocate` で切り捨て（稼働中の熱ダレ低下も自動切断）
- `config/gpu_profiles.json` — SaladCloud Lowest 各GPUの単価・標準/krigベンチマーク・推奨構成
- `tools/salad_fleet.py` — 採算一覧・GPUクラスUUID自動取得・クォータ確認・複数GPU一括デプロイ・停止/削除 CLI
- `tools/profit_watchdog.py` — 5分ごとの常駐キルスイッチ（赤字圏GPUの自動STOP／回復時自動START＋Webhook通知＋税務ログ）
- `tools/pearl_swap_1click.py` — NEAR Intents 1Click API によるノンカストディアル換金 CLI（`prl1p...` → Base/Arb/ETH/SOL の USDC・ETH・BTC、秘密鍵非保持・税務用 `logs/tax_swaps.jsonl` 自動記録）

---

## 最短5分スタート手順（Salad 登録後）

### 1. `.env` を作成
```powershell
cd C:\Users\User\Documents\株\pearl_salad
Copy-Item .env.example .env
```
`.env` を開き、以下を入力してください：
- `SALAD_API_KEY` / `SALAD_ORG_NAME`（SaladCloud Portal の Settings → API Keys）
- `MINER_IMAGE`（次に push する Docker イメージ名）
- `POOL_WALLET`（**重要：実API確認の結果、NEAR Intents 1Click の PRL ソルバー流動性は時間帯により枯渇するため、下の①または②のプール自動換金を強く推奨**）：
  - **推奨① Kryptex PPS+ リアルタイムBTC自動換金（Lowest短命ノード最強）**: `POOL_URL=stratum+ssl://prl.kryptex.network:8048`, `POOL_WALLET=krxXXXXXX`（Kryptex Mining Username。BTC / ETH / USDC等で出金可能）
  - **推奨② 2Miners 登録不要・自分のBTC/TONプラベウォレット直結**: `POOL_URL=stratum+tcp://prl.2miners.com:1818`, `POOL_WALLET=bc1qあなたのBTCアドレス`（2時間毎に自動換金して直接着金。手数料 $0.20）
  - **ルート③ 生PRL受取**: `prl1p...`（公式 Oyster ウォレット）

### 2. Docker イメージをビルド＆Push
（Docker Hub または GitHub Container Registry へ **Public** で push。SaladCloud から認証なしで高速プルできます）
```powershell
docker build -t yourdockerhub/pearl-salad-miner:latest .\docker
docker push yourdockerhub/pearl-salad-miner:latest
```

### 3. ライブ採算・Salad API 疎通確認
```powershell
# 1) リアルタイム採算＆損益分岐TH/sの確認（APIキー不要）
python tools\salad_fleet.py check-profit

# 2) あなたの組織のGPUクラスUUID＆クォータ確認
python tools\salad_fleet.py list-gpu-classes
python tools\salad_fleet.py quotas
```

### 4. 少額テスト起動 → 状況確認 → スケール
まずは AI 需要が薄く枠を取りやすい `rtx4070ti,rtx4070,rtx3080`＋利益率トップの `rtx4090` を少台数でテスト推奨です。
```powershell
# まず dry-run で送信JSONを確認
python tools\salad_fleet.py deploy --gpus rtx4070ti,rtx4070,rtx3080,rtx4090 --replicas 5 --dry-run

# 本番デプロイ (Lowest ティア)
python tools\salad_fleet.py deploy --gpus rtx4070ti,rtx4070,rtx3080,rtx4090 --replicas 5

# 稼働数・割り当て待ち・推定時間コストを確認
python tools\salad_fleet.py status

# 当たりGPUクラスの台数を増やす / 緊急全停止
python tools\salad_fleet.py scale --gpu rtx4070ti --replicas 50
python tools\salad_fleet.py stop-all
```

### 5. 常駐キルスイッチを起動（別ターミナル）
PRL価格下落や難易度急騰で赤字転落したら該当GPUグループを自動 STOP します。
```powershell
python tools\profit_watchdog.py
```

### 6. 掘った PRL を日本から換金（NEAR Intents 1Click API）
※Kryptex の自動 BTC 換金を使う場合はこの手順不要です。プラベウォレット（`prl1p...`）に貯めた PRL を交換する場合：
```powershell
# 1) 見積り確認 (dry-run)
python tools\pearl_swap_1click.py quote --amount 100 --to usdc-base --recipient 0xYOUR_EVM --refund prl1pYOUR_PRL

# 2) 本番1回限り入金アドレス発行 (--execute)
python tools\pearl_swap_1click.py quote --amount 100 --to usdc-base --recipient 0xYOUR_EVM --refund prl1pYOUR_PRL --execute

# 3) Oysterウォレットから表示された depositAddress にPRLを送金し、着金監視
python tools\pearl_swap_1click.py status --deposit-address prl1pDEPOSIT_ADDR --watch
```
確定結果は自動で `logs/tax_swaps.jsonl` に保存されます。受け取った ETH / BTC / USDC を国内取引所へ送って円転してください。
