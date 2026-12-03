"""Trust enforcement: no memory reaches an agent without its truth status.

Each test is one adversarial probe from the 1.11.0 review: a path by which an
agent could receive outdated, disputed or unsupported memory with no warning,
or by which the history that says so could be lost. Every call goes through
the MCP JSON-RPC handler, the same code an agent uses.
"""

import json

import pytest

from engram.knowledge_graph import Triple
from engram.mcp_server import EngramMCPServer, _handle_message
from engram.typed_memory import MemoryType, TypedMemory, TypedMemoryStore


@pytest.fixture
def server(engram_home):
    return EngramMCPServer()


def call(server, tool, **args):
    msg = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": args}}
    resp = _handle_message(server, msg)
    if "error" in resp:
        raise RuntimeError(resp["error"]["message"])
    text = resp["result"]["content"][0]["text"]
    try:
        return json.loads(text)
    except ValueError:
        return text


def add(server, content, room="infra", **kw):
    return call(server, "engram_add_memory", content=content, wing="proj", room=room, **kw)["id"]


def correct(server, mid, content, **kw):
    return call(server, "engram_correct", memory_id=mid, content=content, **kw)["new"]["id"]


def status(server, mid):
    return call(server, "engram_history", memory_id=mid)["status"]


def note_line(note, mid):
    return next(line for line in note.splitlines() if mid[:13] in line)


# ---------------------------------------------------------------------------
# Status travels with every read
# ---------------------------------------------------------------------------

def test_recall_labels_disputed_memories(server):
    a = add(server, "The production database for billing is Postgres 14 on the primary cluster")
    b = add(server, "The production database for billing is MySQL 8 on the primary cluster")
    call(server, "engram_dispute", id_a=a, id_b=b, reason="two engineers said different things")
    note = call(server, "engram_recall", message="which production database does billing use on the primary cluster")
    assert "DISPUTED" in note_line(note, a) and b[:8] in note_line(note, a)
    assert "DISPUTED" in note_line(note, b) and a[:8] in note_line(note, b)


def test_recall_labels_unsupported_inferences(server):
    i = add(server, "Churn in Q3 was caused by the pricing change in July", source="inference")
    note = call(server, "engram_recall", message="what caused churn in Q3 after the pricing change")
    assert "INFERENCE" in note_line(note, i)


def test_recall_does_not_warn_about_memories_with_no_recorded_source(server):
    m = add(server, "The staging cluster runs Kubernetes 1.29 on three nodes")
    note = call(server, "engram_recall", message="which Kubernetes version does the staging cluster run")
    line = note_line(note, m)
    assert not any(word in line for word in ("DISPUTED", "INFERENCE", "OUTDATED", "REVIEW"))


def test_get_drawer_says_a_memory_is_outdated(server):
    a = add(server, "The on-call rota is managed in PagerDuty")
    b = correct(server, a, "The on-call rota is managed in Opsgenie")
    d = call(server, "engram_get_drawer", drawer_id=a)
    assert d["trust"]["status"] == "superseded"
    assert d["trust"]["usable_as_current_fact"] is False
    assert d["trust"]["current_id"] == b
    assert d["trust"]["warnings"]


def test_every_search_result_carries_trust(server):
    a = add(server, "Backups run nightly at 02:00 UTC")
    correct(server, a, "Backups run nightly at 04:00 UTC")
    results = call(server, "engram_search", query="when do nightly backups run")
    assert results and all("trust" in r for r in results)
    old = next(r for r in results if r["id"] == a)
    assert old["trust"]["usable_as_current_fact"] is False


def test_replay_labels_outdated_memories(server):
    a = add(server, "Releases are cut from the develop branch", room="release")
    correct(server, a, "Releases are cut from the main branch")
    story = call(server, "engram_replay", room="release", wing="proj")
    develop = next(line for line in story.splitlines() if "develop" in line)
    i = story.splitlines().index(develop)
    assert "OUTDATED" in "\n".join(story.splitlines()[i - 1:i + 1])
    items = call(server, "engram_replay", room="release", wing="proj", format="json")
    assert next(x for x in items if x["id"] == a)["trust"]["status"] == "superseded"


# ---------------------------------------------------------------------------
# Derived context follows corrections
# ---------------------------------------------------------------------------

def test_wake_up_reflects_a_correction_without_a_manual_rebuild(server):
    a = add(server, "Production region is us-east-1", room="general")
    assert "us-east-1" in call(server, "engram_wake_up", rebuild_l1=True)
    correct(server, a, "Production region is eu-west-2")
    after = call(server, "engram_wake_up")
    assert "us-east-1" not in after and "eu-west-2" in after


def test_wake_up_leaves_out_disputed_facts(server):
    a = add(server, "The deploy freeze starts on December 18", room="general")
    b = add(server, "The deploy freeze starts on December 20", room="general")
    call(server, "engram_dispute", id_a=a, id_b=b)
    l1 = call(server, "engram_wake_up", rebuild_l1=True)
    assert "december 18" not in l1.lower() and "december 20" not in l1.lower()


def test_room_context_drops_a_corrected_fact_even_from_closets_built_before(server):
    a = add(server, "Secrets live in HashiCorp Vault", room="security")
    call(server, "engram_audit", fix=True)
    assert "vault" in call(server, "engram_load_room", wing="proj", room="security").lower()
    correct(server, a, "Secrets live in AWS Secrets Manager")
    room = call(server, "engram_load_room", wing="proj", room="security").lower()
    assert "vault" not in room and "secrets manager" in room


def test_room_context_labels_disputed_facts(server):
    a = add(server, "Log retention is 30 days", room="logging")
    b = add(server, "Log retention is 90 days", room="logging")
    call(server, "engram_dispute", id_a=a, id_b=b)
    call(server, "engram_audit", fix=True)
    room = call(server, "engram_load_room", wing="proj", room="logging")
    assert "disputed" in room.lower()


# ---------------------------------------------------------------------------
# History is never lost
# ---------------------------------------------------------------------------

def test_deleting_a_middle_correction_keeps_the_original_outdated(server):
    a = add(server, "Auth uses Passport.js sessions")
    b = correct(server, a, "Auth uses Lucia sessions")
    c = correct(server, b, "Auth uses Better-Auth sessions")
    call(server, "engram_delete_drawer", wing="proj", room="infra", hall="facts", drawer_id=b,
         confirm=True, reason="duplicate")
    assert call(server, "engram_get_drawer", drawer_id=b) is None
    hist = call(server, "engram_history", memory_id=a)
    assert hist["status"] == "superseded" and hist["current_id"] == c
    assert status(server, c) == "current"


def test_undoing_a_correction_is_recorded_and_flags_the_conflict(server):
    a = add(server, "Deploys happen on Tuesdays")
    b = correct(server, a, "Deploys happen on Thursdays", reason="team decision")
    call(server, "engram_supersede", old_id=a, undo=True, confirm=True, reason="the team reversed it")
    hist = call(server, "engram_history", memory_id=a)
    assert hist["status"] == "disputed" and b in hist["disputed_with"]
    assert any(e["kind"] == "restored" and e.get("reason") == "the team reversed it" for e in hist["events"])
    assert call(server, "engram_check")["unresolved_conflicts"]


def test_removing_a_dispute_is_recorded(server):
    a = add(server, "The SLA is 99.9 percent")
    b = add(server, "The SLA is 99.95 percent")
    call(server, "engram_dispute", id_a=a, id_b=b)
    call(server, "engram_link", memory_id=a, relation="contradicts", target_id=b, undo=True,
         confirm=True, reason="both are right: different tiers")
    events = call(server, "engram_history", memory_id=a)["events"]
    assert any(e["kind"] == "undisputed" and e.get("reason") == "both are right: different tiers" for e in events)


def test_changing_a_source_is_recorded_and_shown_by_why(server):
    i = add(server, "Our biggest customer will renew", source="inference")
    call(server, "engram_source", memory_id=i, source="primary")
    why = call(server, "engram_why", memory_id=i)
    change = why["source_changes"][-1]
    assert (change["from"], change["to"]) == ("inference", "primary")
    assert any("source" in c and "inference" in c for c in why["concerns"])


# ---------------------------------------------------------------------------
# Trust propagates through evidence and disputes
# ---------------------------------------------------------------------------

def test_a_conclusion_resting_only_on_a_guess_is_an_inference(server):
    guess = add(server, "Vendor Acme is probably insolvent", source="inference")
    concl = add(server, "We should stop ordering from Acme", based_on=[guess])
    why = call(server, "engram_why", memory_id=concl)
    assert why["claim"] == "inference" and why["concerns"]
    assert concl in [x["id"] for x in call(server, "engram_check")["unsupported_inferences"]]


def test_a_conclusion_with_real_evidence_stays_supported(server):
    report = add(server, "Acme filed for Chapter 11 on 2026-11-30", source="primary")
    concl = add(server, "We should stop ordering from Acme", based_on=[report])
    assert call(server, "engram_why", memory_id=concl)["claim"] == "supported"


def test_check_flags_a_decision_two_links_above_corrected_evidence(server):
    e = add(server, "Benchmark run 41: latency p99 is 120ms", source="tool")
    b = add(server, "The service meets its 150ms latency SLO", based_on=[e])
    a = add(server, "We can launch to the EU region next week", based_on=[b])
    correct(server, e, "Benchmark run 41 was misconfigured: latency p99 is 310ms")
    stale = [x["memory"]["id"] for x in call(server, "engram_check")["stale_support"]]
    assert a in stale and b in stale


def test_correcting_one_side_of_a_dispute_keeps_the_dispute_open(server):
    a = add(server, "The contract renewal date is March 1")
    b = add(server, "The contract renewal date is April 15")
    call(server, "engram_dispute", id_a=a, id_b=b)
    a2 = correct(server, a, "The contract renewal date is March 3")
    assert status(server, a2) == "disputed"
    assert len(call(server, "engram_check")["unresolved_conflicts"]) == 1


def test_resolving_a_dispute_by_replacing_the_loser_clears_it(server):
    a = add(server, "The contract renewal date is March 1")
    b = add(server, "The contract renewal date is April 15")
    call(server, "engram_dispute", id_a=a, id_b=b)
    call(server, "engram_supersede", old_id=a, new_id=b, reason="checked the signed contract")
    assert status(server, b) == "current"
    assert call(server, "engram_check")["unresolved_conflicts"] == []


# ---------------------------------------------------------------------------
# Side stores: knowledge graph and typed memories
# ---------------------------------------------------------------------------

def test_check_reports_knowledge_graph_conflicts(server):
    call(server, "engram_kg_add", subject="team", predicate="uses_auth", object="Passport", valid_from="2025-01-01")
    call(server, "engram_kg_add", subject="team", predicate="uses_auth", object="Lucia", valid_from="2026-06-01")
    chk = call(server, "engram_check")
    assert chk["kg_conflicts"] and chk["ok"] is False


def test_knowledge_graph_query_flags_values_that_conflict(server):
    call(server, "engram_kg_add", subject="team", predicate="uses_auth", object="Passport", valid_from="2025-01-01")
    call(server, "engram_kg_add", subject="team", predicate="uses_auth", object="Lucia", valid_from="2026-06-01")
    call(server, "engram_kg_add", subject="team", predicate="based_in", object="Lisbon", valid_from="2024-01-01")
    by_object = {t["object"]: t for t in call(server, "engram_kg_query", entity="team")}
    assert by_object["Passport"]["conflicts_with"] == ["Lucia"] and by_object["Lucia"]["conflicts_with"] == ["Passport"]
    assert "conflicts_with" not in by_object["Lisbon"]


def test_check_flags_an_inference_relabelled_without_a_reference(server):
    i = add(server, "Our biggest customer will renew", source="inference")
    call(server, "engram_source", memory_id=i, source="primary")
    flagged = call(server, "engram_check")["unreferenced_source_changes"]
    assert [x["id"] for x in flagged] == [i]
    call(server, "engram_source", memory_id=i, source="primary", source_ref="Renewal order #4417, signed 2026-11-28")
    chk = call(server, "engram_check")
    assert chk["unreferenced_source_changes"] == [] and chk["ok"]


def test_knowledge_graph_rejects_dates_it_cannot_read(server):
    with pytest.raises(RuntimeError, match="date"):
        call(server, "engram_kg_add", subject="alice", predicate="role", object="lead", valid_from="March 2025")


def test_knowledge_graph_compares_times_as_instants():
    bob = Triple("bob", "role", "lead", "2026-01-01T00:00:00+00:00", "2026-12-02T20:00:00-08:00")
    assert bob.is_active("2026-12-03T01:00:00+00:00")       # 3 hours before the end, in UTC
    assert not bob.is_active("2026-12-03T05:00:00+00:00")
    assert Triple("x", "p", "y", "2026-03-01").is_active("2026-03-01T09:00:00+00:00")


def test_typed_memory_validation_reads_words_not_substrings():
    assert not TypedMemory("It is unlikely that the client will renew", MemoryType.PREFERENCE).validate()[0]
    assert not TypedMemory("We have not decided which database to use", MemoryType.DECISION).validate()[0]
    assert TypedMemory("I prefer tabs over spaces", MemoryType.PREFERENCE).validate()[0]
    assert TypedMemory("We decided on Postgres because of JSONB", MemoryType.DECISION).validate()[0]


def test_typed_memory_source_reaches_why(server):
    did = TypedMemoryStore(server.palace, server.backend).add(
        TypedMemory("The vendor is insolvent", MemoryType.FACT, source="ai"), wing="proj")
    why = call(server, "engram_why", memory_id=did)
    assert why["source"] == "inference" and why["claim"] == "inference"


def test_cli_history_shows_logged_changes(engram_home):
    from typer.testing import CliRunner

    from engram.chateau import Chateau, Drawer
    from engram.cli import app

    runner = CliRunner()
    old = Drawer(content="The app stores everything in SQLite.", wing="app", room="db", hall="facts")
    Chateau().save_drawer(old)
    assert runner.invoke(app, ["correct", old.id[:8], "The app moved to PostgreSQL."]).exit_code == 0
    res = runner.invoke(app, ["supersede", old.id[:8], "--undo", "--reason", "migration rolled back"])
    assert res.exit_code == 0, res.output
    res = runner.invoke(app, ["history", old.id[:8]])
    assert res.exit_code == 0, res.output
    assert "Changes" in res.output and "correction undone" in res.output
    assert "migration rolled back" in res.output


def test_deleted_evidence_flagged_on_conclusion(server):
    """A conclusion that rested on a memory gets NEEDS REVIEW when that evidence is deleted."""
    evidence_id = call(server, "engram_add_memory",
                       content="SQLite has no native full-text search.", wing="db", room="facts")["id"]
    conclusion_id = call(server, "engram_add_memory",
                         content="We use a keyword fallback because SQLite lacks FTS.",
                         wing="db", room="decisions",
                         based_on=[evidence_id])["id"]

    # Looks fine before deletion
    t = call(server, "engram_get_drawer", drawer_id=conclusion_id)["trust"]
    assert t["usable_as_current_fact"] is True

    # Delete the evidence (need wing/room/hall for the low-level delete tool)
    ev_drawer = call(server, "engram_get_drawer", drawer_id=evidence_id)
    call(server, "engram_delete_drawer",
         wing=ev_drawer["wing"], room=ev_drawer["room"],
         hall=ev_drawer["hall"], drawer_id=evidence_id,
         confirm=True, reason="testing evidence deletion")

    # Conclusion must now be flagged
    t = call(server, "engram_get_drawer", drawer_id=conclusion_id)["trust"]
    assert t["usable_as_current_fact"] is False, "conclusion should be NEEDS REVIEW after evidence deleted"
    assert any("deleted" in w for w in t["warnings"]), f"expected 'deleted' warning, got: {t['warnings']}"


# ---------------------------------------------------------------------------
# Adversarial orphan-evidence cases (reviewer's post-PR #62 recommendations)
# ---------------------------------------------------------------------------

def test_multi_level_orphan_propagation(server):
    """A → B → C. Delete C. Both B and A must require review (not just the direct dependent)."""
    from engram.trust import TrustResolver
    c_id = add(server, "SQLite supports up to 2 GB of data per row.")
    b_id = add(server, "Our current dataset fits comfortably in SQLite.", based_on=[c_id])
    a_id = add(server, "We can ship to customers using our current SQLite setup.", based_on=[b_id])

    # All trusted before deletion
    resolver = TrustResolver(server.palace)
    for mid in (c_id, b_id, a_id):
        assert resolver.resolve(mid)["usable_as_current_fact"] is True

    # Delete the bottom-level evidence C
    c_drawer = call(server, "engram_get_drawer", drawer_id=c_id)
    call(server, "engram_delete_drawer", wing=c_drawer["wing"], room=c_drawer["room"],
         hall=c_drawer["hall"], drawer_id=c_id, confirm=True, reason="adversarial test")

    # Both B and A must now require review
    resolver2 = TrustResolver(server.palace)
    for mid in (b_id, a_id):
        t = resolver2.resolve(mid)
        assert t["usable_as_current_fact"] is False, f"{mid[:8]} should be NEEDS REVIEW"
        assert t["warnings"], f"{mid[:8]} should have at least one warning"


def test_event_log_destruction_does_not_restore_trust(server):
    """Corrupting the event log must not make a conclusion appear trustworthy again.

    The orphan link remains in relations.json regardless of the event log, so
    TrustResolver still detects the missing evidence from the drawer index.
    """
    from engram.lineage import EVENTS_FILE
    from engram.trust import TrustResolver

    b_id = add(server, "The EU AI Act was signed on 13 June 2024.", source="primary")
    a_id = add(server, "We must comply with EU AI Act high-risk provisions.", based_on=[b_id])

    b_drawer = call(server, "engram_get_drawer", drawer_id=b_id)
    call(server, "engram_delete_drawer", wing=b_drawer["wing"], room=b_drawer["room"],
         hall=b_drawer["hall"], drawer_id=b_id, confirm=True, reason="adversarial test")

    # Destroy the event log entirely
    events_file = server.palace.path / EVENTS_FILE
    events_file.write_text("")  # truncate to empty

    # Trust must still be flagged: missing drawer detected via orphan link, not event log
    t = TrustResolver(server.palace).resolve(a_id)
    assert t["usable_as_current_fact"] is False, "trust must not be restored when event log is destroyed"
    assert t["warnings"], "NEEDS REVIEW warning must survive event log destruction"


def test_evidence_restoration_repairs_trust(server):
    """Re-creating deleted evidence with its original identity must restore trust.

    After deletion the orphan link marks the conclusion NEEDS REVIEW. If the
    evidence drawer is later restored (same ID, same path), the orphan link
    becomes a live link again and trust should be restored.
    """
    from engram.trust import TrustResolver

    # Grab the full Drawer object before forgetting it so we can restore it
    b_id = add(server, "The load balancer passes X-Request-Id headers to every service.")
    a_id = add(server, "Services can correlate logs using the X-Request-Id header.", based_on=[b_id])

    b_drawer_obj = server.palace.find_drawer(b_id)

    b_drawer = call(server, "engram_get_drawer", drawer_id=b_id)
    call(server, "engram_delete_drawer", wing=b_drawer["wing"], room=b_drawer["room"],
         hall=b_drawer["hall"], drawer_id=b_id, confirm=True, reason="adversarial test")

    # Confirm it's flagged
    assert TrustResolver(server.palace).resolve(a_id)["usable_as_current_fact"] is False

    # Restore B by re-creating its drawer file at the original location
    server.palace.save_drawer(b_drawer_obj)

    # Trust must be restored: the orphan link is now a live link again
    t = TrustResolver(server.palace).resolve(a_id)
    assert t["usable_as_current_fact"] is True, "trust must be restored when missing evidence is re-created"
    assert not any("deleted" in w or "no longer exists" in w for w in t["warnings"]), \
        f"unexpected warnings after restoration: {t['warnings']}"
