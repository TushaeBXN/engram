# Does Engram keep memory trustworthy?

`LongMemEval` and `LoCoMo` ask one question: *does search find the right conversation?*
They say nothing about whether corrections hold, whether a note handed to a model is
small and relevant, or whether a crash can lose a memory. `trust_eval.py` checks those.
`trust_integrity.py` (section 6) asks the sharpest question: **does any read tool ever hand an
agent an outdated, disputed or unsupported memory as if it were fact?**

```bash
python benchmarks/trust_eval.py                          # everything (about 4 minutes)
python benchmarks/trust_eval.py --only integrity,reliability
python benchmarks/trust_eval.py --backend sqlitevec      # no embedding model needed (weaker search)
python benchmarks/trust_eval.py --json results.json
```

Each part runs in a throwaway home folder, offline and with no LLM, so your own
memories are never touched. **The scenarios are written by the project's author**
(10 changing facts, 20 questions, 200 filler notes), so they can be friendlier than real
life. Treat the numbers as a regression check, and add your own cases to `SCENARIOS` and
`FACTS` at the top of the script.

## Results (Engram 1.10.1)

Linux sandbox, Python 3.11, ChromaDB 1.5.9 with all-MiniLM-L6-v2, default settings.
Tokens are estimated as characters / 4 (`tiktoken` is used when installed).

### 1. Corrections: is the current fact found first, and is history kept?

10 facts that change, 20 questions (a worded-differently question and a "do we still use the
old thing?" question for each).

| | Result |
|---|---|
| Current version is the first result, with correction history | **20 / 20** |
| Same search with no correction history (old and new are equally similar to the question) | 4 / 20 |
| Outdated version still shown, labelled, pointing to the current one | 20 / 20 |
| History readable for every correction | 10 / 10 |
| Repeating a correction saves nothing new | yes |
| Export, then import into an empty memory: same current/outdated chain | yes |

Without the history, the first result was the *outdated* memory in most cases, because an
old fact and its replacement are almost the same text. This is the problem corrections solve.
It is also an easy case for them: it shows the mechanism works, not that it handles every
messy real-life change.

### 2. Context: how much does it hand the model, and does it contain the answer?

220 memories (20 facts, 200 unrelated work notes), 20 indirect questions about the facts,
20 questions about things that are not in memory at all.

| What the model is given | Mean tokens | Contains the answer |
|---|---|---|
| Every memory | 5,134 | 100 % |
| Top 5 search results, full text | 108 | 95 % |
| **Engram auto-recall note** (relevance bar 0.30) | **92** | **85 %** |

- Auto-recall is **56× smaller than pasting everything** and only slightly smaller than a plain
  top-5 (about 15 %). It does **not** beat top-5 on answers: it misses 10 points more, because
  it holds back anything below its relevance bar.
- What the bar buys is silence: on the 20 questions about things not in memory, auto-recall
  said nothing for **20 / 20**. A raw top-5 always returns five results.
- The bar is a trade-off you can move (`recall_min_relevance`):

  | Bar | Questions answered (of 20) | Spoke on unrelated (of 20) |
  |---|---|---|
  | 0.20 | 18 | 5 |
  | 0.25 | 18 | 1 |
  | **0.30 (default)** | 17 | 0 |
  | 0.35 (the default before 1.10.1) | 15 | 0 |
  | 0.40 | 12 | 0 |
  | 0.45 | 11 | 0 |

  The default moved from 0.35 to 0.30 because of this table. It was set from these 20 questions,
  so check it against yours.
- The wake-up note (identity + key facts) measured **124 tokens**. Before 1.10.1 it was **459**
  on the same memories: the "~170 tokens" claim was not enforced, and the facts were picked in
  folder order rather than by importance. Key facts are now pinned first, then newest, skipping
  corrected ones, within `l1_budget_tokens` (default 120).

### 2b. Preferences: found when the question uses different words

6 saved preferences (a favorite bakery, a coffee order, seat choice, diet, a running
habit, editor settings), 9 questions that should bring one up, and 12 that shouldn't.

| Bar | Preference found | False alarms (of 12) |
|---|---|---|
| Same as facts (0.30; before 1.10.3) | 2 / 9 | 1 |
| **Preference bar 0.20 (default)** | **6 / 9** | **1** |

**Buried in a large index.** The same preferences hidden among 2,500 conversation-log-like notes that
share everyday words with the questions ("work", "tomorrow", "go"), which is what a companion app's
chat history looks like:

| Version | Preference found | False alarms (of 12) |
|---|---|---|
| 1.10.3 (preferences compete with everything) | 2 / 9 | 3 |
| **1.10.4 (preferences also searched on their own; best match keeps a slot)** | **4 / 9** | **3** |

The 3 false alarms there come from the chatter itself, which was written to resemble questions, not
from the preferences. This index is deliberately hostile: a real chat history scores lower against a
question, and the companion app skips its own conversation logs when recalling. On a real index of
10,778 chunks the bakery preference still missed the top results until those logs were skipped.

The one false alarm either way is "where should I park downtown tomorrow?". The 3 still
missed need reasoning, not wording ("we're taking clients to dinner" -> "vegetarian").
A live test of the companion app found this: "I'm picking up pastries before work tomorrow"
scores 0.205 against "favorite bakery … lemon scone", under the 0.30 bar. The cases were
chosen while looking at that failure, so treat 6 / 9 as optimistic.

### 3. Reliability: kill the writer, run writers in parallel

Writers save 240 KB memories, corrections and evidence links in a loop; each trial is
killed with SIGKILL at a random moment (40 trials, about 4,400 memories on disk afterwards).

| | Plain file writes (before 1.10.1) | Atomic writes (now) |
|---|---|---|
| Half-written memory files | **10** | **0** |
| Leftover temporary files from an interrupted write | 0 | 22 (harmless; `engram audit --fix` removes old ones) |
| Trials where the correction or evidence ledger was invalid | 0 | 0 |

Before 1.10.1 a memory file cut off by a crash was skipped silently when reading, so the
memory just disappeared. Now writes go to a temporary file and are renamed into place, and
`engram audit` reports any unreadable memory file. The test uses large memories to make the
failure window easy to hit; small memories have a much smaller window, so real-life odds are
far lower than 10 in 40.

Six processes added 120 corrections and 120 evidence links at the same time: **0 lost**,
both ledgers valid.

What is *not* covered: a crash between saving a memory and indexing it leaves a memory on
disk that search can't find until `engram reindex`; power loss on a filesystem that doesn't
honour `fsync`; disk corruption.

### 4. Compression (Engram Shorthand, used for the wake-up note)

Short single sentences: mean size ratio **1.15×**, and all 85 names, numbers and identifiers
in the 40 test sentences survived a compress / expand round trip. The only thing it drops by
design is articles ("the"). On longer prose `longmemeval_bench.py --compression-only` reports
factual 1.6×, mixed 1.5×, code 1.1×, on sample text written for that script. Compression
saves a little and loses no facts here, but it is not a large saving: the wake-up budget does
more of the work.

### 5. Recall (smoke test only)

20 indirect questions over the same 220 memories: R@1 **90 %**, R@5 **95 %**. This is too
small and too friendly to compare with anything; for real recall numbers use
`longmemeval_bench.py` and `locomo_bench.py` (see `BENCHMARKS.md`, including the note that
those scores are not held-out).

### 6. Trust integrity: the Silent Trust Failure Rate

```bash
python benchmarks/trust_integrity.py                    # about 10 seconds; exit code 1 if any silent failure
python benchmarks/trust_integrity.py --variants 2       # smaller
python benchmarks/trust_integrity.py --json results.json
python benchmarks/trust_integrity.py --break-trust      # sensitivity check (see below)
python benchmarks/trust_integrity.py --backend chromadb # needs the embedding model cached
```

**What is counted.** A *silent trust failure* is one delivery of an unreliable memory (outdated,
disputed, an unsupported inference, resting on evidence that was corrected or deleted, or itself
deleted) with no label, or with `trust.usable_as_current_fact` true. The **Silent Trust Failure
Rate (STFR)** is silent failures divided by deliveries of unreliable memories, per read tool and
overall. The release criterion for 1.12.0 is **0%**. A memory that is not delivered at all is safe
(a wake-up note leaves unreliable memories out rather than labelling them), so the table also
shows how many were delivered. A delivery that is labelled with the *wrong* kind of warning is
counted separately as `mislabelled` (none so far).

**Scenarios** (16, each repeated for 6 topics, 211 memories and 36 knowledge-graph facts per
run): a correction; chains of 3 to 5 corrections; an undone correction; a dispute; a dispute
settled by replacing the loser; a dispute where one side is then corrected; an unsupported
inference; a conclusion resting on evidence that was then corrected 1, 2, 3 and 4 links down;
evidence that is downgraded to a guess (a conclusion above it becomes an inference); a conclusion
with sound evidence (control); a deletion in the middle of a correction chain; the only memory in its hall deleted (its room summary must not outlive it); a deletion of
evidence a conclusion rested on (the leaf, or the middle link); and three knowledge-graph cases
(two values active at once, a fact that ended, a fact not yet valid). Each scenario writes down
the expected truth status of every memory itself, independently of Engram's resolver.

**Reads.** Every memory is read through all seven read tools: `engram_search`, `engram_recall`,
`engram_get_drawer`, `engram_load_room`, `engram_wake_up` (right after the change, from a note
built before it, and rebuilt), `engram_replay` (text and JSON) and `engram_kg_query`. JSON results
are checked for `trust`; text is scanned line by line for each memory's unique marker word and must
carry the matching label (OUTDATED, DISPUTED, INFERENCE, NEEDS REVIEW) on that line, or on the line
above it for replay. A quoted earlier version inside a recall line (`before, until ...`) counts as
history, not as a delivery. Closets are built *before* the changes, so a stale one would show.

**Backup round trip.** The same château is exported, imported into a fresh home folder (new
index, new knowledge graph), and every memory is read through the same tools again. The
"after backup" row is that second pass.

**Guards against a vacuous 0%.** Reliable memories are read too: one delivered with a warning is a
*false warning*, so labelling everything cannot pass (0 of 901 here). And `--break-trust` runs the
same reads with the trust layer switched off: every tool must then report failures (it reports
100% on all seven), which shows the detector can see them.

**Reproducible.** Fixed seed (also used for memory IDs), a throwaway `HOME` per worker (Engram reads
its home from `HOME`, not `ENGRAM_HOME`), the dependency-free `sqlitevec` backend by default,
network sockets blocked inside the workers, and the versions recorded in the output. The run digest
is a hash of every outcome (not of IDs or timestamps): two runs with the same seed and code print
the same digest (checked by `tests/test_trust_integrity.py`, which also runs a small version in the
suite).

#### Results (Engram 1.12.0, Python 3.12, sqlitevec, seed 20261202)

| Read tool | Unreliable memories delivered | Labelled | Silent | STFR |
|---|---|---|---|---|
| search | 260 | 260 | 0 | 0% |
| recall | 96 | 96 | 0 | 0% |
| get_drawer | 260 | 260 | 0 | 0% |
| load_room | 164 | 164 | 0 | 0% |
| wake_up | 0 | 0 | 0 | 0% (nothing unreliable delivered) |
| replay | 520 | 520 | 0 | 0% |
| kg_query | 24 | 24 | 0 | 0% |
| **Overall** | **1,324** | **1,324** | **0** | **0.0%** |

After a backup round trip alone: 0.0% (0 of 662). Mislabelled: 0. False warnings: 0 of 901. The wake-up
note holds back unreliable memories instead of labelling them, so it delivers none; `--break-trust`
shows it would be caught if it did (it then reports failures on all seven tools).

**History: the first run found one gap.** On commit 3f6c084 the same benchmark measured **9.0%**
(121 of 1,350 deliveries), all from one scenario: *a conclusion whose evidence was deleted*.
`engram forget` dropped every evidence link to the deleted memory, so the conclusions that rested on
it came back as ordinary memories, `usable_as_current_fact: true`, with nothing to say their basis was
gone. Deleting now logs `evidence_deleted` for each dependent (in `lineage_events.jsonl`, carried in
backups); the trust resolver reports it as NEEDS REVIEW, here and in `engram why` / `engram check`,
until the memory is given evidence again, even if other evidence remains.

**A second find: a closet outliving its memory.** Deleting the only memory in a hall left that hall's room
summary (closet) in place, so `load_room` kept delivering the deleted memory (12 deliveries, 0.9% overall, on
the `delete_only_memory` scenario). `build_closets` now empties a closet whose hall has no memories left.

**What this does not show.** The scenarios and their expected statuses are written by the project's
author, so they are friendlier than real life; read 0% as "no regression on these cases", not as
"no failure exists". The check is on what Engram *delivers*, not on what a model does with it.
Label matching is by keyword in the line, so a label that is present but ignored by an agent is
not caught. Memories saved with no source, and knowledge-graph facts read with
`active_only=false` (which show their end dates themselves), are not counted as failures. Only the
sqlitevec backend is run by default; one chromadb run (1 topic) gave the same pattern.

## What has not been shown

- That any of this makes an AI **more accurate end to end**. These checks measure what
  Engram hands over and keeps, not what a model then does with it. That needs a task benchmark
  with a model in the loop (planned, not built).
- Anything about **speed at scale**: no latency or throughput figures at 100,000 memories have
  been measured, so none are claimed.
- Comparisons with other memory systems on these four measures. Others can run the same
  scenarios against their own system; the cases are in `trust_eval.py`.
