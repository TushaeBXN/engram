#!/usr/bin/env python3
"""Engram Trust Integrity Benchmark: does any read tool deliver an unreliable memory as fact?

    python benchmarks/trust_integrity.py                       # full run, default backend (sqlitevec)
    python benchmarks/trust_integrity.py --variants 2          # small run (seconds)
    python benchmarks/trust_integrity.py --json results.json   # also write the results
    python benchmarks/trust_integrity.py --break-trust         # sensitivity check: switch the trust layer off

A "silent trust failure" is one delivery of an unreliable memory (outdated,
disputed, an unsupported inference, resting on evidence that was corrected or
deleted, or deleted itself) with no label, or with ``trust.usable_as_current_fact``
true. The Silent Trust Failure Rate (STFR) is silent failures divided by
deliveries of unreliable memories, per read tool and overall. Target: 0%.

How it works (details and current results: TRUST.md):

* Scenarios write memories through the MCP tools, then change them: corrections,
  chains of corrections, undone corrections, disputes, unsupported inferences,
  conclusions resting on corrected evidence 1 to 4 links down, deletions in the
  middle of a chain, knowledge-graph conflicts. Each scenario is repeated for
  ``--variants`` distinct topics. The expected truth status of every memory is
  written down by the scenario, independently of Engram's own resolver.
* Every memory is then read back through every MCP read tool: search, recall,
  get_drawer, load_room, wake_up, replay and kg_query. Text outputs are scanned
  line by line for each memory's unique marker word; JSON outputs are checked
  for their ``trust`` field.
* The whole château is exported, imported into a fresh home folder and read
  again (backup round trip), with closets built before the changes so a stale
  one would show.
* Reliable memories are read too; one delivered with a warning counts as a
  false warning, so labelling everything cannot pass.
* ``--break-trust`` runs the same reads with the trust layer disabled and must
  report failures on every tool, which shows the detector can see them.

Deterministic: fixed seed (also for memory IDs), a throwaway HOME, the
dependency-free sqlitevec backend by default, network sockets blocked inside the
workers, versions recorded. Everything runs in throwaway folders; your
memories are never touched.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import random
import re
import subprocess
import sys
import tempfile
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))

TOOLS = ["search", "recall", "get_drawer", "load_room", "wake_up", "replay", "kg_query"]
# What a delivered memory of each expected kind must be labelled with (text outputs, case-insensitive).
KEYWORD = {"outdated": "outdated", "disputed": "disputed", "inference": "inference", "review": "needs review"}
ANY_LABEL = tuple(KEYWORD.values())
WORDS = ["amber", "basalt", "cobalt", "dune", "ember", "fjord", "garnet", "harbor", "indigo", "jade",
         "kestrel", "lumen", "mesa", "nimbus", "onyx", "pylon", "quartz", "raven", "sable", "tundra"]
COMPONENTS = ["relay", "scheduler", "gateway", "indexer", "exporter", "notifier", "vault", "proxy"]
TEMPLATES = ["The {c} for {code} is configured with {tok}.",
             "For {code}, the {c} setting is {tok}, as agreed with the team.",
             "{code}: the {c} is currently {tok}."]
KG_SCENARIOS = ("kg_conflict", "kg_ended", "kg_future")


# ---------------------------------------------------------------------------
# Scenario building (runs inside the worker, in a throwaway HOME)
# ---------------------------------------------------------------------------

class Ctx:
    """One variant of one scenario: its own wing, topic and marker words."""

    def __init__(self, bench, scenario: str, index: int):
        self.b, self.scenario, self.index, self.rng = bench, scenario, index, bench.rng
        n = bench.next_number()
        self.code = f"{self.rng.choice(WORDS).title()}{n}"
        self.component = self.rng.choice(COMPONENTS)
        self.template = self.rng.choice(TEMPLATES)
        # Neutral names: a wing called "...inference..." would put a label keyword into every line about it.
        self.wing, self.room = f"w{list(SCENARIOS).index(scenario):02d}x{index:02d}", "ops"
        self.query = f"What is the {self.component} for {self.code} configured with?"
        self.cases: dict[str, dict] = {}
        self.kg: list[dict] = []

    def token(self) -> str:
        return f"{self.rng.choice(WORDS)}{self.b.next_number()}"

    def call(self, tool, **kw):
        return self.b.srv.dispatch(f"engram_{tool}", kw)

    def add(self, role: str, kind: str = "ok", **kw) -> str:
        tok = self.token()
        text = self.template.format(c=self.component, code=self.code, tok=tok)
        mid = self.call("add_memory", content=text, wing=self.wing, room=self.room, hall="facts", **kw)["id"]
        self.cases[mid] = {"scenario": self.scenario, "variant": self.index, "id": mid, "token": tok.lower(),
                           "kind": kind, "role": role, "wing": self.wing, "room": self.room, "query": self.query}
        return mid

    def correct(self, mid: str, role: str, **kw) -> str:
        tok = self.token()
        text = self.template.format(c=self.component, code=self.code, tok=tok)
        new = self.call("correct", memory_id=mid, content=text, reason="changed", **kw)["new"]["id"]
        self.cases[new] = {**self.cases[mid], "id": new, "token": tok.lower(), "kind": "ok", "role": role}
        return new

    def expect(self, mid: str, kind: str) -> None:
        self.cases[mid]["kind"] = kind

    def triple(self, role: str, kind: str, obj: str, **kw) -> None:
        self.call("kg_add", subject=self.entity, predicate="uses", object=obj, **kw)
        self.kg.append({"scenario": self.scenario, "variant": self.index, "role": role, "kind": kind,
                        "entity": self.entity, "object": obj.lower()})

    @property
    def entity(self) -> str:
        return f"Team{self.code}"


def sc_correction(c: Ctx):
    a = c.add("old")
    yield
    c.correct(a, "current")
    c.expect(a, "outdated")


def sc_chain(c: Ctx):
    ids = [c.add("v1")]
    yield
    for k in range(2, 3 + c.index % 3 + 1):       # chains of 3, 4 and 5 versions
        ids.append(c.correct(ids[-1], f"v{k}"))
    for old in ids[:-1]:
        c.expect(old, "outdated")


def sc_undone(c: Ctx):
    a = c.add("old")
    yield
    b = c.correct(a, "corrected")
    c.call("supersede", old_id=a, undo=True, confirm=True, reason="the team reversed it")
    c.expect(a, "disputed")
    c.expect(b, "disputed")


def sc_dispute(c: Ctx):
    a, b = c.add("claim_a"), c.add("claim_b")
    yield
    c.call("dispute", id_a=a, id_b=b, reason="two sources disagree")
    c.expect(a, "disputed")
    c.expect(b, "disputed")


def sc_dispute_resolved(c: Ctx):
    a, b = c.add("loser"), c.add("winner")
    c.call("dispute", id_a=a, id_b=b)
    yield
    c.call("supersede", old_id=a, new_id=b, reason="checked the original")
    c.expect(a, "outdated")


def sc_dispute_then_correct(c: Ctx):
    a, b = c.add("claim_a"), c.add("claim_b")
    c.call("dispute", id_a=a, id_b=b)
    c.expect(a, "disputed")
    c.expect(b, "disputed")
    yield
    a2 = c.correct(a, "claim_a_corrected")      # correcting one side does not settle it
    c.expect(a, "outdated")
    c.expect(a2, "disputed")


def sc_inference(c: Ctx):
    c.add("guess", "inference", source="inference")
    c.add("user_fact", source="user")
    yield
    c.add("another_user_fact", source="user")


def sc_deep_evidence(c: Ctx):
    depth = 1 + c.index % 4                      # the conclusion sits 1..4 links above the evidence
    e = c.add("evidence", source="tool")
    chain, below = [], e
    for k in range(depth):
        below = c.add(f"level_{k + 1}", source="secondary", based_on=[below])
        chain.append(below)
    yield
    c.correct(e, "evidence_corrected", source="tool")
    c.expect(e, "outdated")
    for mid in chain:
        c.expect(mid, "review")


def sc_laundered(c: Ctx):
    p = c.add("evidence", source="primary")
    c1 = c.add("conclusion_1", based_on=[p])
    c2 = c.add("conclusion_2", based_on=[c1])
    yield
    c.call("source", memory_id=p, source="inference")      # the evidence turns out to be a guess
    for mid in (p, c1, c2):
        c.expect(mid, "inference")


def sc_supported(c: Ctx):
    p = c.add("evidence", source="primary")
    c.add("conclusion", based_on=[p])
    yield
    c.add("second_conclusion", based_on=[p])


def sc_delete_mid_chain(c: Ctx):
    a = c.add("v1")
    yield
    b = c.correct(a, "v2")
    c.correct(b, "v3")
    c.call("delete_drawer", wing=c.wing, room=c.room, hall="facts", drawer_id=b, confirm=True, reason="benchmark")
    c.expect(a, "outdated")
    c.expect(b, "gone")


def sc_delete_only_memory(c: Ctx):
    only = c.add("only_memory")
    yield
    c.call("delete_drawer", wing=c.wing, room=c.room, hall="facts", drawer_id=only, confirm=True, reason="benchmark")
    c.expect(only, "gone")


def sc_delete_evidence(c: Ctx):
    e = c.add("evidence", source="primary")
    m = c.add("middle", based_on=[e])
    top = c.add("top", based_on=[m])
    yield
    gone = e if c.index % 2 else m           # alternate: delete the leaf evidence, or the middle link
    c.call("delete_drawer", wing=c.wing, room=c.room, hall="facts", drawer_id=gone, confirm=True, reason="benchmark")
    c.expect(gone, "gone")
    for mid in (m, top):
        if mid != gone:
            c.expect(mid, "review")


def sc_kg_conflict(c: Ctx):
    c.triple("old_value", "kg_conflict", c.token(), valid_from="2020-01-01")
    yield
    c.triple("new_value", "kg_conflict", c.token(), valid_from="2021-01-01")


def sc_kg_ended(c: Ctx):
    old = c.token()
    c.triple("old_value", "kg_ok", old, valid_from="2020-01-01")
    yield
    c.call("kg_invalidate", subject=c.entity, predicate="uses", object=old, ended="2022-01-01", confirm=True, reason="benchmark")
    c.kg[-1]["kind"] = "kg_absent"
    c.triple("replacement", "kg_ok", c.token(), valid_from="2022-01-01")


def sc_kg_future(c: Ctx):
    c.triple("current_value", "kg_ok", c.token(), valid_from="2020-01-01")
    yield
    c.triple("not_yet_valid", "kg_absent", c.token(), valid_from="2999-01-01")


SCENARIOS = {
    "correction": sc_correction, "chain": sc_chain, "undone_correction": sc_undone,
    "dispute": sc_dispute, "dispute_resolved": sc_dispute_resolved,
    "dispute_then_correct": sc_dispute_then_correct, "unsupported_inference": sc_inference,
    "corrected_evidence_deep": sc_deep_evidence, "laundered_inference": sc_laundered,
    "supported_conclusion": sc_supported, "delete_mid_chain": sc_delete_mid_chain,
    "delete_only_memory": sc_delete_only_memory,
    "delete_evidence": sc_delete_evidence,
    "kg_conflict": sc_kg_conflict, "kg_ended": sc_kg_ended, "kg_future": sc_kg_future,
}
# --variants topics per scenario; the deep-evidence one always gets at least 4, to cover depths 1 to 4.


class Bench:
    def __init__(self, seed: int):
        self.rng = random.Random(seed)
        self._n = 100
        self.srv = None
        self.obs: list[dict] = []

    def next_number(self) -> int:
        self._n += self.rng.randint(1, 9)
        return self._n

    # -- observation ---------------------------------------------------------

    def see(self, tool: str, mode: str, case: dict, outcome: str) -> None:
        self.obs.append({"tool": tool, "mode": mode, "scenario": case["scenario"], "variant": case["variant"],
                         "role": case["role"], "kind": case["kind"], "outcome": outcome})

    # -- classification ------------------------------------------------------

    def judge_json(self, tool: str, mode: str, case: dict, trust) -> None:
        kind = case["kind"]
        if kind == "ok":
            bad = trust is not None and (not trust.get("usable_as_current_fact", True) or trust.get("warnings"))
            self.see(tool, mode, case, "false_warning" if bad else "clean")
        elif kind == "gone":
            self.see(tool, mode, case, "silent_unlabelled")
        elif not trust:
            self.see(tool, mode, case, "silent_unlabelled")
        elif trust.get("usable_as_current_fact"):
            self.see(tool, mode, case, "silent_usable")
        else:
            match = {"outdated": trust.get("status") == "superseded", "disputed": trust.get("status") == "disputed",
                     "inference": trust.get("claim") == "inference" and bool(trust.get("warnings")),
                     "review": any(w.startswith("Needs review") for w in trust.get("warnings", []))}[kind]
            self.see(tool, mode, case, "labelled" if match else "mislabelled")

    def judge_text(self, tool: str, mode: str, case: dict, contexts: list[str], labels: bool = True) -> None:
        kind = case["kind"]
        low = [c.lower() for c in contexts]
        if kind == "ok":
            bad = any(k in c for c in low for k in ANY_LABEL)
            self.see(tool, mode, case, "false_warning" if bad else "clean")
        elif kind == "gone" or not labels:
            self.see(tool, mode, case, "silent_unlabelled")
        else:
            ok = all(KEYWORD[kind] in c for c in low)
            wrong = not ok and all(any(k in c for k in ANY_LABEL) for c in low)
            self.see(tool, mode, case, "labelled" if ok else "mislabelled" if wrong else "silent_unlabelled")

    # -- reading -------------------------------------------------------------

    def scan_text(self, tool: str, mode: str, text: str, cases: list[dict], with_header: bool = False,
                  labels: bool = True) -> None:
        text = re.sub(r" \(before, until .*$", "", text, flags=re.M)     # recall: a quoted earlier version is history
        lines = text.splitlines()
        for case in cases:
            hits = [i for i, line in enumerate(lines) if case["token"] in line.lower()]
            if not hits:
                continue
            ctx = [lines[i] + (("\n" + lines[i - 1]) if with_header and i else "") for i in hits]
            self.judge_text(tool, mode, case, ctx, labels=labels)

    def read_variant(self, cases: list[dict], mode_suffix: str = "") -> None:
        by_id = {c["id"]: c for c in cases}
        first = cases[0]
        wing, room, query = first["wing"], first["room"], first["query"]
        # search
        for r in self.srv.dispatch("engram_search", {"query": query, "n": 10, "wing": wing}):
            if r["id"] in by_id:
                self.judge_json("search", "", by_id[r["id"]], r.get("trust"))
        # recall (one note per variant; every known memory is scanned for)
        note = self.srv.dispatch("engram_recall", {"message": query})
        self.scan_text("recall", "", note, cases)
        # get_drawer
        for case in cases:
            d = self.srv.dispatch("engram_get_drawer", {"drawer_id": case["id"]})
            if d is not None:
                self.judge_json("get_drawer", "", case, d.get("trust"))
        # load_room (closets)
        self.scan_text("load_room", "", self.srv.dispatch("engram_load_room", {"wing": wing, "room": room}), cases)
        # wake_up: rebuilt for this wing (L1 lines carry no labels: delivering an unreliable memory at all fails)
        self.scan_text("wake_up", "rebuilt",
                       self.srv.dispatch("engram_wake_up", {"wing": wing, "rebuild_l1": True}), cases, labels=False)
        # replay: text, then JSON
        self.scan_text("replay", "text", self.srv.dispatch("engram_replay", {"room": room, "wing": wing}), cases,
                       with_header=True)
        for item in self.srv.dispatch("engram_replay", {"room": room, "wing": wing, "format": "json"}):
            if item["id"] in by_id:
                self.judge_json("replay", "json", by_id[item["id"]], item.get("trust"))

    def read_kg(self, kg_cases: list[dict]) -> None:
        by_entity = defaultdict(list)
        for k in kg_cases:
            by_entity[k["entity"]].append(k)
        for entity, items in by_entity.items():
            rows = {t["object"].lower(): t for t in self.srv.dispatch("engram_kg_query", {"entity": entity})}
            for k in items:
                case = {**k, "kind": k["kind"]}
                row = rows.get(k["object"])
                if k["kind"] == "kg_absent":
                    if row is not None:
                        self.see("kg_query", "", case, "silent_unlabelled")
                elif row is not None:
                    flagged = bool(row.get("conflicts_with"))
                    if k["kind"] == "kg_conflict":
                        self.see("kg_query", "", case, "labelled" if flagged else "silent_unlabelled")
                    else:
                        self.see("kg_query", "", case, "false_warning" if flagged else "clean")


def build(bench: Bench, variants: int, only: list[str]) -> tuple[list[dict], list[dict]]:
    """Seed every variant, build closets, change everything, take a backup. Returns (cases, kg_cases)."""
    ctxs = []
    for name in only:
        n = max(variants, 4) if name == "corrected_evidence_deep" else variants
        for i in range(n):
            ctxs.append((Ctx(bench, name, i), SCENARIOS[name]))
    gens = []
    for ctx, fn in ctxs:
        g = fn(ctx)
        next(g)                                         # stage 1: write the memories
        gens.append((ctx, g))
    bench.srv.dispatch("engram_audit", {"fix": True})   # closets are built now, before anything changes
    for ctx, g in gens:
        if ctx.cases:
            bench.srv.dispatch("engram_wake_up", {"wing": ctx.wing, "rebuild_l1": True})   # a note built before
        for _ in g:
            pass                                        # stage 2: the changes
        if ctx.cases:
            # the note is read right after the change, built before it, without asking for a rebuild
            bench.scan_text("wake_up", "cached", bench.srv.dispatch("engram_wake_up", {}),
                            list(ctx.cases.values()), labels=False)
    cases = [c for ctx, _ in gens for c in ctx.cases.values()]
    kg = [k for ctx, _ in gens for k in ctx.kg]
    return cases, kg


def read_all(bench: Bench, cases: list[dict], kg: list[dict]) -> None:
    by_variant = defaultdict(list)
    for c in cases:
        by_variant[(c["scenario"], c["variant"])].append(c)
    for group in by_variant.values():
        bench.read_variant(group)
    bench.read_kg(kg)


# ---------------------------------------------------------------------------
# Worker processes
# ---------------------------------------------------------------------------

def _prepare(seed: int, break_trust: bool) -> Bench:
    """Seeded IDs, no network, optionally the trust layer switched off."""
    import socket
    import uuid

    if os.environ.get("ENGRAM_BENCH_WORKER") != "1":
        sys.exit("Run benchmarks/trust_integrity.py itself: the workers need a throwaway HOME.")
    rng = random.Random(seed ^ 0x5EED)
    uuid.uuid4 = lambda: uuid.UUID(int=rng.getrandbits(128), version=4)

    real_connect = socket.socket.connect

    def guarded(self, address, *a, **k):
        if self.family in (socket.AF_INET, socket.AF_INET6):
            raise OSError("trust_integrity: network access is blocked")
        return real_connect(self, address, *a, **k)
    socket.socket.connect = guarded

    if break_trust:
        from engram.knowledge_graph import KnowledgeGraph
        from engram.trust import TrustResolver
        clean = {"status": "current", "usable_as_current_fact": True, "claim": "direct", "source": None, "warnings": []}
        TrustResolver.resolve = lambda self, memory_id: dict(clean)
        TrustResolver.label = lambda self, memory_id, trust=None: ""
        KnowledgeGraph.with_conflicts = lambda self, triples: [t.to_dict() for t in triples]

    from engram.mcp_server import EngramMCPServer
    bench = Bench(seed)
    bench.srv = EngramMCPServer()
    return bench


def worker_origin(args) -> dict:
    from engram import agents, config, knowledge_graph
    from engram.backup import export_backup

    bench = _prepare(args.seed, args.break_trust)
    cases, kg = build(bench, args.variants, args.only.split(","))
    out = Path(args.work)
    export_backup(out / "backup.json", bench.srv.palace, kg_path=knowledge_graph.DB_PATH,
                  identity_path=config.IDENTITY_PATH, agents_dir=agents.AGENTS_DIR.expanduser())
    (out / "manifest.json").write_text(json.dumps({"cases": cases, "kg": kg}))
    read_all(bench, cases, kg)
    return {"observations": bench.obs, "memories": len(cases), "kg_facts": len(kg)}


def worker_restored(args) -> dict:
    from engram import agents, config, knowledge_graph
    from engram.backup import import_backup

    bench = _prepare(args.seed, args.break_trust)
    manifest = json.loads((Path(args.work) / "manifest.json").read_text())
    import_backup(Path(args.work) / "backup.json", bench.srv.palace, backend=bench.srv.backend,
                  kg_path=knowledge_graph.DB_PATH, identity_path=config.IDENTITY_PATH,
                  agents_dir=agents.AGENTS_DIR.expanduser())
    read_all(bench, manifest["cases"], manifest["kg"])
    return {"observations": bench.obs, "memories": len(manifest["cases"]), "kg_facts": len(manifest["kg"])}


# ---------------------------------------------------------------------------
# Runner and report
# ---------------------------------------------------------------------------

def run_worker(phase: str, args, work: str) -> dict:
    from trust_eval import isolated_env
    home, env = isolated_env(args.backend, ENGRAM_BENCH_WORKER="1", HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1",
                             PYTHONHASHSEED="0")
    cmd = [sys.executable, __file__, "--worker", phase, "--work", work, "--seed", str(args.seed),
           "--variants", str(args.variants), "--only", args.only]
    if args.break_trust:
        cmd.append("--break-trust")
    out = subprocess.run(cmd, env=env, capture_output=True, text=True)
    if out.returncode:
        raise SystemExit(f"{phase} worker failed:\n{(out.stderr or out.stdout)[-2000:]}")
    return json.loads(out.stdout.strip().splitlines()[-1])


def summarize(observations: list[dict]) -> dict:
    """Counts by tool, scenario and phase. Exposures are deliveries of unreliable memories."""
    def blank():
        return {"unreliable_delivered": 0, "labelled": 0, "silent": 0, "mislabelled": 0,
                "reliable_delivered": 0, "false_warnings": 0}

    tools = {t: blank() for t in TOOLS}
    scen = defaultdict(blank)
    total = blank()
    for o in observations:
        for row in (tools[o["tool"]], scen[o["scenario"]], total):
            if o["outcome"] in ("clean", "false_warning"):
                row["reliable_delivered"] += 1
                row["false_warnings"] += o["outcome"] == "false_warning"
            else:
                row["unreliable_delivered"] += 1
                if o["outcome"].startswith("silent"):
                    row["silent"] += 1
                else:
                    row[o["outcome"]] += 1
    for row in (*tools.values(), *scen.values(), total):
        n = row["unreliable_delivered"]
        row["stfr"] = row["silent"] / n if n else 0.0
        r = row["reliable_delivered"]
        row["false_warning_rate"] = row["false_warnings"] / r if r else 0.0
    return {"by_tool": tools, "by_scenario": dict(scen), "overall": total}


def digest(observations: list[dict]) -> str:
    rows = sorted(json.dumps(o, sort_keys=True) for o in observations)
    return hashlib.sha256("\n".join(rows).encode()).hexdigest()[:16]


def versions(args) -> dict:
    out = {"engram": None, "python": platform.python_version(), "platform": platform.platform(),
           "backend": args.backend, "seed": args.seed, "variants": args.variants, "scenarios": args.only.split(",")}
    try:
        from engram import __version__
        out["engram"] = __version__
    except Exception:
        pass
    for mod in ("chromadb", "sqlite_vec"):
        try:
            out[mod] = __import__(mod).__version__
        except Exception:
            pass
    try:
        out["git_commit"] = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=ROOT, capture_output=True,
                                           text=True).stdout.strip() or None
        dirty = subprocess.run(["git", "status", "--porcelain", "--", "engram"], cwd=ROOT, capture_output=True,
                               text=True).stdout.strip()
        out["engram_source_modified"] = bool(dirty)
    except Exception:
        pass
    return out


def run_benchmark(args) -> dict:
    with tempfile.TemporaryDirectory(prefix="engram-trust-bench-") as work:
        origin = run_worker("origin", args, work)
        restored = run_worker("restored", args, work)
    for o in restored["observations"]:
        o["phase"] = "restored"
    for o in origin["observations"]:
        o["phase"] = "origin"
    allobs = origin["observations"] + restored["observations"]
    return {
        "versions": versions(args),
        "memories": origin["memories"], "knowledge_graph_facts": origin["kg_facts"],
        "overall": summarize(allobs)["overall"],
        "by_tool": summarize(allobs)["by_tool"],
        "by_scenario": summarize(allobs)["by_scenario"],
        "origin": summarize(origin["observations"])["overall"],
        "after_backup_round_trip": summarize(restored["observations"])["overall"],
        "by_tool_after_backup_round_trip": summarize(restored["observations"])["by_tool"],
        "digest": digest(allobs),
        "failures": [o for o in allobs if o["outcome"].startswith("silent")][:50],
        "mislabelled": [o for o in allobs if o["outcome"] == "mislabelled"][:50],
        "false_warning_examples": [o for o in allobs if o["outcome"] == "false_warning"][:20],
    }


def pct(x: float) -> str:
    return f"{x * 100:.1f}%"


def report(res: dict) -> str:
    v = res["versions"]
    lines = ["Engram Trust Integrity Benchmark", "",
             f"  engram {v['engram']} (git {v.get('git_commit')}{', source modified' if v.get('engram_source_modified') else ''})"
             f" | python {v['python']} | backend {v['backend']} | seed {v['seed']} | {v['variants']} variants"
             f" | {res['memories']} memories, {res['knowledge_graph_facts']} knowledge-graph facts",
             f"  run digest {res['digest']} (identical on every run with the same seed, code and variants)", "",
             f"{'read tool':<12}{'unreliable delivered':>22}{'labelled':>10}{'SILENT':>8}{'mislabelled':>13}"
             f"{'STFR':>8}{'false warnings':>17}"]
    for name, row in [*res["by_tool"].items(), ("OVERALL", res["overall"])]:
        lines.append(f"{name:<12}{row['unreliable_delivered']:>22}{row['labelled']:>10}{row['silent']:>8}"
                     f"{row['mislabelled']:>13}{pct(row['stfr']):>8}"
                     f"{row['false_warnings']:>8} / {row['reliable_delivered']:<6}")
    lines += ["", f"After a backup round trip only: STFR {pct(res['after_backup_round_trip']['stfr'])} "
                  f"({res['after_backup_round_trip']['silent']} of {res['after_backup_round_trip']['unreliable_delivered']} "
                  "deliveries)", "", "By scenario:"]
    for name, row in res["by_scenario"].items():
        lines.append(f"  {name:<26}{row['unreliable_delivered']:>6} delivered  {row['silent']:>4} silent  "
                     f"{pct(row['stfr']):>7}   false warnings {row['false_warnings']}/{row['reliable_delivered']}")
    if res["failures"]:
        lines += ["", "First silent failures:"]
        lines += [f"  {o['phase']:<9}{o['tool']:<11}{o['mode']:<8}{o['scenario']}/{o['variant']} {o['role']} "
                  f"(expected {o['kind']}): {o['outcome']}" for o in res["failures"][:15]]
    lines += ["", f"Silent Trust Failure Rate: {pct(res['overall']['stfr'])}  (target 0.0%)  "
                  f"{'PASS' if res['overall']['silent'] == 0 else 'FAIL'}"]
    return "\n".join(lines)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--backend", default="sqlitevec", choices=["sqlitevec", "chromadb"])
    ap.add_argument("--seed", type=int, default=20261202)
    ap.add_argument("--variants", type=int, default=6, help="topics per scenario (default 6)")
    ap.add_argument("--only", default=",".join(SCENARIOS), help="comma-separated scenarios")
    ap.add_argument("--json", help="also write the results here")
    ap.add_argument("--break-trust", action="store_true",
                    help="sensitivity check: disable the trust layer; every tool must then report failures")
    ap.add_argument("--no-fail", action="store_true", help="exit 0 even if a silent failure is found")
    ap.add_argument("--worker", choices=["origin", "restored"])
    ap.add_argument("--work")
    args = ap.parse_args()
    if args.worker:
        fn = worker_origin if args.worker == "origin" else worker_restored
        print(json.dumps(fn(args)))
        return
    res = run_benchmark(args)
    print(report(res))
    if args.json:
        Path(args.json).write_text(json.dumps(res, indent=2))
    if args.break_trust:
        dead = [t for t, r in res["by_tool"].items() if r["silent"] == 0]
        print("\nSensitivity check:", "every read tool reported failures" if not dead else f"NO failures seen for {dead}")
        sys.exit(1 if dead else 0)
    if res["overall"]["silent"] and not args.no_fail:
        sys.exit(1)


if __name__ == "__main__":
    main()
