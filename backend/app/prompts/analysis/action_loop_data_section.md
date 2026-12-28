
${column_name_rule}
${sql_purpose_rule}
${sql_no_write_rule}

可验证指标契约（写 SQL 前先用 metric_lookup 查所用指标的单位、聚合方式、时间字段和固定筛选）：
${contract_lines}
${metric_ref_rule}
${numeric_assertion_rule}
${sql_date_rule}

当前公司可用业务表（字段用 describe_table 查看）：
${table_lines}${seeded_block}
