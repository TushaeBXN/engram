"""Destructive MCP tools preview first, need confirm=true and a reason, and log every change.

An agent must not be able to delete a memory, undo a correction, drop a link
or end a knowledge-graph fact in one silent call. Each test goes through the
MCP JSON-RPC handler, the same path an agent uses.
"""

import json

import pytest

from engram import config
from engram.lineage import EVENTS_FILE, Lineage, events
from engram.mcp_server import INSTRUCTIONS, TOOLS, EngramMCPServer, _handle_message
from engram.relations import Relations

GATED = ("engram_delete_drawer", "engram_supersede", "engram_link", "engram_kg_invalidate")


@pytest.fixture
def server(engram_home):
    return EngramMCPServer()


@pytest.fixture
def legacy_server(engram_home):
    engram_home.mkdir(parents=True, exist_ok=True)
    config.CONFIG_PATH.write_text(json.dumps({"confirm_destructive": False}))
    return EngramMCPServer()


def call(server, tool, **args):
    msg = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": args}}
    resp = _handle_message(server, msg)
    if "error" in resp:
        raise RuntimeError(resp["error"]["message"])
    return json.loads(resp["result"]["content"][0]["text"])


def add(server, content, **kw):
    return call(server, "engram_add_memory", content=content, wing="proj", room="infra", **kw)["id"]


def delete(server, mid, **kw):
    return call(server, "engram_delete_drawer", wing="proj", room="infra", hall="facts", drawer_id=mid, **kw)


def logged(server, kind=None):
    return [e for e in events(server.palace.path) if kind is None or e["kind"] == kind]


# ---------------------------------------------------------------------------
# What the tools accept
# ---------------------------------------------------------------------------

def test_gated_tools_take_confirm_and_reason_and_the_instructions_say_so():
    schemas = {t["name"]: t["inputSchema"] for t in TOOLS}
    for name in GATED:
        props = schemas[name]["properties"]
        assert props["confirm"]["type"] == "boolean" and props["confirm"]["default"] is False
        assert "reason" in props
    assert "confirm=true" in INSTRUCTIONS and "preview" in INSTRUCTIONS
    assert "confirm_destructive" in config.DEFAULT_CONFIG and config.DEFAULT_CONFIG["confirm_destructive"] is True


# ---------------------------------------------------------------------------
# Deleting a memory
# ---------------------------------------------------------------------------

def test_delete_without_confirm_only_previews(server):
    old = add(server, "We use SQLite.")
    new = call(server, "engram_correct", memory_id=old, content="We use PostgreSQL.")["new"]["id"]
    out = delete(server, new)
    assert out["preview"] is True and out["changed"] is False
    assert out["would"]["memory"]["id"] == new
    assert [m["id"] for m in out["would"]["becomes_current_again"]] == [old]
    assert "confirm" in out["to_apply"]
    assert server.palace.find_drawer(new) is not None
    assert Lineage(server.palace.path).status(old)["status"] == "superseded"
    assert logged(server) == []


def test_confirm_without_a_reason_is_refused_and_changes_nothing(server):
    mid = add(server, "The staging host is stg-3.")
    with pytest.raises(RuntimeError, match="Invalid arguments.*reason"):
        delete(server, mid, confirm=True)
    with pytest.raises(RuntimeError, match="reason"):
        delete(server, mid, confirm=True, reason="   ")
    assert server.palace.find_drawer(mid) is not None and logged(server) == []


def test_confirmed_delete_is_logged_with_reason_but_not_the_text(server):
    secret = "My bank PIN hint is the dog's birthday."
    mid = add(server, secret)
    ev = add(server, "A conclusion resting on it.", based_on=[mid])
    out = delete(server, mid, confirm=True, reason="the user asked to forget it")
    assert out["deleted"] is True and server.palace.find_drawer(mid) is None
    [event] = logged(server, "forgotten")
    assert event["ids"][0] == mid and event["reason"] == "the user asked to forget it" and event["by"] == "mcp"
    assert (event["wing"], event["room"], event["hall"]) == ("proj", "infra", "facts")
    assert event["was_evidence_for"] == [ev]
    assert "PIN" not in (server.palace.path / EVENTS_FILE).read_text()


def test_missing_drawer_still_reports_not_deleted(server):
    assert delete(server, "nope") == {"deleted": False}


# ---------------------------------------------------------------------------
# Undoing a correction
# ---------------------------------------------------------------------------

def test_undo_supersede_previews_then_restores_with_a_logged_reason(server):
    a = add(server, "Deploys happen on Tuesdays.")
    b = call(server, "engram_correct", memory_id=a, content="Deploys happen on Thursdays.",
             reason="team decision")["new"]["id"]
    before = Lineage(server.palace.path).links()

    out = call(server, "engram_supersede", old_id=a, undo=True)
    assert out["preview"] is True and out["changed"] is False
    assert out["would"]["memory"]["id"] == a
    assert out["would"]["no_longer_replaced_by"]["id"] == b
    assert out["would"]["undone_link"]["reason"] == "team decision"
    assert Lineage(server.palace.path).links() == before and logged(server) == []

    with pytest.raises(RuntimeError, match="reason"):
        call(server, "engram_supersede", old_id=a, undo=True, confirm=True)
    out = call(server, "engram_supersede", old_id=a, undo=True, confirm=True, reason="reverted")
    assert out["restored"] is True
    [event] = logged(server, "restored")
    assert event["reason"] == "reverted" and event["ids"] == [a, b]


def test_superseding_itself_is_not_gated(server):
    a, b = add(server, "Cache is Redis."), add(server, "Cache is Memcached.")
    assert call(server, "engram_supersede", old_id=a, new_id=b)["created"] is True


# ---------------------------------------------------------------------------
# Removing links
# ---------------------------------------------------------------------------

def test_removing_an_evidence_link_previews_then_is_logged(server):
    ev = add(server, "The contract says 30 days notice.")
    concl = add(server, "We can leave the vendor in March.", source="inference", based_on=[ev])
    out = call(server, "engram_link", memory_id=concl, relation="based_on", target_id=ev, undo=True)
    assert out["preview"] is True and out["would"]["link"]["kind"] == "based_on"
    assert len(Relations(server.palace.path).evidence(concl)) == 1

    out = call(server, "engram_link", memory_id=concl, relation="based_on", target_id=ev, undo=True,
               confirm=True, reason="wrong contract")
    assert out["removed"] is True and Relations(server.palace.path).evidence(concl) == []
    [event] = logged(server, "unlinked")
    assert event["ids"] == [concl, ev] and event["relation"] == "based_on"
    assert event["reason"] == "wrong contract" and event["by"] == "mcp" and event["linked"]["at"]


def test_removing_a_dispute_previews_first(server):
    a, b = add(server, "The SLA is 99.9 percent."), add(server, "The SLA is 99.95 percent.")
    call(server, "engram_dispute", id_a=a, id_b=b, reason="two docs")
    out = call(server, "engram_link", memory_id=a, relation="contradicts", target_id=b, undo=True)
    assert out["preview"] is True and out["would"]["link"]["kind"] == "disputes"
    assert Lineage(server.palace.path).status(a)["status"] == "disputed"
    call(server, "engram_link", memory_id=a, relation="contradicts", target_id=b, undo=True,
         confirm=True, reason="different tiers")
    assert Lineage(server.palace.path).status(a)["status"] == "current"
    assert logged(server, "undisputed")[0]["reason"] == "different tiers"


def test_undoing_a_supersedes_link_previews_the_restore(server):
    a, b = add(server, "Cache is Redis."), add(server, "Cache is Memcached.")
    call(server, "engram_link", memory_id=b, relation="supersedes", target_id=a)
    out = call(server, "engram_link", memory_id=b, relation="supersedes", target_id=a, undo=True)
    assert out["preview"] is True and out["would"]["no_longer_replaced_by"]["id"] == b
    assert Lineage(server.palace.path).status(a)["status"] == "superseded"


def test_a_preview_of_a_link_that_does_not_exist_says_nothing_would_change(server):
    a, b = add(server, "One."), add(server, "Two.")
    out = call(server, "engram_link", memory_id=a, relation="based_on", target_id=b, undo=True)
    assert out["preview"] is True and out["would"]["link"] is None


def test_adding_a_link_is_not_gated(server):
    a, b = add(server, "One."), add(server, "Two.")
    assert call(server, "engram_link", memory_id=a, relation="based_on", target_id=b)["created"] is True


# ---------------------------------------------------------------------------
# Knowledge graph
# ---------------------------------------------------------------------------

def test_kg_invalidate_previews_then_logs_what_it_ended(server):
    call(server, "engram_kg_add", subject="Maya", predicate="owns", object="auth", valid_from="2026-01-01")
    out = call(server, "engram_kg_invalidate", subject="Maya", predicate="owns", object="auth")
    assert out["preview"] is True and out["changed"] is False
    [t] = out["would"]["triples"]
    assert (t["subject"], t["object"], t["valid_until"]) == ("Maya", "auth", None)
    assert [x["object"] for x in call(server, "engram_kg_query", entity="Maya")] == ["auth"]
    assert logged(server) == []

    out = call(server, "engram_kg_invalidate", subject="Maya", predicate="owns", object="auth",
               confirm=True, reason="Maya moved to billing", ended="2026-06-01")
    assert out["invalidated"] == 1 and call(server, "engram_kg_query", entity="Maya") == []
    [event] = logged(server, "kg_invalidated")
    assert event["reason"] == "Maya moved to billing" and event["by"] == "mcp"
    assert event["ended"] == "2026-06-01"
    assert event["triples"] == [{"id": t["id"], "subject": "Maya", "predicate": "owns", "object": "auth",
                                 "valid_until_before": None}]


def test_kg_invalidate_that_matches_nothing_logs_nothing(server):
    out = call(server, "engram_kg_invalidate", subject="X", predicate="y", object="z",
               confirm=True, reason="cleanup")
    assert out["invalidated"] == 0 and logged(server) == []


def test_cli_kg_invalidate_is_logged(engram_home):
    from typer.testing import CliRunner

    from engram.chateau import Chateau
    from engram.cli import app
    from engram.knowledge_graph import KnowledgeGraph
    KnowledgeGraph().add("Maya", "owns", "auth")
    res = CliRunner().invoke(app, ["kg", "invalidate", "Maya", "owns", "auth", "--reason", "reorg"])
    assert res.exit_code == 0, res.output
    [event] = [e for e in events(Chateau().path) if e["kind"] == "kg_invalidated"]
    assert event["reason"] == "reorg" and event["by"] == "cli"


# ---------------------------------------------------------------------------
# Backward compatibility: one-call mode, still logged
# ---------------------------------------------------------------------------

def test_legacy_mode_acts_in_one_call_and_still_logs(legacy_server):
    s = legacy_server
    mid = add(s, "Temporary note.")
    assert delete(s, mid)["deleted"] is True
    assert logged(s, "forgotten")[0]["ids"] == [mid]

    a = add(s, "Old fact.")
    call(s, "engram_correct", memory_id=a, content="New fact.")
    assert call(s, "engram_supersede", old_id=a, undo=True)["restored"] is True

    call(s, "engram_kg_add", subject="A", predicate="b", object="c")
    assert call(s, "engram_kg_invalidate", subject="A", predicate="b", object="c")["invalidated"] == 1
    assert logged(s, "kg_invalidated")


def test_legacy_mode_still_previews_when_asked(legacy_server):
    mid = add(legacy_server, "Keep me.")
    out = delete(legacy_server, mid, confirm=False)
    assert out["preview"] is True and legacy_server.palace.find_drawer(mid) is not None


# ---------------------------------------------------------------------------
# A source change keeps what it replaced
# ---------------------------------------------------------------------------

def test_source_change_logs_the_previous_reference(server):
    mid = add(server, "Rates rose in May.", source="secondary", source_ref="https://example.com/a")
    call(server, "engram_source", memory_id=mid, source="primary", source_ref="https://example.com/b")
    [event] = logged(server, "source_changed")
    assert event["from_ref"] == "https://example.com/a" and event["ref"] == "https://example.com/b"
