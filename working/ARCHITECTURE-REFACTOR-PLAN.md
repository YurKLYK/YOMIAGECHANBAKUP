# コードベース構造調査と段階的改善計画

調査日: 2026-12-07。対象: `migration-work/` の作業版。調査中に実装、本番DB、本番サービスは変更していない。

## 調査方法と基準線

- `AGENTS.md`、`PROJECT-STRUCTURE.md`、`CODE-DRIFT.md`、`README-migration.md`、`deploy/README.md`、主要な Bot/API/DB/音声モジュールを確認した。
- Python の AST で通常の import、ファイル行数、関数本文の完全一致、条件分岐等の概算を集計した。動的 import、Discord のイベント登録、実行時に組み立てる依存はこのグラフに含まれない。未使用判定には使わない。
- Bot/API の Python は98ファイル、30,532行（空行・コメントを除くと27,389行）。内部 import 辺は205本、平均出次数は約2.09。強連結成分は2組。完全一致する5行以上の関数本文は4組8関数。これは複製の下限であり、意味的な重複を数えたものではない。
- `main.py` は1,471行、内部56モジュールを import。`src/user_data_db.py` は3,472行、`src/music_player.py` は1,567行、`src/radio_service.py` は1,487行、`src/settings_views.py` は1,451行、`api_server/app.py` は1,151行。長さだけを分割理由にはしない。
- 分岐等の節点数による**複雑度の代理値**では `api_server/app.py:create_app` が282、`src/settings_views.py:create_settings_view` が243、`src/music_service.py:create_music_handlers` が134。これは McCabe の循環的複雑度ではない。後続段階で同じツール・条件の基準線を取り、前後比較する。
- `tools/audit_code_drift.py --json` は対象91ファイルについて作業版と親の稼働版が一致（相違0）。`CODE-DRIFT.md` の「45ファイル差分」「残り27モジュール」は現在の記述ではない。
- `.venv/bin/python -m pytest -q tests` は `tests/test_control_api_event_delivery.py` の `_apply_ccfolia_once` import 失敗で収集停止。このファイルだけを除外すると **616成功、8失敗、6 subtests成功**。失敗内訳は絵文字1、Spotify1、音楽Menu1、優先読み上げ1、自動参加プロンプト4。これは改善前の基準線であり、変更後は新規失敗を許容しない。テストを合わせるだけの修正はしない。
- CPU、RSS、音声レイテンシ、DBアクセス回数、エラー率はこの調査では同一条件の計測基盤がないため未測定。本番負荷をかけず、後続段階で模擬VC・ローカルDB/APIと固定入力のベンチマークを作る。

## 現在の構造と責任範囲

```text
Discord interaction / VC event
  -> main.py（組み立てと一部直接の状態変更）
  -> menu/settings/music/radio/voice service と View
  -> voice_connection（接続要求） + guild_tts_manager / voice_service（読み上げ）
  -> music_player / radio_service / ambient_audio（再生状態）
  -> audio_mixer / Discord VoiceClient（PCM とVC出力）

Bot設定 -> user_data_db -> db_core/SQLite（1号機）
                         -> remote_db -> settings_db_bridge/API -> 同じSQLite（2号機）
Web UI -> api_server/app.py -> api_server/store.py -> Control API queue
     -> control_api_sync -> dashboard_service -> user_data_db
計測 -> performance_monitor/events -> Control API -> performance.py -> Web UI
```

| 領域 | 現在の実質的な管理元 | 共有・重複する状態と注意点 |
|---|---|---|
| VC接続 | Discord `guild.voice_client`、`voice_connection.py` の要求世代・ロック | `main.py`、自動参加、音楽、ラジオ、再起動復元が接続・切断を起動する |
| 読み上げ/SE/時報 | `voice_service.py` のジョブ、`guild_tts_manager.py` のキューとミキサー登録 | `guild_tts_manager.py` のキュー等はモジュールグローバル。時報は同じ経路へ音源を入れる |
| 音楽 | `main.py` の `music_players`、各 `MusicPlayer` の曲/キュー/ミキサー | `music_mode_guilds` と `mixed_mode_guilds` を5ファイルが変更し、再起動復元にも渡す |
| ラジオ | `RadioManager`、局・リスナー・PCMハブ | `radio_service.py` 内に配信、音質、DB、スレッド通知が集中 |
| 環境音 | `AmbientRegistry`/guildごとの `AmbientEngine` | `MusicPlayer` のミキサーを出力先として借りる。音楽/読み上げ切替の影響を受け得る |
| サーバー/ユーザー設定 | `user_data_db.py`、1号機SQLite | 2号機は同期HTTPの `RemoteConnection`。TTSキャッシュとAPIストアは別DB |
| 管理画面/課金 | `api_server/app.py`、`store.py`、Bot `dashboard_service.py`、`plan_access.py` | APIキューとBot設定反映はプロセス間境界。支払状態と利用制限の反映時刻を区別する必要がある |
| 性能監視 | `performance_monitor.py`/`performance_events.py` と API `performance.py` | 収集失敗時の扱いと表示の値の意味を揃える必要がある |

## 重要度順の問題、根拠、影響、改善方針

### P0: 先に基準線と安全境界を固める

1. **テスト収集が止まり、8件が失敗している。** 上記テスト結果。全体回帰を判定できない。各失敗の期待仕様と実装を調査し、問題ごとに独立した修正または根拠のあるテスト更新を行う。新しいリファクタリングとはコミットを分ける。ライブDiscordを要するものは模擬テストと手動確認項目を分ける。
2. **設定DBスキーマの定義が二重化。** `user_data_db.py:init_db` と `user_data_schema.py` に重なるDDLがあり、後者には同一の feedback table 本文がある。`user_data_schema.py` の通常 import は見つからず、`cogs/sync_cog.py` は `sys.modules` にある場合を参照する。動的参照を確認するまで削除禁止。スキーマの現行値、初期化経路、2号機RPC対応をテストで固定し、単一の定義元へ収束する。**DDLの変更・データ移行は別計画/別コミットで、既存DBのバックアップと復元手順を先に用意する。**
3. **音声モードの変更元が分散。** `music_mode_guilds` の追加・削除は `main.py`、`music_service.py`、`autojoin_views.py`、`voice_state_events.py`、`restart_state.py` に存在。音楽停止後の環境音/読み上げ維持、切断/移動/復元時の遷移を横断して推論する必要がある。先に状態遷移表と回帰テストを作り、単一の遷移操作に順次集約する。Discord `VoiceClient` は接続の正本として維持し、複製しない。

### P1: 変更波及と競合を減らす

4. **DBアクセス方針が機能で異なる。** `user_data_db.py` は `_connect` と手動 commit/close、`db_core.py` は context manager、`settings_db_bridge.py` は RPCセッション、`tts_cache.py` と `free_plan_grants.py` は独立SQLite、API `store.py` は別トランザクション境界。DBが異なる理由を維持しつつ、各DBの所有者・書き込みトランザクション・rollback・timeoutを明文化。`user_data_db` の処理を機能群単位で分ける場合も公開関数を当面維持する。2号機の同期RPCをイベントループから呼ぶ経路を洗い出し、計測してからスレッド移譲を検討する。RPCは最大8秒待つため無計測の移動やキャッシュ追加はしない。
5. **依存循環が2組。** `radio_service` が実行時に `radio_views.PlaylistRadioActionsView` を import し、`radio_views` が `radio_service.RADIO_QUALITY_LABELS` を import。`i18n` は実行時に `user_data_db` を import し、DBは言語検証で `i18n` を import。循環のための遅延 import を増やさず、前者は表示情報をUI側へ渡す境界、後者は言語の純粋な値検証と保存を分ける境界を検討する。公開APIとロード順をテストで固定してから直す。
6. **起動/画面ハンドラに依存が集中。** `main.py` は組み立てに加えモード切替やイベント処理を持つ。`settings_views.py`、`music_service.py`、`ambient_views.py` は大きな factory の閉包に状態とUI処理が混在。画面数や行数を理由に一括分割せず、変化頻度と状態責任が異なる処理だけを、公開振る舞いを保って移す。
7. **非同期タスクとエラー可視性にばらつき。** `voice_connection.py` は接続競合タスクを `finally` で回収する一方、`performance_monitor.py:run` は全例外を無記録で続行する。`main.py`、ラジオ、時報、通知は `create_task` の管理方法が複数ある。タスクごとに所有者、停止契機、例外報告を台帳化し、終了時の回収テストを追加する。正常なベストエフォート通知と監視異常を区別する。

### P2: 重複とドキュメントを安全に整理する

8. **重複候補と小さな中継ファイル。** ASTの完全一致は4組。特に feedback DDL は実体の重複。一方 `entry_commands.py` 等の短い登録/委譲は Discord 登録境界になり得る。呼出元、起動スクリプト、動的参照、テストを確認し、同じ変更理由を持つものだけ統合する。静的な「未使用」だけで削除しない。
9. **説明書の鮮度が落ちている。** `PROJECT-STRUCTURE.md` には環境音、共有DB RPC、性能監視の最新の経路が欠け、`CODE-DRIFT.md` の差分数は現行監査と不一致。実装段階ごとに構成図・責務表・運用手順を更新し、最後に `AGENTS.md` へ設計ルールを追加する。

## 改善後の配置方針（提案、まだ移動しない）

- 既存の `src/`、`api_server/`、`site-static-source/` を維持。大規模な名前変更や全ファイル再配置はしない。
- `main.py` は依存組み立て・Discord登録を担当し、VCモード遷移のロジックは既存の `voice_connection`/再生サービスの境界に寄せる。実際の状態管理者を決めた後でのみ小さな補助モジュールを認める。
- 音声は接続要求、読み上げキュー、各音源の再生状態、最終PCMミキサーを別の責務として保持する。新しい万能 `AudioManager` は作らない。モード状態は単一の遷移API経由で更新し、各機能の停止は自分のレイヤーだけを解放する。
- DBは「1号機設定DB」「2号機からのRPC」「TTSキャッシュDB」「Control APIストアDB」を区別する。設定DBのスキーマ定義を一箇所にまとめても、設定/ラジオ/フィードバック等の公開操作は機能単位で段階的に整理し、呼出元を一度に変えない。
- `api_server/app.py` はルート登録と依存組み立ての境界を維持し、すでに独立した `performance.py`/`billing.py`/`store.py` へ責務を寄せる。ルートを移すときはURL・認証・レスポンスの契約テストを先行させる。
- 既存の `*_views.py` はUI表示と入力検証に集中し、状態遷移やDBトランザクションの実装を抱えない。Viewを機械的に1画面1ファイルへ増やさない。

## 実施順序と独立コミット

1. **準備コミット:** テスト収集エラーと既存8失敗の原因を判定。仕様・実装・テストのどこを直すか個別に記録。音楽/読み上げ/ラジオ/環境音/SE/時報の併用、VC移動・切断・再起動復元、2号機の設定RPCの契約テストを先に追加。ここで基準ベンチマークとDBスキーマハッシュを保存。
2. **状態境界コミット群:** VC/再生モード遷移を一つずつ移す。各コミットで全テスト、状態遷移表、リソース解放を確認。UI表示・コマンド・絵文字・メッセージは変えない。
3. **DB境界コミット群:** まず接続/rollbackルールを文書化し、公開関数を保ったままフィードバック等の一領域ずつ責務を整理。1号機SQLiteと模擬2号機RPCで同じ契約テストを実行。スキーマ変更が必要なら実装PRから分離し、バックアップ/復旧/整合チェック付きの別計画とする。
4. **依存循環コミット群:** 上記2組を片方ずつ解消。importグラフ、起動時 import、Discord登録、対象テストを確認。
5. **UI/API/タスク整理コミット群:** 大きな factory とバックグラウンドタスクを責務ごとに小刻みに整理し、実際の依存辺・変更影響を比較。不要コード候補は参照台帳を作ってから判断。
6. **最終確認と文書コミット:** 全テスト、模擬負荷、DB同時アクセス/失敗注入、静的Web/API契約、1号機・2号機配布監査を実施。`PROJECT-STRUCTURE.md`、`CODE-DRIFT.md`、運用文書、`AGENTS.md` を実装と一致させる。本番への反映・本番DB変更・サービス再起動は別途明示的な許可を得る。

各コミットの受入条件: 直前の基準線から新規失敗0、API/DB/Discord操作の契約維持、差分確認、戻し方を記録。段階に必要のないファイル移動をしない。

## 前後比較の方法

同一コミットの作業版 `.venv`、同じ模擬入力・VC数・測定時間・DBコピーを使用する。ファイル数/行数、AST内部 import 辺と循環、完全一致関数群、同一ツールで測った循環的複雑度、代表機能の変更対象ファイル数、テスト成功/失敗を毎段階記録する。音声フレーム処理時間・CPU/RSS・イベントループ遅延、DB操作回数/ロック待ち/失敗時rollbackは固定の模擬ワークロードで測る。本番では読み取り監視のみを行い、実VCへの大量接続はしない。計測不能な項目は「未測定」と理由を書く。

## この段階の残件

- 音声全モードの状態遷移表、タスク所有者台帳、DB操作ごとのトランザクション一覧は次段階でテストとともに完成させる。
- 動的 import、Cog登録、外部API・起動スクリプトの利用を伴う未使用コードは未判定。削除候補を確定していない。
- 実VCでの音質/切替、長時間メモリ、2号機からのRPC障害時の利用体験は今回の静的調査とローカルテストでは確認していない。
- この文書は計画であり、改善後の数値はまだ存在しない。
