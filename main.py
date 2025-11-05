import os
import json
import logging
import requests
import base64
import secrets
import hashlib
from datetime import datetime, timedelta, timezone
from typing import Dict, Any, Optional
from google.cloud import secretmanager
try:
    # ローカル/Cloud Functionsでの相対/同階層インポート両対応
    from cleanup_secrets import destroy_all_but_latest
except Exception:  # noqa: BLE001
    destroy_all_but_latest = None

# 日本時間タイムゾーン設定
JST = timezone(timedelta(hours=9))

# ログ設定（日本時間対応）
class JSTFormatter(logging.Formatter):
    def formatTime(self, record, datefmt=None):
        dt = datetime.fromtimestamp(record.created, JST)
        if datefmt:
            return dt.strftime(datefmt)
        return dt.strftime('%Y-%m-%d %H:%M:%S JST')

# ログハンドラーの設定
logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)
handler = logging.StreamHandler()
formatter = JSTFormatter('%(asctime)s - %(levelname)s - %(message)s')
handler.setFormatter(formatter)
logger.addHandler(handler)

class FitbitToObsidianSync:
    """FitbitデータをObsidianに同期するクラス"""
    
    def __init__(self):
        self.fitbit_client_id = os.environ.get('FITBIT_CLIENT_ID')
        self.fitbit_client_secret = os.environ.get('FITBIT_CLIENT_SECRET')
        self.fitbit_refresh_token = os.environ.get('FITBIT_REFRESH_TOKEN')
        self.fitbit_auth_code = os.environ.get('FITBIT_AUTH_CODE')  # 初回セットアップ用認証コード
        self.fitbit_code_verifier = os.environ.get('FITBIT_CODE_VERIFIER')  # PKCE用Code Verifier
        self.webdav_url = os.environ.get('WEBDAV_URL')
        self.webdav_username = os.environ.get('WEBDAV_USERNAME')
        self.webdav_password = os.environ.get('WEBDAV_PASSWORD')
        self.webdav_path = os.environ.get('WEBDAV_PATH')
        self.fitbit_heading_template = os.environ.get('FITBIT_HEADING_TEMPLATE', '## 📊 Fitbitデータ ({date})')
        self.daily_note_filename_format = os.environ.get('DAILY_NOTE_FILENAME_FORMAT', '📅{date}({weekday}).md')
        
        # 必須環境変数の検証
        if not self.webdav_url:
            logger.error("WEBDAV_URL環境変数が設定されていません")
        if not self.webdav_username:
            logger.error("WEBDAV_USERNAME環境変数が設定されていません")
        if not self.webdav_password:
            logger.error("WEBDAV_PASSWORD環境変数が設定されていません")
        if not self.webdav_path:
            logger.error("WEBDAV_PATH環境変数が設定されていません")
        
        logger.info(f"WebDAV設定: URL={self.webdav_url}, PATH={self.webdav_path}")
        
        # Google Cloud設定
        self.project_id = os.environ.get('GOOGLE_CLOUD_PROJECT', 'your-project-id-here')
        self.secret_name = os.environ.get('SECRET_NAME', 'fitbit-refresh-token')
        
        # Secret Managerクライアント初期化
        self.secret_client = secretmanager.SecretManagerServiceClient()

        # Secret Managerアクセスのメモリキャッシュ（起動時ロード + TTL）
        self._cached_refresh_token: Optional[str] = None
        self._cached_refresh_token_expiry: Optional[datetime] = None
        # 環境変数でTTL秒を上書き可能（デフォルト6時間）
        try:
            ttl_env = os.environ.get('SECRET_MANAGER_TTL_SECONDS')
            self._secret_ttl_seconds = int(ttl_env) if ttl_env else 6 * 60 * 60
        except Exception:
            self._secret_ttl_seconds = 6 * 60 * 60
        # 起動時一度だけロードしてキャッシュ
        try:
            token = self._access_secret_manager_latest_token()
            if token:
                self._set_refresh_token_cache(token)
        except Exception as e:
            logger.warning(f"起動時のSecret Managerロードに失敗: {e}")
        
        # 日本語曜日マッピング
        self.weekdays_jp = {
            0: '月', 1: '火', 2: '水', 3: '木', 4: '金', 5: '土', 6: '日'
        }
        
        # Fitbit APIのベースURL
        self.fitbit_api_base = 'https://api.fitbit.com/1/user/-'
        
        # アクセストークン（実行時に取得）
        self.access_token = None
    
    def _set_refresh_token_cache(self, token: str) -> None:
        self._cached_refresh_token = token
        self._cached_refresh_token_expiry = datetime.now(timezone.utc) + timedelta(seconds=self._secret_ttl_seconds)

    def _access_secret_manager_latest_token(self) -> Optional[str]:
        secret_path = f"projects/{self.project_id}/secrets/{self.secret_name}/versions/latest"
        response = self.secret_client.access_secret_version(request={"name": secret_path})
        return response.payload.data.decode("UTF-8")

    def get_refresh_token_from_secret_manager(self) -> Optional[str]:
        """Secret Managerからリフレッシュトークンを取得（TTLキャッシュ）"""
        # キャッシュが生きていればそれを返す
        if self._cached_refresh_token and self._cached_refresh_token_expiry and datetime.now(timezone.utc) < self._cached_refresh_token_expiry:
            return self._cached_refresh_token
        # 期限切れまたは未キャッシュの場合のみSecret Managerへアクセス
        try:
            token = self._access_secret_manager_latest_token()
            if token:
                self._set_refresh_token_cache(token)
                logger.info("Secret Managerからリフレッシュトークンを取得（キャッシュ更新）")
            return token
        except Exception as e:
            logger.warning(f"Secret Managerからのトークン取得に失敗: {e}")
            # フォールバック: 環境変数から取得（これもキャッシュ）
            if self.fitbit_refresh_token:
                self._set_refresh_token_cache(self.fitbit_refresh_token)
            return self.fitbit_refresh_token
    
    def save_refresh_token_to_secret_manager(self, new_refresh_token: str) -> bool:
        """新しいリフレッシュトークンをSecret Managerに保存"""
        try:
            # シークレットが存在しない場合は作成
            try:
                parent = f"projects/{self.project_id}"
                secret_id = self.secret_name
                secret = {"replication": {"automatic": {}}}
                self.secret_client.create_secret(
                    request={"parent": parent, "secret_id": secret_id, "secret": secret}
                )
                logger.info(f"新しいシークレット '{self.secret_name}' を作成しました")
            except Exception:
                # シークレットが既に存在する場合は無視
                pass
            
            # 新しいバージョンを追加
            parent = f"projects/{self.project_id}/secrets/{self.secret_name}"
            payload = {"data": new_refresh_token.encode("UTF-8")}
            self.secret_client.add_secret_version(
                request={"parent": parent, "payload": payload}
            )
            logger.info("新しいリフレッシュトークンをSecret Managerに保存しました")
            # キャッシュも更新
            self._set_refresh_token_cache(new_refresh_token)

            # 保存直後クリーンアップ（最新N件のみ保持）
            try:
                keep_last_env = int(os.environ.get('SECRET_KEEP_LAST', '2'))
            except Exception:
                keep_last_env = 2
            cleanup_mode = os.environ.get('SECRET_CLEANUP_MODE', 'latest')
            if cleanup_mode == 'latest' and destroy_all_but_latest:
                try:
                    destroyed = destroy_all_but_latest(self.project_id, self.secret_name, keep_last=keep_last_env)
                    logger.info(f"保存直後クリーンアップ実行: 破棄 {destroyed} 件 (最新{keep_last_env}保持)")
                except Exception as ce:  # noqa: BLE001
                    logger.warning(f"保存直後クリーンアップに失敗: {ce}")
            return True
        except Exception as e:
            logger.error(f"Secret Managerへのトークン保存に失敗: {e}")
            return False
    
    def _setup_initial_refresh_token(self) -> None:
        """初回セットアップ: 認証コードからリフレッシュトークンを取得してSecret Managerに保存（PKCE対応）"""
        try:
            logger.info(f"認証コード: {self.fitbit_auth_code[:10]}... を使用してリフレッシュトークンを取得中")
            
            # PKCE用のパラメータを生成
            code_verifier, code_challenge = self._generate_pkce_pair()
            
            # 認証コードをリフレッシュトークンに交換
            token_url = "https://api.fitbit.com/oauth2/token"
            headers = {
                "Content-Type": "application/x-www-form-urlencoded",
                "Authorization": f"Basic {self._get_basic_auth()}"
            }
            data = {
                "client_id": self.fitbit_client_id,
                "grant_type": "authorization_code",
                "redirect_uri": "http://localhost:8080",
                "code": self.fitbit_auth_code,
                "code_verifier": code_verifier
            }
            
            response = requests.post(token_url, headers=headers, data=data)
            response.raise_for_status()
            
            token_data = response.json()
            refresh_token = token_data.get('refresh_token')
            
            if not refresh_token:
                logger.error("レスポンスにリフレッシュトークンが含まれていません")
                return
            
            # Secret Managerに保存
            if self.save_refresh_token_to_secret_manager(refresh_token):
                logger.info("✅ 初回セットアップ完了: リフレッシュトークンをSecret Managerに保存しました")
                logger.info("🔄 次回デプロイ時は FITBIT_AUTH_CODE 環境変数を削除してください")
            else:
                logger.error("❌ 初回セットアップ失敗: Secret Managerへの保存に失敗しました")
                
        except requests.exceptions.RequestException as e:
            logger.error(f"初回セットアップエラー: {e}")
            if e.response is not None:
                logger.error(f"Fitbit APIからのエラーレスポンス: {e.response.text}")
        except Exception as e:
            logger.error(f"初回セットアップで予期しないエラー: {e}")
    
    def refresh_access_token(self) -> Optional[str]:
        """アクセストークンをリフレッシュ（自動復旧機能付き）"""
        # まずSecret Managerから最新のリフレッシュトークンを取得
        current_refresh_token = self.get_refresh_token_from_secret_manager()
        if not current_refresh_token:
            logger.error("リフレッシュトークンが取得できません")
            return None
        
        try:
            url = "https://api.fitbit.com/oauth2/token"
            headers = {
                'Content-Type': 'application/x-www-form-urlencoded',
                'Authorization': f'Basic {self._get_basic_auth()}'
            }
            data = {
                'grant_type': 'refresh_token',
                'refresh_token': current_refresh_token
            }
            
            response = requests.post(url, headers=headers, data=data)
            response.raise_for_status()
            
            token_data = response.json()
            access_token = token_data.get('access_token')
            new_refresh_token = token_data.get('refresh_token')
            
            # 新しいリフレッシュトークンが発行された場合、Secret Managerに保存
            if new_refresh_token and new_refresh_token != current_refresh_token:
                self.save_refresh_token_to_secret_manager(new_refresh_token)
                logger.info("リフレッシュトークンが更新されました")
            
            logger.info("アクセストークンのリフレッシュが成功しました")
            return access_token
            
        except requests.exceptions.RequestException as e:
            logger.error(f"トークンリフレッシュエラー: {e}")
            if e.response is not None:
                error_response = e.response.text
                logger.error(f"Fitbit APIからのエラーレスポンス: {error_response}")
                
                # invalid_grantエラーの検出と自動復旧
                if self._is_invalid_grant_error(error_response):
                    logger.warning("🚨 invalid_grantエラーを検出しました。自動復旧を試行します...")
                    return self._attempt_auto_recovery()
            
            return None
    
    def _is_invalid_grant_error(self, error_response: str) -> bool:
        """invalid_grantエラーかどうかを判定"""
        try:
            import json
            error_data = json.loads(error_response)
            errors = error_data.get('errors', [])
            for error in errors:
                if error.get('errorType') == 'invalid_grant':
                    return True
        except Exception:
            pass
        return False
    
    def _attempt_auto_recovery(self) -> Optional[str]:
        """自動復旧処理：新しい認証コードでリフレッシュトークンを取得"""
        logger.info("🔄 自動復旧処理を開始します...")
        
        # 環境変数から認証コードを取得
        auth_code = os.environ.get('FITBIT_AUTH_CODE')
        if not auth_code:
            logger.error("❌ 自動復旧失敗: FITBIT_AUTH_CODE環境変数が設定されていません")
            logger.error("💡 解決方法: 新しい認証コードを取得してFITBIT_AUTH_CODEに設定し、再デプロイしてください")
            self._generate_auth_url()
            return None
        
        try:
            logger.info(f"🔧 認証コード: {auth_code[:10]}... を使用してリフレッシュトークンを取得中")
            
            # 認証コードをリフレッシュトークンに交換
            token_url = "https://api.fitbit.com/oauth2/token"
            headers = {
                "Content-Type": "application/x-www-form-urlencoded",
                "Authorization": f"Basic {self._get_basic_auth()}"
            }
            data = {
                "client_id": self.fitbit_client_id,
                "grant_type": "authorization_code",
                "redirect_uri": "http://localhost:8080",
                "code": auth_code
            }
            
            response = requests.post(token_url, headers=headers, data=data)
            response.raise_for_status()
            
            token_data = response.json()
            refresh_token = token_data.get('refresh_token')
            access_token = token_data.get('access_token')
            
            if not refresh_token:
                logger.error("❌ 自動復旧失敗: レスポンスにリフレッシュトークンが含まれていません")
                return None
            
            # Secret Managerに新しいリフレッシュトークンを保存
            if self.save_refresh_token_to_secret_manager(refresh_token):
                logger.info("✅ 自動復旧成功: 新しいリフレッシュトークンをSecret Managerに保存しました")
                logger.warning("⚠️ 重要: FITBIT_AUTH_CODE環境変数を削除して再デプロイしてください")
                return access_token
            else:
                logger.error("❌ 自動復旧失敗: Secret Managerへの保存に失敗しました")
                return None
                
        except requests.exceptions.RequestException as e:
            logger.error(f"❌ 自動復旧失敗: {e}")
            if e.response is not None:
                logger.error(f"Fitbit APIからのエラーレスポンス: {e.response.text}")
            self._generate_auth_url()
            return None
        except Exception as e:
            logger.error(f"❌ 自動復旧で予期しないエラー: {e}")
            return None
    
    def _generate_pkce_pair(self) -> tuple[str, str]:
        """PKCE用のcode_verifierとcode_challengeを生成"""
        # 環境変数から既存のcode_verifierを取得
        existing_verifier = os.environ.get("FITBIT_CODE_VERIFIER")
        
        if existing_verifier:
            # 既存のcode_verifierを使用
            code_verifier = existing_verifier
        else:
            # 新しいcode_verifierを生成
            code_verifier = base64.urlsafe_b64encode(secrets.token_bytes(32)).decode('utf-8').rstrip('=')
        
        # code_challenge: code_verifierのSHA256ハッシュをBase64URLエンコード
        code_challenge = base64.urlsafe_b64encode(
            hashlib.sha256(code_verifier.encode('utf-8')).digest()
        ).decode('utf-8').rstrip('=')
        
        return code_verifier, code_challenge

    def _generate_auth_url(self) -> None:
        """新しい認証URLを生成してログに出力（PKCE対応）"""
        if not self.fitbit_client_id:
            logger.error("❌ Client IDが設定されていません")
            return
        
        # PKCE用のパラメータを生成
        code_verifier, code_challenge = self._generate_pkce_pair()
        
        auth_url = (
            f"https://www.fitbit.com/oauth2/authorize?"
            f"response_type=code&"
            f"client_id={self.fitbit_client_id}&"
            f"scope=activity+heartrate+profile+sleep+weight&"
            f"redirect_uri=http%3A%2F%2Flocalhost%3A8080&"
            f"code_challenge={code_challenge}&"
            f"code_challenge_method=S256"
        )
        
        logger.error("🔗 新しい認証コードを取得してください:")
        logger.error(f"   {auth_url}")
        logger.error("💡 手順:")
        logger.error("   1. 上記URLをブラウザで開く")
        logger.error("   2. Fitbitアカウントでログインしてアクセスを許可")
        logger.error("   3. リダイレクト後のURLから'code'パラメータの値をコピー")
        logger.error("   4. FITBIT_AUTH_CODE環境変数に設定して再デプロイ")
        logger.error(f"🔑 この認証コードにはPKCEパラメータが含まれています")
        logger.error(f"🔐 Code Verifier: {code_verifier}")
        logger.error(f"💡 このCode VerifierをFITBIT_CODE_VERIFIER環境変数に設定してください")
    
    def _get_basic_auth(self) -> str:
        """Basic認証用のエンコードされた文字列を生成"""
        import base64
        credentials = f"{self.fitbit_client_id}:{self.fitbit_client_secret}"
        return base64.b64encode(credentials.encode()).decode()
    
    def get_fitbit_data(self, date: str) -> Dict[str, Any]:
        """指定日のFitbitデータを取得"""
        if not self.access_token:
            self.access_token = self.refresh_access_token()
            if not self.access_token:
                raise Exception("アクセストークンの取得に失敗しました")
        
        headers = {'Authorization': f'Bearer {self.access_token}'}
        
        # 取得するデータの種類
        endpoints = {
            'steps': f'{self.fitbit_api_base}/activities/steps/date/{date}/1d.json',
            'distance': f'{self.fitbit_api_base}/activities/distance/date/{date}/1d.json',
            'calories': f'{self.fitbit_api_base}/activities/calories/date/{date}/1d.json',
            'active_minutes': f'{self.fitbit_api_base}/activities/minutesVeryActive/date/{date}/1d.json',
            'sleep': f'{self.fitbit_api_base}/sleep/date/{date}.json'
        }
        
        data = {}
        
        for key, url in endpoints.items():
            try:
                logger.info(f"🔍 {key}データ取得開始: {url}")
                response = requests.get(url, headers=headers)
                logger.info(f"📊 {key}データ取得レスポンス: status_code={response.status_code}")
                
                if response.status_code == 401:  # トークン期限切れ
                    logger.info("トークンが期限切れです。リフレッシュします。")
                    self.access_token = self.refresh_access_token()
                    if self.access_token:
                        headers = {'Authorization': f'Bearer {self.access_token}'}
                        response = requests.get(url, headers=headers)
                        logger.info(f"📊 {key}データ取得再試行レスポンス: status_code={response.status_code}")
                    else:
                        logger.error("トークンリフレッシュに失敗しました")
                        continue
                
                response.raise_for_status()
                json_data = response.json()
                data[key] = json_data
                
                # デバッグ: 取得したデータの構造をログ出力
                if key == 'steps' and json_data:
                    logger.info(f"✅ {key}データ取得成功: {json_data}")
                elif key == 'distance' and json_data:
                    logger.info(f"✅ {key}データ取得成功: {json_data}")
                elif key == 'calories' and json_data:
                    logger.info(f"✅ {key}データ取得成功: {json_data}")
                elif key == 'active_minutes' and json_data:
                    logger.info(f"✅ {key}データ取得成功: {json_data}")
                
            except requests.exceptions.RequestException as e:
                logger.error(f"❌ {key}データの取得に失敗: {e}")
                if hasattr(e, 'response') and e.response is not None:
                    logger.error(f"❌ {key}エラーレスポンス: status_code={e.response.status_code}, body={e.response.text[:200]}")
                data[key] = None
        
        # デバッグ: 取得結果のサマリーをログ出力
        logger.info(f"📋 データ取得結果サマリー: steps={data.get('steps') is not None}, distance={data.get('distance') is not None}, calories={data.get('calories') is not None}, active_minutes={data.get('active_minutes') is not None}, sleep={data.get('sleep') is not None}")
        
        return data
    
    def format_data_to_markdown(self, fitbit_data: Dict[str, Any], date: datetime) -> str:
        """FitbitデータをMarkdown形式に整形"""
        # 日本語曜日を取得
        weekday_jp = self.weekdays_jp[date.weekday()]
        date_str = date.strftime('%Y-%m-%d')
        
        markdown_content = f"\n{self.fitbit_heading_template.format(date=date_str)}\n"
        markdown_content += f"*更新時刻: {datetime.now(JST).strftime('%H:%M')}*\n\n"
        
        # アクティビティデータテーブル
        markdown_content += "| **アクティビティ** | データ | 単位 |\n"
        markdown_content += "| :--- | :--- | :--- |\n"
        
        # 歩数データ
        steps = 0
        if fitbit_data.get('steps'):
            logger.info(f"📝 歩数データ構造: {fitbit_data['steps'].keys() if isinstance(fitbit_data['steps'], dict) else 'Not a dict'}")
            if 'activities-steps' in fitbit_data['steps']:
                steps_data = fitbit_data['steps']['activities-steps'][0]
                steps = int(steps_data.get('value', '0'))
                logger.info(f"✅ 歩数データ抽出成功: {steps}歩")
            else:
                logger.warning(f"⚠️ 歩数データに'activities-steps'キーが見つかりません: {fitbit_data['steps']}")
        else:
            logger.warning("⚠️ 歩数データが取得できていません")
        markdown_content += f"| 🚶‍♂️ 歩数 | {steps:,} | 歩 |\n"
        
        # 距離データ
        distance = 0.0
        if fitbit_data.get('distance'):
            logger.info(f"📝 距離データ構造: {fitbit_data['distance'].keys() if isinstance(fitbit_data['distance'], dict) else 'Not a dict'}")
            if 'activities-distance' in fitbit_data['distance']:
                distance_data = fitbit_data['distance']['activities-distance'][0]
                distance = float(distance_data.get('value', '0'))
                logger.info(f"✅ 距離データ抽出成功: {distance}km")
            else:
                logger.warning(f"⚠️ 距離データに'activities-distance'キーが見つかりません: {fitbit_data['distance']}")
        else:
            logger.warning("⚠️ 距離データが取得できていません")
        markdown_content += f"| 📏 距離 | {distance:.2f} | km |\n"
        
        # カロリーデータ
        calories = 0
        if fitbit_data.get('calories'):
            logger.info(f"📝 カロリーデータ構造: {fitbit_data['calories'].keys() if isinstance(fitbit_data['calories'], dict) else 'Not a dict'}")
            if 'activities-calories' in fitbit_data['calories']:
                calories_data = fitbit_data['calories']['activities-calories'][0]
                calories = int(calories_data.get('value', '0'))
                logger.info(f"✅ カロリーデータ抽出成功: {calories}kcal")
            else:
                logger.warning(f"⚠️ カロリーデータに'activities-calories'キーが見つかりません: {fitbit_data['calories']}")
        else:
            logger.warning("⚠️ カロリーデータが取得できていません")
        markdown_content += f"| 🔥 消費カロリー | {calories:,} | kcal |\n"
        
        # アクティブ時間
        active_minutes = 0
        if fitbit_data.get('active_minutes'):
            logger.info(f"📝 アクティブ時間データ構造: {fitbit_data['active_minutes'].keys() if isinstance(fitbit_data['active_minutes'], dict) else 'Not a dict'}")
            if 'activities-minutesVeryActive' in fitbit_data['active_minutes']:
                active_data = fitbit_data['active_minutes']['activities-minutesVeryActive'][0]
                active_minutes = int(active_data.get('value', '0'))
                logger.info(f"✅ アクティブ時間データ抽出成功: {active_minutes}分")
            else:
                logger.warning(f"⚠️ アクティブ時間データに'activities-minutesVeryActive'キーが見つかりません: {fitbit_data['active_minutes']}")
        else:
            logger.warning("⚠️ アクティブ時間データが取得できていません")
        markdown_content += f"| ⚡ 高強度アクティブ時間 | {active_minutes} | 分 |\n\n"
        
        # デバッグ: フォーマットされたアクティビティテーブルをログ出力
        activity_table_lines = []
        for line in markdown_content.split('\n'):
            if '🚶‍♂️' in line or '📏' in line or '🔥' in line or '⚡' in line or 'アクティビティ' in line:
                activity_table_lines.append(line)
        if activity_table_lines:
            logger.info(f"📋 フォーマットされたアクティビティテーブル ({date_str}):")
            for line in activity_table_lines:
                logger.info(f"  {line}")
        
        # 睡眠データテーブル
        markdown_content += "| **睡眠** | データ | 単位 | **睡眠** | データ | 単位 |\n"
        markdown_content += "| :--- | :--- | :--- | :--- | :--- | :--- |\n"
        
        # 睡眠データを解析
        deep_sleep = 0
        light_sleep = 0
        rem_sleep = 0
        wake_sleep = 0
        total_sleep_hours = 0.0
        total_sleep_hhmm = "00:00"
        bedtime = ""
        wake_time = ""
        time_in_bed_hours = 0.0
        time_in_bed_hhmm = "00:00"
        wake_count = 0
        restless_count = 0
        
        if fitbit_data.get('sleep') and fitbit_data['sleep'].get('sleep'):
            # 複数の睡眠ログがある場合、メインスリープを優先的に選択
            sleep_logs = fitbit_data['sleep']['sleep']
            sleep_data = None
            
            # メインスリープ（isMainSleep: true）を探す
            for log in sleep_logs:
                if log.get('isMainSleep', False):
                    sleep_data = log
                    break
            
            # メインスリープが見つからない場合、最も長い睡眠ログを選択
            if not sleep_data and sleep_logs:
                sleep_data = max(sleep_logs, key=lambda x: x.get('minutesAsleep', 0))
            
            if sleep_data:
                # デバッグ情報をログ出力
                logger.info(f"睡眠データ詳細: dateOfSleep={sleep_data.get('dateOfSleep')}, isMainSleep={sleep_data.get('isMainSleep')}, logType={sleep_data.get('logType')}")
                logger.info(f"睡眠時間: minutesAsleep={sleep_data.get('minutesAsleep')}, timeInBed={sleep_data.get('timeInBed')}")
                
                # 睡眠データの詳細構造をログ出力
                levels = sleep_data.get('levels', {})
                if levels:
                    logger.info(f"levels構造: data要素数={len(levels.get('data', []))}, shortData要素数={len(levels.get('shortData', []))}")
                    
                    # summaryの詳細
                    summary = levels.get('summary', {})
                    if summary:
                        logger.info(f"levels.summary詳細: {summary}")
                    
                    # dataとshortDataの一部をサンプル出力
                    data_sample = levels.get('data', [])[:5]  # 最初の5要素
                    short_data_sample = levels.get('shortData', [])[:5]  # 最初の5要素
                    logger.info(f"data例: {data_sample}")
                    logger.info(f"shortData例: {short_data_sample}")
                
                # 全体のsummaryも確認
                if fitbit_data.get('sleep') and fitbit_data['sleep'].get('summary'):
                    global_summary = fitbit_data['sleep']['summary']
                    logger.info(f"全体summary: {global_summary}")
                
                # 基本睡眠時間
                sleep_minutes = sleep_data.get('minutesAsleep', 0)
                total_sleep_hours = sleep_minutes / 60.0
                total_sleep_hhmm = f"{int(sleep_minutes // 60):02d}:{int(sleep_minutes % 60):02d}"
                
                # 就寝時間
                start_time = sleep_data.get('startTime', '')
                bedtime = ""
                wake_time = ""
                if start_time:
                    try:
                        # ISO形式の時間をパース
                        start_dt = datetime.fromisoformat(start_time.replace('Z', '+00:00'))
                        # 日本時間に変換
                        start_dt_jst = start_dt.astimezone(JST)
                        bedtime = start_dt_jst.strftime('%H:%M')
                        
                        # 起床時刻を計算（就寝時刻 + 総睡眠時間）
                        wake_dt = start_dt_jst + timedelta(minutes=sleep_minutes)
                        wake_time = wake_dt.strftime('%H:%M')
                    except:
                        bedtime = "不明"
                        wake_time = "不明"
                
                # ベッドにいた時間
                time_in_bed = sleep_data.get('timeInBed', 0)
                time_in_bed_hours = time_in_bed / 60.0
                time_in_bed_hhmm = f"{int(time_in_bed // 60):02d}:{int(time_in_bed % 60):02d}"
                
                # 起床回数
                wake_count = sleep_data.get('awakeCount', 0)
                
                # 寝返り回数（restlessCountまたはrestlessCountとして取得）
                restless_count = sleep_data.get('restlessCount', 0)
                
                # 睡眠ステージデータ
                levels = sleep_data.get('levels', {})
                if levels:
                    summary = levels.get('summary', {})
                    if summary:
                        # 深い睡眠
                        deep_data = summary.get('deep', {})
                        deep_sleep = deep_data.get('minutes', 0)
                        
                        # 浅い睡眠
                        light_data = summary.get('light', {})
                        light_sleep = light_data.get('minutes', 0)
                        
                        # レム睡眠
                        rem_data = summary.get('rem', {})
                        rem_sleep = rem_data.get('minutes', 0)
                        
                        # 目覚めた状態
                        wake_data = summary.get('wake', {})
                        wake_sleep = wake_data.get('minutes', 0)
                        
                        # 睡眠ステージの詳細ログ
                        logger.info(f"睡眠ステージ(levels.summary): deep={deep_sleep}, light={light_sleep}, rem={rem_sleep}, wake={wake_sleep}")
                
                # もしlevels.summaryにデータがない場合、全体のsummary.stagesからも試す
                if deep_sleep == 0 and light_sleep == 0 and rem_sleep == 0 and wake_sleep == 0:
                    logger.info("levels.summaryからデータが取得できませんでした。summary.stagesを試します。")
                    if fitbit_data.get('sleep') and fitbit_data['sleep'].get('summary'):
                        stages_summary = fitbit_data['sleep']['summary'].get('stages', {})
                        if stages_summary:
                            deep_sleep = stages_summary.get('deep', 0)
                            light_sleep = stages_summary.get('light', 0)
                            rem_sleep = stages_summary.get('rem', 0)
                            wake_sleep = stages_summary.get('wake', 0)
                            logger.info(f"睡眠ステージ(summary.stages): deep={deep_sleep}, light={light_sleep}, rem={rem_sleep}, wake={wake_sleep}")
                        else:
                            logger.warning("summary.stagesも利用できませんでした。")
                    else:
                        logger.warning("sleep.summaryが存在しません。")
        
        # 睡眠ステージテーブルの行を作成（修正版）
        wake_sleep_hhmm = f"{int(wake_sleep // 60):02d}:{int(wake_sleep % 60):02d}" if wake_sleep > 0 else "00:00"
        rem_sleep_hhmm = f"{int(rem_sleep // 60):02d}:{int(rem_sleep % 60):02d}" if rem_sleep > 0 else "00:00"
        light_sleep_hhmm = f"{int(light_sleep // 60):02d}:{int(light_sleep % 60):02d}" if light_sleep > 0 else "00:00"
        deep_sleep_hhmm = f"{int(deep_sleep // 60):02d}:{int(deep_sleep % 60):02d}" if deep_sleep > 0 else "00:00"
        
        markdown_content += f"| 💡 目覚めた状態 | {wake_sleep_hhmm} | hh:mm | 🌃 就寝時刻 | {bedtime if bedtime else '不明'} | hh:mm |\n"
        markdown_content += f"| 🧠 レム睡眠 | {rem_sleep_hhmm} | hh:mm | 🌅 起床時刻 | {wake_time if wake_time else '不明'} | hh:mm |\n"
        markdown_content += f"| 😴 浅い睡眠 | {light_sleep_hhmm} | hh:mm | 🛌 ベッドにいた合計時間 | {time_in_bed_hhmm} | hh:mm |\n"
        markdown_content += f"| 🌌 深い睡眠 | {deep_sleep_hhmm} | hh:mm | 👀 起床回数 | {wake_count} | 回 |\n"
        markdown_content += f"| 💤 総睡眠時間 | {total_sleep_hhmm} | hh:mm | 🔄 寝返りの回数 | {restless_count} | 回 |\n"
        
        return markdown_content.rstrip() + '\n\n'
    
    def get_daily_note_filename(self, date: datetime) -> str:
        """デイリーノートのファイル名を生成"""
        weekday_jp = self.weekdays_jp[date.weekday()]
        return self.daily_note_filename_format.format(
            date=date.strftime('%Y-%m-%d'),
            weekday=weekday_jp
        )
    
    def webdav_request(self, method: str, path: str, data: bytes = None) -> requests.Response:
        """WebDAVリクエストを送信"""
        if not self.webdav_url:
            raise ValueError("WEBDAV_URL環境変数が設定されていません")
        
        url = f"{self.webdav_url.rstrip('/')}/{path.lstrip('/')}"
        auth = (self.webdav_username, self.webdav_password)
        
        headers = {}
        if method in ['PUT', 'POST'] and data:
            headers['Content-Type'] = 'text/plain; charset=utf-8'
        
        logger.info(f"-- WebDAV Request --")
        logger.info(f"  Method: {method}")
        logger.info(f"  URL: {url}")
        logger.info(f"  Auth User: {self.webdav_username}")
        logger.info(f"--------------------")

        response = requests.request(method, url, auth=auth, headers=headers, data=data)
        return response
    
    def get_existing_note(self, filename: str) -> Optional[str]:
        """既存のデイリーノートを取得"""
        try:
            path = f"{self.webdav_path.rstrip('/')}/{filename}"
            response = self.webdav_request('GET', path)
            
            if response.status_code == 200:
                logger.info(f"既存ノート発見: {filename}")
                return response.text
            elif response.status_code == 404:
                logger.info(f"既存ノートなし: {filename}")
                return None
            else:
                response.raise_for_status()
        except Exception as e:
            logger.error(f"ノート取得エラー: {e}")
            return None
    
    def save_note(self, filename: str, content: str) -> bool:
        """デイリーノートを保存"""
        try:
            path = f"{self.webdav_path.rstrip('/')}/{filename}"
            
            # デバッグ: 保存するコンテンツのFitbitセクション部分を確認
            lines = content.split('\n')
            fitbit_section_lines = []
            in_fitbit_section = False
            for i, line in enumerate(lines):
                if 'Fitbit' in line or '📊' in line:
                    in_fitbit_section = True
                    fitbit_section_lines.append(f"{i+1}: {line}")
                elif in_fitbit_section:
                    if line.startswith('###') or line.startswith('##') or (line.startswith('#') and line.strip() != '#'):
                        break
                    fitbit_section_lines.append(f"{i+1}: {line}")
            
            if fitbit_section_lines:
                logger.info(f"💾 保存するFitbitセクション ({filename}):")
                for line in fitbit_section_lines[:30]:  # 最初の30行
                    logger.info(f"  {line}")
            else:
                logger.warning(f"⚠️ Fitbitセクションが見つかりません ({filename})")
            
            # コンテンツのサイズをログ出力
            logger.info(f"💾 保存するコンテンツサイズ: {len(content)}文字 ({filename})")
            
            encoded_content = content.encode('utf-8')
            response = self.webdav_request('PUT', path, data=encoded_content)
            
            logger.info(f"📤 WebDAV PUTレスポンス: status_code={response.status_code}")
            
            if response.status_code in [201, 204]: # 201: Created, 204: No Content (Updated)
                logger.info(f"✅ ノート保存成功: {filename}")
                return True
            else:
                logger.error(f"❌ ノート保存エラー: status_code={response.status_code}, response={response.text[:200]}")
                response.raise_for_status()
                return False
        except Exception as e:
            logger.error(f"❌ ノート保存エラー: {e}")
            import traceback
            logger.error(f"❌ トレースバック: {traceback.format_exc()}")
            return False
    
    def sync_data(self) -> Dict[str, Any]:
        """メインの同期処理"""
        try:
            # 初回セットアップ処理（認証コードが設定されている場合）
            if self.fitbit_auth_code:
                logger.info("🔧 初回セットアップ: 認証コードからリフレッシュトークンを取得します")
                self._setup_initial_refresh_token()
                # セットアップ完了後は処理を終了（次回実行時に通常の同期処理が動作）
                return {
                    'success': True,
                    'message': '初回セットアップが完了しました。次回デプロイ時はFITBIT_AUTH_CODE環境変数を削除してください。',
                    'setup_completed': True
                }
            
            # 直近3日分のデータを同期
            now = datetime.now(JST)
            logger.info(f"Fitbitデータ同期開始: 直近3日分 ({now.strftime('%Y-%m-%d')}から過去3日)")
            
            sync_results = []
            all_success = True
            
            # 直近3日分をループ処理
            for days_ago in range(3):
                target_date = now - timedelta(days=days_ago)
                date_str = target_date.strftime('%Y-%m-%d')
                
                logger.info(f"📅 {date_str} のデータを処理中...")
                
                try:
                    # Fitbitデータを取得
                    fitbit_data = self.get_fitbit_data(date_str)
                    
                    # Markdownに整形
                    markdown_content = self.format_data_to_markdown(fitbit_data, target_date)
                    
                    # ファイル名を生成
                    filename = self.get_daily_note_filename(target_date)
                    
                    # 既存のノートを取得
                    existing_content = self.get_existing_note(filename)
                    
                    if existing_content:
                        # 既存のFitbitデータセクションを探して置き換える
                        lines = existing_content.split('\n')
                        new_lines = []
                        fitbit_section_found = False
                        fitbit_section_start = -1
                        fitbit_section_end = -1
                        
                        # FITBIT_HEADING_TEMPLATEから日付部分を除いた基本見出しを生成
                        base_heading = self.fitbit_heading_template.replace(' ({date})', '').replace('({date})', '')
                        
                        # 既存のFitbitセクションを探す
                        for i, line in enumerate(lines):
                            if line.strip().startswith(base_heading):
                                fitbit_section_found = True
                                fitbit_section_start = i
                                logger.info(f"  既存のFitbitセクションを発見: 行{i+1}")
                                break
                        
                        if fitbit_section_found:
                            # Fitbitセクションの終了位置を探す（次の見出し3またはファイル末尾）
                            for i in range(fitbit_section_start + 1, len(lines)):
                                if lines[i].strip().startswith('### ') or lines[i].strip().startswith('## ') or lines[i].strip().startswith('# '):
                                    fitbit_section_end = i
                                    break
                            
                            if fitbit_section_end == -1:
                                fitbit_section_end = len(lines)
                            
                            # 既存のFitbitセクションを新しいデータで置き換え
                            new_lines = lines[:fitbit_section_start]
                            new_lines.extend(markdown_content.rstrip('\n').split('\n'))
                            new_lines.append('')  # 空行を追加してスペースを確保
                            new_lines.extend(lines[fitbit_section_end:])
                            
                            final_content = '\n'.join(new_lines)
                            logger.info(f"  {filename}: 既存のFitbitセクションを更新")
                        else:
                            # 既存のFitbitセクションが見つからない場合は末尾に追加
                            final_content = existing_content.rstrip() + '\n\n' + markdown_content.strip()
                            logger.info(f"  {filename}: 末尾に新規Fitbitセクションを追加")
                    else:
                        # 新規ノート作成
                        header = f"# {target_date.strftime('%Y年%m月%d日')}({self.weekdays_jp[target_date.weekday()]})\n\n"
                        final_content = header + markdown_content
                        logger.info(f"  {filename}: 新規ノートを作成")
                    
                    # ノートを保存
                    success = self.save_note(filename, final_content)
                    
                    sync_results.append({
                        'date': date_str,
                        'filename': filename,
                        'success': success
                    })
                    
                    if not success:
                        all_success = False
                        logger.error(f"  {filename}: 保存に失敗")
                    else:
                        logger.info(f"  {filename}: 保存完了")
                
                except Exception as e:
                    error_msg = str(e)
                    logger.error(f"  {date_str} の処理中にエラー: {error_msg}")
                    
                    # invalid_grantエラーの場合は自動復旧を試行
                    if "invalid_grant" in error_msg or "アクセストークンの取得に失敗" in error_msg:
                        logger.warning(f"  {date_str}: 認証エラーを検出。自動復旧を試行します...")
                        try:
                            # 自動復旧を試行
                            recovered_token = self._attempt_auto_recovery()
                            if recovered_token:
                                logger.info(f"  {date_str}: 自動復旧成功。データ取得を再試行します...")
                                # 復旧成功時は再試行
                                try:
                                    fitbit_data = self.get_fitbit_data(date_str)
                                    markdown_content = self.format_data_to_markdown(fitbit_data, target_date)
                                    filename = self.get_daily_note_filename(target_date)
                                    existing_content = self.get_existing_note(filename)
                                    
                                    if existing_content:
                                        lines = existing_content.split('\n')
                                        new_lines = []
                                        fitbit_section_found = False
                                        fitbit_section_start = -1
                                        fitbit_section_end = -1
                                        
                                        base_heading = self.fitbit_heading_template.replace(' ({date})', '').replace('({date})', '')
                                        
                                        for i, line in enumerate(lines):
                                            if line.strip().startswith(base_heading):
                                                fitbit_section_found = True
                                                fitbit_section_start = i
                                                break
                                        
                                        if fitbit_section_found:
                                            for i in range(fitbit_section_start + 1, len(lines)):
                                                if lines[i].strip().startswith('### ') or lines[i].strip().startswith('## ') or lines[i].strip().startswith('# '):
                                                    fitbit_section_end = i
                                                    break
                                            
                                            if fitbit_section_end == -1:
                                                fitbit_section_end = len(lines)
                                            
                                            new_lines = lines[:fitbit_section_start]
                                            new_lines.extend(markdown_content.rstrip('\n').split('\n'))
                                            new_lines.append('')
                                            new_lines.extend(lines[fitbit_section_end:])
                                            
                                            final_content = '\n'.join(new_lines)
                                        else:
                                            final_content = existing_content.rstrip() + '\n\n' + markdown_content.strip()
                                    else:
                                        header = f"# {target_date.strftime('%Y年%m月%d日')}({self.weekdays_jp[target_date.weekday()]})\n\n"
                                        final_content = header + markdown_content
                                    
                                    success = self.save_note(filename, final_content)
                                    
                                    sync_results.append({
                                        'date': date_str,
                                        'filename': filename,
                                        'success': success,
                                        'recovered': True
                                    })
                                    
                                    if success:
                                        logger.info(f"  {filename}: 自動復旧後の保存完了")
                                    else:
                                        logger.error(f"  {filename}: 自動復旧後の保存に失敗")
                                        all_success = False
                                    
                                except Exception as retry_e:
                                    logger.error(f"  {date_str}: 自動復旧後の再試行でもエラー: {retry_e}")
                                    sync_results.append({
                                        'date': date_str,
                                        'filename': f"📅{date_str}({self.weekdays_jp[target_date.weekday()]}).md",
                                        'success': False,
                                        'error': f"自動復旧後も失敗: {retry_e}",
                                        'recovery_attempted': True
                                    })
                                    all_success = False
                            else:
                                logger.error(f"  {date_str}: 自動復旧に失敗しました")
                                sync_results.append({
                                    'date': date_str,
                                    'filename': f"📅{date_str}({self.weekdays_jp[target_date.weekday()]}).md",
                                    'success': False,
                                    'error': f"自動復旧失敗: {error_msg}",
                                    'recovery_attempted': True
                                })
                                all_success = False
                        except Exception as recovery_e:
                            logger.error(f"  {date_str}: 自動復旧処理中にエラー: {recovery_e}")
                            sync_results.append({
                                'date': date_str,
                                'filename': f"📅{date_str}({self.weekdays_jp[target_date.weekday()]}).md",
                                'success': False,
                                'error': f"復旧処理エラー: {recovery_e}",
                                'recovery_attempted': True
                            })
                            all_success = False
                    else:
                            # その他のエラー
                        sync_results.append({
                            'date': date_str,
                            'filename': f"📅{date_str}({self.weekdays_jp[target_date.weekday()]}).md",
                            'success': False,
                                                'error': error_msg
                        })
                        all_success = False
            
            # 全体の結果をまとめる
            result = {
                'success': all_success,
                'sync_count': len(sync_results),
                'results': sync_results,
                'message': f'直近3日分のデータ同期{"完了" if all_success else "一部失敗"}'
            }
            
            logger.info(f"全体の同期結果: {result['message']} ({len([r for r in sync_results if r['success']])}/{len(sync_results)}件成功)")
            return result
            
        except Exception as e:
            logger.error(f"同期処理エラー: {e}")
            return {
                'success': False,
                'error': str(e),
                'message': 'データ同期中にエラーが発生しました'
            }


def fitbit_sync_handler(request):
    """Google Cloud Functions のエントリーポイント"""
    try:
        # CORS対応
        if request.method == 'OPTIONS':
            headers = {
                'Access-Control-Allow-Origin': '*',
                'Access-Control-Allow-Methods': 'GET, POST',
                'Access-Control-Allow-Headers': 'Content-Type',
                'Access-Control-Max-Age': '3600'
            }
            return ('', 204, headers)
        
        # アクション振り分け（cleanup / sync）
        payload = {}
        try:
            payload = request.get_json(silent=True) or {}
        except Exception:
            payload = {}

        action = payload.get('action') or request.args.get('action') if hasattr(request, 'args') else None
        if action == 'cleanup':
            if destroy_all_but_latest is None:
                body = { 'success': False, 'message': 'cleanup関数が利用できません' }
                return (json.dumps(body, ensure_ascii=False), 500, {'Access-Control-Allow-Origin': '*', 'Content-Type': 'application/json; charset=utf-8'})

            project_id = os.environ.get('GOOGLE_CLOUD_PROJECT', 'your-project-id-here')
            secret_name = os.environ.get('SECRET_NAME', 'fitbit-refresh-token')
            try:
                keep_last_env = int(os.environ.get('SECRET_KEEP_LAST', '2'))
            except Exception:
                keep_last_env = 2
            destroyed = destroy_all_but_latest(project_id, secret_name, keep_last=keep_last_env)
            body = { 'success': True, 'destroyed': destroyed, 'kept': keep_last_env }
            headers = { 'Access-Control-Allow-Origin': '*', 'Content-Type': 'application/json; charset=utf-8' }
            return (json.dumps(body, ensure_ascii=False), 200, headers)
        else:
            # 同期処理を実行
            sync = FitbitToObsidianSync()
            result = sync.sync_data()
        
        # レスポンスヘッダー
        headers = {
            'Access-Control-Allow-Origin': '*',
            'Content-Type': 'application/json; charset=utf-8'
        }
        
        return (json.dumps(result, ensure_ascii=False), 200, headers)
        
    except Exception as e:
        logger.error(f"関数実行エラー: {e}")
        error_result = {
            'success': False,
            'error': str(e),
            'message': '関数実行中にエラーが発生しました'
        }
        
        headers = {
            'Access-Control-Allow-Origin': '*',
            'Content-Type': 'application/json; charset=utf-8'
        }
        
        return (json.dumps(error_result, ensure_ascii=False), 500, headers)
