from app.core.text import strip_invisible_chars


def test_strip_invisible_chars_removes_control_zero_width_bom_and_bidi() -> None:
    dirty = (
        "\ufeff2025\u200b年\u200c7\u200d月\u2060"
        "销售额\x00\x08\x0b\x1f\x7f\x9f"
        "\u00ad\u200e\u200f\u202a\u202e\u2066\u2069\U000e0020"
    )
    assert strip_invisible_chars(dirty) == "2025年7月销售额"


def test_strip_invisible_chars_preserves_newlines_tabs_fullwidth_and_currency() -> None:
    text = "第一行\t数据，\n第二行\r\n全角１２３（万元）：￥100、$200、€300！"
    assert strip_invisible_chars(text) == text
