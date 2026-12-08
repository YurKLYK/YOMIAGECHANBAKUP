# YOMIAGECHAN テスト用Bot構成

本番Bot・本番DB・課金APIとは分離した、実Discord検証専用構成。

## 構成

- Discord Developer Portalでテスト専用Application/Botを作成
- 非公開テストサーバーにだけ招待
- Muse VMまたは専用Proxmox VMで `working/main.py` を起動
- 人間役の操作は所有者が手動で行う
- Stripe、Control API、共有設定API、CCFOLIAは無効
- DB・キャッシュ・ログはテスト専用ディレクトリに保存

## Discord側設定

Bot設定で以下を有効化する。

- Server Members Intent
- Message Content Intent

招待URLテンプレート:

```text
https://discord.com/oauth2/authorize?client_id=<APPLICATION_ID>&permissions=36817920&scope=bot%20applications.commands
```

権限はチャンネル閲覧、送信、埋め込み、添付、履歴閲覧、VC接続、発話、音声検出のみ。Administratorは付けない。

## 起動

1. `.env.example` を `.env` にコピー
2. テスト専用BotのトークンとApplication IDを設定
3. `YOMIAGE_ENV_FILE` にその `.env` を指定して起動

トークンをGit、Issue、チャットへ貼らない。

## 検証項目

- 起動、コマンド同期、メニュー表示
- VC参加・退出・移動
- 読み上げ、音楽、ラジオ、環境音の切替
- 再起動後の復元
- 長時間稼働時のCPU・メモリ・音切れ
- 障害時の他機能継続とログ

## 未解決

現スナップショットには `working/locales/` と `working/api_server/billing.py` が無い。実Bot検証前に揃える。

## Museへのメール報告

`src/email_reporter.py` で、異常・テスト結果・長時間稼働レポートをMuseのメールへ送れる。既定では無効で、同一キーの通知は15分間抑制し、トークン類とURLクエリは伏せる。SMTP認証情報は専用アカウント／アプリパスワードを使い、Gitへ入れない。
