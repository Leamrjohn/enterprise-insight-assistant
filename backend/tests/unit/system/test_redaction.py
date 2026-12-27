import json
import random
import time
from pathlib import Path

import pytest
from app.core import redaction
from app.core.redaction import (
    REDACTED,
    redact_outbound_secrets,
    redact_outbound_secrets_with_count,
    redact_text,
)


@pytest.mark.parametrize(
    ("text", "secret"),
    [
        ('{"password": "hunter2 x"}', "hunter2"),
        ("{'secret': 'abc123'}", "abc123"),
        ("db_password=s3cret", "s3cret"),
        ("JWT_SECRET=topsecret", "topsecret"),
        ("postgresql+psycopg://app:pa55@db:5432/x", "pa55"),
        ("redis://:r3dis@cache:6379/0", "r3dis"),
        ("OBJECT_STORAGE_SECRET_ACCESS_KEY=MyAwsSecret123", "MyAwsSecret123"),
        ("TOOL_CONTEXT_SIGNING_KEY=MySignKey123", "MySignKey123"),
        # A provider answers a wrong key by quoting its two ends.
        ("Incorrect API key provided: sk-ab12****wxyz. See", "wxyz"),
        ("Incorrect API key provided: ab12****wxyz. See", "wxyz"),
        ("Authentication Fails, Your api key: ****wxyz is invalid", "wxyz"),
    ],
)
def test_redacts_credentials_the_old_pattern_missed(text, secret):
    out = redact_text(text)
    assert secret not in out
    assert REDACTED in out


@pytest.mark.parametrize(
    "text",
    ["secretary: Bob", "password reset requested", "postgresql://db:5432/x"],
)
def test_leaves_ordinary_text_alone(text):
    assert redact_text(text) == text


def _with_id_check(body: str) -> str:
    total = sum(int(char) * 2 ** (17 - i) for i, char in enumerate(body))
    return body + "10X98765432"[total % 11]


# Made-up numbers: only the check digits are real.
FAKE_ID = _with_id_check("11010119900307771")
FAKE_ID_X = next(
    number
    for number in (_with_id_check(f"62010219851231{n:03}") for n in range(100))
    if number.endswith("X")
)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (f"身份证{FAKE_ID}，已登记", f"身份证{REDACTED}，已登记"),
        (f"id={FAKE_ID_X.lower()} ok", f"id={REDACTED} ok"),
        ("卡号6222020000000000018，已登记", f"卡号{REDACTED}，已登记"),
        ("card 6222 0200 0000 0000 018 ok", f"card {REDACTED} ok"),
        ("card 4111-1111-1111-1111.", f"card {REDACTED}."),
        ("card=6222020123456789 200 OK", f"card={REDACTED} 200 OK"),
        ("card 6222 0201 2345 6789 200 OK", f"card {REDACTED} 200 OK"),
        ("密码：“abc 123”，已更新", f"{REDACTED}，已更新"),
        ("密码: abc12345", REDACTED),
        ("数据库密码：Pa55word!9，已更新", f"数据库{REDACTED}，已更新"),
        ("口令为：abcdefgh 后面", f"{REDACTED} 后面"),
        ("密码是Pa55word9，请更换", f"{REDACTED}，请更换"),
        ('{"密码": "abc 123"}', '{"' + REDACTED + "}"),
        (json.dumps({"t": '{"密码": "abc123"}'}, ensure_ascii=False), None),
    ],
)
def test_redacts_id_and_card_numbers_and_chinese_passwords(text, expected):
    out = redact_text(text)
    if expected is None:
        assert "abc123" not in out
    else:
        assert out == expected


@pytest.mark.parametrize(
    "text",
    [
        "订单号 20251227000123456",
        "订单号 202512270001234567",
        "订单号 100001202612270001",
        "订单号 SO6222020000000000018",
        "订单号 6222020000000000019",
        "订单号 4111111111111112",
        "时间戳 1766793600123",
        "时间戳 1766793600123456",
        "时间戳 1766793600123456789",
        "2026-12-27T08:00:00.123456+00:00",
        "比率 0.4111111111111111",
        "金额 4111111111111111.25",
        "trace 4111111111111111abcdef0123456789",
        f"编号 {FAKE_ID[:-1]}{(int(FAKE_ID[-1]) + 1) % 10}",
        f"编号 9{FAKE_ID}",
        "密码：错误，请重试",
        "密码为空",
        "密码重置 3 次",
        "口令是 pureletters",
    ],
)
def test_keeps_ordinary_long_numbers_and_password_prose(text):
    assert redact_text(text) == text


@pytest.mark.parametrize(
    "unit", ["密码", "密码：", "密码是", '密码:"', "密码 ", "密码：“", "6222 ", "4111"]
)
def test_new_log_rules_run_in_linear_time(unit):
    started = time.perf_counter()
    redact_text((unit * 50_000)[:50_000])
    assert time.perf_counter() - started < 1.0


def test_long_unbroken_text_is_redacted_quickly():
    started = time.perf_counter()
    redact_text("a" * 50_000 + " password_nope")
    assert time.perf_counter() - started < 1.0


def test_still_redacts_ordinary_emails():
    assert redact_text("mail ops.team+x@example.com now") == f"mail {REDACTED} now"


def _fake_sk() -> str:
    return "sk-" + "a1b2c3d4e5f60718293a4b5c6d7e8f90"


def _fake_pem(*, closed: bool = True) -> str:
    head = "-----BEGIN " + ("PRIVATE KEY-----" if closed else "RSA PRIVATE KEY-----")
    tail = "\n-----END PRIVATE KEY-----\n" if closed else ""
    return f"{head}\nMIIEabc123\nZZZ99{tail}"


def _fake_encrypted_pem() -> str:
    head = "-----BEGIN " + "RSA PRIVATE KEY-----"
    return f"{head}\nProc-Type: 4,ENCRYPTED\nDEK-Info: AES-128-CBC,0A1B\n\nMIIEabc123\n"


def _outbound_leak_cases() -> list[tuple[str, str]]:
    sk = _fake_sk()
    tok = "abcdefgh" + "12345678"
    ghp = "ghp_" + "AbCdEfGh1234567890IjKlMn"
    pat = "github_pat_" + "11ABCDEFG_0123456789abcdef"
    akia = "AKIA" + "IOSFODNN7EXAMPLE"
    xoxb = "xoxb-" + "1234567890-abcdef"
    jwt = (
        "eyJ"
        + "hbGciOiJIUzI1NiJ9."
        + "eyJzdWIiOiIxMjM0NTY3ODkwIn0."
        + "SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c"
    )
    sa = json.dumps(
        {"type": "service_account", "private_key": _fake_pem(), "client": "x"}
    )
    return [
        ("密钥是" + sk, sk),
        (ghp, ghp),
        (pat, pat),
        (akia, akia),
        (xoxb, xoxb),
        ("令牌" + jwt, jwt),
        ("连接串postgresql://app:Pa55word@db:5432/x", "Pa55word"),
        ("x redis://:r3dis@c:6379/0", "r3dis"),
        ("a mysql://root:p@ss@host/db", "p@ss"),
        ("令牌Bearer " + tok, "abcdefgh1"),
        ("Authorization: Basic YWRtaW46UGE1NXdvcmQ5", "YWRt"),
        ("数据库密码：Pa55word!9", "Pa55"),
        ("password：Pa55word9", "Pa55"),
        ("token=" + tok, "abcd"),
        ("refresh_token: " + tok, "abcd"),
        ("auth_token=" + tok, "abcd"),
        ("api_token: abc-9def", "9def"),
        ("client-token: abc-9def", "9def"),
        ("passwd=Pa55word9", "Pa55"),
        ("private_key=SecretKey123", "SecretKey123"),
        ("密码是Pa55word9", "Pa55"),
        ("口令为Pass9988", "Pass9988"),
        ("密钥：Key9988ab", "Key9988ab"),
        ("令牌是Tok9988ab", "Tok9988ab"),
        (json.dumps({"text": '{"password": "Pa55word9"}'}), "Pa55"),
        (
            json.dumps({"t": json.dumps({"text": '{"password": "Pa55word9"}'})}),
            "Pa55",
        ),
        (json.dumps({"password": "it's9Long"}), "9Long"),
        (json.dumps({"password": 'a"b9Long'}), "9Long"),
        (json.dumps({"password": "a\\b9Long"}), "9Long"),
        (json.dumps({"t": json.dumps({"password": "it's9Long"})}), "9Long"),
        ("Host=db;Username=app;Password=s3cret;Database=sales", "s3cret"),
        ('{"password": "hunter2 x"}', "hunter2"),
        ("password=Ab&cd1234", "cd1234"),
        ("password: P@(ss)w0rd9", "w0rd9"),
        ("password=x{9}Long", "Long"),
        ("密码：Ab<9>xyz", "xyz"),
        ("密码：12345678", "1234"),
        ("password=12345678", "1234"),
        (_fake_pem(closed=False), "MIIE"),
        (sa, "MIIE"),
        (json.dumps({"text": sa}), "MIIE"),
        (json.dumps({"r": json.dumps({"text": sa})}), "MIIE"),
        ("db_password=s3cret", "s3cret"),
        ("JWT_SECRET=topsecret", "topsecret"),
        ("密码是：Pa55word9", "Pa55"),
        ("密钥为: Key9988ab", "Key9988ab"),
        ('密码是"Pa55word9"', "Pa55"),
        ("密码：“Pa55word9”", "Pa55"),
        (json.dumps({"session_token": "Ab9" * 200}), "Ab9"),
        ("session_token=" + "Ab9" * 200, "Ab9"),
        (_fake_encrypted_pem(), "MIIE"),
        (json.dumps({"k": _fake_encrypted_pem()}), "MIIE"),
        ("gho_" + "AbCdEfGh1234567890IjKlMn", "AbCd"),
    ]


@pytest.mark.parametrize(("text", "secret"), _outbound_leak_cases())
def test_outbound_redacts_secrets_passwords_and_tokens(text, secret):
    out = redact_outbound_secrets(text)
    assert secret not in out
    assert REDACTED in out


def test_outbound_preserves_host_and_semicolon_delimiters():
    assert (
        redact_outbound_secrets("连接串postgresql://app:Pa55word@db:5432/x")
        == f"连接串postgresql://app:{REDACTED}@db:5432/x"
    )
    assert (
        redact_outbound_secrets("Host=db;Username=app;Password=s3cret;Database=sales")
        == f"Host=db;Username=app;Password={REDACTED};Database=sales"
    )


def test_outbound_avoids_old_pattern_false_positives():
    sample = "营收 13800000000 元，产品编号 SK-1001"
    old_out = redact_text(sample)
    assert "13800000000" not in old_out
    assert "SK-1001" not in old_out
    assert redact_outbound_secrets(sample) == sample


@pytest.mark.parametrize(
    "text",
    [
        "单次 token：128000，费用 3 元",
        "令牌为100000个",
        "token: 128000",
        "input_token: 1234567",
        "Token=1200000",
        "input_token: 1234567,output_token: 234567",
        "token=128000,cost=3",
        "token: 128000;model=abc",
        "password: required，至少8位",
        "令牌：2025-12-31前更换",
        "password: 至少8位，每90天更换一次，营收目标1200万元",
        "secret: 第三季度营收增长20%",
        "Bearer 令牌过期后需重新登录，营收1200万元",
        "bearer bonds 收益率 3%",
        "sk-2025-spring-collection-red-xl",
        "sk-1001",
        "SK-1001",
        "SK-2026-A01",
        "见 http://wiki:8080，营收1200万元，联系ops@example.com",
        "password: character varying",
        '"password": {"type": "string"}',
        "secretary: Bob",
        "password reset requested",
        "token_count: 500",
        "13800000000 元",
        "13812345678",
        "+86 13800000000",
        "20251227000123456",
        "postgresql://db:5432/x",
        "密钥管理制度第 3 条",
        "令牌：有效期30天",
        '{"url":"http://h:8080","mail":"a@b.com"}',
        "registry.io:5000/app@sha256:abc",
        "密码为8位以上",
        "口令是 pureletters",
        "password=12345",
    ],
)
def test_outbound_keeps_business_numbers_codes_and_prose_intact(text):
    assert redact_outbound_secrets(text) == text


def test_outbound_keeps_nested_json_parseable_and_passes_fixed_seed_fuzz():
    sa = json.dumps(
        {"type": "service_account", "private_key": _fake_pem(), "client": "x"}
    )
    samples = [
        {"query": "password=abc12345"},
        {"q": "Bearer " + "abcdefgh" + "12345678", "n": 3},
        {"question": "api_key: abc12345", "m": [1]},
        {"password": 'a"b9Long', "n": 1},
        {"password": "a\\", "n": 'x"y'},
        {"password": "it's", "n": 1},
        {"k": sa},
    ]
    for obj in samples:
        for sep in ((", ", ": "), (",", ":")):
            raw = json.dumps(obj, separators=sep)
            for payload in (raw, json.dumps({"t": raw}, separators=sep)):
                parsed = json.loads(redact_outbound_secrets(payload))
                assert isinstance(parsed, dict)

    rng = random.Random(7)
    alphabet = "abXY019\"'\\,;&(){}<>/ @#$:\n"
    for _ in range(3000):
        pw = "".join(rng.choice(alphabet) for _ in range(rng.randint(1, 14)))
        depth = rng.randint(0, 2)
        sep = rng.choice([(", ", ": "), (",", ":")])
        payload = json.dumps({"password": pw, "n": 'q"z', "m": 3}, separators=sep)
        for _ in range(depth):
            payload = json.dumps({"t": payload}, separators=sep)
        masked = redact_outbound_secrets(payload)
        cur = json.loads(masked)
        for _ in range(depth):
            cur = json.loads(cur["t"])
        assert cur["password"] == REDACTED
        assert (cur["n"], cur["m"]) == ('q"z', 3)


def test_outbound_handles_100k_pathological_inputs_in_linear_time():
    units = [
        "a",
        "a.",
        "a-",
        "-----BEGIN " + "PRIVATE KEY-----",
        "营收增长",
        "a://b:",
        "eyJaaaaaaaa.",
        "sk-",
        "sk-ant-a-",
        "password" + " " * 50,
        "password=",
        "token",
        "Bearer ",
        "ghp_",
        "\\",
        "密码：",
        "AKIA",
        'password":"',
        "password:'\\",
        "\\n",
        "github_pat_",
        "密码：a",
        "密码是",
        "password:'a\"",
        'password:\\"a',
        "-----BEGIN " + "PRIVATE KEY-----\\\\",
    ]
    for unit in units:
        text = (unit * (100_000 // len(unit) + 1))[:100_000]
        started = time.perf_counter()
        redact_outbound_secrets(text)
        # Linear takes about 0.1 s; rescanning from every start takes far longer than 1 s.
        assert time.perf_counter() - started < 1.0, unit


def test_outbound_leaves_business_knowledge_base_unchanged():
    kb_dir = Path(__file__).resolve().parents[4] / "data" / "business_knowledge_base"
    files = [p for p in kb_dir.rglob("*") if p.is_file()]
    assert files
    for path in files:
        content = path.read_text(encoding="utf-8", errors="ignore")
        assert redact_outbound_secrets(content) == content, path.name


def test_outbound_known_secrets_respects_boundaries_and_json_escaping(monkeypatch):
    monkeypatch.setattr(
        redaction,
        "_known_secrets",
        ('my"quotedSecret1', "PlainSecret99"),
    )
    text = (
        'raw my"quotedSecret1 '
        + json.dumps({"s": 'my"quotedSecret1'})
        + " 密钥PlainSecret99! prefixPlainSecret99 PlainSecret99suffix"
    )
    out, count = redact_outbound_secrets_with_count(text)
    assert count == 3
    assert 'my"quotedSecret1' not in out
    assert 'my\\"quotedSecret1' not in out
    assert "密钥[REDACTED]!" in out
    assert "prefixPlainSecret99" in out
    assert "PlainSecret99suffix" in out
