from app.modules.reporting.numeric_validation import validate_numbers


def _data(columns, rows):
    return {
        "status": "ready",
        "evidence": [{"purpose": "查询", "columns": columns, "rows": rows}],
    }


# ── dates must not supply negative numbers ────────────────────────────────
def test_date_parts_do_not_supply_a_negative_value():
    data = _data(["月份", "销售额"], [["2025-03-01", 500]])
    valid, _ = validate_numbers("2025 年销售额 500，环比 -3", data)
    assert valid is False


def test_date_parts_still_back_the_date_in_the_answer():
    data = _data(["月份", "销售额"], [["2025-03-01", 500]])
    valid, _ = validate_numbers("2025 年 3 月销售额 500", data)
    assert valid is True


# ── a ratio is not a percentage of the same digits ────────────────────────
def test_ratio_half_is_not_half_a_percent():
    data = _data(["毛利率"], [[0.5]])
    assert validate_numbers("毛利率 0.5%", data)[0] is False
    assert validate_numbers("毛利率 50%", data)[0] is True


def test_value_already_in_percent_units_still_matches():
    data = _data(["毛利率(%)"], [[35.2]])
    assert validate_numbers("毛利率 35.2%", data)[0] is True


# ── thousands separators are one number ───────────────────────────────────
def test_grouped_digits_are_read_as_one_number():
    data = _data(["销售额"], [[1234567]])
    assert validate_numbers("销售额 1,234,567 元", data)[0] is True


def test_invented_grouped_number_is_not_backed_by_its_fragments():
    data = _data(["客户数", "订单数", "金额"], [[1, 234, 999]])
    assert validate_numbers("销售额 1,234 元", data)[0] is False


# ── 万 / 亿 units ────────────────────────────────────────────────────────
def test_wan_unit_matches_the_scaled_value():
    data = _data(["销售额"], [[1235000]])
    assert validate_numbers("销售额 123.5 万元", data)[0] is True


def test_wan_unit_does_not_match_the_unscaled_digits():
    data = _data(["销售额"], [[123.5]])
    assert validate_numbers("销售额 123.5 万元", data)[0] is False


def test_yi_unit_matches_the_scaled_value():
    data = _data(["销售额"], [[320000000]])
    assert validate_numbers("销售额 3.2 亿元", data)[0] is True


# ── review #522: the same reading rules on both sides ─────────────────────
def test_full_date_in_the_answer_is_backed_by_the_same_date():
    data = _data(["日期", "销售额"], [["2025-03-01", 500]])
    assert validate_numbers("2025-03-01 销售额 500", data)[0] is True


def test_hyphen_after_letters_is_not_a_minus_sign():
    data = _data(["SKU", "销量"], [["SKU-123", 500]])
    assert validate_numbers("SKU-123 销量 500", data)[0] is True


def test_minus_after_chinese_text_is_still_negative():
    data = _data(["同比"], [[-3.2]])
    assert validate_numbers("同比-3.2", data)[0] is True


def test_grouped_number_in_document_text_backs_the_same_grouped_number():
    docs = [{"chunk_id": 1, "content": "全年销售额 1,234,567 元"}]
    assert (
        validate_numbers("销售额 1,234,567 元", None, knowledge_evidences=docs)[0]
        is True
    )


def test_wan_is_compared_at_the_displayed_precision():
    data = _data(["销售额"], [[1234567]])
    assert validate_numbers("销售额约 123.5 万元", data)[0] is True
    assert validate_numbers("销售额约 123.4 万元", data)[0] is False


def test_percent_written_in_document_text_is_a_percent_source():
    docs = [{"chunk_id": 1, "content": "毛利率 0.5%"}]
    assert validate_numbers("毛利率 0.5%", None, knowledge_evidences=docs)[0] is True


def test_dict_rows_use_their_keys_as_column_names():
    data = {
        "status": "ready",
        "evidence": [{"purpose": "查询", "rows": [{"毛利率(%)": 0.5}]}],
    }
    assert validate_numbers("毛利率 0.5%", data)[0] is True


def test_rows_without_column_names_are_treated_as_ratios():
    data = {"status": "ready", "evidence": [{"purpose": "查询", "rows": [[0.5]]}]}
    assert validate_numbers("毛利率 0.5%", data)[0] is False
