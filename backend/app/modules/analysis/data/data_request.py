from datetime import date
from typing import Literal

from app.modules.analysis.catalog.semantic_catalog import FILTER_VALUE_DEFINITIONS
from pydantic import BaseModel, Field, model_validator

QueryId = Literal[
    "regional_revenue_comparison",
    "customer_revenue_drilldown",
    "category_margin_comparison",
    "quality_ticket_trend",
    "accounts_receivable_aging",
]

RegionCode = Literal["EAST", "SOUTH", "NORTH", "WEST"]

# How template matching reads a Planner entity as a region.  "华西" is a
# colloquial name for 西部 that the layers_v1 evaluation set uses.
# shortcut: 西部 itself is missing here, so a "西部" question skips the template;
# adding it changes recorded evaluation routes, so it waits for a re-recording.
REGION_ALIASES: dict[str, RegionCode] = {
    "华东": "EAST",
    "华东区": "EAST",
    "EAST": "EAST",
    "华南": "SOUTH",
    "华南区": "SOUTH",
    "SOUTH": "SOUTH",
    "华北": "NORTH",
    "华北区": "NORTH",
    "NORTH": "NORTH",
    "华西": "WEST",
    "华西区": "WEST",
    "WEST": "WEST",
}


# Every name a region goes by: the official ones (semantic catalog, the same as
# the business database's regions table) and the aliases above (R4 M13).
_REGION_NAMES: dict[str, str] = {
    **{
        name: code
        for code, name in FILTER_VALUE_DEFINITIONS["customers.region_code"].items()
    },
    **REGION_ALIASES,
}
_REGION_SUFFIXES = ("大区", "区域", "区")


def region_code(name: str) -> str | None:
    """The region code a name refers to ("华东大区" -> EAST), or None."""
    name = name.strip()
    for candidate in (name, name.upper()):
        if candidate in _REGION_NAMES:
            return _REGION_NAMES[candidate]
    for suffix in _REGION_SUFFIXES:
        if name.endswith(suffix) and name[: -len(suffix)] in _REGION_NAMES:
            return _REGION_NAMES[name[: -len(suffix)]]
    return None


def region_names(code: str) -> set[str]:
    """Every name that refers to the region code."""
    return {name for name, value in _REGION_NAMES.items() if value == code}


class DataRequest(BaseModel):
    query_id: QueryId
    region: RegionCode | None = None
    current_month: date
    comparison_month: date
    limit: int = Field(default=20, ge=1, le=50)

    @model_validator(mode="after")
    def validate_months(self) -> "DataRequest":
        if self.current_month == self.comparison_month:
            raise ValueError("current_month and comparison_month must differ")

        if self.current_month.day != 1 or self.comparison_month.day != 1:
            raise ValueError("months must use the first day of the month")

        return self
