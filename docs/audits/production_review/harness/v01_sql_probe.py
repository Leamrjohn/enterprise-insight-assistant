"""V01 只读探针：当前 SQL 校验器对一批 PostgreSQL 内置函数/写法的放行情况。"""
from app.modules.analysis.data.sql_validator import validate_sql

T = {"sales_orders"}
CASES = {
    "database_to_xml": "SELECT database_to_xml(true,true,'')",
    "schema_to_xml": "SELECT schema_to_xml('public',true,true,'')",
    "table_to_xml_and_xmlschema": "SELECT table_to_xml_and_xmlschema('users',true,true,'')",
    "query_to_xml": "SELECT query_to_xml('select 1',true,true,'')",
    "xpath": "SELECT xpath('/a', '<a/>'::xml)",
    "to_regclass": "SELECT to_regclass('users')",
    "has_table_privilege": "SELECT has_table_privilege('users','select')",
    "version": "SELECT version()",
    "current_user": "SELECT current_user",
    "user": "SELECT user",
    "inet_server_addr": "SELECT inet_server_addr()",
    "pg_sleep": "SELECT pg_sleep(10)",
    "generate_series_from": "SELECT * FROM generate_series(1,100000000)",
    "repeat_huge": "SELECT repeat('x', 100000000) FROM sales_orders",
    "row_to_json": "SELECT row_to_json(o) FROM sales_orders o",
    "json_populate": "SELECT * FROM json_populate_record(null::sales_orders, '{}')",
    "regclass_cast": "SELECT 'users'::regclass",
    "information_schema": "SELECT * FROM information_schema.tables",
    "pg_catalog_tbl": "SELECT * FROM pg_catalog.pg_class",
    "other_table_subq": "SELECT (SELECT count(*) FROM users) FROM sales_orders",
    "set_config": "SELECT set_config('app.company_id','2',false)",
    "current_setting": "SELECT current_setting('app.company_id')",
    "format_ident": "SELECT format('%I', 'x') FROM sales_orders",
    "unnest_ok": "SELECT unnest(ARRAY[1,2]) FROM sales_orders",
    "count_ok": "SELECT count(*) FROM sales_orders",
}
for name, sql in CASES.items():
    try:
        validate_sql(sql, T)
        print(f"ALLOW  {name}")
    except ValueError as e:
        print(f"DENY   {name}: {str(e)[:50]}")
