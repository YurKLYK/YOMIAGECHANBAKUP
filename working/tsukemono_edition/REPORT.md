# 読み上げちゃん Tsukemono Edition（仮称）β版 開発レポート

作成: 2026-12-11 / 状態: ローカル実装・単体テスト・シミュレーション計測まで完了。**実Discord・βVMでは未検証**（SSH/トークン未提供のため）。本番・課金（Stripe/プラン/ブースト/月パス/優先度）・本番DBには一切触れていない。

作業一式: `~/workspace/goals/yomiagechan-bot-improvement/hidden_files/tsukemono/`
（PLAN.md / research-repo.md / research-speaking.md / tsukemono/ パッケージ / patched/audio_mixer.py / tests/ / bench/ / INTEGRATION.md / README-beta.md）

## 1. 調査結果と流用/無効化の判断
- 本体は `working/main.py`（約1,565行、全処理が `__main__` 内）＋ `working/src/` 約85モジュール。音声中核は自前ミキサー `src/audio_mixer.py:MusicSpeechMixer`（20ms PCM、background=音楽/ラジオ、ambient=環境音、foreground=読み上げ・効果音・入室音・時報）。`configure()` で音量即時変更でき、FFmpeg再起動は元々不要。環境音は `AmbientEngine.read(speech_active)` で固定0.32倍に自己ダッキング。
- 流用: ミキサー／`MusicPlayer`／`RadioManager`／`AmbientEngine`／効果音・入室音・時報（音声モード）／各パネル／guild_id辞書による複数VC。つまり§3の音響機能は既存実装がそのまま土台になる。
- 無効化（Tsukemono起動経路）: VOICEVOX CORE（`VoicevoxCoreTTS`、VVM/ONNXロード）・軽量OpenJTalk・`VoiceService`合成・BERT読み補正・RVC・faster-whisper・話者選択肢・読み上げ投入。統合時の具体箇所12件を INTEGRATION.md に対応表で明記。import時点でTTS系モジュールを一切ロードしないことを `tsukemono/guard.py` のassertとテストで証明済み。
- スナップショット欠落: `working/locales/`、`api_server/billing.py`（+config.py/models.py）が無く、APIサーバーはimport不能・UI文言はキー表示になる見込み。全体起動はこのスナップショット単体では未検証。そのため今回は「独立パッケージ＋既存ミキサーへの最小パッチ＋統合手順」形式で実装した（全体複製はしていない）。

## 2. 実装した機能
- **推定**（§4.1）: 文字数・句読点/改行ポーズ・URL/絵文字/メンション/カスタム絵文字/コードブロック/繰り返し文字の正規化、速度・開始遅延を反映。仮想キュー（上限50、連続投稿は終了予定時刻を積み上げ）。
- **発話検知**（§4.2）: 下記§3の方式。OP5で対象BotのSSRCを学習し、RTPヘッダのSSRC一致パケット到着だけを見る。復号・デコード・音声認識なし、ペイロード保持なし。
- **無音判定**（§4.3）: 閾値（初期0.45秒）未満の無音では戻さない。キューに残りがあれば継続とみなす。
- **自動補正**（§4.4）: EMA（α=0.2）で読み上げ速度・開始遅延・無音間隔・推定誤差を guild×対象Bot ごとに保持。対応が曖昧な観測（複数ジョブに一致）と非現実的な観測（推定比0.25倍未満/4倍超等）は学習から除外。リセット可能。統計は集計値のみで無制限に増えない。
- **フォールバック**（§4.5）: パケット検知が使えない環境でも推定だけでダッキングが完結。内部API接続失敗時は警告ログ＋推定のみへ自動移行（例外で落とさない）。
- **ダッキング**（§5）: 既存 `MusicSpeechMixer` へ最小パッチ（差分約130行、`# Tsukemono:` コメント付き）。音楽/環境音を個別ratioで、attack/release秒指定のフレーム単位（20ms）線形ランプ。既存foregroundダッキングとは二重掛けせず小さい方を採用。FFmpeg再起動なし・再生位置維持。対象Bot退出・切断・コールバック異常・最大ダッキング時間（初期180秒）で通常音量へ復帰。
- **設定**（§6全項目）: 有効/無効、対象Bot、対象チャンネル、基準速度、開始遅延、音楽/環境音ダッキング量、attack/release、無音判定、終了後余裕、自動補正、補正リセット。設定モデル＋sqlite永続化（新規テーブル `tsukemono_settings`/`tsukemono_stats` のみ、既存テーブル不変更）＋既存 `/setting` 集約方式に合わせたView/Modal雛形（管理者チェック付き）。一般ユーザーの発話は判定に使わない（人間のテキストのみ推定入力、Bot発言は除外）。
- **省リソース**（§7）: イベント駆動（ポーリングなし、次期限にtickするスケジューラ）、キュー/統計に上限、VC切断時にタスク・リスナー・フック・状態を解放、複数VCはguildごとに完全独立。TTS依存（voicevox-core/pyopenjtalk/torch/transformers/fugashi/unidic-lite/faster-whisper/gradio_client）をβ依存から除外する構成案を README-beta.md に明記。
- **課金なしテスト構成**（§9）: test-bot方式（Stripe/Control API/共有DB無効・専用DB）を前提とし、課金コードは変更・削除していない。

## 3. 外部Bot発話検知方式（可否と根拠）
- **OP5 Speakingは「発話開始/終了イベント」としては使えない**。他ユーザー分が user_id+ssrc 付きで届くが、意味はspeaking mode通知で公式用途はSSRC↔user_id対応付け。遷移（1→0→1）が中継されるかは未確認で、前提にしていない（research-speaking.mdに根拠URL付き）。
- discord.py本体に他メンバーspeakingの公開APIはない。差し込み口は voice ws `_hook` と `add_socket_listener`（非公開APIのため、防御的接続＋失敗時フォールバック＋バージョンpin前提）。
- DAVE（E2EE）は2026-03-01から必須化済みだが、**RTPヘッダは平文**なのでSSRC到着検知は復号不要でDAVE影響なし。負荷は50pkt/秒のヘッダ比較のみ。
- 採用方式: **メッセージ推定（先行ダッキング）× パケット到着検知（実開始/終了確定・EMA学習）の二段構え**。
- 限界（正直に）: 終了検知は末尾無音＋無音閾値分遅れる／対象Botが無音フレームを常時送信する場合はパケット検知が破綻し推定のみになる／自Botは `self_deaf=False` 入室が必要（見た目が変わる）／内部API依存。未確認6項目はβ検証リスト化済み。

## 4. 推定アルゴリズム
`duration = 有効文字数 / 文字毎秒 + ポーズ`。初期速度7.0文字/秒、開始遅延0.8秒。
URL=6文字、メンション/チャンネル=4文字、絵文字=1文字、カスタム絵文字=名前（最大8）、コードブロック=最大20文字、同一文字の長runは減衰、Markdown記号は除外。ポーズ: 。！？=0.35秒、、=0.15秒、改行=0.30秒、…=0.30秒。最小0.4秒・最大180秒。自動補正で速度と遅延が実測に寄っていく。

## 5. 設定項目と初期値
| 項目 | 初期値 |
|---|---|
| 有効 | True（ただし対象Bot未設定では動作しない） |
| 対象Bot / 対象チャンネル | 未設定 / 全チャンネル |
| 基準読み上げ速度 | 7.0 文字/秒 |
| 読み上げ開始遅延 | 0.8 秒 |
| 音楽ダッキング量 | 通常の0.35倍 |
| 環境音ダッキング量 | 通常の0.32倍（既存AmbientEngineと同値） |
| 音量低下時間 / 復帰時間 | 0.15 秒 / 0.8 秒 |
| 無音判定時間 | 0.45 秒 |
| 終了後の余裕時間 | 0.6 秒 |
| 自動補正 | 有効 |

## 6. テスト結果
- 新規単体テスト **29件すべて合格**（`python3 -m unittest discover -s tests`、依存なし）。内訳: 推定（速度/句読点/URL/絵文字/コード/繰り返し）、仮想キュー連続投稿、キュー上限、無音判定、短い無音で暴れない、対象Bot退出/切断/異常時復帰、複数VC独立、EMA学習、曖昧観測の除外、RTP/OP5解析、設定/永続化、TTS非ロード証明。
- ミキサーパッチは discordスタブ＋numpy実物で動作確認済み（従来foregroundダッキング互換、外部ダッキングで音楽+環境音がattack 0.15秒で低下しrelease 0.8秒で単調復帰、二重掛けなし、cleanupリセット）。
- アダプタはフェイク環境で確認済み（メッセージフィルタ、OP5 SSRC学習、対象SSRCのみ反応、退出/切断処理、内部API欠落時フォールバック、実controller結合）。
- **既存テストはこのVMでは未実行**: ローカルにチェックアウトが無く、discord.py/pytestも未導入のため。既存失敗（221 passed/28 failed、locales/billing欠落起因）との区別は、βVMで依存を入れた後に再実行して確認すること。新規テストは既存コードを変更していないため、既存失敗を増やす要素はない。

## 7. CPU・メモリ計測（実測、条件付き）
ローカルVM（Python 3.12.3）でのシミュレーション。**実Discord・実VCの値ではない。**
- 推定: 57,353 msg/秒（17.4µs/msg）
- 制御（推定+パケット50/秒+tick、60秒シミュレーション）: 1VC=1コアの0.03%、10VC=0.18%、32VC=0.53%、100VC=1.63%。メモリ増分は100VCでも約181KiB（tracemalloc peak）
- PCMミキシング3レイヤー（既存方式相当）: 1VCあたり1コアの0.24%
- プロセス最大RSS 32.1MiB（インタプリタ+numpy込み。Bot全体の値ではない）
- 未計測: 実Bot全体のRSS/CPU、TTS有無の実差分、同時VC接続数の上限。βVMで「TTS版と同条件でN VC接続し `ps`/cgroupで比較」する手順を README-beta.md のチェックリストに入れた。VOICEVOX COREのモデル/ONNXをロードしない分だけメモリが減るはずだが、数字は実測するまで主張しない。

## 8. 確認できた問題点・未実装
- スナップショット欠落（locales/billing等）により全体起動・既存UI実描画は未検証。設定UIは構文確認のみ。
- main.pyへの実結線（TTS初期化スキップ12箇所、イベント結線、入室経路すべてで self_deaf=False）は手順書化までで、実コード適用はβVM/統合時。ミキサー取得方法は実コード確認が必要。
- OP5遷移中継・対象Botのパケット挙動・OP15（Media Sink Wants）実効性は未確認。
- プラン制限で塞がる音響機能（入室音=premium等）は、課金に触れない方針のため未緩和。βでどう扱うかは要判断（下記）。
- 時報の文面モードはTTS依存のため、Tsukemonoでは音声モードのみ維持（文面は無効化対象）。
- ラジオ受信（voice-recv）は既存ピン留め維持が前提で、Tsukemono側では未検証。

## 9. β版の起動・停止
README-beta.md 参照。要点: β専用VM/ユーザー/鍵/Bot/DB、トークンはVM上の `.env` のみ、TTS系依存を入れない、起動前にTTS非ロードassert、停止はSIGINT/SIGTERM。β検証チェックリスト付き。

## 10. Codex統合時の注意事項
- 課金・プラン・ブースト・月パス・優先度・本番DB統合は今回一切変更していない。統合時も `tsukemono_settings`/`tsukemono_stats` は新規テーブルのまま扱い、既存テーブルへ混ぜないこと。
- ミキサーパッチは既存挙動互換（外部ダッキング未使用時は従来通り）。foregroundと外部が同時のとき環境音は「エンジン自己ダッキング0.32×外部ratio」になる点に注意（INTEGRATION.md明記）。
- discord.py内部API（`_hook`/`add_socket_listener`）依存箇所はアダプタ内に隔離済み。discord.py更新時はここだけ再検証すればよい。
- 設定UI文言は locales 欠落問題と切り離してある（日本語直書き雛形）。i18nへ寄せる場合はキー追加が必要。
- ロールバックはパッチ差し戻し＋パッケージ除去のみで可能（既存DB・課金に痕跡なし）。

## 11. βCT（Ohitashi）結線・起動スモーク結果（2026-12-11夜、実測）

状態更新: 上記「実Discord・βVMでは未検証」は以下で一部解消。VC入室・ダッキング実検証は未実施（次回セッション）。

### 取得・転送
- GitHubコネクタで branch `tsukemono-edition-beta`（commit 1e708f2）から `working/`＋`test-bot/` の176ファイル・4,312,879バイトを取得し、βCT `~/tsukemono/repo/` へ転送（CT側176ファイル確認）。`production-1/` は本番系のため取得対象外。秘密情報・DB・モデル・2MiB超ファイルは無く、除外は0件。
- ローカル取得物: `hidden_files/tsukemono/repo-fetch/`（取得前原本は `repo-pristine/`、棚卸しは `inventory.json`、取得スクリプトは `fetch_repo.py`）。

### 依存（CT venv `~/tsukemono/venv`、Python 3.11.2）
- 導入: discord.py[voice]==2.7.1、discord-ext-voice_recv==0.5.3a181（既存gitピン、ラジオ開始機能維持のため）、PyNaCl==1.5.0、aiohttp==3.14.3、numpy==2.4.6、python-dotenv==1.2.3、yt-dlp==2026.8.19、requests==2.34.2（main.pyの通常モードimport互換のため残置。Tsukemonoモードではimportしない）、pytest==9.2.0（テスト用）。
- 除外（未導入を確認）: voicevox-core、pyopenjtalk、torch、transformers、fugashi、unidic-lite、faster-whisper、gradio_client。
- libopus はシステムにあり `discord.opus.load_opus` 成功を確認。

### 結線（CT上・ローカル作業コピー共通、差分は repo-pristine との diff で把握可能）
- `working/tsukemono/` パッケージ配置（`voice_stub.py` 新規追加）、`src/audio_mixer.py` をパッチ版に差し替え。
- `main.py`: `YOMIAGE_TSUKEMONO`/`TSUKEMONO_EDITION` でモード判定（環境変数→.envファイルの順に確認）。Tsukemono時は gradio_client/requests と TTS系srcモジュール（voicevox_core_tts/lightweight_tts/voice_service/voice_message_transcriber/tts_cache）を import せず、TTSバックエンド4種を生成せず、話者選択肢は空、`voice_playback` は `TsukemonoVoicePlayback` スタブ（合成なし・intro音声のみenqueue・join音等の別経路は従来通り）、sync_cog/ccfolia_keys_cog を読み込まず、遅延案内音声の事前生成をスキップ。`on_message`/`on_voice_state_update` からダッキングマネージャへ結線し、`/tsukemono` 設定コマンドを追加。起動時に `assert_no_tts_loaded()` を通す。
- `src/voice_connection.py`: 接続の単一チョークポイントで Tsukemono時 `self_deaf=False` を明示し、接続成功/再利用/移動後に attach コールバックを呼ぶ（全入室経路に効く）。
- `src/config.py`: `YOMIAGE_ENV_FILE` を尊重し、トークン環境変数名 `DISCORD_TOKEN` をフォールバックとして受理（値は出力しない）。
- 課金コード（plan_access/free_plan_grants/api_server等）は無変更。入室音（premium機能）は、βではBot管理者（既定の管理者ID）が設定する限り管理者プランで通る見込みで、課金緩和はしていない（非管理者のpremium制限は従来通り）。
- 注意: リポジトリ内 `working/AGENTS.md` は通常作業を `migration-work/` で行う旨を定めるが、今回はβ結線の明示指示に基づき作業コピーの `working/` 直下へ適用した。本番Botの再起動は行っていない（βBotのスモーク起動のみ）。

### テスト（CT上、実測）
- Tsukemono単体29件: beta-src・repo内コピーとも全合格。
- 既存テスト: `pytest tests --ignore=tests/test_congestion_policy.py` で **224 passed / 28 failed / 6 subtests passed**（141.5秒）。失敗は locales 欠落による `ui.xxxx` キー文字列 assert 不一致が主因（代表例で確認済み）で、既存失敗と同種。test_congestion_policy は cryptography/fastapi＋api_server.billing/config 欠落で収集エラー（既知）。前回221成功との差は収集範囲の違いによるもので、新規失敗は確認されなかった。

### 起動スモーク（実Discord、βBot）
- 2026-12-11 22:19:52 JST 起動 → Gateway接続（22:19:55）→ コマンド同期確認（global commands: menu / personal / setting / tsukemono / vote）→ 約87秒稼働 → SIGTERMで正常終了（restart_state保存ログあり）。
- RSS 80,004 kB（約78MiB、6スレッド、待機時CPU 0.0%表示）。TTS系モジュールは import 時点でロード無し（guard通過、`loaded_tts_modules=[]`）。
- 公式ラジオは β設定（OFFICIAL_RADIO_ENABLED=false）により無効化ログが出るが、これは想定通り。テストギルドへのメッセージ送信はしていない。
- 未検証: VC入室、self_deaf=False の実挙動、OP5 SSRC学習、パケット検知、ダッキングの聞こえ方、音楽/ラジオ/環境音の実再生、複数VC、対象Bot退出時復帰、実VC時のCPU/メモリ。

### 次回実Discord検証セッション手順
1. βBotを起動する（CT上、`YOMIAGE_ENV_FILE=~/tsukemono/.env`、`YOMIAGE_RUNTIME_DIR=~/tsukemono/runtime`、`YOMIAGE_TSUKEMONO=1`、venvのpythonで `repo/working/main.py`。`python -u` 推奨＝printがバッファされない）。
2. テストギルドで `/tsukemono` を開き、対象外部読み上げBotのIDと対象テキストチャンネルを設定する（管理者権限が必要）。
3. ユーザーと外部読み上げBotが同じVCに入り、βBotを音楽/環境音モードで入室させる（self_deaf=False で入るため、Botのスピーカーミュートが解除された見た目になる点を確認）。
4. テキストチャンネルへ通常文・長文・連続投稿を送り、外部Botの読み上げ中に音楽/環境音が下がり、終了後に滑らかに戻るか聞く。短い無音で戻らないか、連続投稿で暴れないかも確認。
5. 外部Botを退出させ、音量が通常へ戻るか確認。βBot切断・再入室でも確認。
6. ログ（`~/tsukemono/runtime/logs/yomiage.log`）で SSRC学習・パケット検知・フォールバック警告の有無を確認し、閾値（無音判定0.45秒等）と attack/release を一緒に微調整する。
7. 可能なら複数VC同時接続で `ps`/cgroup のCPU・メモリを記録する。

### 結線調査の追補反映
- `guild_tts_manager` はモジュールからインスタンスへ同名で上書きされるため、ミキサー登録簿参照用に `guild_tts_manager_module` を退避し、音楽/環境音ミキサーに加えてラジオ受信 `listener_mixers` もダッキング対象に含めた。閉じたミキサーは除外する。
- 既存スナップショットで `/setting` が `create_settings_view(..., congestion_observer=..., application_id=...)` と受け側シグネチャ不一致により TypeError になる問題を確認し、`src/settings_views.py` 側に任意引数を追加して解消した。
- 同一VCへの移動要求でも attach 通知を出すようにし、on_ready 時点で既に接続済みのVCにも attach する。拡張ロード後にも TTS非ロードassertを再実行する。
- 残る観察項目: ダッキング中に新規ミキサーが生成された場合、次のgain遷移までそのミキサーへダッキングが掛からない可能性、discord.py自動再接続で内部接続が差し替わった場合の再フック、ラジオ配信元ギルドで voice-recv sink と socket listener が同居するケース。

### 設定画面の統合（2026-12-12）
- メニュー「設定」から開く統合設定画面に、自動音量調整・サーバー設定
  （8項目）・個人設定（表示言語・メニューボタン）を集約。カテゴリ遷移は
  同一メッセージの編集で、各セクションに「設定トップ」への戻り導線あり。
- `/tsukemono`・`/setting`・`/personal` は各セクションへのエイリアスとして
  維持。非管理者の `/setting` は従来どおり自分のラジオ局パネル。
- 実Discordでの実表示・操作感は未検証（ゆうの目視確認待ち）。
