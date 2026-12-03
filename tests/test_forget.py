"""engram forget: delete a memory and clean everything that pointed at it."""

import json

import pytest
from typer.testing import CliRunner

from engram.cli import app
from engram.forget import forget, plan
from engram.lineage import Lineage, LineageError
from engram.mcp_server import EngramMCPServer
from engram.relations import Relations, check


@pytest.fixture
def server(engram_home):
    return EngramMCPServer()


def add(server, text, **kw):
    return server.dispatch("engram_add_memory", {"content": text, "wing": "brian", "room": "pref", **kw})["id"]


def ids(server, query):
    return [r["id"] for r in server.dispatch("engram_search", {"query": query, "n": 10})]


def test_forgetting_removes_the_memory_from_disk_and_from_search(server):
    mid = add(server, "Brian's favorite bakery is Rosewater Bakery and he always gets the lemon scone.")
    keep = add(server, "The office printer is called Gutenberg.")
    assert mid in ids(server, "favorite bakery Rosewater")
    forget(server.palace, server.backend, mid[:8])
    assert server.palace.find_drawer(mid) is None and keep in ids(server, "printer Gutenberg")
    assert mid not in ids(server, "favorite bakery Rosewater") and mid not in ids(server, "lemon scone")


def test_forgetting_the_newer_half_of_a_correction_makes_the_old_one_current_again(server):
    old = add(server, "Brian's favorite coffee shop is Krankies, a local spot.")
    new = server.dispatch("engram_correct", {"memory_id": old, "content": "Brian's favorite coffee shop is Copper Kettle.",
                                             "reason": "test"})["new"]["id"]
    assert Lineage(server.palace.path).status(old)["status"] == "superseded"
    what = plan(server.palace, new)
    assert [m["id"] for m in what["becomes_current_again"]] == [old]
    forget(server.palace, server.backend, new)
    assert Lineage(server.palace.path).status(old)["status"] == "current"
    assert Lineage(server.palace.path).links() == [] and check(server.palace)["ok"]
    top = server.dispatch("engram_search", {"query": "favorite coffee shop", "n": 3})[0]
    assert top["id"] == old and top["status"] == "current"


def test_forgetting_evidence_leaves_dependents_and_check_lists_the_orphans(server):
    evidence = add(server, "Article I says representatives are apportioned by population.", source="primary")
    view = add(server, "My view: population is the baseline.", source="inference", based_on=[evidence])
    what = plan(server.palace, evidence)
    assert [m["id"] for m in what["memories_that_lose_it_as_evidence"]] == [view]
    forget(server.palace, server.backend, evidence)
    assert server.palace.find_drawer(view) is not None
    # Orphan link is kept so TrustResolver detects missing evidence from the drawer index,
    # not the event log — fail-safe rather than fail-open.
    links = Relations(server.palace.path).links()
    assert len(links) == 1 and links[0]["from"] == view and links[0]["to"] == evidence
    rpt = check(server.palace)
    assert any(m["memory"]["id"] == view for m in rpt["stale_support"])
    assert [m["id"] for m in rpt["unsupported_inferences"]] == [view]


def test_conflict_marks_and_provenance_go_too(server):
    a, b = add(server, "Standup is at 9:30 every day."), add(server, "Standup is at 10:15 every day.")
    server.dispatch("engram_dispute", {"id_a": a, "id_b": b})
    prov = server.palace.path / "provenance"
    prov.mkdir(exist_ok=True)
    (prov / f"{a}.json").write_text("{}")
    forget(server.palace, server.backend, a)
    assert Lineage(server.palace.path).status(b)["status"] == "current" and not (prov / f"{a}.json").exists()


def test_cli_shows_what_would_happen_and_only_deletes_with_yes(server):
    mid = add(server, "Brian's favorite bakery is Rosewater Bakery.")
    runner = CliRunner()
    res = runner.invoke(app, ["forget", mid[:8]])
    assert res.exit_code == 0 and "Nothing was deleted" in res.output and "Rosewater" in res.output
    assert server.palace.find_drawer(mid) is not None
    res = runner.invoke(app, ["forget", mid[:8], "--yes"])
    assert res.exit_code == 0 and "Forgot" in res.output and server.palace.find_drawer(mid) is None
    assert runner.invoke(app, ["forget", "no-such-id", "--yes"]).exit_code == 1


def test_unknown_ids_are_refused_and_nothing_is_touched(server):
    a = add(server, "first memory about tabs")
    with pytest.raises(LineageError):
        plan(server.palace, "zzzzzzzz")
    assert server.palace.find_drawer(a) is not None


def test_the_mcp_delete_tool_cleans_links_too(server):
    old = add(server, "We use SQLite.")
    new = server.dispatch("engram_correct", {"memory_id": old, "content": "We use PostgreSQL."})["new"]
    out = server.dispatch("engram_delete_drawer", {"wing": "brian", "room": "pref", "hall": "facts", "drawer_id": new["id"],
                                               "confirm": True, "reason": "a test note"})
    assert out["deleted"] is True and Lineage(server.palace.path).links() == []
    assert [m["id"] for m in out["becomes_current_again"]] == [old]   # the agent is told what changed
    assert server.dispatch("engram_delete_drawer", {"wing": "brian", "room": "pref", "hall": "facts", "drawer_id": "nope"}) == {"deleted": False}
    json.dumps(out)


# ---------------------------------------------------------------------------
# A conclusion whose evidence was deleted says so (found by benchmarks/trust_integrity.py)
# ---------------------------------------------------------------------------

def _rested_on_deleted_evidence(server):
    evidence = add(server, "The audit report says the vendor passed its 2026 security review.", source="primary")
    middle = add(server, "The vendor is approved for customer data.", based_on=[evidence])
    top = add(server, "We can onboard the vendor's EU customers.", based_on=[middle])
    return evidence, middle, top


def test_a_conclusion_whose_evidence_was_deleted_needs_review(server):
    from engram.trust import TrustResolver
    evidence, middle, top = _rested_on_deleted_evidence(server)
    forget(server.palace, server.backend, evidence)
    resolver = TrustResolver(server.palace)
    for mid in (middle, top):                      # the direct dependent and the conclusion above it
        t = resolver.resolve(mid)
        assert t["usable_as_current_fact"] is False and "NEEDS REVIEW" in resolver.label(mid)
        assert any("was deleted" in w for w in t["warnings"])
    assert evidence[:8] in server.dispatch("engram_why", {"memory_id": middle})["concerns"][0]
    flagged = {x["memory"]["id"] for x in check(server.palace)["stale_support"]}
    assert middle in flagged and not check(server.palace)["ok"]


def test_deleting_a_middle_link_flags_the_conclusion_above_it_but_not_the_evidence_below(server):
    from engram.trust import TrustResolver
    evidence, middle, top = _rested_on_deleted_evidence(server)
    forget(server.palace, server.backend, middle)
    resolver = TrustResolver(server.palace)
    assert resolver.resolve(top)["usable_as_current_fact"] is False
    assert resolver.resolve(evidence)["usable_as_current_fact"] is True


def test_giving_the_conclusion_new_evidence_clears_the_note(server):
    from engram.trust import TrustResolver
    evidence, middle, top = _rested_on_deleted_evidence(server)
    forget(server.palace, server.backend, evidence)
    new = add(server, "The 2026 audit report was re-issued and confirms the review.", source="primary")
    server.dispatch("engram_link", {"memory_id": middle, "relation": "based_on", "target_id": new})
    resolver = TrustResolver(server.palace)
    assert resolver.resolve(middle)["usable_as_current_fact"] is True
    assert resolver.resolve(top)["usable_as_current_fact"] is True


def test_the_note_survives_a_backup_round_trip(server, tmp_path):
    from engram.backup import export_backup, import_backup
    from engram.chateau import Chateau
    from engram.trust import TrustResolver
    evidence, middle, top = _rested_on_deleted_evidence(server)
    forget(server.palace, server.backend, evidence)
    export_backup(tmp_path / "b.json", server.palace)
    fresh = Chateau(chateau_path=tmp_path / "fresh")
    import_backup(tmp_path / "b.json", fresh)
    assert TrustResolver(fresh).resolve(top)["usable_as_current_fact"] is False


# ---------------------------------------------------------------------------
# A closet cannot outlive the memories it summarised
# ---------------------------------------------------------------------------

def test_deleting_the_only_memory_in_a_hall_empties_its_closet(server):
    mid = add(server, "The staging password is kept in the shared vault under ZEBRA77.")
    server.dispatch("engram_audit", {"fix": True})                        # builds the room's closets
    assert "zebra77" in server.dispatch("engram_load_room", {"wing": "brian", "room": "pref"}).lower()
    forget(server.palace, server.backend, mid)
    room = server.dispatch("engram_load_room", {"wing": "brian", "room": "pref"}).lower()
    assert "zebra77" not in room
    assert "zebra77" not in server.dispatch("engram_wake_up", {"rebuild_l1": True}).lower()
