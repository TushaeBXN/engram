"""Write-time contradiction review (``possible_conflicts``).

When a memory is saved, Engram looks for existing current memories that make
a competing claim about the same subject and hands them back with a suggested
action. Similarity only picks the candidates; a candidate is reported only if
its wording has the shape of a competing claim. Nothing is ever linked: the
agent or the user decides.
"""

import json

import pytest
from typer.testing import CliRunner

from engram.contradiction import compare
from engram.lineage import Lineage, short_id
from engram.mcp_server import EngramMCPServer, _handle_message
from engram.relations import Relations


def call(server, tool, **args):
    msg = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": args}}
    resp = _handle_message(server, msg)
    if "error" in resp:
        raise RuntimeError(resp["error"]["message"])
    return json.loads(resp["result"]["content"][0]["text"])


@pytest.fixture
def server(engram_home):
    return EngramMCPServer()


def add(server, content, **kw):
    return call(server, "engram_add_memory", content=content, wing=kw.pop("wing", "shop"),
                room=kw.pop("room", "infra"), **kw)


def conflict_ids(result):
    return [c["id"] for c in result["possible_conflicts"]]


# ---------------------------------------------------------------------------
# A competing claim is surfaced
# ---------------------------------------------------------------------------

def test_same_subject_different_value_is_surfaced_as_a_dispute(server):
    old = add(server, "The checkout service stores sessions in Redis.")
    new = add(server, "The checkout service stores sessions in Memcached.")
    [c] = new["possible_conflicts"]
    assert c["id"] == old["id"]
    assert c["kind"] == "different_value"
    assert c["values"] == {"existing": "Redis", "new": "Memcached"}
    # Nothing says which is newer, so both stand until someone decides.
    assert c["suggested_action"] == "dispute"
    assert set(c["actions"]) == {"correct", "dispute", "unrelated"}
    assert old["id"] in c["actions"]["dispute"] and new["id"] in c["actions"]["dispute"]


def test_a_stated_change_suggests_correct(server):
    old = add(server, "Decision: the app stores everything in SQLite because it is simple and local.")
    new = add(server, "Decision: we migrated the app from SQLite to PostgreSQL because we need concurrent writers.")
    [c] = new["possible_conflicts"]
    assert c["id"] == old["id"] and c["suggested_action"] == "correct"
    assert c["values"] == {"existing": "SQLite", "new": "PostgreSQL"}
    assert "engram_supersede" in c["actions"]["correct"] and old["id"] in c["actions"]["correct"]


def test_change_marker_on_a_value_suggests_correct(server):
    old = add(server, "Team lunch is on Tuesday.")
    new = add(server, "Team lunch moved to Wednesday.")
    [c] = new["possible_conflicts"]
    assert c["id"] == old["id"] and c["kind"] == "different_value"
    assert c["suggested_action"] == "correct"


def test_opposite_polarity_is_surfaced(server):
    old = add(server, "The billing service uses Stripe webhooks.")
    plain = add(server, "The billing service does not use Stripe webhooks.")
    [c] = plain["possible_conflicts"]
    assert c["id"] == old["id"] and c["kind"] == "opposite_polarity"
    assert c["suggested_action"] == "dispute"

    changed = add(server, "The billing service no longer uses Stripe webhooks.", wing="other")
    assert changed["possible_conflicts"] == []  # other wing: not reviewed
    later = add(server, "The billing service no longer uses Stripe webhooks.", wing="shop")
    hit = {c["id"]: c for c in later["possible_conflicts"]}[old["id"]]
    assert hit["kind"] == "opposite_polarity" and hit["suggested_action"] == "correct"


def test_newer_date_for_the_same_fact_suggests_correct(server):
    old = add(server, "As of March 2026 the platform team has 5 engineers.")
    new = add(server, "As of June 2026 the platform team has 8 engineers.")
    [c] = new["possible_conflicts"]
    assert c["id"] == old["id"] and c["kind"] == "newer_date"
    assert c["suggested_action"] == "correct"


def test_older_date_is_history_not_a_correction(server):
    add(server, "As of June 2026 the platform team has 8 engineers.")
    older = add(server, "As of March 2026 the platform team has 5 engineers.")
    [c] = older["possible_conflicts"]
    assert c["kind"] == "newer_date" and c["suggested_action"] == "unrelated"


# ---------------------------------------------------------------------------
# Similar but compatible memories are not
# ---------------------------------------------------------------------------

def test_similar_but_compatible_memory_is_not_a_conflict(server):
    old = add(server, "The checkout service stores sessions in Redis.")
    new = add(server, "The checkout service stores sessions in Redis with a 30 minute expiry.")
    # Similar enough to be offered as a possible update...
    assert old["id"] in [p["id"] for p in new["possible_updates"]]
    # ...but adding detail is not a competing claim.
    assert new["possible_conflicts"] == []


@pytest.mark.parametrize("existing, new", [
    ("The app uses PostgreSQL for storage.", "The app uses Redis for caching."),
    ("The backup job runs on Friday.", "The deploy job runs on Friday."),           # different subject
    ("We do not use Redis in tests.", "We use Redis in production."),                # different scope
    ("The app does not use MySQL.", "The app does not use MongoDB."),                # two denials
    ("Alice's laptop runs macOS.", "Bob's laptop runs Linux."),
    ("The checkout service stores sessions in Redis.", "The checkout service stores sessions in Redis."),
])
def test_compatible_pairs_are_not_competing_claims(existing, new):
    assert compare(new, existing) is None


def test_similarity_alone_never_establishes_a_conflict(server):
    a = add(server, "PostgreSQL backups run nightly at 2am for the checkout service.")
    b = add(server, "The checkout service stores orders in PostgreSQL.")
    assert a["id"] not in conflict_ids(b)


# ---------------------------------------------------------------------------
# Nothing is linked automatically
# ---------------------------------------------------------------------------

def test_nothing_is_ever_linked_automatically(server):
    old = add(server, "The checkout service stores sessions in Redis.")
    add(server, "The checkout service stores sessions in Memcached.")
    add(server, "The checkout service no longer stores sessions in Redis.")
    assert Lineage(server.palace.path).links() == []
    assert Relations(server.palace.path).links() == []
    trust = call(server, "engram_get_drawer", drawer_id=old["id"])["trust"]
    assert trust["status"] == "current" and trust["usable_as_current_fact"] is True


def test_acting_on_a_suggestion_is_the_agents_call(server):
    old = add(server, "The checkout service stores sessions in Redis.")
    new = add(server, "The checkout service stores sessions in Memcached.")
    call(server, "engram_dispute", id_a=old["id"], id_b=new["id"], reason="unclear which is right")
    assert Lineage(server.palace.path).status(old["id"])["status"] == "disputed"


def test_superseded_memories_are_not_reviewed(server):
    old = add(server, "The checkout service stores sessions in Redis.")
    fix = call(server, "engram_correct", memory_id=old["id"],
               content="The checkout service stores sessions in Memcached.")
    again = add(server, "The checkout service stores sessions in DynamoDB.")
    ids = conflict_ids(again)
    assert old["id"] not in ids and fix["new"]["id"] in ids


def test_add_with_supersedes_still_reviews_other_memories(server):
    a = add(server, "The checkout service stores sessions in Redis.")
    b = add(server, "The checkout service stores sessions in DynamoDB.", room="legacy")
    add(server, "Sessions for the checkout service expire after 30 minutes.")
    c = add(server, "The checkout service stores sessions in Memcached.", supersedes=a["id"])
    # The memory it replaces is not a conflict; another competing one still is.
    assert conflict_ids(c) == [b["id"]]
    assert "possible_updates" not in c


# ---------------------------------------------------------------------------
# CLI: engram add
# ---------------------------------------------------------------------------

def test_cli_add_reports_possible_conflicts(engram_home):
    from engram.cli import app

    runner = CliRunner()
    first = runner.invoke(app, ["add", "The checkout service stores sessions in Redis.",
                                "--wing", "shop", "--json"])
    assert first.exit_code == 0, first.output
    old = json.loads(first.output)
    assert old["possible_conflicts"] == []

    res = runner.invoke(app, ["add", "The checkout service stores sessions in Memcached.", "--wing", "shop"])
    assert res.exit_code == 0, res.output
    assert "possible conflict" in res.output.lower()
    assert short_id(old["id"]) in res.output and "dispute" in res.output

    from engram.chateau import Chateau
    assert Lineage(Chateau().path).links() == []
