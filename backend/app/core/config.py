from pydantic_settings import BaseSettings, SettingsConfigDict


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
    gemini_api_keys: str = ""
    gemini_model: str = "gemini-2.5-flash"
    upstash_redis_rest_url: str = ""
    upstash_redis_rest_token: str = ""
    app_env: str = "development"
    poll_interval_seconds: int = 120
    enable_scheduler: bool = False
    enable_eval_api: bool = True
    public_webhook_url: str = ""

    @property
    def gemini_key_list(self) -> list[str]:
        return [k.strip() for k in self.gemini_api_keys.split(",") if k.strip()]


settings = Settings()
