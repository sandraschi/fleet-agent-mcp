"""Configuration via pydantic-settings."""

import os
from pathlib import Path
from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


def _default_port() -> int:
    """Port default: MCP_PORT fallback, then 10996.

    The central MCPB pack script probes the packaged bundle with
    MCP_PORT=<high free port> so the launch check never collides with a live
    dev server. Honoring it here is what makes that contract hold.
    FLEET_AGENT_PORT still wins (pydantic-settings env beats the default).
    """
    try:
        return int(os.environ.get("MCP_PORT", "10996"))
    except ValueError:
        return 10996


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="FLEET_AGENT_",
        env_file=".env",
        env_file_encoding="utf-8",
    )

    host: str = "127.0.0.1"
    port: int = Field(default_factory=_default_port)
    transport: str = "http"

    # Paths
    project_root: Path = Path(__file__).resolve().parent.parent.parent
    data_dir: Path = Path.home() / ".fleet-agent"
    memory_dir: Path = Path("memory")
    workflows_dir: Path = Path("workflows")
    identity_dir: Path = Path("identity")
    db_path: Path = data_dir / "fleet-agent.db"

    # Agent identity
    agent_name: str = "Fritz"
    human_name: str = "Sandra"

    # Heartbeat
    heartbeat_enabled: bool = False
    heartbeat_interval_minutes: int = 30

    # Agent step (SFB brain tier): cline-mcp REST endpoint + local model
    cline_mcp_url: str = "http://127.0.0.1:11103"
    cline_mcp_provider: str = "ollama"
    cline_mcp_model: str = "MobiusDevelopment/Bonsai-27B-Q1_0-gguf"
    cline_mcp_timeout_s: float = 300.0
    llm_fallback_providers: list[dict[str, str]] = [
        {"provider": "ollama", "model": "MobiusDevelopment/Bonsai-27B-Q1_0-gguf"},
        {"provider": "ollama", "model": "llama3"},
    ]

    # Fleet registry (mcp-federation-hub bridge) for dynamic server discovery
    fleet_hub_url: str = "http://127.0.0.1:10857"

    # Bearer token for hub board/inbox + management endpoints (empty = no auth)
    fleet_hub_token: str = ""

    # SFB crosspost (P2): discord-mcp REST + channel map + vla diary db
    discord_mcp_url: str = "http://127.0.0.1:10756"
    sfb_channels: dict[str, str] = {
        "work": "1538243264300196031",
        "thoughts": "1538243282759454751",
        "alerts": "1538243284554743861",
        "approvals": "",  # empty until #sfb-approvals exists; empty disables posting
    }

    # Tool ceilings (observe = log only; enforce = hold unattended calls for approval)
    ceiling_mode: Literal["observe", "enforce"] = "observe"
    ceilings_path: Path = Path(__file__).resolve().parent.parent.parent / "config" / "ceilings.yaml"
    discord_operator_user_id: str = ""
    approval_poll_enabled: bool = True
    vla_notebooks_db: str = "D:/Dev/repos/vla-mcp/data/notebooks/notebooks.sqlite3"

    # Speech-mcp REST (P5 voice loop): TTS via /api/v1/tts (provider windows = SAPI5)
    speech_mcp_url: str = "http://127.0.0.1:10909"

    # Bluesky channel (P6): bluesky-mcp HTTP daemon; empty = leg disabled.
    # Credentials live in bluesky-mcp's own .env (BLUESKY_HANDLE/APP_PASSWORD).
    bluesky_mcp_url: str = ""

    def ensure_dirs(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.data_dir.joinpath("cards").mkdir(parents=True, exist_ok=True)
        self.data_dir.joinpath("projects").mkdir(parents=True, exist_ok=True)
        self.data_dir.joinpath("evolution").mkdir(parents=True, exist_ok=True)
        self.data_dir.joinpath("artifacts").mkdir(parents=True, exist_ok=True)


settings = Settings()
