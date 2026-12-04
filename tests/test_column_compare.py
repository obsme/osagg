"""(0.2.18) Comparisons between two columns: pushed down as a script query (dates, numbers, keywords), in WHERE and in
CASE WHEN inside SUM/COUNT/AVG/MIN/MAX; a single-quoted column name compared with a date or number column is that
column (as Superset users often write it)."""
from __future__ import annotations

import json
from zoneinfo import ZoneInfo

import pytest
import sqlglot

from osagg import duck
from osagg.metadata import ID_FIELD, TableMeta, fields_from_mapping
from osagg.planner import Planner, Settings

INDEX = "jobs"
MAPPING = {"properties": {
    "@timestamp_date": {"type": "date"},
    "REPORT_DATE_TIME_date": {"type": "date"},
    "END_DATE_date": {"type": "date", "format": "yyyyMMdd"},
    "A_d": {"type": "double"},
    "B_d": {"type": "long"},
    "APPLICATION": {"type": "keyword"},
    "OWNER_APPLICATION": {"type": "keyword"},
}}


@pytest.fixture(scope="module")
def planner():
    fields = fields_from_mapping({INDEX: {"mappings": MAPPING}})
    fields["_id"] = ID_FIELD
    m = TableMeta(INDEX, [INDEX], fields)
    con = duck.locked_session("Europe/Paris")
    return Planner(lambda n: m if n == INDEX else None, Settings(tz=ZoneInfo("Europe/Paris")),
                   lambda node: con.execute("SELECT " + node.sql(dialect="duckdb")).fetchone()[0])


def scan(planner, sql):
    return planner.plan(sqlglot.parse_one(sql, read="duckdb")).scans[0]


def scripts(obj) -> list[dict]:
    """Every script query in a DSL tree, with its params."""
    out = []
    if isinstance(obj, dict):
        if "script" in obj and isinstance(obj["script"], dict) and "script" in obj["script"]:
            out.append(obj["script"]["script"]["params"])
        for v in obj.values():
            out += scripts(v)
    elif isinstance(obj, list):
        for v in obj:
            out += scripts(v)
    return out


def test_the_reported_query(planner):
    sql = (f'SELECT "APPLICATION", SUM(CASE WHEN "@timestamp_date" > "REPORT_DATE_TIME_date" THEN 1 ELSE 0 END) AS late '
           f'FROM "{INDEX}" WHERE "@timestamp_date" >= TIMESTAMP \'2026-12-05 00:00:00\' '
           f'AND "@timestamp_date" < TIMESTAMP \'2026-12-05 23:00:00\' GROUP BY "APPLICATION"')
    s = scan(planner, sql)
    found = scripts(s.describe())
    assert {"a": "@timestamp_date", "b": "REPORT_DATE_TIME_date", "op": "gt"} in found


def test_single_quoted_column_name_is_the_column(planner):
    sql = f'SELECT SUM(CASE WHEN \'@timestamp_date\' > REPORT_DATE_TIME_date THEN 1 ELSE 0 END) FROM "{INDEX}"'
    assert {"a": "@timestamp_date", "b": "REPORT_DATE_TIME_date", "op": "gt"} in scripts(scan(planner, sql).describe())


@pytest.mark.parametrize("op,name", [(">", "gt"), (">=", "gte"), ("<", "lt"), ("<=", "lte"), ("=", "eq"),
                                     ("<>", "neq"), ("!=", "neq")])
def test_every_comparison_in_where(planner, op, name):
    s = scan(planner, f'SELECT COUNT(*) FROM "{INDEX}" WHERE "A_d" {op} "B_d"')
    assert {"a": "A_d", "b": "B_d", "op": name} in scripts(s.describe())


def test_column_on_the_right_of_a_flipped_comparison_keeps_its_meaning(planner):
    s = scan(planner, f'SELECT COUNT(*) FROM "{INDEX}" WHERE "REPORT_DATE_TIME_date" < "@timestamp_date"')
    assert {"a": "REPORT_DATE_TIME_date", "b": "@timestamp_date", "op": "lt"} in scripts(s.describe())


def test_not_keeps_sql_null_logic(planner):
    s = scan(planner, f'SELECT COUNT(*) FROM "{INDEX}" WHERE NOT ("A_d" > "B_d")')
    d = json.dumps(s.describe())
    assert '"op": "lte"' in d and '"exists"' in d          # NOT (a > b) = a <= b where both are present


@pytest.mark.parametrize("agg", ["COUNT", "AVG", "MIN", "MAX"])
def test_case_in_other_aggregates(planner, agg):
    then = "1" if agg == "COUNT" else '"A_d"'
    s = scan(planner, f'SELECT {agg}(CASE WHEN "END_DATE_date" >= "@timestamp_date" THEN {then} END) FROM "{INDEX}"')
    assert {"a": "END_DATE_date", "b": "@timestamp_date", "op": "gte"} in scripts(s.describe())


def test_keyword_columns_compared(planner):
    s = scan(planner, f'SELECT COUNT(*) FROM "{INDEX}" WHERE "APPLICATION" = "OWNER_APPLICATION"')
    assert {"a": "APPLICATION", "b": "OWNER_APPLICATION", "op": "eq"} in scripts(s.describe())


def test_mixed_with_other_conditions(planner):
    s = scan(planner, f'SELECT SUM(CASE WHEN "@timestamp_date" > "REPORT_DATE_TIME_date" AND "APPLICATION" = \'X\' '
                      f'THEN 1 ELSE 0 END) FROM "{INDEX}"')
    d = json.dumps(s.describe())
    assert '"op": "gt"' in d and '"APPLICATION": "X"' in d


def test_a_real_string_stays_a_string(planner):
    s = scan(planner, f'SELECT COUNT(*) FROM "{INDEX}" WHERE "APPLICATION" = \'OWNER_APPLICATION\'')
    d = json.dumps(s.describe())
    assert '"APPLICATION": "OWNER_APPLICATION"' in d and not scripts(s.describe())
