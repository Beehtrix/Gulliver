"""--relationship: every non-NULL value of a column exists in another table, read in the same gated scan."""

from __future__ import annotations

import asyncio
import json

import duckdb
import pytest

from gulliver import features
from gulliver.checks import CheckSpec, merge_specs, parse_spec
from gulliver.cli import main
from gulliver.config import load_settings
from gulliver.core import UsageError
from gulliver.mcp_server import build_server


@pytest.fixture
def rel_settings(tmp_path, state):
    db = tmp_path / "rel.duckdb"
    with duckdb.connect(str(db)) as con:
        con.execute("CREATE TABLE users AS SELECT * FROM (VALUES (1), (2), (3)) t(user_id)")
        con.execute("CREATE TABLE events AS SELECT * FROM (VALUES "
                    "(10, 1), (11, 2), (12, 9), (13, 9), (14, 7), (15, NULL)) t(event_id, user_id)")
        con.execute("CREATE SCHEMA crm")
        con.execute("CREATE TABLE crm.accounts AS SELECT * FROM (VALUES (1), (2), (7), (9)) t(user_id)")
    return load_settings(dsn=str(db))


def relationship(result, references="users.user_id"):
    return next(c for c in result["checks"] if c["check"] == "relationship" and c["references"] == references)


def test_parse_relationship_forms():
    spec = parse_spec(relationships=["user_id=users.user_id", " account = crm.accounts.id "])
    assert spec.relationships == [("user_id", ("users", "user_id")), ("account", ("crm", "accounts", "id"))]
    assert not spec.is_empty()
    assert parse_spec(relationships=["a=t.c", "a=t.c"]).relationships == [("a", ("t", "c"))]


@pytest.mark.parametrize("text", ["user_id", "user_id=users", "=users.user_id", "user_id=.user_id",
                                  "user_id=users.", "user_id=a.b.c.d", "user_id=users..user_id"])
def test_malformed_relationship_is_a_usage_error(text):
    with pytest.raises(UsageError, match=r"--relationship needs col=table.col \(or col=schema.table.col\)") as err:
        parse_spec(relationships=[text])
    assert "--relationship user_id=users.user_id" in err.value.next_step


def test_merge_keeps_both_sides_relationships():
    base = CheckSpec(relationships=[("user_id", ("users", "user_id"))])
    override = CheckSpec(relationships=[("user_id", ("users", "user_id")), ("org", ("orgs", "id"))])
    assert merge_specs(base, override).relationships == [("user_id", ("users", "user_id")), ("org", ("orgs", "id"))]


def test_passing_relationship(rel_settings):
    result = features.check(rel_settings, "events", where="user_id <= 2", relationships=["user_id=users.user_id"])
    assert result["status"] == "ok"
    assert relationship(result) == {"check": "relationship", "column": "user_id", "references": "users.user_id",
                                    "failing_rows": 0, "passed": True}


def test_orphans_fail_and_nulls_do_not_count(rel_settings):
    result = features.check(rel_settings, "events", relationships=["user_id=users.user_id"])
    assert result["status"] == "fail" and result["failed"] == 1
    # 9, 9 and 7 have no user; the NULL row is not an orphan.
    assert relationship(result)["failing_rows"] == 3
    assert "relationship on user_id" in result["next_step"]
    # One statement: the other table is read inside the gated scan, not in a second query.
    assert result["sql"].count("SELECT") == 2 and "NOT EXISTS" in result["sql"]


def test_where_narrows_only_the_checked_table(rel_settings):
    result = features.check(rel_settings, "events", where="event_id >= 14", relationships=["user_id=users.user_id"])
    assert relationship(result)["failing_rows"] == 1


def test_schema_qualified_reference_and_query_target(rel_settings):
    result = features.check(rel_settings, "SELECT * FROM events", relationships=["user_id=crm.accounts.user_id"])
    assert result["status"] == "ok"
    assert relationship(result, "crm.accounts.user_id")["failing_rows"] == 0


def test_same_column_name_in_both_tables_is_not_captured(rel_settings):
    # users also has user_id: the outer column must stay the checked table's, or every row would match itself.
    result = features.check(rel_settings, "users", relationships=["user_id=events.user_id"])
    assert relationship(result, "events.user_id")["failing_rows"] == 1  # user 3 has no event


def test_self_reference(rel_settings):
    with duckdb.connect(rel_settings.connection(None).params["path"]) as con:
        con.execute("CREATE TABLE staff AS SELECT * FROM (VALUES (1, NULL), (2, 1), (3, 8)) t(id, manager_id)")
    result = features.check(rel_settings, "staff", relationships=["manager_id=staff.id"])
    assert relationship(result, "staff.id")["failing_rows"] == 1


def test_samples_list_the_orphans(rel_settings):
    result = features.check(rel_settings, "events", relationships=["user_id=users.user_id"], samples=5)
    assert relationship(result)["samples"] == [{"values": {"user_id": 9}, "rows": 2},
                                               {"values": {"user_id": 7}, "rows": 1}]


def test_a_blocked_referenced_table_stays_blocked(rel_settings, tmp_path_factory):
    outside = tmp_path_factory.mktemp("outside") / "users"
    result = features.check(rel_settings, "events", relationships=[f"user_id={outside.as_posix()}.user_id"])
    assert result["status"] == "block"
    assert "checks" not in result


def test_cli_relationship_exit_code_and_errors(rel_settings, capsys):
    db = rel_settings.connection(None).params["path"]
    assert main(["--dsn", db, "--json", "check", "events", "--relationship", "user_id=users.user_id"]) == 4
    assert relationship(json.loads(capsys.readouterr().out))["failing_rows"] == 3
    assert main(["--dsn", db, "--json", "check", "events", "--where", "user_id <= 2",
                 "--relationship", "user_id=users.user_id"]) == 0
    capsys.readouterr()
    main(["--dsn", db, "--json", "check", "events", "--relationship", "user_id=users"])
    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "error" and "--relationship needs col=table.col" in out["error"]


def test_mcp_relationship_and_blocked_table(rel_settings, monkeypatch, tmp_path_factory):
    monkeypatch.setenv("GULLIVER_DSN", rel_settings.connection(None).params["path"])
    server = build_server()

    def call(args):
        content = asyncio.run(server.call_tool("gulliver_check", args))
        return json.loads(content[0].text) if isinstance(content, list) else content.structured_content

    result = call({"target": "events", "relationships": ["user_id=users.user_id"]})
    assert result["status"] == "fail" and relationship(result)["failing_rows"] == 3
    outside = tmp_path_factory.mktemp("outside") / "users"
    blocked = call({"target": "events", "relationships": [f"user_id={outside.as_posix()}.user_id"]})
    assert blocked["status"] == "block"
