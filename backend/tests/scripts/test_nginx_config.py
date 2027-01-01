from __future__ import annotations

import importlib.util
import re
from pathlib import Path
from types import ModuleType

PROJECT_ROOT = Path(__file__).resolve().parents[3]
NGINX_TEMPLATE = PROJECT_ROOT / "ops" / "deploy" / "nginx.conf.template"
CHECK_SCRIPT = PROJECT_ROOT / "backend" / "scripts" / "ops" / "check_nginx_config.py"


def _load_checker() -> ModuleType:
    spec = importlib.util.spec_from_file_location("check_nginx_config", CHECK_SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_nginx_template_passes_all_hardening_checks() -> None:
    checker = _load_checker()
    text = NGINX_TEMPLATE.read_text(encoding="utf-8")
    assert checker.check_nginx_config_text(text) == []
    assert checker.main(["--config", str(NGINX_TEMPLATE)]) == 0


def test_nginx_checker_flags_tls_version_csp_and_sse_regressions() -> None:
    checker = _load_checker()
    text = NGINX_TEMPLATE.read_text(encoding="utf-8")
    broken = (
        text.replace("ssl_protocols TLSv1.2 TLSv1.3;", "ssl_protocols TLSv1.0 TLSv1.2;")
        .replace("server_tokens off;", "server_tokens on;")
        .replace("img-src 'self' data:", "img-src 'self' https:")
    )
    errors = checker.check_nginx_config_text(broken)
    joined = "\n".join(errors)
    assert "legacy TLS/SSL protocol" in joined
    assert "server_tokens on" in joined
    assert "img-src must restrict" in joined


def test_nginx_upstreams_exist_in_compose() -> None:
    # Compose has no production frontend server; only api:8000 can be proxied to.
    text = NGINX_TEMPLATE.read_text(encoding="utf-8")
    assert re.findall(r"^\s*server\s+([\w-]+:\d+);", text, re.MULTILINE) == ["api:8000"]
    assert "try_files $uri /index.html;" in text
