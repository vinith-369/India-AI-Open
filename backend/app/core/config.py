from dotenv import load_dotenv
from pydantic_settings import BaseSettings, SettingsConfigDict

load_dotenv()


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    database_url: str = "sqlite:///./ndr_rescue.db"
    supabase_url: str = ""
    tms_base_url: str = "https://d2fx6o52qv8n2b.cloudfront.net"
    tms_api_key: str = ""
    tms_tenant_id: str = ""
    tms_webhook_secret: str = ""
    gemini_api_keys: str = ""
    gemini_model: str = "gemini-2.5-flash"
    upstash_redis_rest_url: str = ""
    upstash_redis_rest_token: str = ""
    app_env: str = "development"
    poll_interval_seconds: int = 120
    enable_scheduler: bool = False
    enable_eval_api: bool = False
    public_webhook_url: str = ""
    cors_origins: str = "*"
    reminder_auto_escalate_minutes: int = 0

    @property
    def cors_origin_list(self) -> list[str]:
        origins = [o.strip() for o in self.cors_origins.split(",") if o.strip()]
        return origins or ["*"]

    @property
    def gemini_key_list(self) -> list[str]:
        import os
        import re

        numbered: list[tuple[int, str]] = []
        for env_name, env_val in os.environ.items():
            match = re.fullmatch(r"GEMINI_API_KEY(\d+)", env_name)
            if match and env_val.strip():
                numbered.append((int(match.group(1)), env_val.strip()))
        if numbered:
            numbered.sort(key=lambda item: item[0])
            return [val for _, val in numbered]

        # Also support single GEMINI_API_KEY or legacy comma-separated GEMINI_API_KEYS
        keys: list[str] = []
        single = os.environ.get("GEMINI_API_KEY", "").strip()
        if single:
            keys.append(single)
        keys.extend(k.strip() for k in self.gemini_api_keys.split(",") if k.strip())
        return list(dict.fromkeys(keys))


settings = Settings()
