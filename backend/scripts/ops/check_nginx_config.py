"""Offline validator for ops/deploy/nginx.conf.template.

Checks required TLS, security header, version-hiding and SSE pass-through
directives without requiring an nginx binary.
"""

from __future__ import annotations

import argparse
import re
from pathlib import Path

DEFAULT_CONFIG_PATH = (
    Path(__file__).resolve().parents[3] / "ops" / "deploy" / "nginx.conf.template"
)


def _strip_comments(text: str) -> str:
    lines: list[str] = []
    for line in text.splitlines():
        if line.lstrip().startswith("#"):
            continue
        lines.append(line)
    return "\n".join(lines)


def check_nginx_config_text(text: str) -> list[str]:
    """Return a list of security/hardening violations found in Nginx config text."""
    body = _strip_comments(text)
    errors: list[str] = []

    if not re.search(r"return\s+301\s+https://\$host\$request_uri;", body):
        errors.append("missing HTTP to HTTPS 301 redirect")

    if not re.search(r"ssl_protocols\s+TLSv1\.2\s+TLSv1\.3;", body):
        errors.append("ssl_protocols must restrict to TLSv1.2 TLSv1.3")
    if re.search(
        r"ssl_protocols[^;]*\b(?:SSLv2|SSLv3|TLSv1(?:\.0|\.1)?)\b(?!\.[23])", body
    ):
        errors.append("legacy TLS/SSL protocol detected in ssl_protocols")

    if not re.search(r"\bserver_tokens\s+off;", body):
        errors.append("server_tokens off is required")
    if re.search(r"\bserver_tokens\s+on;", body):
        errors.append("server_tokens on must not be enabled")

    if not re.search(r"\bproxy_hide_header\s+X-Powered-By;", body):
        errors.append("proxy_hide_header X-Powered-By is required")
    if not re.search(r"\bproxy_hide_header\s+Server;", body):
        errors.append("proxy_hide_header Server is required")

    if not re.search(r'Strict-Transport-Security\s+"max-age=\d+', body):
        errors.append("Strict-Transport-Security header is required")

    csp_matches = re.findall(r'Content-Security-Policy\s+"([^"]+)"', body)
    if len(csp_matches) < 2:
        errors.append(
            "Content-Security-Policy must be present on both server and SSE location blocks"
        )
    for idx, csp in enumerate(csp_matches, start=1):
        img_src = re.search(r"img-src\s+([^;]+)", csp)
        if not img_src:
            errors.append(f"CSP #{idx} is missing img-src directive")
        else:
            tokens = set(img_src.group(1).split())
            allowed = {"'self'", "data:"}
            disallowed = tokens - allowed
            if disallowed or "'self'" not in tokens:
                errors.append(
                    f"CSP #{idx} img-src must restrict to 'self' (optional data:), got: {img_src.group(1)}"
                )
        if "object-src 'none'" not in csp:
            errors.append(f"CSP #{idx} must set object-src 'none'")
        if "frame-ancestors 'none'" not in csp:
            errors.append(f"CSP #{idx} must set frame-ancestors 'none'")

    if not re.search(r'X-Content-Type-Options\s+"nosniff"', body):
        errors.append("X-Content-Type-Options nosniff header is required")

    if not re.search(r"\bproxy_buffering\s+off;", body):
        errors.append("SSE location must set proxy_buffering off")
    if not re.search(r'add_header\s+X-Accel-Buffering\s+"no"\s+always;', body):
        errors.append("SSE location must set X-Accel-Buffering: no")

    return errors


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Validate production Nginx template.")
    parser.add_argument(
        "--config",
        type=Path,
        default=DEFAULT_CONFIG_PATH,
        help="Path to the Nginx configuration template.",
    )
    args = parser.parse_args(argv)
    text = args.config.read_text(encoding="utf-8")
    errors = check_nginx_config_text(text)
    if errors:
        for err in errors:
            print(f"FAIL: {err}")
        return 1
    print(f"OK: {args.config} passed all TLS, CSP, header, and SSE checks.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
