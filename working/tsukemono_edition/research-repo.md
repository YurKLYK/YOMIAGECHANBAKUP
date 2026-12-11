# YOMIAGECHANBAKUP リポジトリ調査（読み取り専用）

- 対象: `YurKLYK/YOMIAGECHANBAKUP`（テスト用スナップショット、本番ではない）
- 調査日: 2026-12-11
- 方法: GitHub コネクタの読み取りツール `get_file_contents` / `search_code` のみ。書き込み・PR・issue 作成なし。`.env` 実ファイルは取得していない（`.env.example` も中身は読んでいない）。秘密情報は本書に記載しない。
- 参照リビジョン: ルート一覧の URL に現れた `f1d18ab3e8c6dd22e9cac3f537736c8da6277d1c`
- 注意: `search_code` は `stripe` / `billing` / `locales` のいずれも `total_count: 0, incomplete_results: true` を返し使えなかったため、所在確認はディレクトリ一覧＋取得したファイル本文の検索で行った。取得できなかったものは「未確認」と明記する。

## 1. ルート構成・主要ディレクトリ/モジュール

ルート直下は以下だけ（`README.md` によればコードスナップショット置き場で、実行時秘密情報・DB・ログ・キャッシュ・ホスト固有設定は除外され、デプロイや再起動はしない）。

```
.github/       ci-workflow.yml, dependabot.yml, requirements-ci.txt
README.md
production-1/  1号機本番ディレクトリのスナップショット（main.py, src/, second-bot/, assets/, AGENTS.md, requirements.txt, pyproject.toml）
test-bot/      README.md, .env.example（テスト専用Bot構成の説明）
working/       現行 migration-work のスナップショット（未コミット作業含む、混雑機能は開発中）
```

以下は原則 `working/` 配下を対象とする（`production-1/` はほぼ同構成で、`working/` にだけ `api_server/`・`tests/`・`tools/`・`site-static/`・`site-static-source/`・各種計画/監査 `.md`・`src/email_reporter.py` がある）。

`working/` 直下:

- `main.py`（約1,565行）: Bot 本体エントリポイント（§2）
- `requirements.txt`, `pyproject.toml`（ruff / pyright 設定のみ、依存定義なし）, `.gitignore`
- `AGENTS.md` ほか計画・監査ドキュメント: `ARCHITECTURE-REFACTOR-PLAN.md`, `AUDIO-PERFORMANCE-INVESTIGATION.md`, `CONGESTION-MANAGEMENT-PLAN.md`, `CONGESTION_IMPLEMENTATION_STATUS.md`, `CUSTOM-EMOJI-AUDIT.md`, `FAULT-TOLERANCE-AUDIT.md`
- `src/`（Python モジュール約85ファイル＋`cogs/` サブパッケージ＋JSON 2件＋`BGMORE-LICENSE.txt`）
- `api_server/`: `app.py`, `congestion.py`, `performance.py`, `store.py` の4ファイルのみ（§9 の欠落参照）
- `assets/ambient/`: 環境音素材 `.opus` 15件＋`manifest.json`＋`ATTRIBUTION.md`
- `second-bot/`: `run.py`, `.env.example`（2号機用ランチャ、§2）
- `site-static/`, `site-static-source/`: 静的サイト（中身は未確認）
- `tests/`: テスト19ファイル（§7）
- `tools/`: `apply_api_staged.sh`, `audit_production_release.py`, `build_api_deploy_bundle.py`

`working/src/` の主要モジュール（機能別）:

- 音声コア: `audio_mixer.py`, `guild_tts_manager.py`, `voice_service.py`, `voice_connection.py`, `voice_state_events.py`, `deferred_audio.py`, `audio_compression.py`, `audio_quality.py`, `audio_upload_service.py`, `media.py`
- 音楽: `music_player.py`, `music_service.py`, `music_views.py`, `bgmore_loop.py`, `niconico_audio.py`, `cogs/music_prefix_cog.py`
- ラジオ: `radio_service.py`, `radio_views.py`
- 環境音・時報・効果音系: `ambient_audio.py`, `ambient_views.py`, `chime_service.py`, `server_audio_commands.py`, `message_events.py`（音声トリガー再生）
- TTS: `voicevox_core_tts.py`, `lightweight_tts.py`, `tts_cache.py`, `tts_text.py`, `tts_timing.py`, `tts_fallback_views.py`, `bert_pronunciation.py`, `pronunciation_dictionary.py`（＋`.json`）, `pronunciation_feedback_views.py`, `romaji_reading.py`, `voice_message_transcriber.py`
- UI/メニュー: `entry_commands.py`, `event_handlers.py`, `voice_views.py`, `menu_handlers.py`, `menu_button_config.py`, `menu_customization_views.py`, `settings_views.py`, `personal_settings_views.py`, `autojoin_views.py`, `admin_views.py`, `admin_service.py`, `announcement_views.py`, `language_views.py`, `pinned_menu_service.py`, `pinned_menu_views.py`, `speaker_pages.py`, `global_dictionary_views.py`, `ccfolia_key_views.py`, `custom_emojis.py`（＋`custom_emoji_profiles.json`）, `i18n.py`, `interaction_errors.py`, `discord_markdown.py`, `system_message_format.py`
- DB/設定/基盤: `config.py`, `paths.py`, `db_core.py`, `user_data_db.py`（約3,472行）, `user_data_schema.py`, `settings_db_bridge.py`, `remote_db.py`, `control_api_sync.py`, `dashboard_service.py`, `dashboard_snapshot.py`, `plan_access.py`, `free_plan_grants.py`, `background_tasks.py`, `restart_state.py`, `rate_limiter.py`, `logging_setup.py`, `checker.py`, `command_timer.py`, `timer_utils.py`, `trigger_permissions.py`
- 監視/混雑: `performance_monitor.py`, `performance_events.py`, `congestion_monitor.py`, `congestion_policy.py`, `anomaly_reporter.py`, `email_reporter.py`
- その他機能: `ccfolia_commands.py`, `ccfolia_service.py`, `ccfolia_webhook.py`, `earthquake_service.py`, `letter_service.py`, `cogs/feedback_cog.py`, `cogs/sync_cog.py`, `cogs/ccfolia_keys_cog.py`

## 2. エントリポイントと起動経路、Botクラス構成

- 本体: `working/main.py`。モジュール直下は import のみで、実処理はすべて `if __name__ == "__main__":` ブロック内（約1,490行）に書かれている。専用の Bot サブクラスは無く、discord.py の `commands.Bot`（シャード数>1 のとき `commands.AutoShardedBot`、`shard_count`/`shard_ids=[config.discord_shard_id]` で1ホスト1シャード）をその場で生成する。`command_prefix=("y!", "!")`, `help_command=None`, `intents=discord.Intents.all()`（ただし `members=False`, `presences=False`）, `allowed_mentions=discord.AllowedMentions.none()`。
- 起動経路（`main.py` の `__main__` 内、順序）:
  1. `os.umask(0o077)`、`logging_setup.configure_logging()`
  2. `config = config.Config()`（`src/config.py` の `Config`。`load_dotenv(working/.env)` して環境変数を読む。`YOMIAGE_ENV_FILE` は `src/custom_emojis.py` だけが参照し、`Config` 自体は常に `working/.env` を読む点に注意）
  3. `user_data_db.init_db()`、`paths.ensure_runtime_directories()`
  4. TTS 初期化: `config.tts_backend == "core"` なら `voicevox_core_tts.VoicevoxCoreTTS(config)`、軽量TTS有効なら `lightweight_tts.LightweightTTS()`、音声メッセージ有効なら `voice_message_transcriber.VoiceMessageTranscriber(config)`、RVC 有効時のみ `gradio_client.Client` 接続（§4）
  5. `guild_tts_manager.guild_tts_manager()`（クラス名も小文字のまま）、`performance_monitor.PerformanceMonitor`、`congestion_monitor.CongestionObserver` / `CongestionAdmission`（Control API 有効時）、古い WAV 掃除 `cleanup_stale_wavs`
  6. 状態辞書の初期化: `music_players = {}`（guild_id → `MusicPlayer`）、`music_mode_guilds`, `mixed_mode_guilds`（set）、`pending_autojoin_choices`, `pending_setting_uploads`、各種 `rate_limiter.SlidingWindowLimiter`
  7. 話者選択肢構築 `build_speaker_choices()`（§4）、ffmpeg / yt-dlp のパス探索（`shutil.which`＋Windows の候補パス、`paths.find_executable("yt-dlp")`）
  8. `free_plan_grants.FreePlanGrants(paths.DB_PATH)`、`plan_access.PlanAccessStore`、`voice_service.VoiceService(...)` 生成＋TTSキャッシュ初期化（`asyncio.run`）
  9. Bot 生成、`radio_service.RadioManager(...)` 生成、`get_music_player(guild_id)` 等のクロージャ群、コマンド/イベント関数の定義
  10. `event_handlers.register_event_handlers(client, tree, on_ready, on_voice_state_update, on_message, on_app_command_error, on_error)` で登録し、最後に `client.run(<トークン>)`
- `on_ready` 内: 性能監視開始、拡張ロード（`client.yomiage_extensions = ("src.cogs.sync_cog", "src.cogs.music_prefix_cog", "src.cogs.ccfolia_keys_cog")`。`feedback_cog` は import されるが拡張リストには無い）、永続 View の `client.add_view(...)`、Control API 同期タスク、時報ループ（`background_tasks.hourly_chime_loop`）、タイマーループ、再起動後の VC 復元（`restart_state.restore_voice_connections`）、`tree.sync()`（初回のみ）、公式/プレイリストラジオ開始（`radio_manager.start_official()`, `start_playlist_radios()`）、CCFOLIA API 起動（有効時）。
- 2号機: `working/second-bot/run.py` が `second-bot/.env` を検証して読み込み、`YOMIAGE_ENV_FILE` / `YOMIAGE_RUNTIME_DIR` を設定し `runpy.run_path(working/main.py, run_name="__main__")` で同一実装を別アプリケーションとして起動する。
- API サーバー: `working/api_server/app.py` は FastAPI（`create_app` 相当のファクトリ＋`lifespan`）。ただし §9 の欠落モジュール import があるため、このスナップショット単体では import できない。起動コマンド（uvicorn 等）は未確認。

## 3. 音声ミキシング/音楽/ラジオ/環境音/効果音/時報/入室音/パネル/複数VC/音量

### 3.1 ミキサー本体: `working/src/audio_mixer.py`

- 自前ミキサー。`PCMVolumeTransformer` はミキサー経路では使わず、PCM サンプルに直接ゲインを掛ける。
- `class MusicSpeechMixer(discord.AudioSource)`: 1ギルド分。`is_opus()` は `False`（PCM 前提、Opus ソースは `TypeError`）。フレームは `PCM_FRAME_BYTES = 3840`（20ms / 48kHz / stereo / s16le）。
  - レイヤー: background（音楽/ラジオ受信）1本 `set_background(source, after)` / `clear_background` / `pause_background` / `resume_background`、ambient 1本 `set_ambient(source)` / `clear_ambient`、foreground（読み上げ・効果音等）優先度付きキュー `enqueue_foreground(source, after, overlap=False, max_queue_size=50, priority=0)` / `clear_foreground`。`overlap=True` の foreground は `_foreground_overlays` として同時再生される。
  - `configure(music_volume, speech_volume, ducking_volume)`: 各値を 0.0〜2.0 にクランプ（ducking は music_volume 以下）。再生中の呼び出しで即時反映され、FFmpeg 再起動は不要。
  - ダッキング: `_next_music_gain(speech_active)` が foreground の有無で目標ゲイン（`ducking_volume` / `music_volume`）へ `attack_step=0.20` / `release_step=0.05` ずつフレーム単位で滑らかに遷移。
  - `read()`: foreground 群＋background＋ambient を読み、`mix_pcm_frames(frames, gains)` で合成。ambient のゲインは 1.0 固定（音量は ambient 側で処理、§3.4）。background のみでゲイン 1.0 のときは無加工で素通し。無音時はゼロフレームを返し続ける（ミキサーは張り付いたまま）。
  - 合成 `mix_pcm_frames(frames, gains=None)`: NumPy で `np.trunc(samples * gain)` を int32 に積算し `np.clip(-32768, 32767)`。旧 `_mix_pcm_frames`（array 版、Python ループ）も残っている。
  - PCM タップ: `register_pcm_tap(guild_id, callback)` / `unregister_pcm_tap` / `has_pcm_tap` / `_emit_pcm_tap`。最終ミックス PCM を消費せず観測できる（ラジオ放送への転送に使用）。
- スレッド前提: `read()` は discord.py の送信スレッドから呼ばれ、`threading.RLock` で状態を守り、ソース I/O 中はロックを保持しない設計（コメント明記）。

### 3.2 foreground キュー管理: `working/src/guild_tts_manager.py`

- `class guild_tts_manager`。モジュールレベルの辞書 `mixer_dict` / `blocked_mixer_dict` / `speech_mixer_dict` / `queue_dict` / `active_dict`（いずれも guild_id キー）で複数 VC を管理。
- `register_mixer(guild_id, mixer)`（読み上げを混ぜてよい音楽/ラジオ用ミキサー）、`block_mixer(guild_id, mixer)`（混ぜないモード。`allow_blocked=True` のときだけ foreground 投入可）、`unregister_mixer`。
- `enqueue(voice_client, guild, source, cleanup_paths=(), overlap=False, priority=0, allow_blocked=False, speech_volume=None)`:
  - 登録済みミキサーがあればその `enqueue_foreground` へ。
  - 無ければ通常キュー経路。ここでだけ音量調整に `discord.PCMVolumeTransformer(source, volume=volume)` を使う（`volume != 1.0` のとき。既定は `user_data_db.get_guild_mix_settings(guild.id)["speech_volume"]`）。
  - `overlap` 指定・既存 speech ミキサーあり・PCM タップありの場合は、音楽なし（`music_volume=0.0, speech_volume=1.0, ducking_volume=0.0`）の `MusicSpeechMixer` を `speech_mixer_dict` に作って `voice_client.play` し、そこへ投入する。つまり読み上げ単体でも状況によりミキサー経路になる。
  - 通常キューは `play(voice_client, guild_id, queue)` が `voice_client.play(source, after=...)` で1件ずつ再生し、after から次をスケジュール。
- `clear(guild_id, voice_client=None)` でキュー破棄・一時ファイル掃除。

### 3.3 音楽再生: `working/src/music_player.py` / `music_service.py` / `music_views.py`

- `class MusicPlayer`（guild ごとに1個、`main.py` の `music_players` 辞書＋`get_music_player(guild_id)` で生成。`on_track_start` コールバックで曲名アナウンス）。
  - 解決: `resolve(query)`, `add(query)`, `add_query(query)`, `add_search_results`、YouTube プレイリスト/ミックス、Spotify（oEmbed＋検索置換）、Apple Music（lookup＋検索置換）、ニコニコ（`src/niconico_audio.py`）対応。yt-dlp をサブプロセスで使う（`_extract_music_json`）。
  - 再生: `bind(voice_client, mixing_enabled=False, mix_settings=None)` が `MusicSpeechMixer` を生成/再利用し `voice_client.play(mixer, after=self._mixer_stopped)`。`configure_mix(settings)` → `mixer.configure(**settings)` で音量即時変更（FFmpeg 再起動なし）。`set_mixing_enabled(enabled)` は `tts_manager.register_mixer` / `block_mixer` の切替。
  - トラック開始 `_start_track(track, mixer, token, local_path=None, ...)`: `discord.FFmpegPCMAudio(stream_url or local_path, executable=ffmpeg_path, before_options=..., options="-vn")` を作り `mixer.set_background(source, after=...)`。ストリームには再接続系 `before_options`（`-reconnect 1` 等）。シームレスループ時は `-filter_complex` の `atrim`/`aloop`/`concat` で1プロセス内ループ（`bgmore_loop.py` の解析、`enable_seamless_loop`）。
  - 操作: `pause()` / `resume()`（ミキサーの background pause/resume）、`skip()`, `stop()`, `close()`, `set_loop_mode` / `cycle_loop_mode`, `cycle_quality_mode`, `snapshot()` / `restart_snapshot()` / `restore_restart_snapshot()`（再起動復元）。
  - `_MusicSource(discord.AudioSource)` が FFmpeg ソースを包みフレーム数・失敗を記録。`MusicTrack` データクラス。
- コマンド/ハンドラ: `music_service.create_music_handlers(...)` 内の `music_join_command`, `music_mix_join_command`, `music_mix_settings_command(music_volume, speech_volume, ducking_volume)`（% → /100 して DB 保存＋反映）, `music_play_command`, `music_queue_command`, `music_pause/resume/skip/loop/seamless/quality/stop/leave_command`, `music_command`（パネル表示）、`announce_now_playing`。
- パネル: `music_views.create_music_view(...)` 内の `class MusicMenuView(discord.ui.View)`、`MusicSelect`、`MusicPlayModal`, `ModeStartModal`, `MixSettingsModal`（音楽/読み上げ/ダッキング音量を % 入力）, `SearchCountModal`。
- プレフィックス: `src/cogs/music_prefix_cog.py` に `p` / `pause(pa)` / `resume(r)` / `skip(s)` / `stop(st)` / `queue(q)` / `loop(l)` / `leave(disconnect,d,lv)`。

### 3.4 ラジオ: `working/src/radio_service.py` / `radio_views.py`

- `class RadioManager`: 放送局（ギルドVCの受信音声を他ギルドへ配信）とプレイリスト局（公式局含む）を管理。`start(interaction)` / `stop(guild_id)` / `listen(interaction, station_id, mix_reading=False)` / `leave(guild_id)` / `detach_listener(guild_id)`、`start_official()`, `start_playlist_radios()`, `create_playlist_radio` 等。
- 受信: `discord-ext-voice-recv` の `voice_recv.AudioSink` サブクラス `_RadioSink`（`wants_opus()=True`、自前 `OpusDecoder` でデコードし壊れたフレームを落とす）。Bot 自身の出力は `audio_mixer.register_pcm_tap` 経由で `_FrameHub.push(-1, pcm)` に入る想定（user_id=-1 はゲイン1.0固定のコメントあり）。
- `class _FrameHub`: 専用スレッド `radio-pcm-hub` が20ms周期で入力フレーム群を `mix_pcm_frames(active, gains)` 合成（人間の声にだけ `vc_volume` ゲイン）。購読者ごとに品質/エフェクト別にレンダリングして bounded queue（maxsize=10）へ配る。`subscribe_with_quality(listener_id, quality_mode)`, `set_subscriber_quality`。
- ラジオ風エフェクト（自前 DSP）: `_BroadcastRadioFilter`, `_AMRadioFilter`, `_FMRadioFilter`, `_ShortwaveRadioFilter`（各 `process(pcm)`）、および `audio_quality.radioize_pcm_frame`（未精読）。
- `class RadioAudioSource(discord.AudioSource)`: 購読キューから読む。`listen` ではこれを background にした `MusicSpeechMixer` を作り、`mix_reading` なら `register_mixer`、そうでなければ `block_mixer` して `voice.play(mixer)`。音量はギルドの mix 設定（music/speech/ducking）。
- プレイリスト局の再生は `_playlist_loop(station)` が `discord.FFmpegPCMAudio` を `_pump_track(source, hub, stop_event)` で hub へ流す。
- UI: `radio_views.py` の `RadioPanel`, `RadioStationSelectView`, `RadioListenModeView`, `RadioQualityView`, `RadioListenerQualityView`, `RadioSettingsModal`（vc/music/speech/se の4音量をまとめて入力）, `PlaylistRadioModal` 等多数。

### 3.5 環境音: `working/src/ambient_audio.py` / `ambient_views.py`

- `class AmbientClipCache`: `assets/ambient/manifest.json` のカタログから素材を ffmpeg サブプロセスで16秒分だけ s16le 48kHz stereo にデコードし、末尾250msを先頭へクロスフェードしてループ可能化。プロセス全体で1つの LRU（上限 `MAX_CACHE_BYTES = 48MiB`）、デコードはワーカースレッド＋`asyncio.Semaphore(1)`。
- `class AmbientEngine`（ギルドごと）: 最大 `MAX_LAYERS = 3` レイヤー（`AmbientLayer`）＋ランダムイベント（`RandomEvent`）。`add(asset_id, volume=0.16, fade_seconds=1.0)`, `update(layer_id, volume/muted/paused/fade_seconds)`, `remove`, `preset(items)`, `configure_random(config)`, `status()`, `read(speech_active=False)`。NumPy でフェード包絡・音量・ダッキング（読み上げ中は `duck = 0.32`、`self.ducking` で切替）を適用して1フレーム返す。`AmbientRegistry` が guild_id → engine を管理し `MAX_ACTIVE_VCS = 32`。
- 接続先は `MusicSpeechMixer.set_ambient(engine)`（`ambient_views.create_ambient_menu_handler(registry, database, get_music_player, guild_tts_manager, ...)` がミキサー確保と接続を行う）。UI は `AmbientView`, `AssetSelect`, `PresetSelect`, `LayerPicker`, `LayerControl`（音量±0.05、最大0.5）, `FadeModal`, `SavePresetModal`, `RandomModal`。プリセット定義 `PRESETS`（雨の日の喫茶店、深夜のキャンプ等7種）。

### 3.6 効果音（音声トリガー）・入室音・時報

- 音声トリガー（キーワードで登録音声を再生）: `message_events._play_audio_trigger(...)` が `handle_reading_message` から呼ばれ、`guild_tts_manager.enqueue` 経由で foreground 再生（詳細未精読）。登録/一覧/削除は `server_audio_commands.py` の `/audio trigger add|list|remove` と設定UI `settings_views.AudioSettingsView` / `TriggerUploadModal` 等、アップロード受付は `audio_upload_service.py`。保存先 `paths.CUSTOM_AUDIO_DIR/<guild_id>/`、DB は `wav_triggers` テーブル。
- 入室音: `voice_state_events._schedule_join_sound(member, database=..., guild_tts_manager=..., ffmpeg_path=...)` が `database.get_guild_join_sound(guild_id)` のパスを `discord.FFmpegPCMAudio(path, executable=ffmpeg_path)` で enqueue。設定は `settings_views` の `join_sound` / `join_sound_clear` アクションと `audio_upload_service._save_join_sound`、DB は `guild_settings.join_sound_path`。プラン制限あり（`plan_access` の `join_sound: premium`）。
- 時報: `chime_service.play_hourly_chime(current_time, voice_clients=..., music_mode_guilds=..., mixed_mode_guilds=..., ...)`。接続中VCを走査し、音楽のみモードのギルドは除外。ギルド別スケジュール（時刻・メッセージ/音声モード）に従い、音声なら `FFmpegPCMAudio` を enqueue、文面なら `schedule_play_text`（TTS）。起動は `background_tasks.hourly_chime_loop`（`on_ready` で supervise 付き起動）。設定は `/audio chime add|list|remove|enabled` と設定UI。
- いずれも foreground としてミキサー/キューに入るため、音楽・ラジオ・環境音と同時再生され、ダッキング対象になる。

### 3.7 複数VC・音量まとめ

- 複数VCは「1ギルド=1VC」前提で、ギルド単位の辞書群（`music_players`, `mixer_dict` 等、`RadioManager.stations` / `listener_station` / `listener_mixers`、`AmbientRegistry`）で並行管理する。同一ギルドで複数VC同時接続はしない（ラジオ受信でも別VC使用中はエラー）。
- 音量の変え方:
  - 音楽/読み上げ/ダッキング: 自前ミキサー `MusicSpeechMixer.configure(...)` でゲイン即時変更。FFmpeg 再起動なし。設定値は DB `guild_settings.mix_music_volume`（既定0.7）/ `mix_speech_volume`（1.0）/ `mix_ducking_volume`（0.25）、UI は % 入力（`music_views.MixSettingsModal`, `settings_views.MixSettingsModal` / `SpeechVolumeModal`, `music_service.music_mix_settings_command`）。
  - ミキサー無しの読み上げ単体: `guild_tts_manager.enqueue` 内で `discord.PCMVolumeTransformer` を被せる（再生開始時のみ、途中変更不可）。
  - 環境音: `AmbientEngine.update(volume=...)`＋フェード。ミキサー側ゲインは1.0固定。
  - ラジオ放送の人間音声: `_FrameHub.vc_volume` ゲイン。ラジオ局設定は `radio_stations` テーブルの `vc_volume`（1.0）/ `music_volume`（0.2）/ `speech_volume`（0.8）/ `se_volume`（0.7）。ただし `se_volume` が実際の再生経路でどこに適用されるかは未確認（DB・設定UI・`user_data_db` の許可キーには存在）。
  - TTS 合成時の音量パラメータは `voice_service` で `volume=1.0` 固定。

## 4. VOICEVOX/TTS 依存箇所

### 4.1 バックエンド構成

- 既定は VOICEVOX CORE を同一プロセスで使う方式（`tts_backend = "core"`）。代替として VOICEVOX ENGINE（HTTP、既定 `localhost:50021`）方式と、軽量TTS（OpenJTalk）がある。ギルド設定 `tts_engine`（`voicevox` / `lightweight`）で切替。
- プロセス起動: Bot が VOICEVOX ENGINE を子プロセス起動するコードは確認できなかった（ENGINE 方式は外部で起動済みの HTTP サーバーへ接続する前提）。CORE はプロセス内ロード。

### 4.2 ファイル別

- `working/src/voicevox_core_tts.py`: `class VoicevoxCoreTTS`。`voicevox_core.asyncio` の `VoiceModelFile` / `OpenJtalk` / synthesizer を遅延 import。`voicevox_core_dir`（既定 `voicevox_core/`）配下から ONNX Runtime ライブラリ（`*voicevox_onnxruntime*.so*` 等）と VVM 音声モデル・辞書を探し、`voicevox_core_max_loaded_models`（既定2）までモデルをロードして保持。`normal_speaker_choices()` で話者一覧取得。
- `working/src/voice_service.py`: `class VoiceService` が合成の中心。`_generate_wav(...)`, `_synthesize_uncached(text, selected_engine, speaker_id, ...)`（CORE 優先、ENGINE は `http://{voicevox_host}:{voicevox_port}` へ HTTP、軽量は `lightweight_tts.synthesize`、テキスト解析エラー時は軽量へフォールバック）、`play(...)` / `schedule(...)` / `_run_scheduled(guild_id)`（ギルド別キュー）、`PriorityGenerationGate`（生成の優先度制御）、`SequentialAudioSource`（イントロ＋本編の直列再生）、TTSキャッシュ連携（`tts_cache.TTSCache`）、遅いTTS通知と切替提案（`prepare_slow_tts_notice_audio`, `tts_fallback_views.SlowTTSFallbackView`）、BERT 読み補正の遅延生成 `_get_bert_pronunciation_corrector()`、RVC 変換 `_rvc(filepath, pitch)`。
- `working/src/lightweight_tts.py`: `class LightweightTTS`。`pyopenjtalk` を遅延 import し `extract_fullcontext` / `synthesize` で波形生成。
- `working/src/bert_pronunciation.py`: `class BertPronunciationCorrector`。`transformers` の BERT（既定モデル名は config の `bert_pronunciation_model`）と fugashi/unidic で読みを補正。遅延ロード。
- `working/src/voice_message_transcriber.py`: `class VoiceMessageTranscriber`。`faster_whisper.WhisperModel` を遅延 import（音声メッセージの文字起こし用、TTSではないが音声系依存）。
- `working/main.py`: 起動時の生成（§2）、`build_speaker_choices()`（CORE 時は固定フォールバック4件→`core_tts.normal_speaker_choices()` で置換、ENGINE 時は `/speakers` 取得。歌唱系スタイル除外）、`join_command` の話者選択肢、RVC 用 `gradio_client.Client` 接続（`rvc_disabled` 既定 True）。
- `working/src/config.py`: 設定項目 `voicevox_host/port`, `tts_backend`, `voicevox_core_dir`, `voicevox_core_max_loaded_models`, `voicevox_core_vvm_paths`, `voicevox_core_dict_dir`, `voicevox_core_onnxruntime_path`, `lightweight_tts_enabled`, `tts_slow_threshold_seconds`, `tts_cache_*`, `bert_pronunciation_*`, `rvc_*`, `whisper_*`。対応環境変数: `VOICEVOX_HOST`, `VOICEVOX_PORT`, `TTS_BACKEND`, `VOICEVOX_CORE_DIR`, `VOICEVOX_CORE_MAX_LOADED_MODELS`, `VOICEVOX_CORE_VVM_PATHS`, `VOICEVOX_CORE_DICT_DIR`, `VOICEVOX_CORE_ONNXRUNTIME_PATH`, `LIGHTWEIGHT_TTS_ENABLED`, `BERT_PRONUNCIATION_MODEL/TIMEOUT_SECONDS/CONFIDENCE`, `RVC_DISABLED/HOST/PORT/DEFAULT_MODEL`, `WHISPER_MODEL/DEVICE/COMPUTE_TYPE/LANGUAGE`, `TTS_CACHE_DIR/ENABLED/MAX_BYTES/TTL_SECONDS`, `TTS_SLOW_THRESHOLD_SECONDS`。
- その他参照: `settings_views.TTSEngineSelect` / `TTSEngineSettingsView`（エンジン切替UI）、`user_data_db.set_guild_tts_engine` 系、`restart_state.py`（復元時に `engine="voicevox"` で再アナウンス）、`ccfolia_service.py`（`engine='voicevox'` 固定で読み上げ）、`cogs/sync_cog.py`（ホットリロード時に `VoicevoxCoreTTS` / `BertPronunciationCorrector` のクラス差し替え）、`plan_access.py`（`bert_pronunciation: premium`）。

## 5. 設定UI（スラッシュコマンド/パネル/View）とDBスキーマ

### 5.1 コマンド

- 入口は少数に集約: `entry_commands.register_entry_commands(tree, ...)` が `/menu`, `/setting`, `/personal`, `/vote` を登録。実体は `main.py` の `menu` 系ハンドラ（`menu_handlers.create_menu_handlers`）, `setting_command`, `personal_settings_command`, `vote_command`。ほかに `main.py` 内の `join_command`（話者選択肢付き）, `leave_command`, `help_command`, `dictionary_add_global_command`（登録方法の詳細は未精読）。
- グループ: `server_audio_commands.py` の `/audio trigger add|list|remove`, `/audio chime add|list|remove|enabled`。CCFOLIA 系は `ccfolia_commands.py` / `cogs/ccfolia_keys_cog.py`（未精読）。フィードバックは `cogs/feedback_cog.py`（`/feedback`）。
- 音楽・ラジオ・環境音・タイマー等は `/menu` の `voice_views.CommandMenuView`（`MenuSelect`）から各パネルへ遷移する方式。メニューボタン定義は `menu_button_config.py`、ユーザー別カスタマイズは `menu_customization_views.MenuCustomizationView`＋`user_menu_buttons` テーブル。固定メニューは `pinned_menu_service.PinnedReadingMenuView` / `PinnedMenuOnboardingView`。

### 5.2 View/Modal（ファクトリ関数内でクラス定義する方式が多い）

- `settings_views.create_settings_view(...)`: `SettingView` / `SettingSelect` を入口に、`ToggleSettingView`, `MessageSourceSettingsView`, `UserMuteSettingsView`, `ReadChannelSettingsView`, `NotificationSettingsView`, `VoiceSettingsView`（話者・速度・ピッチ）, `TTSEngineSettingsView`, `AutojoinSettingsView` / `AutojoinChannelSettingsView`, `EEWSettingsView`, `AudioSettingsView` / `TriggerListView`, `PinnedMenuSettingsView`, `CCFoliaSettingsView`、Modal 群（`VoiceTuningModal`, `DictionarySettingsModal`, `SpeechVolumeModal`, `MixSettingsModal`, `TriggerUploadModal`, `ChimeTextModal`, `ChimeUploadModal` 等）。管理者チェック付き基底 `AdminView` / `AdminModal`。
- `personal_settings_views.create_personal_settings_panel(...)`: `PersonalSettingsView`, `PersonalDictionaryView`, `PersonalTuningModal` 等（所有者チェック付き `OwnedView` / `OwnedModal`）。
- `music_views.create_music_view(...)`: `MusicMenuView` ほか（§3.3）。`radio_views.py`: `RadioPanel` ほか（§3.4）。`ambient_views.py`: `AmbientView` ほか（§3.5）。`voice_views.create_command_menu_view(...)`: `CommandMenuView`, `TimerPanelView`, `ReadingSwitchConfirmView`。`autojoin_views.create_autojoin_mode_view(...)`: `AutojoinModeView`。`admin_views.create_admin_control_view(...)` / `create_congestion_view(...)`: `AdminControlView`, `CongestionView` 等（運営用）。`language_views.LanguageView` / `WelcomeLanguageView`、`letter_service.LetterPanel` 等、`pronunciation_feedback_views.PronunciationFeedbackView`、`tts_fallback_views.SlowTTSFallbackView`、`global_dictionary_views.GlobalDictionaryReviewView`（main.py 内にも同名クラスあり）。
- UI 文言は `src/i18n.py` の `ui('ui.<hash>')` キー方式で、`working/locales/*.json` カタログから引く前提（§9: 欠落中）。カタログが無い場合 `translate` はキー文字列自体を返す実装のため、表示がキーになるはず（実機未確認）。

### 5.3 DB

- ORM なし。標準 `sqlite3` の生SQL。接続ポリシーは `src/db_core.py` の `connect(path)` / `transaction(path)`（`busy_timeout=5000`, `synchronous=NORMAL`, `foreign_keys=ON`, timeout 5秒）。
- Bot 本体DB: `paths.DB_PATH = working/data/bot.db`。アクセス層は `src/user_data_db.py`（関数群、`init_db()` でスキーマ作成＋列追加マイグレーション）。スキーマ定義は `src/user_data_schema.py` にも重複して存在する（どちらが正かは未確認。`user_data_db.py` 内にも CREATE TABLE 群がある）。
- 主なテーブル（`user_data_db.py` / `user_data_schema.py`）: `guild_settings`, `user_settings`, `autojoin_channel_settings`, `wav_triggers`, `system_message_templates`, `muted_reading_users`, `pronunciation_feedback`, `guild_dictionary`, `user_dictionary`, `global_dictionary`, `global_dictionary_requests`, `music_playlists`, `music_playlist_tracks`, `timers`, `bot_state`, `radio_stations`, `playlist_radio_stations`, `official_radio_forum_threads`, `radio_forum_threads`, `suppressed_radio_forum_stations`, `dashboard_command_results`, `guild_pinned_menus`, `ambient_presets`, `ccfolia_settings`, `ccfolia_characters`, `ccfolia_daily_usage`, `feedback_reports`, `feedback_replies`, `feedback_blocked_users`, `user_menu_buttons`, `guild_languages`, `user_languages`。
- 別DB/別テーブル: `tts_cache.py` の `metadata.sqlite3` 内 `tts_cache`、`letter_service.py` の `letter_panels`、`free_plan_grants.py` の `free_plan_grants` / `free_plan_grant_history`（本体DB内）。
- 共有設定: 2号機等は `remote_db.py`（署名付きローカル Control API 越しの sqlite3 互換接続）と `settings_db_bridge.py`、`control_api_sync.py` で1号機DBを共有する構成（詳細未精読）。
- API サーバー側DB: `api_server/store.py` の `Store`（sqlite3）が `bot_heartbeats`, `oauth_states`, `sessions`, `commands`, `dashboard_snapshot`, `performance_samples`, `assets`, `ccfolia_identities`, `ccfolia_events` 等を作成。`api_server/congestion.py` と `api_server/performance.py` にも専用テーブル群（`congestion_*`, `performance_*`）。課金系テーブルは §8。

## 6. 依存ライブラリとバージョン

`working/requirements.txt`（全文の要点）:

- `discord.py[voice]==2.7.1`（公式 PyPI 版。フォークではない）
- `discord-ext-voice-recv @ git+https://github.com/imayhaveborkedit/discord-ext-voice-recv.git@03dd1e2dafe85522cc458441cd5b143b136ac836`（コメントによれば PyPI 0.5.2a179 は discord.py 2.7.x の DAVE 音声パケットを復号できず落ちるため、上流 PR #58 相当のコミットにピン留め）
- `PyNaCl==1.5.0`, `requests==2.34.2`, `aiohttp==3.14.3`, `numpy>=2.0,<3`, `gradio_client==2.6.0`, `python-dotenv==1.2.3`
- `voicevox-core` 0.16.4（GitHub Releases の wheel 直リンク。win_amd64 / manylinux_2_34_x86_64 の環境マーカー付き）
- `pyopenjtalk==0.4.1`
- `torch==2.8.0+cpu`（`--extra-index-url https://download.pytorch.org/whl/cpu`）, `transformers==4.57.1`, `fugashi==1.5.2`, `unidic-lite==1.0.8`
- `yt-dlp==2026.8.19`, `faster-whisper==1.2.1`

補足:

- `working/pyproject.toml` は ruff（target py313）と pyright の設定のみで、依存・パッケージ定義はない。Python は 3.13 前提（CI も 3.13）。
- `api_server/` が使う `fastapi`, `stripe`, `httpx`, `cryptography`, `pydantic` は `working/requirements.txt` に無く、`.github/requirements-ci.txt`（CI用: aiohttp, cryptography, discord.py[voice]==2.7.1, fastapi, httpx, numpy, pytest, pytest-asyncio, python-dotenv, requests, ruff, stripe）にだけ現れる。API サーバー用の依存定義ファイルはこのスナップショット内に未確認。
- 外部バイナリ: `ffmpeg`（必須。無いと警告のみで継続）、`yt-dlp`（requirements 経由。`paths.find_executable` で探索）。

## 7. 既存テスト構成

- 場所: `working/tests/` に19ファイル。`def test_` / `async def test_` の単純カウントで合計約220件（parametrize 展開前）。
  - 内訳の多い順: `test_music_player.py` 64, `test_radio_service.py` 28, `test_menu_customization.py` 19, `test_congestion_waiters.py` 13, `test_menu_views.py` 13, `test_anomaly_reporter.py` 12, `test_ambient_audio.py` 11, `test_radio_views.py` 11, `test_admin_congestion_view.py` 8, `test_congestion_policy.py` 7, `test_congestion_monitor.py` 6, ほか `test_restart_state.py`, `test_restart_voice_notice.py`, `test_bgmore_loop.py`, `test_menu_handlers.py`, `test_usability_controls.py`, `test_email_reporter.py`, `test_performance_monitor_faults.py`, `test_ambient_custom_emojis.py`。
- 形式: pytest（`pytest.raises`, `fixture`, `parametrize`）と unittest（`unittest.IsolatedAsyncioTestCase`, `unittest.mock`）の混在。`conftest.py` は無し（ディレクトリ一覧に無かった）。
- 実行方法: CI 定義 `.github/ci-workflow.yml` では `working/` で `python -m pytest -q tests/test_ambient_audio.py tests/test_bgmore_loop.py tests/test_performance_monitor_faults.py` のスモークのみ。ただしワークフローは `.github/workflows/` ではなく `.github/ci-workflow.yml` に置かれているため、GitHub Actions では有効化されていない（配置場所からの判断）。全テストの実行コマンドはドキュメント未確認（`working/` で `python -m pytest -q tests` が自然だが、依存不足で収集失敗するファイルがある可能性は未検証）。

## 8. 課金/Stripe 関連ファイルの所在のみ

中身の変更提案はしない。所在だけ記す。

- `working/api_server/app.py`: `import stripe`、`.billing` から `BillingService` 等を import、`/v1/billing/catalog`, `/v1/billing/me` 等のエンドポイント（`stripe`/`billing` 文字列の出現はこのファイルが最多）。
- `working/api_server/store.py`: テーブル `stripe_events`, `billing_subscriptions`, `billing_customers`, `legacy_supporters`, `lottery_records`, `boost_assignments`, `topgg_votes`, `bot_free_grants` 等の定義。
- `working/api_server/billing.py`: 欠落（§9）。
- Bot 側のプラン判定: `working/src/plan_access.py`（`PlanAccessStore`, 機能→プラン対応表）, `working/src/free_plan_grants.py`, `working/src/control_api_sync.py`（エンタイトルメント同期）, `working/src/dashboard_service.py`（プラン制限チェック）, `working/src/admin_views.py` / `admin_service.py`（付与等の管理UI）。
- 依存定義: `.github/requirements-ci.txt` に `stripe`（バージョン未指定）。`working/requirements.txt` には無い。

## 9. 既知欠落 `locales/` と `api_server/billing.py` の現状

- `working/locales/`: 存在しない（`get_file_contents` で不存在を確認。ルート `locales/`、`working/src/locales/` も不存在）。参照箇所は `src/i18n.py` の `_ROOT = Path(__file__).resolve().parent.parent / "locales"` と `tools/build_api_deploy_bundle.py` の `(ROOT / "locales").glob("*.json")`。`i18n.py` は import 時に `_ROOT.glob("*.json")` を読むため、ディレクトリが無くても例外にはならずカタログ空で起動する実装（`ui()` はキー文字列を返す）。
- `working/api_server/billing.py`: 存在しない（不存在を確認）。`api_server/app.py` が `from .billing import BillingService, SUBSCRIPTION_EVENTS, subscription_id_from_event` しているため、API サーバーは import 時点で失敗する。
- 追加で確認できた欠落: `api_server/app.py` は `from .config import Settings` と `from .models import (...)` もしているが、`working/api_server/` には `app.py`, `congestion.py`, `performance.py`, `store.py` しか無く、`config.py` / `models.py` も欠落している。
- `test-bot/README.md` の「未解決」にも「現スナップショットには `working/locales/` と `working/api_server/billing.py` が無い。実Bot検証前に揃える」と明記されている。

## 10. README 等の起動手順

- ルート `README.md`: スナップショットの説明のみで起動手順なし。
- `test-bot/README.md`（テスト用Bot構成）:
  - Discord Developer Portal でテスト専用 Application/Bot を作成し、非公開テストサーバーにだけ招待。Server Members Intent と Message Content Intent を有効化。招待権限は最小限（Administrator なし）。
  - 起動: `test-bot/.env.example` を `.env` にコピーし、テスト専用トークンと Application ID を設定、`YOMIAGE_ENV_FILE` にその `.env` を指定して `working/main.py` を起動。Stripe・Control API・共有設定API・CCFOLIA は無効化し、DB・キャッシュ・ログはテスト専用ディレクトリへ。
  - 注意: §2 のとおり `Config` は `working/.env` を固定で読むため、`YOMIAGE_ENV_FILE` だけではトークン等の読み先は切り替わらない可能性がある（`custom_emojis.py` のみ参照）。実機未確認。
- `working/second-bot/run.py` の docstring/エラー文が2号機の前提条件（専用 `.env`、別アプリケーション、ローカル Control API 必須）を兼ねる。
- 本番/通常起動の手順書（venv 作成、依存インストール、VOICEVOX CORE のモデル配置、systemd ユニット等）はこのスナップショット内に未確認。`voicevox_core_tts.py` のエラーメッセージが `docs/voicevox-core.md` を参照しているが、そのファイルはスナップショット内に無い。
- `working/AGENTS.md` は運用ルール（作業場所、再起動はユーザーが行う、1号機/2号機の同一コミット配布、障害に強い実装、UI絵文字、リアルタイム音声処理の注意、プラン変更時の注意）を記したもので、起動手順ではない。

## 未確認事項まとめ

- `working/site-static/` / `site-static-source/` の中身、API サーバーの起動コマンドと依存定義、通常起動の手順書。
- `se_volume` の実際の適用箇所、`user_data_db.py` と `user_data_schema.py` のどちらがスキーマの正か。
- 全テストが現スナップショットで収集・実行できるか（未実行）。
- `production-1/` と `working/` の差分詳細（ファイル一覧レベルの比較のみ）。
