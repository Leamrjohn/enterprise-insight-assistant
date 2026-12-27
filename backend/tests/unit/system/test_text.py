from app.core.text import strip_invisible_chars


def test_strip_invisible_chars_removes_invisible_and_preserves_zwj_emojis() -> None:
    dirty = (
        "\ufeff2025\u200b年\u200c7\u200d月\u2060"
        "销售额\x00\x08\x0e\x1f\x7f\x84\x86\x9f"
        "\u00ad\u034f\u061c\u115f\u1160\u180e"
        "\u200e\u200f\u202a\u202e\u2066\u2069"
        "\u2800\u3164\uffa0\ufff9\ufffb\U000e0020"
    )
    assert strip_invisible_chars(dirty) == "2025年7月销售额"
    assert strip_invisible_chars("👩\u200d7") == "👩7"
    emojis = (
        "\U0001f468\u200d\U0001f469\u200d\U0001f467 "
        "\U0001f469\U0001f3fd\u200d\U0001f4bb "
        "\U0001f3f3\ufe0f\u200d\U0001f308 "
        "\U0001f3c3\u200d\u2640\ufe0f "
        "\u2764\ufe0f\u200d\U0001f525 "
        "\U0001f408\u200d\u2b1b"
    )
    assert strip_invisible_chars(emojis) == emojis
    assert strip_invisible_chars("\ufe0f") == ""
    assert strip_invisible_chars("\U000e0100\n") == "\n"
    assert strip_invisible_chars("\u200b\ufe0f") == ""
    assert strip_invisible_chars("\ufe0f\u200d\ufe0f") == ""


def test_strip_invisible_chars_turns_line_break_controls_into_newlines() -> None:
    assert strip_invisible_chars("销售额 7\x0b8 月") == "销售额 7\n8 月"
    assert strip_invisible_chars("销售额 7\x0c8 月") == "销售额 7\n8 月"
    assert strip_invisible_chars("销售额 7\x858 月") == "销售额 7\n8 月"


def test_strip_invisible_chars_preserves_formatting_fullwidth_currency_and_vs() -> None:
    text = "第一行\t数据，\n第二行\r\n全角１２３（万元）：￥100、$200、€300！☺\ufe0e ☺\ufe0f 边\U000e0100"
    assert strip_invisible_chars(text) == text
