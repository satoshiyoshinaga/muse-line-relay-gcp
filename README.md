# muse-line-relay (Google Cloud Run + Firestore)

LINE 公式アカウント（Messaging API）からの Webhook を受け取り、**HMAC-SHA256 署名検証**と**送信元 Allowlist チェック**のうえ Firestore に一時保存し、Meta Muse（などのポーリング型 AI エージェント）から安全に取り出すための最小リレーサービスです。

> **着想元**: Cloudflare Worker + KV による自作リレー方式のアイデアを、Google Cloud（Cloud Run + Firestore）および Google AI Pro 特典の毎月 $10 Google Cloud クレジット / 常時無料枠で運用できるよう Python (FastAPI) で再実装したものです。

## アーキテクチャ

```mermaid
flowchart LR
    LINE["LINE 公式アカウント<br/>(1対1 / グループ)"] -- "POST /webhook<br/>(x-line-signature)" --> CR["Cloud Run<br/>muse-line-relay"]
    CR -- "保存 (TTL 24h)" --> FS["Firestore<br/>(Native mode)"]
    MUSE["Meta Muse<br/>(約1分ごとにポーリング)"] -- "GET /events<br/>DELETE /events/{id}<br/>(Bearer RELAY_API_TOKEN)" --> CR
    MUSE -- "POST /v2/bot/message/reply<br/>(replyToken使用・無料枠消費なし)" --> LINE
```

## セキュリティ設計

- **LINE 署名検証 (`x-line-signature`)**: HMAC-SHA256 + 定数時間比較（`hmac.compare_digest`）でなりすまし Webhook を遮断
- **送信元 Allowlist (`ALLOWED_SOURCE_IDS` / Fail-Closed)**: 許可した LINE `userId` / `groupId` / `roomId` 以外のイベントは Firestore に保存せず破棄（`ALLOWED_SOURCE_IDS` 未設定・空の場合も全破棄して安全側に倒す設計。第三者の友だち追加経由のプロンプトインジェクション対策）
- **最小権限 & 仕様非公開**: Cloud Run 側に専用の Bearer トークン認証（`RELAY_API_TOKEN`）を持たせることで、Muse 側に GCP の IAM 権限やサービスアカウント鍵を渡さずに運用可能。公開 URL 上の `/docs`・`/openapi.json` も無効化済み
- **自動削除 (TTL 24h)**: 処理済みイベントは即削除、未処理イベントも Firestore TTL ポリシー（`expireAt`）で 24 時間後に自動削除

> **グループトークで利用する際の注意**
> `groupId` を `ALLOWED_SOURCE_IDS` に追加すると、**そのグループに参加しているメンバー全員の発言**が Muse 側（接続済みのコネクタ権限）で処理されます。必ず家族など信頼できるクローズドなグループに限定してください。

## エンドポイント

| Method & Path | 認証 | 役割 |
| :--- | :--- | :--- |
| `GET /` | なし | 稼働確認（`muse-line-relay is running`） |
| `POST /webhook` | `x-line-signature` | LINE Webhook 受信 → 署名検証＆Allowlist 判定 → Firestore 保存 → 即 `200 OK` |
| `GET /events` | `Authorization: Bearer <RELAY_API_TOKEN>` | 未処理イベント一覧取得（古い順・`?limit=50`） |
| `DELETE /events/{id}` | `Authorization: Bearer <RELAY_API_TOKEN>` | 処理済みイベントの削除 |
| `POST /events/ack` | `Authorization: Bearer <RELAY_API_TOKEN>` | 複数イベント一括削除（`{"ids": ["..."]}`） |

## デプロイ手順（Google Cloud）

### 1. 事前準備

1. **LINE 公式アカウント & Messaging API チャネルを作成**
   - 「応答メッセージ」「あいさつメッセージ」をオフ
   - LINE Developers コンソールで **チャネルシークレット** と **チャネルアクセストークン（長期）** を控える
2. **Google Cloud プロジェクトを作成**し、`gcloud` CLI でログイン

### 2. API 有効化 & Firestore 作成（初回のみ）

```bash
PROJECT_ID="your-gcp-project-id"
REGION="asia-northeast1"

gcloud config set project "$PROJECT_ID"
gcloud services enable \
  run.googleapis.com \
  cloudbuild.googleapis.com \
  artifactregistry.googleapis.com \
  firestore.googleapis.com

# Firestore（Native モード）を作成
gcloud firestore databases create --location="$REGION" --type=firestore-native

# 24時間自動削除用の TTL ポリシーを有効化
gcloud firestore fields ttls update expireAt \
  --collection-group=muse_line_events \
  --enable-ttl
```

### 3. Cloud Run へデプロイ

```bash
# Muse ポーリング用のランダムトークンを生成（控えておく）
export RELAY_API_TOKEN=$(openssl rand -hex 32)
echo "RELAY_API_TOKEN=${RELAY_API_TOKEN}"

# LINE Developers の「チャネル基本設定」にあるチャネルシークレット
export LINE_CHANNEL_SECRET="your-line-channel-secret"

# 許可する送信元 ID（カンマ区切り・必須。未設定の場合は安全のため全イベントを破棄します）
# 自分の userId は LINE Developers コンソール「チャネル基本設定」→「あなたのユーザーID」で確認できます
export ALLOWED_SOURCE_IDS="Uxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx"

gcloud run deploy muse-line-relay \
  --source . \
  --project "$PROJECT_ID" \
  --region asia-northeast1 \
  --allow-unauthenticated \
  --min-instances 0 \
  --max-instances 2 \
  --memory 256Mi \
  --set-env-vars "^:^LINE_CHANNEL_SECRET=${LINE_CHANNEL_SECRET}:RELAY_API_TOKEN=${RELAY_API_TOKEN}:ALLOWED_SOURCE_IDS=${ALLOWED_SOURCE_IDS}"
```

> ※個人用の最小構成・無料枠優先のため環境変数（`--set-env-vars`）で渡していますが、より厳格に管理したい場合は Secret Manager（`--set-secrets`）の利用を推奨します。

デプロイ後に出力される Service URL（例: `https://muse-line-relay-xxxxxxxxxx-an.a.run.app`）を確認し、LINE Developers コンソールの **Webhook URL** に `<Service URL>/webhook` を登録して「Webhookの利用」をオン →「検証」が成功すれば完了です。

> **あとから送信元 ID（家族グループ等）を追加するとき**
> グループに招待してテストメッセージを1通送ると、署名検証通過後に Cloud Run のログへ破棄された `groupId`（`C...`）が出力されます。ID を確認したら、`^:^`（区切り文字エスケープ）付きでカンマ区切りリストを更新します。
> ```bash
> gcloud run services update muse-line-relay \
>   --project "$PROJECT_ID" \
>   --region asia-northeast1 \
>   --update-env-vars "^:^ALLOWED_SOURCE_IDS=Uxxxx,Cyyyy"
> ```

## Muse 側の設定プロンプト例

`RELAY_API_TOKEN` と `LINE_CHANNEL_ACCESS_TOKEN` はチャット本文に直貼りせず、Muse の安全な保存先（Vault 等）に保管したうえで、以下のように依頼します。

```markdown
LINE公式アカウントからのメッセージをリレーサーバー（Cloud Run + Firestore）経由で受け取り、LINE に返信するポーリングの仕組みを作ってください。

- Base URL: `<Service URL>`
- 認証ヘッダー: `Authorization: Bearer <RELAY_API_TOKEN>`
- 未処理イベント取得: `GET <Service URL>/events`
- 処理済みイベント削除: `DELETE <Service URL>/events/{id}`（一括削除: `POST <Service URL>/events/ack`）
- 約1分間隔でポーリングし、新着テキストメッセージがあれば LINE Reply API（`replyToken` 使用・無料枠消費なし）で返信する。期限切れ時のみ Push API にフォールバックする。
- 画像メッセージ（`event.message.type == "image"`）を受け取った場合は、`GET https://api-data.line.me/v2/bot/message/{messageId}/content` で画像を取得して処理する。
- 処理済みイベント（スタンプ等含む）は必ず削除する。
- 店名・病院名・人名などの固有名詞は言い換えせず原文のまま扱うこと。
```

> **画像・ファイルも読み取りたい場合の注意**
> LINE Messaging API はメッセージ送信（`api.line.me`）とコンテンツ取得（`api-data.line.me`）でホストが分かれています。画像や添付ファイルも Muse に読ませたい場合は、Muse のコネクタ／Vault の許可ホストに **`api.line.me` と `api-data.line.me` の両方** を含めて長期チャネルアクセストークンを登録してください（リレー側の変更は不要です）。

## ローカルテスト

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt -r requirements-dev.txt
pytest -v
```

## 免責・利用スコープについて

- 本リポジトリは、自分自身や家族グループなど **明示的に許可したクローズドな送信元（`ALLOWED_SOURCE_IDS`）での個人利用** を想定した非公式の最小サンプルです。不特定多数向けの公開 Bot として運用する場合は、LINE ユーザーデータポリシー・プライバシーポリシーの掲示・外部 AI へのデータ送信に関する規約確認などを別途行ってください。
- 本リポジトリは個人による非公式プロジェクトであり、Meta・LINEヤフー・Google 各社とは無関係です。

## License

MIT License — see [LICENSE](LICENSE).
