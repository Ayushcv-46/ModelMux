from typing import Literal
import os
from pathlib import Path
from pydantic import BaseModel, Field
import yaml

try:
    from pydantic_settings import BaseSettings, SettingsConfigDict

    class Settings(BaseSettings):
        gemini_api_key: str = ""
        groq_api_key: str = ""
        ollama_base_url: str = "http://localhost:11434"
        routing_priority: str = "groq,gemini,ollama"
        admin_secret: str = "modelmux-admin-secret-dev"
        redis_url: str = "redis://localhost:6379/0"
        database_url: str = "sqlite:///./modelmux.db"

        model_config = SettingsConfigDict(
            env_file=".env",
            env_file_encoding="utf-8",
            extra="ignore",
        )

        @property
        def priority_list(self) -> list[str]:
            """Parse comma-separated routing_priority into a clean list of provider names."""
            return [p.strip().lower() for p in self.routing_priority.split(",") if p.strip()]

    settings = Settings()

except ImportError:
    class Settings:  # type: ignore
        def __init__(self):
            env_file = Path(".env")
            if env_file.exists():
                for line in env_file.read_text(encoding="utf-8").splitlines():
                    line = line.strip()
                    if line and not line.startswith("#") and "=" in line:
                        key, val = line.split("=", 1)
                        os.environ.setdefault(key.strip(), val.strip())

            self.gemini_api_key: str = os.getenv("GEMINI_API_KEY", "")
            self.groq_api_key: str = os.getenv("GROQ_API_KEY", "")
            self.ollama_base_url: str = os.getenv("OLLAMA_BASE_URL", "http://localhost:11434")
            self.routing_priority: str = os.getenv("ROUTING_PRIORITY", "groq,gemini,ollama")
            self.admin_secret: str = os.getenv("ADMIN_SECRET", "modelmux-admin-secret-dev")
            self.redis_url: str = os.getenv("REDIS_URL", "redis://localhost:6379/0")
            self.database_url: str = os.getenv("DATABASE_URL", "sqlite:///./modelmux.db")

        @property
        def priority_list(self) -> list[str]:
            return [p.strip().lower() for p in self.routing_priority.split(",") if p.strip()]

    settings = Settings()


# ============================================================================
# YAML Configuration Models (Day 19: Config-driven design)
# ============================================================================

class RoutingConfig(BaseModel):
    strategy: str = "priority"
    priority: list[str] = Field(default_factory=lambda: ["groq", "gemini", "ollama"])


class ReliabilityConfig(BaseModel):
    total_timeout_seconds: float = 30.0
    max_attempts: int = 3
    base_delay: float = 0.5
    max_delay: float = 10.0
    circuit_breaker_failure_threshold: int = 3
    circuit_breaker_recovery_timeout: float = 30.0


class ProviderConfig(BaseModel):
    timeout_seconds: float = 30.0
    models: list[str] = Field(default_factory=list)


FailurePolicy = Literal["fail_open", "fail_closed"]


class RedisConfig(BaseModel):
    url: str = "redis://localhost:6379/0"
    connect_timeout: float = 2.0


class RateLimitConfig(BaseModel):
    failure_policy: FailurePolicy = "fail_open"


class CacheConfig(BaseModel):
    enabled: bool = True
    ttl_seconds: int = 300
    failure_policy: FailurePolicy = "fail_open"


class PriceConfig(BaseModel):
    input_per_1m: float = Field(ge=0)
    output_per_1m: float = Field(ge=0)
    provider: str | None = None
    effective_date: str | None = None
    is_estimated_equivalent: bool = False


class AppConfig(BaseModel):
    routing: RoutingConfig = Field(default_factory=RoutingConfig)
    reliability: ReliabilityConfig = Field(default_factory=ReliabilityConfig)
    redis: RedisConfig = Field(default_factory=RedisConfig)
    rate_limit: RateLimitConfig = Field(default_factory=RateLimitConfig)
    cache: CacheConfig = Field(default_factory=CacheConfig)
    providers: dict[str, ProviderConfig] = Field(default_factory=dict)
    prices: dict[str, PriceConfig] = Field(default_factory=dict)

    def get_model_price(self, model: str) -> PriceConfig | None:
        """Return configured PriceConfig for a model (case-insensitive), or None."""
        if not model:
            return None
        if model in self.prices:
            return self.prices[model]
        target = model.strip().lower()
        for key, price_cfg in self.prices.items():
            if key.strip().lower() == target:
                return price_cfg
        return None

    def get_provider_timeout(self, provider_name: str, default: float = 30.0) -> float:
        """Return configured timeout_seconds for a given provider, or default if not set."""
        prov_cfg = self.providers.get(provider_name.lower())
        if prov_cfg and prov_cfg.timeout_seconds > 0:
            return prov_cfg.timeout_seconds
        return default

    @property
    def model_to_provider(self) -> dict[str, str]:
        """
        Builds a reverse lookup mapping from lowercase model name -> lowercase provider name.
        e.g., {"llama-3.3-70b-versatile": "groq", "gemini-1.5-flash": "gemini"}
        """
        mapping: dict[str, str] = {}
        for provider_name, prov_cfg in self.providers.items():
            for model in prov_cfg.models:
                mapping[model.lower()] = provider_name.lower()
        return mapping


def load_yaml_config(config_path: str | Path | None = None) -> AppConfig:
    """Read and validate YAML config (defaults to CONFIG_PATH env var or config.yaml)."""
    resolved = config_path if config_path is not None else os.getenv("CONFIG_PATH", "config.yaml")
    p = Path(resolved)
    if not p.is_file():
        return AppConfig()
    try:
        with open(p, "r", encoding="utf-8") as f:
            data = yaml.safe_load(f) or {}
        return AppConfig(**data)
    except Exception:
        return AppConfig()


# Global config instance loaded at startup
yaml_config = load_yaml_config()
