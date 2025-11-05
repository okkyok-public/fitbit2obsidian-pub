#!/bin/bash

# --- .env ファイルを読み込む ---
if [ -f .env ]; then
    echo "ℹ️ .envファイルを読み込んでいます..."
    set -o allexport
    source .env
    set +o allexport
else
    echo "❌ エラー: .envファイルが見つかりません。"
    exit 1
fi
# --------------------------

# Fitbit to Obsidian 同期システムのデプロイスクリプト

set -e

echo "🚀 Fitbit to Obsidian 同期システムをデプロイします..."

# 関数名（未設定時のデフォルト）
FUNCTION_NAME=${FUNCTION_NAME:-fitbit-sync}

# 環境変数の確認
required_vars=("FITBIT_CLIENT_ID" "FITBIT_CLIENT_SECRET" "WEBDAV_URL" "WEBDAV_USERNAME" "WEBDAV_PASSWORD")

for var in "${required_vars[@]}"; do
    if [ -z "${!var}" ]; then
        echo "❌ エラー: 環境変数 $var が設定されていません"
        echo "以下のコマンドで環境変数を設定してください:"
        echo "export $var=\"your_value\""
        exit 1
    fi
done

echo "✅ 環境変数の確認完了"

# プロジェクトIDの確認
PROJECT_ID=$(gcloud config get-value project 2>/dev/null)
if [ -z "$PROJECT_ID" ]; then
    echo "❌ エラー: Google Cloudプロジェクトが設定されていません"
    echo "以下のコマンドでプロジェクトを設定してください:"
    echo "gcloud config set project YOUR_PROJECT_ID"
    exit 1
fi

echo "📋 プロジェクトID: $PROJECT_ID"

# リージョンの設定（デフォルト: asia-northeast1）
REGION=${REGION:-asia-northeast1}
echo "🌏 リージョン: $REGION"

# Cloud Functions APIの有効化
echo "🔧 必要なAPIを有効化しています..."
gcloud services enable cloudfunctions.googleapis.com
gcloud services enable cloudbuild.googleapis.com
gcloud services enable cloudscheduler.googleapis.com
gcloud services enable secretmanager.googleapis.com
gcloud services enable appengine.googleapis.com
gcloud services enable iamcredentials.googleapis.com

echo "🔐 Secret Manager権限を設定しています..."
# Cloud FunctionのサービスアカウントにSecret Manager権限を付与
PROJECT_NUMBER=$(gcloud projects describe "$PROJECT_ID" --format='value(projectNumber)')
SERVICE_ACCOUNT="$PROJECT_NUMBER-compute@developer.gserviceaccount.com"

gcloud projects add-iam-policy-binding "$PROJECT_ID" \
    --member="serviceAccount:$SERVICE_ACCOUNT" \
    --role="roles/secretmanager.secretAccessor"

gcloud projects add-iam-policy-binding "$PROJECT_ID" \
    --member="serviceAccount:$SERVICE_ACCOUNT" \
    --role="roles/secretmanager.secretVersionManager"

# 関数のデプロイ
echo "📦 Cloud Functionsをデプロイしています..."
gcloud functions deploy fitbit-sync \
    --runtime python312 \
    --trigger-http \
    --entry-point fitbit_sync_handler \
    --memory 256MB \
    --timeout 540s \
    --region $REGION \
    --set-env-vars FITBIT_CLIENT_ID="$FITBIT_CLIENT_ID",FITBIT_CLIENT_SECRET="$FITBIT_CLIENT_SECRET",FITBIT_REFRESH_TOKEN="${FITBIT_REFRESH_TOKEN:-}",FITBIT_AUTH_CODE="${FITBIT_AUTH_CODE:-}",FITBIT_CODE_VERIFIER="${FITBIT_CODE_VERIFIER:-}",WEBDAV_URL="$WEBDAV_URL",WEBDAV_USERNAME="$WEBDAV_USERNAME",WEBDAV_PASSWORD="$WEBDAV_PASSWORD",WEBDAV_PATH="$WEBDAV_PATH",FITBIT_HEADING_TEMPLATE="${FITBIT_HEADING_TEMPLATE:-## 📊 Fitbitデータ ({date})}",DAILY_NOTE_FILENAME_FORMAT="${DAILY_NOTE_FILENAME_FORMAT:-📅{date}({weekday}).md}",TZ="${TZ:-Asia/Tokyo}",SECRET_NAME="${SECRET_NAME:-fitbit-refresh-token}",SECRET_MANAGER_TTL_SECONDS="${SECRET_MANAGER_TTL_SECONDS:-21600}",SECRET_CLEANUP_MODE="${SECRET_CLEANUP_MODE:-latest}",SECRET_KEEP_LAST="${SECRET_KEEP_LAST:-2}",GOOGLE_CLOUD_PROJECT="$PROJECT_ID",GCP_PROJECT="$PROJECT_ID" 

echo "✅ Cloud Functionsのデプロイ完了"

# Cloud FunctionsのURLを取得 (Gen1/Gen2両対応)
FUNCTION_URL=$(gcloud functions describe "$FUNCTION_NAME" --region="$REGION" --format='value(url)' 2>/dev/null || gcloud functions describe "$FUNCTION_NAME" --region="$REGION" --format='value(serviceConfig.uri)' 2>/dev/null)

if [ -z "$FUNCTION_URL" ]; then
    echo "❌ エラー: Cloud FunctionのURL取得に失敗しました。"
    echo "Google Cloudコンソールで関数の状態を確認してください。"
    exit 1
fi

echo "🔗 関数URL: $FUNCTION_URL"

# OIDC で呼び出すためのスケジューラ用サービスアカウント設定
SCHEDULER_SA_ID=${SCHEDULER_SA_ID:-scheduler-invoker}
SCHEDULER_SA_EMAIL="$SCHEDULER_SA_ID@$PROJECT_ID.iam.gserviceaccount.com"

echo "👤 スケジューラ用サービスアカウントを準備しています: $SCHEDULER_SA_EMAIL"
if ! gcloud iam service-accounts describe "$SCHEDULER_SA_EMAIL" >/dev/null 2>&1; then
    gcloud iam service-accounts create "$SCHEDULER_SA_ID" \
        --description="Cloud Scheduler OIDC invoker for $FUNCTION_NAME" \
        --display-name="Scheduler Invoker"
fi

# 関数のInvoker権限を付与（スケジューラSAと現在のユーザー）
CURRENT_USER=$(gcloud config get-value account 2>/dev/null)
echo "🔐 Invoker権限を付与しています..."
gcloud functions add-iam-policy-binding "$FUNCTION_NAME" \
    --region="$REGION" \
    --member="serviceAccount:$SCHEDULER_SA_EMAIL" \
    --role="roles/cloudfunctions.invoker"

if [ -n "$CURRENT_USER" ]; then
gcloud functions add-iam-policy-binding "$FUNCTION_NAME" \
    --region="$REGION" \
    --member="user:$CURRENT_USER" \
    --role="roles/cloudfunctions.invoker"
fi

# Cloud Scheduler サービスエージェントに SA でのトークン発行権限を付与
# サービスエージェント: service-$PROJECT_NUMBER@gcp-sa-cloudscheduler.iam.gserviceaccount.com
CS_AGENT="service-$PROJECT_NUMBER@gcp-sa-cloudscheduler.iam.gserviceaccount.com"
gcloud iam service-accounts add-iam-policy-binding "$SCHEDULER_SA_EMAIL" \
    --member="serviceAccount:$CS_AGENT" \
    --role="roles/iam.serviceAccountTokenCreator"

# Cloud Schedulerジョブの作成（既存の場合は更新）
echo "⏰ Cloud Schedulerジョブを設定しています..."

# App Engineアプリケーションの存在確認
if ! gcloud app describe >/dev/null 2>&1; then
    echo "📱 App Engineアプリケーションを作成しています..."
    gcloud app create --region=$REGION
fi

# 既存のジョブを削除（エラーを無視）
gcloud scheduler jobs delete fitbit-sync-job --location=$REGION --quiet >/dev/null 2>&1 || true

# 新しいジョブを作成 (同期)
gcloud scheduler jobs create http fitbit-sync-job \
    --schedule="30 9 * * *" \
    --uri="$FUNCTION_URL" \
    --http-method=POST \
    --location=$REGION \
    --time-zone="Asia/Tokyo" \
    --oidc-service-account-email="$SCHEDULER_SA_EMAIL" \
    --oidc-token-audience="$FUNCTION_URL" \
    --description="Fitbitデータを毎日午前9時30分に同期（OIDC認証）"

echo "✅ Cloud Schedulerジョブの設定完了"

# クリーンアップ専用のスケジュールを追加（毎日 09:40 JST）
echo "⏰ Secret Managerクリーンアップジョブを設定しています..."
gcloud scheduler jobs delete fitbit-cleanup-job --location=$REGION --quiet >/dev/null 2>&1 || true
gcloud scheduler jobs create http fitbit-cleanup-job \
    --schedule="40 9 * * *" \
    --uri="$FUNCTION_URL?action=cleanup" \
    --http-method=POST \
    --location=$REGION \
    --time-zone="Asia/Tokyo" \
    --oidc-service-account-email="$SCHEDULER_SA_EMAIL" \
    --oidc-token-audience="$FUNCTION_URL" \
    --description="Secret Managerの古いバージョンを最新2件を残して破棄（OIDC認証）"

# テスト実行（認証付き）
echo "🧪 テスト実行を開始します (OIDC トークン付き)..."
ID_TOKEN=$(gcloud auth print-identity-token 2>/dev/null || echo "")
if [ -n "$ID_TOKEN" ]; then
  curl -X POST "$FUNCTION_URL" -H "Authorization: Bearer $ID_TOKEN" -H "Content-Type: application/json" -d '{}' || echo "⚠️ テスト実行でエラーが発生しました"
else
  echo "⚠️ IDトークンを取得できませんでした。手動で以下を実行してください:"
  echo "   curl -H 'Authorization: Bearer \$(gcloud auth print-identity-token)' -H 'Content-Type: application/json' -X POST '$FUNCTION_URL'"
fi

echo ""
echo "🎉 デプロイが完了しました！"
echo ""
echo "📋 設定内容:"
echo "  - 関数名: fitbit-sync"
echo "  - リージョン: $REGION"
echo "  - スケジュール: 毎日午前9時30分 (30 9 * * *)"
echo "  - クリーンアップ: 毎日午前9時40分 (40 9 * * *)"
echo "  - タイムゾーン: Asia/Tokyo"
echo ""
echo "🔍 ログの確認:"
echo "  gcloud functions logs read fitbit-sync --region=$REGION --limit=50"
echo ""
echo "🔧 手動実行:"
echo "  curl -H 'Authorization: Bearer \$(gcloud auth print-identity-token)' -H 'Content-Type: application/json' -X POST \"$FUNCTION_URL\""
echo ""
echo "⏰ スケジューラーの管理:"
echo "  gcloud scheduler jobs list --location=$REGION"
echo "  gcloud scheduler jobs run fitbit-sync-job --location=$REGION"
echo ""
