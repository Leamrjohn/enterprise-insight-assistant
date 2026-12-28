"""SQL 数据查询工具"""

from app.core.redaction import redact_tool_error
from app.modules.analysis.catalog.semantic_catalog import BUSINESS_TABLES
from app.modules.analysis.catalog.snapshot_catalog import SnapshotCatalog
from app.modules.analysis.data.sql_executor import execute_readonly_sql
from app.modules.analysis.tool_protocol import Tool, ToolInput, ToolOutput
from app.modules.organizations.connections import ConnectionNotAllowed
from app.modules.organizations.data_source_policy import DataSourcePolicyError
from app.modules.organizations.models import BusinessDataSource
from celery.exceptions import SoftTimeLimitExceeded
from psycopg import DataError, NotSupportedError, ProgrammingError
from psycopg.errors import GroupingError, InsufficientPrivilege, QueryCanceled

ALLOWED_TABLES = set(BUSINESS_TABLES)
DEFAULT_STATEMENT_TIMEOUT_MS = 10_000


MAX_ROWS = 1000  # the system row cap, as execute_readonly_sql had by default

# Decision 33: SQLSTATE classes where the statement itself is wrong (unsupported
# feature, subquery returning several rows, bad value; syntax, unknown or ambiguous
# name, wrong type).  Rewriting helps; replaying it never does.
_STATEMENT_SQLSTATES = ("0A", "21", "22", "42")


class SQLTool(Tool):
    """基于只读SQL查询经营数据的工具"""

    def __init__(
        self,
        *,
        data_source: BusinessDataSource | None = None,
        snapshot_catalog: SnapshotCatalog | None = None,
    ) -> None:
        if (data_source is None) != (snapshot_catalog is None):
            raise ValueError("公司数据源和 schema snapshot 必须同时提供")
        self._data_source = data_source
        self._snapshot_catalog = snapshot_catalog

    @property
    def name(self) -> str:
        return "sql_query"

    @property
    def description(self) -> str:
        return "使用 SQL 查询受控经营数据。仅允许业务目录中登记的表、字段和关联关系。"

    def execute(self, input: ToolInput) -> ToolOutput:
        sql = input.parameters.get("sql")
        if not sql:
            return ToolOutput(
                success=False,
                error="缺少 sql 参数",
                error_code="sql_input_missing",
                repairable=False,
            )
        timeout_ms = input.parameters.get(
            "_runtime_timeout_ms", DEFAULT_STATEMENT_TIMEOUT_MS
        )
        if (
            not isinstance(timeout_ms, int)
            or isinstance(timeout_ms, bool)
            or not 100 <= timeout_ms <= 60_000
        ):
            return ToolOutput(
                success=False,
                error="SQL 执行超时策略不合法。",
                error_code="sql_timeout_policy_invalid",
                repairable=False,
            )
        try:
            if self._snapshot_catalog is None:
                columns, rows = execute_readonly_sql(
                    sql,
                    allowed_tables=ALLOWED_TABLES,
                    max_rows=MAX_ROWS + 1,
                    timeout_ms=timeout_ms,
                )
            else:
                columns, rows = execute_readonly_sql(
                    sql,
                    allowed_tables=set(self._snapshot_catalog.tables),
                    catalog=self._snapshot_catalog,
                    data_source=self._data_source,
                    max_rows=MAX_ROWS + 1,
                    timeout_ms=timeout_ms,
                )
            # N-3: one row past the cap tells whether the cap really dropped rows;
            # a user's own LIMIT up to the cap, or exactly MAX_ROWS rows, is whole.
            data: dict = {"columns": columns, "rows": rows[:MAX_ROWS]}
            if len(rows) > MAX_ROWS:
                data["truncated"] = True
                data["row_limit"] = MAX_ROWS
            if getattr(rows, "non_finite", False):
                data["non_finite"] = True
            return ToolOutput(success=True, data=data)
        except (ConnectionNotAllowed, DataSourcePolicyError):
            # Not the statement's mistake, and the reason names other companies.
            return ToolOutput(
                success=False,
                error="当前数据源不可用。",
                error_code="data_source_not_allowed",
                repairable=False,
            )
        except ValueError as error:
            return ToolOutput(
                success=False,
                error=redact_tool_error(str(error)),
                error_code="sql_validation_error",
                repairable=True,
            )
        except QueryCanceled:
            return ToolOutput(
                success=False,
                error="经营数据查询超时。",
                error_code="sql_statement_timeout",
                repairable=True,
            )
        except GroupingError:
            return ToolOutput(
                success=False,
                error="经营数据查询暂时无法完成。",
                error_code="sql_semantic_error",
                repairable=True,
            )
        except InsufficientPrivilege:
            # Decision 33: the connection's account lacks a grant.  A deployment
            # fault, not the user overstepping: never retried, never repaired.
            return ToolOutput(
                success=False,
                error="经营数据库账号缺少读取权限，本次未查询经营数据。",
                error_code="business_db_permission_denied",
                repairable=False,
            )
        except (DataError, NotSupportedError, ProgrammingError) as error:
            raw_reason = error.diag.message_primary or "SQL 执行被数据库拒绝。"
            reason = redact_tool_error(raw_reason)
            if (error.sqlstate or "").startswith(_STATEMENT_SQLSTATES):
                # Decision 33: the statement is wrong; rewrite it with the reason.
                return ToolOutput(
                    success=False,
                    error="经营数据查询语句被数据库拒绝。",
                    error_code="sql_statement_rejected",
                    repairable=True,
                    model_feedback=reason,
                )
            # Other statement-level refusals keep their old code; a model in the
            # loop still reads the reason.
            return ToolOutput(
                success=False,
                error="经营数据查询暂时无法完成。",
                error_code="business_db_execution_failed",
                repairable=False,
                model_feedback=reason,
            )
        except SoftTimeLimitExceeded:
            raise  # N-7: the task deadline ends the task; never a tool/plan failure
        except Exception:  # noqa: BLE001 - Return a non-repairable failure without driver details.
            return ToolOutput(
                success=False,
                error="经营数据查询暂时无法完成。",
                error_code="business_db_execution_failed",
                repairable=False,
            )
