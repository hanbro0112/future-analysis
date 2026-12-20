"""配置模組"""
import os
from pathlib import Path
from dotenv import load_dotenv

# 載入根目錄的 .env
root_dir = Path(__file__).resolve().parents[1]
env_file = root_dir / '.env'
if env_file.exists():
    load_dotenv(env_file)

config = {
    # .env 檔案代表是本機開發環境
    "is_local": env_file.exists(),

    # 僅 price-listener 需要（Shioaji 憑證），其餘服務不使用
    "api_key": os.getenv("API_KEY", ""),
    "secret_key": os.getenv("SECRET_KEY", ""),
    "ca_cert_path": os.getenv("CA_CERT_PATH", ""),
    "ca_password": os.getenv("CA_PASSWORD", ""),

    # GCP 配置
    "gcp_project_id": os.getenv("GCP_PROJECT_ID", "demo-project"),
    "pubsub_topic_id": os.getenv("PUBSUB_TOPIC_ID", "price-updates"),
    # tick 資料：price-listener 發布，price-analyzer 訂閱
    "pubsub_topic_id": os.getenv("PUBSUB_TOPIC_ID", "price-updates"),
    "pubsub_subscription_id_analyzer": os.getenv("PUBSUB_SUBSCRIPTION_ID_ANALYZER", "price-analyzer-subscription"),
    # 即時 K 線與分析：price-analyzer 每秒發布，price-broadcaster 訂閱後轉發給前端
    "pubsub_topic_id_realtime": os.getenv("PUBSUB_TOPIC_ID_REALTIME", "price-realtime"),
    "pubsub_subscription_id_broadcaster": os.getenv(
        "PUBSUB_SUBSCRIPTION_ID_BROADCASTER", "price-realtime-broadcaster-subscription"
    ),
}

__all__ = ["config"]