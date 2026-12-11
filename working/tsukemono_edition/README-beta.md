# Tsukemono Edition β 起動・停止（雛形）

> 状態: βCT（Ohitashi、Debian 12/Python 3.11）へ結線し、実Discord起動スモーク済み
> （2026-12-11、Gateway接続・コマンド同期・約87秒稼働・RSS約78MiB・SIGTERM正常終了）。
> VC入室・ダッキング実検証は未実施。詳細は REPORT.md §11。
> トークンはチャットやGitに書かず、βVM上の `.env` に直接入れること。

## 前提
- β専用VM・β専用SSHユーザー/鍵・β専用Botアプリケーション・β専用DB。
- 本番Botの停止/再起動/設定変更、本番DB書き込みはしない。
- 課金（Stripe/プラン/ブースト/月パス/優先度）には触れない。βは課金不要のテスト構成。

## 依存（TTS系を除外した最小構成案）
既存 `working/requirements.txt` から以下を**入れない**:
`voicevox-core`, `pyopenjtalk`, `torch`, `transformers`, `fugashi`,
`unidic-lite`, `faster-whisper`, `gradio_client`
（いずれも音声合成・読み補正・文字起こし用。Tsukemonoでは不要）

入れる: `discord.py[voice]==2.7.1`, `PyNaCl`, `aiohttp`, `numpy`,
`python-dotenv`, `yt-dlp`（音楽用）, システムの `ffmpeg`。
`discord-ext-voice-recv` はラジオ受信機能を使う場合のみ既存ピン留めを維持
（ダッキングのパケット検知自体は復号不要で voice-recv に依存しない）。

## .env 例（値はVM上で設定。ここに実値を書かない）
```
DISCORD_TOKEN=<beta bot token, VM上でのみ設定>
TSUKEMONO_EDITION=1
TSUKEMONO_DB_PATH=/path/to/beta/tsukemono.db
# Stripe / Control API / 共有DB は無効のままにする（test-bot構成に準拠）
```

## 起動（βCT実績）
```bash
cd ~/tsukemono/repo/working
YOMIAGE_ENV_FILE=$HOME/tsukemono/.env \
YOMIAGE_RUNTIME_DIR=$HOME/tsukemono/runtime \
YOMIAGE_TSUKEMONO=1 \
~/tsukemono/venv/bin/python -u main.py
```
.env には DISCORD_TOKEN（または DISCORD_ACCESS_TOKEN）、
TSUKEMONO_EDITION=1、TSUKEMONO_DB_PATH、CONTROL_API_ENABLED=false、
CCFOLIA_ENABLED=false、OFFICIAL_RADIO_ENABLED=false、RVC_DISABLED=true 等を置く（値はVM上のみ）。

## 起動（統合後・一般形）
1. `INTEGRATION.md` の手順で既存 `working/` へパッチを適用した作業コピーを用意。
2. 起動前に TTS非ロード確認: `python3 -c "import tsukemono.guard as g; g.assert_no_tts_loaded()"`
   （Bot起動経路でも同じassertを通す。失敗したら起動しない）
3. `python3 main.py`（β作業ディレクトリで。systemd化する場合はβ専用ユニット）

## 停止
- プロセスへ SIGINT/SIGTERM。VC切断時にダッキング状態・タイマーは解放される設計。
- 停止しても本番には影響しない（別Bot・別DB・別VM）。

## β検証チェックリスト（実機で確認すること）
- [ ] 対象外部Botと同じVCで共存し、読み上げ中に音楽/環境音が滑らかに下がり戻る
- [ ] OP5で対象BotのSSRCが取れるか、パケット到着検知が働くか（self_deaf=False入室）
- [ ] 対象Botが無音フレームを常時送っていないか（送る場合は推定のみへ切替）
- [ ] 連続メッセージで音量が上下に暴れないか
- [ ] 対象Bot退出・自Bot切断で通常音量へ戻るか
- [ ] 複数VC同時接続時のCPU/メモリ（`bench/bench.py` と実測を比較）
- [ ] 音楽/ラジオ/環境音/効果音/時報(音声)/入室音/パネルが従来通り動くか
- [ ] プラン制限で塞がる音響機能（入室音等）の扱いをユーザーと決める
