# Tsukemono Edition β 実装計画（調査に基づく）

作成: 2026-12-11 / 調査: research-repo.md, research-speaking.md

## 1. 調査結果の要点
- 本体 `working/main.py`(約1565行, 全処理が `__main__` 内) + `working/src/` 約85モジュール。専用Botクラスなし。
- 音声中核 `src/audio_mixer.py:MusicSpeechMixer`: 20ms PCM、background(音楽/ラジオ)/ambient(環境音)/foreground(読み上げ・効果音・入室音・時報)。`configure(music_volume, speech_volume, ducking_volume)` 即時反映=FFmpeg再起動不要。ダッキングは foreground 有無で attack_step=0.20/release_step=0.05 のフレーム遷移。ambient は `AmbientEngine.read(speech_active)` 内で固定0.32倍に自己ダッキング、ミキサー側ゲイン1.0固定。
- 音楽 `music_player.MusicPlayer`、ラジオ `radio_service.RadioManager`、環境音 `ambient_audio.AmbientEngine`(最大3層, MAX_ACTIVE_VCS=32)、入室音 `voice_state_events._schedule_join_sound`、時報 `chime_service.play_hourly_chime`(文面モードはTTS依存)、パネル `music_views/radio_views/ambient_views`、複数VCは guild_id 辞書(1ギルド1VC前提)。
- TTS: 既定 VOICEVOX CORE 同一プロセス(`voicevox_core_tts.VoicevoxCoreTTS`, VVM/ONNXロード)、代替 ENGINE HTTP・軽量OpenJTalk。中心 `voice_service.VoiceService`。他 BERT/RVC(既定無効)/faster-whisper。起動時 main.py が生成。
- UI: `/menu` `/setting` `/personal` `/vote` 集約 + View/Modal。DB: sqlite3生SQL `working/data/bot.db`, `src/user_data_db.py` 約35テーブル。
- 依存: `discord.py[voice]==2.7.1`, `discord-ext-voice-recv` DAVE対応コミットにgitピン, voicevox-core 0.16.4, torch等。Python 3.13前提。
- 欠落: `working/locales/`, `api_server/billing.py`(+config.py/models.py) 不存在 → APIサーバー import不能、UI文言はキー表示になる見込み。全体起動はこのスナップショット単体では未検証。
- 課金所在: `api_server/app.py,store.py`, `src/plan_access.py` 等。**今回は一切変更しない。**

## 2. Speaking検知の可否（research-speaking.md）
- OP5 Speaking は他ユーザー分が user_id+ssrc 付きで届くが意味は speaking mode 通知(SSRC対応付け用)。発話開始/終了の遷移中継は未確認で前提にしない。
- discord.py 本体に他メンバー speaking 公開APIなし。差し込み口は voice ws `_hook` と `VoiceConnectionState.add_socket_listener`(非公開API)。
- DAVE 必須化済み(2026-03-01)。ただし RTPヘッダは平文 → **SSRC一致のパケット到着時刻だけ見る方式は復号・デコード不要でDAVE影響なし**。
- 採用: **メッセージ推定(先行ダッキング) × パケット到着検知(実開始/終了確定・EMA学習) の二段構え**。検知が壊れたら推定のみへ自動フォールバック(§4.5)。自Botは self_deaf=False 入室が必要。

## 3. 方針・流用/無効化
- 流用: MusicSpeechMixer / MusicPlayer / RadioManager / AmbientEngine / 効果音・入室音・時報(音声モード) / 各パネル / guild辞書方式。
- 無効化(Tsukemono起動経路): VoicevoxCoreTTS・LightweightTTS・VoiceService合成・BERT・RVC・whisper・話者選択肢・読み上げキュー投入。import時点で触れないことをテストで証明する。
- 課金: コード不変更。βは課金不要テスト構成(test-bot方式: Stripe/Control API無効・専用DB)。プラン制限で塞がる音響機能(入室音=premium等)はβ検証時の判断点として報告し、勝手に緩和しない。
- スナップショット不完全のため、全体を複製せず「独立パッケージ + 既存ファイルへの最小パッチ案 + 統合手順」形式で実装する。実Discord検証はβVM/トークン到着後。

## 4. 実装物
1. `tsukemono/` 純stdlibパッケージ(discord非依存):
   - settings: §6全項目のdataclass+検証+初期値
   - estimator: 文字数/句読点/改行/URL/絵文字/メンション/コードブロック等から読み上げ時間推定、仮想キュー(上限付き)
   - stats: EMA自動補正(速度/開始遅延/無音間隔/誤差)、対応不明観測の除外、リセット、上限
   - controller: guild毎独立のダッキング状態機械(推定+実測統合、無音判定、余裕時間、退出/異常時復帰、イベント駆動タイマー抽象、切断時解放)
   - packet: RTPヘッダSSRC抽出と到着検知(復号なし)、OP5ペイロード解釈
   - store: sqlite永続化(設定+統計、β専用DBファイル)
   - guard: TTS系モジュール非ロード検証
2. `patched/audio_mixer.py`: upstreamコピーへ外部ダッキング最小追加(音楽/環境音個別量、attack/release秒指定、フレーム単位ランプ、既存挙動互換)。差分を INTEGRATION.md に明記。
3. `tsukemono/discord_adapter.py`: discord.py結線(on_message/on_voice_state_update、OP5 hook、socket listener、ミキサー適用、設定コマンド/パネル雛形)。discord importは遅延。
4. テスト(unittest、依存なし): 推定/キュー/無音/EMA/除外/ランプ/復帰/TTS非ロード/複数VC独立/切断解放/パケット/設定/store/ミキサーパッチ。
5. 計測: シミュレーション(複数VC×推定+制御+PCMミキシング)でCPU/メモリ実測。実機値は未計測と明記しβVM手順を書く。
6. ドキュメント §10全項目 + β起動/停止雛形(env例、トークンはVM側.envのみ)。

## 5. テスト・計測計画
- `python3 -m unittest discover` で全件。既存テストは依存(discord.py等)不足のためこのVMでは実行不可の見込み→理由を明記し、回せる範囲を試す。
- 計測: time/process_time, tracemalloc, resource.getrusage。条件を併記し捏造しない。

## 6. GitHub反映
- ブランチ+PR形式を試みる。書き込み承認で進めなければローカル成果物+反映手順を残す。main直接変更なし。
