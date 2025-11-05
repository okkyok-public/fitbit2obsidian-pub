import os
import logging
from datetime import datetime, timedelta, timezone
from typing import List
from google.cloud import secretmanager

# ログ設定
logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)
handler = logging.StreamHandler()
handler.setFormatter(logging.Formatter('%(asctime)s - %(levelname)s - %(message)s'))
logger.addHandler(handler)

def destroy_old_versions(project_id: str, secret_id: str, keep_last: int = 3, older_than_days: int = 90) -> int:
    """古いシークレットバージョンを破棄する。

    keep_last: 最も新しいバージョンをいくつ保持するか
    older_than_days: 何日より古いバージョンを対象にするか（作成日時ベース）
    戻り値: 破棄した件数
    """
    client = secretmanager.SecretManagerServiceClient()
    parent = f"projects/{project_id}/secrets/{secret_id}"
    versions = list(client.list_secret_versions(request={"parent": parent}))

    # 作成日時で新しい順に並び替え
    versions_sorted = sorted(
        versions,
        key=lambda v: v.create_time.timestamp() if v.create_time else 0,
        reverse=True,
    )

    now = datetime.now(timezone.utc)
    threshold = now - timedelta(days=older_than_days)

    destroyed = 0
    for idx, v in enumerate(versions_sorted):
        name = v.name
        create_ts = v.create_time.timestamp() if v.create_time else 0
        create_dt = datetime.fromtimestamp(create_ts, timezone.utc) if create_ts else None

        # 直近 keep_last は保持
        if idx < keep_last:
            continue

        # 既にDESTROYEDはスキップ
        if v.state == secretmanager.SecretVersion.State.DESTROYED:
            continue

        # 古さ判定
        if create_dt and create_dt < threshold:
            logger.info(f"Destroy: {name} (created: {create_dt.isoformat()})")
            client.destroy_secret_version(request={"name": name})
            destroyed += 1

    logger.info(f"Destroyed {destroyed} old versions for {secret_id}")
    return destroyed

def destroy_all_but_latest(project_id: str, secret_id: str, keep_last: int = 2) -> int:
    """最新のバージョンを keep_last 件だけ残し、その他を即時破棄する。

    keep_last: 最も新しいバージョンをいくつ保持するか（デフォルト2）
    戻り値: 破棄した件数
    """
    client = secretmanager.SecretManagerServiceClient()
    parent = f"projects/{project_id}/secrets/{secret_id}"
    versions = list(client.list_secret_versions(request={"parent": parent}))

    versions_sorted = sorted(
        versions,
        key=lambda v: v.create_time.timestamp() if v.create_time else 0,
        reverse=True,
    )

    destroyed = 0
    for idx, v in enumerate(versions_sorted):
        if idx < keep_last:
            continue
        if v.state == secretmanager.SecretVersion.State.DESTROYED:
            continue
        name = v.name
        logger.info(f"Destroy (keep_latest): {name}")
        client.destroy_secret_version(request={"name": name})
        destroyed += 1

    logger.info(f"Destroyed {destroyed} versions (kept latest {keep_last}) for {secret_id}")
    return destroyed

if __name__ == "__main__":
    project_id = os.environ.get("GOOGLE_CLOUD_PROJECT", "your-project-id-here")
    secret_id = os.environ.get("SECRET_NAME", "fitbit-refresh-token")
    keep_last = int(os.environ.get("SECRET_KEEP_LAST", "3"))
    older_than_days = int(os.environ.get("SECRET_OLDER_THAN_DAYS", "90"))

    mode = os.environ.get("SECRET_CLEANUP_MODE", "age")  # age or latest
    if mode == "latest":
        keep_latest = int(os.environ.get("SECRET_KEEP_LAST", "2"))
        destroy_all_but_latest(project_id, secret_id, keep_last=keep_latest)
    else:
        destroy_old_versions(project_id, secret_id, keep_last=keep_last, older_than_days=older_than_days)


