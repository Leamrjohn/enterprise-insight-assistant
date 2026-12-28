"""Authentication, request rate limits and data-source egress rules."""

from __future__ import annotations

import ipaddress

from pydantic import Field, SecretStr, field_validator

from app.core.config.base import ConfigDomain, require_positive

DEVELOPMENT_JWT_SECRET = "development-only-change-before-production"
DEVELOPMENT_TOOL_CONTEXT_SIGNING_KEY = "development-only-tool-context-key"


class SecurityConfig(ConfigDomain):
    jwt_secret: SecretStr = SecretStr(DEVELOPMENT_JWT_SECRET)
    jwt_algorithm: str = "HS256"
    jwt_access_token_minutes: int = 30
    # M1: the worker signs each tool call's runtime context; the tool service verifies it.
    tool_context_signing_key: SecretStr = SecretStr(
        DEVELOPMENT_TOOL_CONTEXT_SIGNING_KEY
    )
    tool_context_ttl_seconds: int = 60
    # Fixed-window rate limits (core/rate_limit.py): write, read, and analysis buckets.
    rate_limit_max_requests: int = 100
    rate_limit_read_max_requests: int = 300
    rate_limit_analysis_max_requests: int = 30
    rate_limit_company_analysis_max_requests: int = 60
    rate_limit_window_seconds: int = 60
    # Only requests arriving from these proxy CIDRs may supply X-Forwarded-For.
    trusted_proxy_cidrs: list[str] = Field(default_factory=list)
    # Tenant data sources may read only these credential names and never reach these hosts.
    data_source_credential_env_allowlist: list[str] = Field(
        default_factory=lambda: [
            "ACME_DEMO_DATABASE_PASSWORD",
            "BETA_DEMO_DATABASE_PASSWORD",
        ]
    )
    data_source_blocked_hosts: list[str] = Field(
        default_factory=lambda: [
            "postgres",
            "redis",
            "api",
            "worker",
            "report-worker",
            "beat",
            "tools",
            "frontend",
            "clamd",
            "localstack",
            "capacity-signal",
            "localhost",
        ]
    )

    @field_validator(
        "rate_limit_max_requests",
        "rate_limit_read_max_requests",
        "rate_limit_analysis_max_requests",
        "rate_limit_company_analysis_max_requests",
        "rate_limit_window_seconds",
        "tool_context_ttl_seconds",
    )
    @classmethod
    def security_validate_positive_int(cls, value: int) -> int:
        return require_positive(value)

    @field_validator("trusted_proxy_cidrs")
    @classmethod
    def security_validate_trusted_proxy_cidrs(cls, value: list[str]) -> list[str]:
        normalized: list[str] = []
        for entry in value:
            cidr = entry.strip()
            if not cidr:
                raise ValueError("trusted_proxy_cidrs entries must not be blank")
            normalized.append(str(ipaddress.ip_network(cidr, strict=False)))
        return normalized
