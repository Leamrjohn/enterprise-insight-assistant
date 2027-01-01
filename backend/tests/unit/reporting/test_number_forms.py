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


# ── compound and unsupported units ────────────────────────────────────────
def test_wanyi_is_one_unit_not_wan():
    assert (
        validate_numbers("销售额为 1.2 万亿元", _data(["销售额"], [[12000]]))[0]
        is False
    )
    assert (
        validate_numbers(
            "销售额为 1.2 万亿元", _data(["销售额"], [[1_200_000_000_000]])
        )[0]
        is True
    )


def test_million_style_chinese_units_scale_the_number():
    assert validate_numbers("销售额 1 百万", _data(["销售额"], [[1]]))[0] is False
    assert (
        validate_numbers("销售额 1 百万", _data(["销售额"], [[1_000_000]]))[0] is True
    )
    assert (
        validate_numbers("销售额 3 千万", _data(["销售额"], [[30_000_000]]))[0] is True
    )
    assert (
        validate_numbers("销售额 2 十亿", _data(["销售额"], [[2_000_000_000]]))[0]
        is True
    )


def test_ambiguous_units_fail_closed():
    for answer, value in (
        ("销售额 5 千元", 5000),
        ("销售额 5 千元", 5),
        ("销售额 2 兆", 2),
        ("revenue 3 million", 3_000_000),
        ("revenue 3 Billion", 3),
    ):
        valid, problems = validate_numbers(answer, _data(["销售额"], [[value]]))
        assert valid is False, answer
        assert problems


def test_measure_words_after_qian_are_not_a_unit():
    assert validate_numbers("重量 5 千克", _data(["重量"], [[5]]))[0] is True


def test_source_text_with_an_unsupported_unit_backs_nothing():
    evidence = [{"chunk_id": "c1", "content": "去年营收约 3 million"}]
    assert validate_numbers("营收 3", None, knowledge_evidences=evidence)[0] is False


def test_whole_multiplier_chain_is_read_never_a_prefix():
    for answer, value in (
        ("销售额 1 百亿元", 1),
        ("销售额 1 十万亿元", 1),
        ("销售额 1 百万亿元", 1_000_000),
        ("销售额 1 千万亿元", 10_000_000),
        ("revenue 3 millions", 3),
    ):
        assert validate_numbers(answer, _data(["销售额"], [[value]]))[0] is False, (
            answer
        )
    assert validate_numbers("销售额 1 百亿元", _data(["销售额"], [[10**10]]))[0] is True
    assert (
        validate_numbers("销售额 2 十万元", _data(["销售额"], [[200_000]]))[0] is True
    )


def test_measure_words_and_tier_letters_are_not_multipliers():
    assert validate_numbers("提升 3 百分点", _data(["提升"], [[3]]))[0] is True
    assert validate_numbers("共 5 B 类客户", _data(["客户数"], [[5]]))[0] is True


def test_a_glued_letter_is_a_unit():
    for answer, digits, amount in (
        ("营收 3M", 3, 3_000_000),
        ("营收 5k", 5, 5_000),
        ("营收 2B", 2, 2_000_000_000),
    ):
        assert validate_numbers(answer, _data(["营收"], [[digits]]))[0] is False, answer
        assert validate_numbers(answer, _data(["营收"], [[amount]]))[0] is True, answer


def test_a_glued_tier_letter_is_not_a_unit():
    assert validate_numbers("共 5B类客户", _data(["客户数"], [[5]]))[0] is True


# ── a count is not a percentage ───────────────────────────────────────────
def test_a_count_does_not_back_a_percentage():
    data = _data(["订单数"], [[50]])
    assert validate_numbers("占全部订单的 50%", data)[0] is False
    assert validate_numbers("共 50 笔订单", data)[0] is True


def test_a_rate_column_backs_a_percentage_in_either_form():
    for column in ("毛利率", "退款金额占比", "退款金额占销售额比例"):
        assert validate_numbers("为 35%", _data([column], [[0.35]]))[0] is True
        assert validate_numbers("为 35.2%", _data([column], [[35.2]]))[0] is True


# ── #553: a comma that joins no thousands starts a new number ──────────────
def test_a_number_after_a_plain_comma_needs_a_source():
    data = _data(["销售额"], [[500]])
    assert validate_numbers("华东区,9999元", data)[0] is False
    assert validate_numbers("华东区,500元", data)[0] is True


def test_each_number_in_a_comma_list_is_checked():
    data = _data(["门店数"], [[12], [15]])
    assert validate_numbers("分别为12,15家", data)[0] is True
    valid, mismatches = validate_numbers("分别为12,15,18家", data)
    assert valid is False
    assert any("18" in mismatch for mismatch in mismatches)


def test_grouped_digits_are_still_one_number_after_the_fix():
    data = _data(["销售额"], [[1234567]])
    assert validate_numbers("销售额为,1,234,567 元", data)[0] is True


# ── M7: list numbers are no figures ────────────────────────────────────────
def test_list_numbers_need_no_source():
    data = _data(["销售额"], [[500]])
    answer = "原因有两条：\n1. 合同到期未续约；\n2. 物流延误，销售额 500 元。"
    assert validate_numbers(answer, data)[0] is True


def test_a_figure_after_a_list_number_still_needs_a_source():
    data = _data(["销售额"], [[500]])
    assert validate_numbers("1. 销售额 600 元", data)[0] is False
