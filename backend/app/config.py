"""
config.py — Application settings loaded from environment variables.

Pydantic Settings reads values from the `.env` file (or real env vars).
Every configurable value lives here — nothing is hard-coded in app code.
"""

from pathlib import Path
from typing import Optional

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    # ── Server ────────────────────────────────────────────────────────────────
    app_name: str = "NEXORA AI — Skin Health Analyzer"
    app_version: str = "0.1.0"
    debug: bool = False
    server_host: str = "0.0.0.0"
    server_port: int = 8000

    # ── Static frontend ───────────────────────────────────────────────────────
    # Absolute or relative (to working directory) path to the Vite build output.
    # FastAPI will serve these files as the frontend on the same host/port.
    # Default assumes Uvicorn is launched from the backend/ directory.
    frontend_build_dir: str = "../frontend/dist"

    # ── CORS (development only) ───────────────────────────────────────────────
    # In single-host mode the browser sees everything as same-origin, so CORS
    # headers are NOT required. This value is kept so the local dev workflow
    # (Vite :5173 + FastAPI :8000 with Vite proxy) continues to work unchanged.
    allowed_origins: str = "http://localhost:5173"

    # ── Ollama Local LLM ──────────────────────────────────────────────────────
    ollama_base_url: str = "http://localhost:11434"
    ollama_model: str = "medgemma:27b"
    ollama_timeout: float = 600.0
    ollama_num_ctx: int = 1024
    ollama_num_predict: int = 128
    ollama_num_gpu: Optional[int] = 0
    max_upload_size_mb: int = 10

    # ── Pydantic Settings config ───────────────────────────────────────────────
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    @property
    def allowed_origins_list(self) -> list[str]:
        """Split the comma-separated string into a list FastAPI CORS middleware accepts."""
        return [o.strip() for o in self.allowed_origins.split(",") if o.strip()]

    @property
    def frontend_build_path(self) -> Path:
        """Resolve frontend_build_dir to an absolute Path object."""
        return Path(self.frontend_build_dir).resolve()


# Single shared instance — import this everywhere instead of re-instantiating.
settings = Settings()
