# Tsukemono Edition β — 既存 `working/` への統合手順

作成: 2026-12-11 / 前提調査: `research-repo.md`, `research-speaking.md`, `PLAN.md`

> **適用済み（2026-12-11、βCT Ohitashi）。** 本書の手順で結線し、起動スモーク
> （Gateway接続・コマンド同期・TTS非ロード・SIGTERM終了）まで確認済み。
> VC入室・ダッキング実検証は未実施。差分は main.py / src/audio_mixer.py /
> src/config.py / src/voice_connection.py / working/tsukemono/（voice_stub.py含む）。
> 適用スクリプトは hidden_files/tsukemono/apply_integration.py。
> 本番・課金（Stripe / billing / plan / boost / priority）・本番DB・デプロイには
> 一切触らない。トークン等の秘密情報はVM側 `.env` のみに置き、コードや本書に書かない。

## 0. 成果物の配置

```
tsukemono/                  # 純stdlibコア + discord_adapter.py（discord遅延import）
patched/audio_mixer.py      # upstream/audio_mixer.py への外部ダッキング最小パッチ
upstream/audio_mixer.py     # 差分確認用の原本コピー（統合には使わない）
```

統合先レイアウト案（`working/` 直下に置き、`main.py` から import する）:

```
working/
  main.py                   # Tsukemonoモード分岐を追加（§3）
  src/audio_mixer.py        # patched/audio_mixer.py で差し替え（§1）
  tsukemono/                # パッケージをそのままコピー
  data/tsukemono.db         # β専用DBファイル（新規、§5）
```

## 1. audio_mixer 差し替え

`patched/audio_mixer.py` を `working/src/audio_mixer.py` に上書きする。
差分は `# Tsukemono:` コメント付き箇所のみで、既存API・既存挙動は互換
（外部ダッキング未使用時は従来通り。`diff -u upstream/audio_mixer.py patched/audio_mixer.py` で確認可能）。

追加API:

```python
mixer.set_external_ducking(
    active,                      # bool
    music_ratio=0.35,            # 通常ゲインに対する倍率 0..1
    ambient_ratio=0.32,
    attack_seconds=0.15,         # 下げるまでの秒数
    release_seconds=0.8,         # 戻すまでの秒数
)
mixer.clear_external_ducking()   # releaseランプで復帰
mixer.external_ducking_active    # bool プロパティ
```

仕様上の要点:

- ランプは `read()` の20msフレーム単位で線形に進む。FFmpeg再起動なし、再生位置維持。
- 音楽: 自前foregroundダッキング（`ducking_volume`）と外部ダッキング
  （`music_volume * music_ratio`）が両方ある場合は**小さい方だけ**を採用し、二重に掛けない。
- 環境音: `AmbientEngine.read(speech_active=...)` の自己ダッキングは自前foreground時のみ従来通り。
  外部ダッキング分はミキサー側で `mix_pcm_frames` の ambient ゲインとして適用する
  （外部発話で `speech_active=True` にはしない）。自前foregroundと外部が同時のときは
  エンジン側0.32倍 × 外部ratio になる点だけ留意（時報・入室音・効果音と重なった場合）。
- スレッド安全: 既存 `_lock` 規約に従い、イベントループ側から呼んでよい。
- `cleanup()` で外部状態はリセットされる。

## 2. Tsukemonoモードの切り替え

環境変数で明示的に切り替える案（βVMの `.env` のみに設定）:

```python
# main.py 冒頭付近
TSUKEMONO_MODE = os.environ.get("YOMIAGE_TSUKEMONO", "").strip() in ("1", "true", "yes")
```

通常モードでは以下の分岐は一切通らず、従来挙動のままになること。
βは test-bot 方式（専用Bot・専用DB、Stripe / Control API / 共有DB無効）を前提とする。

## 3. TTS初期化のスキップ（main.py の具体箇所）

`research-repo.md` §2（起動経路）と §4（TTS依存箇所）に基づく。
`working/main.py` は全処理が `__main__` 内にあるため、各生成箇所を
`if not TSUKEMONO_MODE:` で囲むか、Tsukemono時は `None` / 空を代入する。

| # | 箇所（research-repo.md） | Tsukemono時 |
|---|---|---|
| 1 | TTS初期化: `voicevox_core_tts.VoicevoxCoreTTS(config)`（`tts_backend == "core"` 時） | 生成しない。`core_tts = None` |
| 2 | `lightweight_tts.LightweightTTS()`（軽量TTS有効時） | 生成しない |
| 3 | `voice_message_transcriber.VoiceMessageTranscriber(config)`（whisper） | 生成しない |
| 4 | RVC用 `gradio_client.Client` 接続（`rvc_disabled` 既定True） | 接続しない |
| 5 | `build_speaker_choices()`（話者選択肢構築、CORE/ENGINE両経路） | 呼ばない。話者選択肢は空リスト |
| 6 | `voice_service.VoiceService(...)` 生成＋TTSキャッシュ初期化（`asyncio.run`） | 生成しない。合成・読み上げキュー投入経路自体を使わない |
| 7 | BERT読み補正（`bert_pronunciation`、VoiceService内遅延生成） | VoiceServiceが無ければ到達しない。importもしない |
| 8 | `join_command` の話者選択肢付き引数 | Tsukemono時は話者引数なしの入室に差し替え（または読み上げ入室コマンド自体を登録しない） |
| 9 | 時報の文面モード（`chime_service` の `schedule_play_text` 経由TTS） | 音声モードのみ使う。文面モード設定時はスキップしてログ |
| 10 | 読み上げ投入経路（`message_events.handle_reading_message` → 合成 → `guild_tts_manager.enqueue`） | 合成しない。テキストは §4 の推定にだけ渡す。効果音トリガー・入室音・時報音声の foreground 再生は従来通り流用可 |
| 11 | `cogs/sync_cog.py` のホットリロード時クラス差し替え（`VoicevoxCoreTTS` / `BertPronunciationCorrector`） | Tsukemono時は対象から外す |
| 12 | 設定UIのTTS系（`settings_views.TTSEngineSelect`、話者・速度・ピッチ、辞書等） | `/setting` 集約の中でTsukemono設定（§6）に差し替え、TTS系項目は出さない |

import時点でも触れないことの確認: 起動後に
`tsukemono.guard.assert_no_tts_loaded()` を呼ぶ（またはテストで検証する）。
`voicevox_core` / `pyopenjtalk` / `transformers` / `faster_whisper` /
`gradio_client` / `torch` 等が `sys.modules` に入っていたら失敗させる。

注意: `main.py` 冒頭の import 群にTTS系モジュールが含まれている場合は、
Tsukemonoモードではその import 自体を条件分岐の内側へ移す必要がある
（モジュールレベルの import が重い依存を引き込むため）。実ファイルで要確認。

## 4. イベント結線（on_message / on_voice_state_update / 入室）

`main.py` の既存ハンドラから呼ぶ（`register_listeners` と二重登録しないこと）。

```python
from tsukemono.discord_adapter import TsukemonoDuckingManager, make_ducking_settings_view, ducking_settings_embed
from tsukemono.store import TsukemonoStore

tsukemono_store = TsukemonoStore("data/tsukemono.db")  # β専用ファイル

def _tsukemono_mixers(guild_id):
    # 音楽/ラジオ/環境音が載っているミキサーを返す（複数可）。
    # 例: guild_tts_manager.mixer_dict.get(guild_id) や
    #     music_players[guild_id] のミキサー、radio listener mixer 等。
    # 実コードの保持場所を確認して合わせること。
    ...

tsukemono_manager = TsukemonoDuckingManager(
    get_settings=tsukemono_store.load_settings,
    get_mixer=_tsukemono_mixers,
    own_user_id=lambda: client.user.id if client.user else None,
    on_stats=lambda guild_id, stats: tsukemono_store.save_stats(
        guild_id, _primary_target_bot_id(guild_id), stats),
)
```

既存ハンドラへの追加（Tsukemonoモード時のみ）:

```python
# 既存 on_message の中（読み上げ投入の代わり）
await tsukemono_manager.on_message(message)

# 既存 on_voice_state_update の中
await tsukemono_manager.on_voice_state_update(member, before, after)
```

- `on_message` 側のフィルタ（対象チャンネル、Bot発言除外、システムメッセージ除外）は
  アダプタ内で行う。人間のテキストが推定入力、対象Botのパケットが実測入力。
  人間の音声は使わない。
- コントローラの `tick()` 駆動はアダプタが guild 毎の asyncio タスクで行う
  （ポーリングなし）。イベントループ上で呼ばれる前提。
- 設定変更後は `tsukemono_manager.refresh_guild(guild_id)` を呼ぶ（§6のUIが自動で呼ぶ）。

### 入室とパケット検知の結線

```python
voice_client = await channel.connect(self_deaf=False)   # ← 必須
tsukemono_manager.attach_voice_client(guild.id, voice_client)
```

- **`self_deaf=False` が必須。** deaf入室だとDiscordが他メンバーの音声パケットを
  送ってこず、パケット検知が成立しない（推定のみに落ちる）。見た目上も
  「スピーカーミュート解除」になるため、利用者向け説明に一言入れること。
  既存の入室経路（音楽・ラジオ・環境音・autojoin・再起動復元 `restart_state`）すべてで
  Tsukemono時は `self_deaf=False` を明示し、接続後に `attach_voice_client` を呼ぶ。
  再接続・チャンネル移動後も呼び直すこと（冪等）。
- `attach_voice_client` は discord.py 内部API
  （`voice_client._connection.add_socket_listener`、voice ws の `_hook`）へ
  防御的に接続し、失敗したら警告ログを残して推定のみにフォールバックする（例外で落とさない）。
  戻り値 `False` / `manager.packet_detection_ok(guild_id)` で状態確認できる。
- OP5（Speaking）で対象Botの `user_id -> ssrc` を学習し、SSRC一致パケットの
  到着時刻だけを `controller.handle_packet()` に渡す。パケットの中身は保持・復号しない
  （DAVE必須化の影響を受けない。`research-speaking.md` 参照）。
- 自Bot切断時は `on_voice_state_update` 経由で guild 状態が破棄され、
  リスナー解除・フック復元・ミキサー復帰まで行われる。

## 5. 設定・統計の保存先（新規テーブルのみ）

既存テーブルは変更しない。β専用DBファイル（例 `data/tsukemono.db`）に
新規テーブルだけを作る。`tsukemono.store.TsukemonoStore` がこのDDLを使う:

```sql
CREATE TABLE IF NOT EXISTS tsukemono_settings (
    guild_id INTEGER PRIMARY KEY,
    settings_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS tsukemono_stats (
    guild_id INTEGER NOT NULL,
    bot_id INTEGER NOT NULL,
    stats_json TEXT NOT NULL,
    PRIMARY KEY (guild_id, bot_id)
);
```

- `settings_json` は `DuckingSettings.to_dict()`、`stats_json` は
  `CorrectionStats.to_dict()`（EMA自動補正の学習値）。
- 本番DB（`working/data/bot.db`）・共有DB・Control API経由の同期には載せない。
  後で本統合する場合はこの2テーブルを移すだけで済む形にしてある。
- アダプタ自体はDBに書かない。保存はコールバック注入
  （`save_settings=tsukemono_store.save_settings`）。

## 6. 設定UI（/setting 集約への組み込み）

既存の `/setting` 集約方式に合わせ、Tsukemono項目のサブViewを差し込む:

```python
view = make_ducking_settings_view(
    guild_id=guild.id,
    settings=tsukemono_store.load_settings(guild.id),
    save_settings=tsukemono_store.save_settings,
    on_settings_changed=lambda gid, s: tsukemono_manager.refresh_guild(gid),
)
await interaction.response.send_message(
    embed=ducking_settings_embed(tsukemono_store.load_settings(guild.id)),
    view=view, ephemeral=True,
)
```

編集できる項目: 有効/無効、対象Bot、対象チャンネル、推定速度、開始遅延、
音楽/環境音ダッキング量、attack/release、無音判定、余裕時間、自動補正、数値リセット
（リセットは対象Bot/チャンネルIDを保持する）。全操作に管理者権限チェックあり。
文言は現状ハードコード日本語（`locales/` 欠落のため i18n キー化は統合時に判断）。

## 7. 課金コード不変更の明記

- `api_server/`（`app.py`, `store.py`, 欠落中の `billing.py` 等）、
  `src/plan_access.py`, `src/free_plan_grants.py`, `src/control_api_sync.py`,
  `src/dashboard_service.py`, `src/admin_views.py` の課金・プラン関連は**一切変更しない**。
- βは課金不要のテスト構成で動かす。プラン制限で塞がる音響機能
  （入室音=premium等）がβ検証で問題になる場合は、勝手に緩和せず判断点として報告する。
- Tsukemonoのダッキング自体にプラン判定は入れていない（後段の統合判断）。

## 8. ロールバック方法

1. βVMでBotを停止する。
2. `src/audio_mixer.py` を元のファイルに戻す（git管理下なら `git checkout -- src/audio_mixer.py`、
   そうでなければ `upstream/audio_mixer.py` 相当の原本で上書き）。
   パッチは追加APIのみで既存挙動互換のため、戻しても他機能に影響しない。
3. `main.py` のTsukemono分岐を外す（または `YOMIAGE_TSUKEMONO` を未設定にして再起動。
   分岐が環境変数ガード内だけなら、これだけで通常モードに戻る）。
4. `tsukemono/` パッケージと `data/tsukemono.db` は残しても無害
   （importされなければ何もしない）。完全に消す場合はフォルダとDBファイルを削除。
5. 既存DB・既存テーブルには何も書いていないため、DB側のロールバックは不要。

## 9. βVMでの検証チェックリスト（未検証事項）

- [ ] `self_deaf=False` 入室で対象Botのパケットが届くか（SSRC学習ログが出るか）
- [ ] OP5の遷移（speaking 1→0→1）が中継されるか（前提にはしていない。届けばボーナス信号）
- [ ] 対象Botのパケット挙動（先行無音・末尾無音・常時無音送信の有無、20ms周期）
- [ ] 推定のみ／パケット併用それぞれでダッキング開始・解除のタイミング
- [ ] 音楽・ラジオ・環境音・効果音・入室音・時報（音声）との同時再生と音量バランス
- [ ] 複数VC同時接続時の独立性、対象Bot退出・自Bot切断時の復帰
- [ ] TTS系モジュールがロードされていないこと（`guard.assert_no_tts_loaded()`）
- [ ] CPU/メモリ実測（シミュレーション値ではなく実機値）
- [ ] `locales/`・`api_server/billing.py` 欠落の影響範囲（スナップショット既知問題）

## 10. おひたしEdition UI改修（2026-12-11）

エディション名は「おひたしEdition」に変更（旧称 Tsukemono Edition）。
`/tsukemono` コマンド名・ブランチ名・環境変数名・内部モジュール名は未変更。
表示文言の新規分のみ新名称を使う。

Tsukemonoモード時のみ（通常モードの表示・挙動は不変）:

- メニュー: 「読み上げで接続」「文章を読み上げる」「Webで設定を開く」
  「投票特典」をボタン・セレクト・ショートカット候補から除外。
  既定表示は 音楽を操作 / 環境音 / 同時再生 / ラジオを聞く / ラジオ /
  VCから切断 / ダッキング設定（新規、管理者のみ、既存の設定Viewを開く）/
  ショートカット設定。読み上げ系サーバー設定のショートカットも候補から除外。
  別モードで保存された個人レイアウトは使えないボタンを落として読み込む
  （ダッキング設定は既存レイアウトでも表示）。
- サーバー設定: 音声エンジン / 話者・速度・ピッチ / 読み上げ音量 /
  読み上げ対象チャンネル / 重複読み上げ / ボイスメッセージ /
  Bot・Webhook投稿 / カスタム絵文字名 / BERT読み補正 / ユーザーをミュート /
  曲名読み上げ / 辞書 / グローバル辞書へ申請 / 常設読み上げメニュー /
  CCFOLIA連携 を非表示（古い部品からの操作もガード）。Webダッシュボード
  ボタンも非表示。残すのは 言語 / 入室通知 / 自動参加 / 音量設定 /
  ラジオ局設定 / 緊急地震速報 / 運営通知 / 音声トリガー・時報。
- 個人設定: 話者セレクト / 速度・ピッチ調整 / 辞書 / BOOST / 音声リセット
  を非表示。残るのは表示言語とメニューボタン設定。
- ステータス: 接続先・音楽（曲名/待機数）・環境音レイヤー・
  ダッキング状態（無効/対象未設定/有効/作動中）を表示し、
  読み上げ先・読み上げ音量の行は出さない。
- ギルド参加時の常設読み上げメニュー案内は出さない。
- モード判定は `src/tsukemono_mode.py` の `tsukemono_mode()` を共有
  （環境変数の実行時判定）。フィルタ定義は `src/menu_button_config.py`。

## 人間の発話ダッキング（2026-12-11）
- モード（サーバー単位）: OFF / Botのみ（既定、既存挙動維持）/ 人間のみ / 両方。
  人間検知は既定OFFで、モード選択が有効化操作。設定UIに「発話状態のみ利用、
  録音・文字起こし・保存なし」を明示。ステータス表示にモードと作動理由を表示。
- 検知: OP5で全VCメンバーのSSRCを学習し、人間/Botを分類（自Bot・対象外Botは除外）。
  人間はRTPパケット到着=発話中、hold（既定600ms）無音で終了。複数人は集約し、
  全対象の発話終了後に復帰。退出・移動・ミュート・デフで状態解除。
  ペイロードは復号・デコード・保存しない。
- 音量: 既定30%（音楽・ラジオ/環境音個別）、attack 100ms / hold 600ms /
  release 800ms、設定変更可能。発話が既定3秒続くまでは下げない
  （human_onset_delay_seconds、設定変更可能。短い相槌で下げないため。
  継続判定は人間全体の集約で、hold未満の交代は同じ会話として扱う。
  途中で止まればタイマーはリセット。Bot経路は遅延なし）。Botと人間同時は低い方の比率のみ適用
  （重複適用なし）。ラジオは音楽レイヤー比率に従う。適用先トグルあり。
- 既存設定JSONは mode="bot" として移行され、Botダッキング挙動は不変。

## 設定画面の統合（2026-12-12）

Tsukemonoモード時のみ、設定の入口を1画面に統合した（通常モード不変）:

- メニューの「ダッキング設定」ボタンを「設定」に改め、統合設定画面
  （ホーム）を開く。ホームから自動音量調整 / サーバー設定 / 個人設定の
  カテゴリを選ぶと同一メッセージ内で各セクションへ切り替わり、
  各セクションから「設定トップ」へ戻れる。
- 自動音量調整セクションは既存ダッキング設定View（モード・対象Bot/
  チャンネルのセレクト・詳細モーダル・人間モード時のプライバシー明示）
  を再利用。人間適用先トグルは1ボタン（両方/音楽・ラジオのみ/
  環境音のみ/なしの巡回）に集約し、ナビゲーション行を確保した。
- サーバー設定セクションは既存8項目、個人設定セクションは表示言語と
  メニューボタン設定。実体は既存View/ハンドラの再利用。
- `/tsukemono` は自動音量調整セクション、`/setting` はサーバー設定
  セクション（非管理者は従来どおり自分のラジオ局パネル）、`/personal`
  は個人設定セクションへのエイリアス。ショートカット候補からは
  個別のサーバー設定/個人設定ボタンを除き、保存済みレイアウトでも
  壊れない（統合入口は既存レイアウトでも表示）。
- 権限: 自動音量調整・サーバー設定は管理者のみ、個人設定は本人のみ。
  実装は `src/ohitashi_settings_views.py`。
