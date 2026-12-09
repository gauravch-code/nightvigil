"""Settings from the environment. Unsafe or missing values stop the process at start-up."""
from __future__ import annotations

import os
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from .models import parse_bytes


class Settings(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mode: Literal["observe", "approve", "auto"] = "observe"
    namespaces: list[str] = Field(min_length=1)
    own_namespace: str = "nightvigil"
    alert_secret: str = Field(min_length=16, repr=False)
    admin_token: str = Field(min_length=16, repr=False)
    db_path: str = "/data/nightvigil.db"
    memory_cap: int = 2 * 2**30          # no container is ever raised above this
    max_factor: float = Field(default=2.0, gt=1.0, le=2.0)
    auto_memory: bool = False            # in auto mode, memory changes still need approval by default
    threshold: float = Field(default=85.0, gt=0, le=100)
    per_target_hour: int = Field(default=4, ge=0)
    global_hour: int = Field(default=10, ge=0)
    raises_per_day: int = Field(default=1, ge=0)
    rollbacks_per_day: int = Field(default=1, ge=0)
    scales_per_day: int = Field(default=2, ge=0)
    rollback_window_s: int = Field(default=6 * 3600, ge=60)  # only a recent rollout can be the culprit
    escalation_window_s: int = 900
    cooldown_s: int = 60
    human_cooldown_s: int = 1800         # quiet period once a person has been asked to look
    approval_ttl_s: int = 900
    rollout_timeout_s: int = 180
    soak_s: int = 60
    leak_points: float = Field(default=10.0, gt=0)  # growth in the second half of the check that means a leak
    poll_s: float = 3.0
    # the agents' model: any provider with an OpenAI-compatible chat API. Empty = hand everything to a person
    llm_provider: Literal["", "gemini", "openai", "ollama", "custom"] = ""
    llm_model: str = "gemini-2.5-flash"
    llm_base_url: str = ""
    llm_api_key: str = Field(default="", repr=False)
    llm_min_interval_s: float = Field(default=0.0, ge=0)  # space calls out for rate-limited free tiers
    agent_max_steps: int = Field(default=12, ge=2, le=40)
    read_logs: bool = True               # let the investigator read pod logs (redacted, treated as untrusted)
    # telling people
    notify_slack_url: str = Field(default="", repr=False)
    notify_discord_url: str = Field(default="", repr=False)
    notify_webhook_url: str = Field(default="", repr=False)
    notify_webhook_secret: str = Field(default="", repr=False)
    notify_on: str = "awaiting_approval,escalated,denied,failed,rolled_back,unknown,proposed,resolved"
    # GitHub: issues for incidents that need a person, and pull requests for apps deployed from Git
    github_token: str = Field(default="", repr=False)
    github_api_url: str = "https://api.github.com"
    github_issues_repo: str = ""
    git_repos: list[str] = []            # repositories Nightvigil may open pull requests in; empty = none

    @field_validator("namespaces")
    @classmethod
    def _not_system(cls, v: list[str]) -> list[str]:
        bad = [n for n in v if n.startswith("kube-") or not n]
        if bad:
            raise ValueError(f"refusing to manage system namespaces: {bad}")
        return v

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> Settings:
        e = dict(os.environ if env is None else env)
        kw: dict = {}
        for f in cls.model_fields:
            v = e.get(f"NV_{f.upper()}")
            if v is None or v == "":
                continue
            if f in ("namespaces", "git_repos"):
                kw[f] = [x.strip() for x in v.split(",")]
            else:
                kw[f] = parse_bytes(v) if f == "memory_cap" else v
        if not kw.get("llm_api_key"):  # the usual variable names work too
            prov = kw.get("llm_provider", "")
            kw["llm_api_key"] = e.get({"gemini": "GEMINI_API_KEY", "openai": "OPENAI_API_KEY"}.get(prov, ""), "")
        s = cls(**kw)
        if s.own_namespace in s.namespaces:
            raise ValueError("the agent must not manage its own namespace")
        return s
