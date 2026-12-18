# 外部読み上げBotの発話開始/終了検知 — 調査レポート

調査日: 2026-12-11（JST）
対象: Python / discord.py系 Bot が、同じVCにいる他Bot（外部読み上げBot）の発話開始・終了を検知し、共存ダッキングに使えるか。

## 結論（先に）

- **検知は可能。ただし「公式の speaking イベント」を購読する形ではない。**
  現実解は **Voice Gateway OP5（Speaking）で対象Botの SSRC を特定し、UDP受信ソケットでそのSSRCのパケット到着だけを見る**方式。復号もOpusデコードも不要で、省リソースという要件に最も合う。
- OP5 は「発話開始/終了イベント」ではなく **speaking mode（microphone / soundshare / priority）の通知**であり、公式docs上は主に SSRC↔user_id 対応付けのためのもの。これ単体で開始/終了を判定してはいけない（後述、実機未確認の部分あり）。
- discord.py 本体には他メンバーの speaking を受ける公開APIが無い。内部の voice websocket hook と socket listener という**非公開の差し込み口**を使う必要があり、バージョン固定＋起動時検証＋フォールバック（メッセージ推定）必須。
- 音声受信（voice receive）自体は Discord 公式サポート外の領域で、discord.py 本体も意図的に取り込んでいない。DAVE（E2EE）は **2026-03-01 から必須化済み**（2024-09 導入開始、2025年中に各プラットフォーム展開）。ただしパケット到着検知は暗号化の中身を見ないため、DAVE必須化の影響をほぼ受けない。これが本方式の最大の利点。
- 採用推奨: **①メッセージ推定（既存計画）を先行ダッキングの主軸にし、②パケット到着検知を「実発話の開始確認・終了確定・推定誤差のEMA補正」に使う二段構え。** パケット検知が壊れたら推定のみに自動フォールバックする。

---

## 1. Voice Gateway OP5 (Speaking) は他ユーザー分が届くか

**届く。ただし意味が想像と違う。**

公式 Voice Connections docs（2026-11-17更新版）より要約:

- OP5 Speaking は client / server 双方向。「Indicate which users are speaking」と opcode 表にある。
  - https://docs.discord.com/developers/topics/opcodes-and-status-codes
- 本文 Speaking 節: 「Speaking updates are used to update the **speaking modes** used by the client」。クライアントは音声送信前に少なくとも1回送って SSRC と初期 speaking mode を設定しなければならない。フラグは Microphone=`1<<0`、Soundshare=`1<<1`（speaking indicator なし）、Priority=`1<<2` のビットマスク。mode が 0 だと音声送信できない。
- 「The voice gateway will also send you Opcode 5 Speaking payloads **for the other users in the voice channel**. These include the `user_id` of the user and the `ssrc` of their voice data, which you can use to identify the user that a received voice packet is from.」
  - https://docs.discord.com/developers/topics/voice-connections

つまり公式に保証されているのは「他ユーザーの OP5 が user_id + ssrc 付きで届く」ことまでで、その用途は明示的に **受信パケットの送信者特定**。発話のたびに 1→0→1 と遷移通知が来ることは公式docsに書かれていない。

裏付けとして discord-ext-voice-recv の README は、この OP5 由来イベントを `on_voice_member_speaking_state` と呼び、明示的にこう警告している:

> 「このイベントは Discord の speaking indicator（緑の丸）**ではない**。発火するのは (a) メンバーがセッションで初めて音声送信したとき（セッション毎に1回だけ）、(b) priority speaker mode の切替時。主目的は SSRC の開示である」
> - https://github.com/imayhaveborkedit/discord-ext-voice-recv

緑の丸（voice activity）は **パケット到着状況からクライアント側で合成**されるもので、voice-recv も `on_voice_member_speaking_start/stop` を「packet activity から合成した virtual event」と明記している（同README）。これが本レポートの推奨方式そのものである。

**未確認**: 対象の外部読み上げBotが discord.py 系で再生毎に speaking=1 / 0 を送る場合、サーバがその遷移を他クライアントへ中継するかどうかは、公式docs・上記READMEの記述からは「中継されない（初回のみ）」が濃厚だが、実機ログで確認していない。β検証時に OP5 の全受信ログを取れば即判定できる。もし遷移が届くならボーナス信号として使えるが、**設計の前提にしてはいけない**。

補足: Voice Gateway は現在 v8 推奨（discord.py 2.7 系も v8）。OP5 の意味は v4 で boolean→bitmask に変わって以降、mode 通知という性格は不変。
- https://docs.discord.com/developers/topics/voice-connections

## 2. discord.py 本体の公開APIと内部実装

### 公開API: なし

- 他メンバーの speaking 開始/終了を受ける公開イベント・プロパティは discord.py 本体に存在しない。`VoiceClient` は送信専用設計。
- `on_voice_state_update(member, before, after)` は**メインGateway**のイベントで、入退室・self_mute・self_deaf・server mute/deaf・suppress 等の VoiceState 変化のみ。speaking は含まれない。VoiceState オブジェクトにも speaking 相当フィールドはない。
- 音声受信を本体に入れない方針は明示的: discord.py の RFC issue #1094 で「Discord は voice receive を二級市民として扱い、公式サポート/文書化はまずしない。保証がない以上、本体には入れず拡張モジュールでやる」と結論づけられ、それが discord-ext-voice-recv の起源になっている。
  - https://github.com/Rapptz/discord.py/issues/1094

### 内部実装（master ソース確認）

`discord/gateway.py` の `DiscordVoiceWebSocket`:
- https://raw.githubusercontent.com/Rapptz/discord.py/master/discord/gateway.py

- `SPEAKING = 5` は docstring 上「**Send only**. Notifies the client if you are currently speaking」とされ、受信側の処理は実装されていない。`received_message()` は READY / HEARTBEAT_ACK / RESUMED / SESSION_DESCRIPTION / HELLO / DAVE系 opcode のみ処理し、**OP5 を含むそれ以外は素通り**する。
- ただし `received_message()` の最後で必ず `await self._hook(self, msg)` が呼ばれる。`_hook` はコンストラクタ引数 `hook=` で差し替え可能で、デフォルトは no-op。これが voice-recv 等の拡張が OP5 を拾うための事実上の差し込み口。`VoiceConnectionState` 側に `hook` 属性として保持され、再接続時にも渡される設計になっている（voice-recv の `VoiceRecvClient` はこの経路を使う。実例として hook をラップして OP5 から SSRC→user_id を拾う実装が公開されている）。
- 送信側: `speak(state)` が OP5 を送る。接続直後、`load_secret_key()` が `speak(SpeakingState.none)` を送る（コメント: 「Discord が音声データを送ってくる前に自SSRCを通知する必要がある」）。つまり**自Botが何も喋っていなくても、この初期 OP5 送信が受信開始の前提**であり、discord.py は自動でやっている。
- `AudioPlayer` は再生開始時に `_speak(SpeakingState.voice)`、停止時に `_speak(SpeakingState.none)` を送る（player.py）。前項の「遷移が中継されるか未確認」はこの送信に対するサーバ側挙動の話。

UDP受信側:
- `VoiceConnectionState.add_socket_listener(callback)` / `remove_socket_listener()` が内部にあり、IP discovery 自体がこれを使っている（gateway.py `discover_ip()`）。受信ソケットを読むスレッド（SocketReader）から生パケット bytes がコールバックされる。voice-recv はこれを置き換えて復号・デコードまでやるが、**到着検知だけならこの listener に軽い関数を1つ足すだけで足りる**。
- `_speaking` のような他メンバー状態保持や decoder は本体に無い（decoder は voice-recv / py-cord 側の持ち物）。

### バージョン差異

- **2.7.0（2026-02）で DAVE 対応追加**、voice gateway v8 化。2.7.1 で `davey` 依存が無い場合にエラー/警告を出すようになった。
  - https://discordpy.readthedocs.io/en/stable/whats_new.html
- 2.6 以前は DAVE 非対応のため、2026-03-01 以降は通常VCに接続できない（close code 4017 の報告多数）。**現行運用は 2.7.1 以降が前提**。
- hook / add_socket_listener は非公開APIのため、将来バージョンでシグネチャが変わる可能性は常にある。バージョン固定（pin）と、起動時に `hasattr` 等で差し込み口の存在を検証して無ければ推定のみに落とす防御が必要。

## 3. 音声受信の公式サポート状況・フォーク・DAVEの影響

### 公式サポート: なし（ただしプロトコル自体は文書化されている）

公式docsは「デフォルトでは voice server が VC 内全ユーザーの voice data を UDP で送ってくる」と明記しており、受信パケットの形式（RTPヘッダ＋暗号化Opus）も文書化されている。つまり**受信そのものはプロトコル上想定内**だが、Bot向けに「録音/受信API」として保証・サポートされているわけではない、というのが正確な表現。
- https://docs.discord.com/developers/topics/voice-connections

### ライブラリ状況（2026-12 時点）

| ライブラリ | 受信 | DAVE | 備考 |
|---|---|---|---|
| discord.py 本体 (2.7.1) | なし（送信のみ） | 送信対応（davey依存） | 受信は意図的に非搭載 |
| discord-ext-voice-recv | あり（AudioSink、`get_speaking()`、speaking start/stop合成イベント） | **PyPI版は未対応**。DAVE復号は未マージPR #54 等のコミュニティパッチ頼み | alpha、安定性保証なしと明記。https://github.com/imayhaveborkedit/discord-ext-voice-recv / https://github.com/imayhaveborkedit/discord-ext-voice-recv/pull/54 |
| py-cord (2.8.x) | あり（`discord.sinks`、`start_recording`） | 送信は2.8.0で対応。受信側DAVE復号は版・ブランチにより状況が割れており、2.8.1で復号できるとする報告と、未マージPRブランチが必要とする報告が混在（**未確認**、要実機検証） | discord.py と import 名が衝突するため移行コスト大。https://docs.pycord.dev/en/v2.8.1/_modules/discord/voice/client.html |
| nextcord (3.2.0, 2026-05) | 本体に受信APIなし（discord.py系譜） | 3.2でDAVE対応（送信） | 受信するなら結局拡張頼み |
| discord.py-self | ユーザーアカウント用フォーク。受信機能を持つとされる | 未確認 | **セルフボットはDiscord ToS違反。本用途では採用不可**（通常Botトークンで使うものではない） |

DAVE必須化後に voice-recv の PyPI版で受信すると、transport復号は成功するが中身がDAVE暗号文のままOpusデコーダに渡り `OpusError: corrupted stream` で受信スレッドが死ぬ、という報告が複数ある。
- https://www.cursedshrine.com/blog/posts/discord-dave-e2ee-broke-voice-receive/
- https://www.xhepi.dev/logs/discord-dave-voice-receive/

### DAVE必須化の経緯（正確な時系列）

- 2024-09: DAVE導入開始、DM/GDM/VC/Go Live を順次E2EE化。
- 2025年中: Web・コンソール・Bot/アプリ等へ展開。
- **2026-03-01: E2EE必須化**。公式changelog「only support E2EE calls starting on March 1st, 2026 … any client or application not updated for DAVE support will no longer be able to participate」。非対応クライアントは close code **4017** で拒否される（Stage channel は例外）。
  - https://docs.discord.com/developers/change-log
  - https://docs.discord.com/developers/topics/voice-connections （DAVE節）

### 暗号化の二層構造

1. **Transport暗号化**（クライアント↔SFU、パケット単位）: 現在のモードは `aead_aes256_gcm_rtpsize`（preferred、ハードウェア次第）と `aead_xchacha20_poly1305_rtpsize`（required、必須サポート）。旧 `xsalsa20_poly1305` 系は deprecated。鍵は OP4 Session Description の `secret_key`。
2. **DAVE E2EE**（フレーム単位、参加者のみ）: Opusフレーム全体を AES-128-GCM で暗号化、送信者毎の ratchet 鍵を MLS グループから導出。SFUも中身を読めない。

**到着検知方式はどちらも復号しない**。RTPヘッダ（先頭12バイト: version/flags、payload type `0x78`=120、sequence、timestamp、SSRC）は平文であり、公式docsに形式が明記されている。DAVE必須化で壊れたのは「中身を読む」受信スタックであって、「ヘッダと到着時刻だけ見る」方式ではない。

## 4. 音声パケット到着検知方式の実現可能性

### 方式

1. 自Botは `self_deaf=False` で入室する（deaf 状態だとサーバが他者音声パケットを送ってこない。複数報告あり。discord.py master の `connect()` デフォルトは `self_deaf=False` だが、明示指定を推奨。既存Botが deaf 入室している場合は変更が必要で、見た目上も「スピーカーミュート解除」になる）。
   - https://www.xhepi.dev/logs/discord-dave-voice-receive/
2. voice websocket hook で OP5 を拾い、`user_id → ssrc` 対応表を作る（対象Botの user_id だけ保持すればよい）。
3. `add_socket_listener` に軽量コールバックを登録。パケット毎に:
   - 長さ12以上、payload type が 120（`data[1] & 0x7f == 0x78`）であること（RTCP等を除外）
   - SSRC（`data[8:12]` big-endian）が対象Botのものか
   - 一致したら `last_packet_time = monotonic()` を更新するだけ。**復号・デコード・保存は一切しない。**
4. 状態遷移は別途 watchdog（50〜100ms周期、またはタイマ）で判定:
   - idle 中に対象パケット到着 → speaking開始イベント（ダッキング開始/推定補正）
   - 最終パケットから閾値（例 300〜600ms）無音 → speaking終了イベント（ダッキング解除）

### 負荷

- Opusフレームは20ms周期＝発話中 50パケット/秒/人。コールバックはヘッダ数バイトの比較のみで、TTS合成や再生に比べれば誤差レベル。パケット毎に asyncio を起こさず、時刻更新だけして遷移判定を watchdog に寄せるのが省リソースの肝。
- 注意点は「対象Bot以外のパケットも全部届く」こと。デフォルトではVC全員の音声が送られてくるため、大人数VCで同時発話が多いと帯域とコールバック回数が増える（それでも同時20人発話で1000回/秒の軽い比較処理）。これを絞る公式手段が **OP15 Media Sink Wants**: SSRC毎に 0〜100 で受信要否を指定でき、`any: 0` ＋ 対象SSRC `100` で対象Botのパケットだけにできる。SSRCはOP5由来、Ready受信後いつでも送信可、再接続不要、と公式docsにある。
  - https://docs.discord.com/developers/topics/voice-connections （Media Sink Wants節）
  - discord.py には OP15 の公開APIが無いため、`ws.send_as_json({'op': 15, 'd': {'any': 0, '<ssrc>': 100}})` 相当の生送信が必要。**実機未確認**（βで検証項目に入れること）。効けば帯域・CPUとも最小化でき、プライバシー面でも「対象Bot以外のパケットはそもそも受け取らない」形になる。効かなくても方式自体は成立する（フィルタが受信側に移るだけ）。

### 精度・限界

- **開始検知**: 最初のパケット到着＝ほぼ実発話開始（ネットワーク遅延分のみ）。ただし対象Botが音声の前に無音フレームを先行送信する実装だと、その分だけ早くダッキングが始まる（実害は小さい）。逆に、OP5（SSRC対応付け）より先にパケットが届くケースが報告されており、その場合は対応付け完了まで開始検知が数十ms遅れる可能性がある。未知SSRCのパケットを短時間バッファして対応付け後に遡及判定する手もあるが、ダッキング用途では必須ではない。
- **終了検知**: 送信側は公式推奨として末尾に無音フレーム5個（`0xF8 0xFF 0xFE`、20ms×5=100ms）を送ってから止める。復号しない方式では無音フレームと音声フレームを確実には区別できない（パケット長による推測は可能だが、DAVE/transportのオーバーヘッド込みの長さ閾値は実測が必要で**未確認**）。よって終了は「最終パケット＋無音閾値」で判定し、実終了より 100ms＋閾値 分だけ解除が遅れる。ダッキング解除の遅れとしては許容範囲だが、閾値を短くしすぎると文中の短いポーズで解除→再ダッキングのバタつきが出る。300〜600ms程度＋ヒステリシスが現実的。
- **常時無音送信Bot**: 対象Botが無音フレームを常時送り続ける実装（keepalive目的等）だと到着検知は常時speaking判定になり破綻する。その場合はパケット長分布で無音を弾くか、推定方式にフォールバックするしかない。対象Botの実挙動は**未確認**であり、β検証の最重要項目。
- **SSRC変化**: 対象Botの再接続・再入室でSSRCは変わりうる。OP5受信毎に対応表を更新し、OP13 Client Disconnect や voice_state の退出で掃除すること。再接続直後の取りこぼしは推定方式がカバーする。
- **soundshare / priority フラグ**: 対象Botが soundshare mode で送ると speaking indicator は出ないが、パケット自体は届くので到着検知には影響しない。むしろOP5方式より堅い。
- **Stage channel**: DAVE対象外だが、パケット到着方式自体は同様に成立すると考えられる（**未確認**）。本用途は通常VCが主と想定。

### discord.py への差し込み箇所まとめ

| 差し込み口 | 役割 | 公開/非公開 |
|---|---|---|
| `VoiceConnectionState(hook=...)` 経由の voice ws hook | OP5受信（SSRC対応付け） | 非公開（拡張向け事実上の口） |
| 接続後に `vc._connection.hook` と現在の `vc.ws._hook` を両方ラップ | 上記の後付け版。再接続対策に両方必要という実例あり | 非公開・やや脆い |
| `vc._connection.add_socket_listener(cb)` | UDP生パケット到着 | 非公開 |
| `vc.ws.send_as_json(...)` で OP15 生送信 | 受信パケットの絞り込み | 非公開・実機未確認 |

いずれも内部APIのため、**discord.py のバージョンpin、起動時セルフチェック（属性存在確認）、失敗時の推定方式フォールバック**をセットで設計すること。voice-recv を丸ごと入れる必要はない（あちらは復号・デコード・sink処理まで含み、DAVE未対応のPyPI版は現行環境で壊れる。必要なのは hook と socket listener の2点だけ）。

## 5. 代替案の信頼性比較

| 方式 | 開始検知 | 終了検知 | 信頼性 | 備考 |
|---|---|---|---|---|
| メッセージ推定のみ（文字数×EMA等） | メッセージ受信時点から予測（実発話より早い/遅い両方あり） | 推定尺のみ。キュー待ち・合成遅延・割り込みで大きくずれる | 中（単独では限界） | 追加負荷ゼロ、壊れない。既存計画の主軸として妥当 |
| voice_state の self_mute 変化 | 対象Botが発話毎にmute切替する実装なら正確 | 同左 | 低〜中（相手依存） | 多くの読み上げBotは常時unmuteで、切替しない。するBot相手なら無料で使える補助信号 |
| Botのアクティビティ/ステータス（presence） | 更新頻度・内容とも相手依存 | 同左 | 低 | presence intent が必要になる場合あり。発話状態を出すBotは稀 |
| OP5 speaking遷移 | 届けば正確 | 届けば正確 | **未確認**（公式保証なし、初回のみ説が濃厚） | ログで確認できたらボーナス。前提にしない |
| パケット到着検知（本命） | 実パケット到着＝ほぼ正確 | 最終パケット＋閾値（100〜数百ms遅れ） | 高（常時無音送信Botを除く） | 復号不要でDAVE影響なし。内部API依存が弱点 |
| voice-recv / py-cord で完全受信＋音量判定 | 正確（無音フレームも区別可） | 正確 | 中（DAVE対応が不安定） | 復号・デコード分の負荷と依存リスク。ダッキングには過剰 |

## 6. 推奨方式と限界（正直に）

### 推奨: 推定 × パケット到着の二段構え

1. **先行ダッキングはメッセージ推定で開始**する。パケット到着を待つと、対象Botの発話頭に自Botの音が被る。推定は「早めに下げておく」用途に向く。
2. **パケット到着で実開始を確定**し、推定開始時刻との差をEMA補正の学習信号にする（合成遅延・キュー待ちの実測が取れる）。
3. **終了はパケット途絶（閾値300〜600ms）で確定**して解除。推定尺より早く終われば早く戻し、長引けば推定で勝手に解除しない。これが単独推定に対する最大の改善点。
4. パケット検知が使えない環境（内部API変更、対象Botの常時無音送信、OP5が来ない等）では**推定のみに自動フォールバック**し、機能低下をログに残す。ダッキング自体は止めない。
5. OP15 Media Sink Wants が効くなら `any:0`＋対象のみ受信にし、帯域・CPU・プライバシー懸念を最小化。効かなければ受信側フィルタで代替（方式は不変）。
6. 復号・デコード・録音・保存は一切しない設計を明記する。対象は「他Botの発話タイミング」だけで、人間の音声内容には触れない（OP15が効けば人間のパケット自体受け取らない）。それでも自Botが deaf 解除で入室する見た目の変化はあるため、利用者向け説明には一言入れるのが誠実。

### 限界

- discord.py 内部API（hook / add_socket_listener / OP15生送信）に依存する。公式保証はなく、バージョンアップで壊れる前提でpin＋検証＋フォールバックが必須。
- 終了検知には原理的に 100ms（末尾無音）＋無音閾値 の遅れが残る。文中のポーズとのトレードオフで、完全な「発話終了の瞬間」は取れない（完全受信＋無音判定なら可能だが、DAVE対応の不安定さと負荷に見合わない）。
- 対象Botが無音フレームを常時送る実装だと到着検知は使えない。パケット長ヒューリスティクスで救える可能性はあるが未検証。
- OP5の遷移中継・OP15の実効性・対象Botのパケット挙動（先行無音の有無、末尾無音、常時送信の有無）は**すべて実機未確認**。β環境で対象Bot相手に (a) OP5全ログ、(b) 対象SSRCパケットの到着時刻と長さのログ、(c) OP15送信前後の受信パケット内訳、を取れば1回で判定できる。

### 未確認事項リスト（β検証で潰す）

1. OP5 speaking遷移（1→0→1）が他クライアントに中継されるか
2. 対象読み上げBotのパケット送信パターン（先行無音・末尾無音・常時無音・20ms周期の安定性）
3. OP15 Media Sink Wants 生送信が現行discord.py 2.7.1＋現行Discordで効くか
4. 無音フレームのパケット長が音声フレームと長さで分離できるか（DAVE込み）
5. py-cord 2.8.1 の受信DAVE復号の実態（採用予定はないが、比較材料として）
6. Stage channel での挙動

## 根拠URL一覧

- Discord公式 Voice Connections: https://docs.discord.com/developers/topics/voice-connections
- Discord公式 Opcodes: https://docs.discord.com/developers/topics/opcodes-and-status-codes
- Discord公式 Change Log（DAVE必須化 2026-03-01）: https://docs.discord.com/developers/change-log
- discord.py 本体ソース（gateway.py, master）: https://raw.githubusercontent.com/Rapptz/discord.py/master/discord/gateway.py
- discord.py Changelog（2.7.0 DAVE対応）: https://discordpy.readthedocs.io/en/stable/whats_new.html
- discord.py voice receive RFC issue #1094: https://github.com/Rapptz/discord.py/issues/1094
- discord-ext-voice-recv README: https://github.com/imayhaveborkedit/discord-ext-voice-recv
- discord-ext-voice-recv DAVE対応PR #54（未マージ）: https://github.com/imayhaveborkedit/discord-ext-voice-recv/pull/54
- py-cord 2.8 voice client ソース: https://docs.pycord.dev/en/v2.8.1/_modules/discord/voice/client.html
- DAVE必須化後の受信破綻報告: https://www.cursedshrine.com/blog/posts/discord-dave-e2ee-broke-voice-receive/
- 同上（self_deaf・OP5順序問題含む）: https://www.xhepi.dev/logs/discord-dave-voice-receive/
