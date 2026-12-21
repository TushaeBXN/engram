# Changelog

## 1.13.3

- **Pin `tokenizers<1.0` for Python < 3.15.** `tokenizers 1.0.0` removed `enable_truncation`, `enable_padding`, and `encode_batch` used by the ONNX cross-encoder reranker; capping `tokenizers<1.0` keeps reranking working until `tokenizers 1.x` migration is complete.

## 1.13.2

- **Compatibility with newer `tokenizers` releases.** `CrossEncoder` in `engram/reranker.py` now guards `enable_truncation`/`enable_padding` and handles truncation and padding in `score()` when those methods are absent.
- **Lint fix.** Fixed import grouping in `engram/recall.py` (`ruff` `I001`).

## 1.13.1

- **Unified KG conflict detection on save.** `engram_add_memory` now also checks active Knowledge Graph assignment triples via `engram.conflict.detect_text_conflicts()` and returns `kg_conflicts` alongside drawer-level `possible_conflicts` when a new memory contradicts an active KG assignment.

## 1.13.0

- **Compact MCP tool profile (`--profile compact`).** `engram-mcp` now supports `--profile compact` (or `ENGRAM_MCP_PROFILE=compact`) to expose the 10 core memory tools (`engram_recall`, `engram_search`, `engram_add_memory`, `engram_correct`, `engram_wake_up`, `engram_get_drawer`, `engram_why`, `engram_check`, `engram_kg_query`, `engram_status`), cutting MCP tool schema token overhead by ~70% while keeping `--profile full` (all 31 tools) as the default.
- **`O(1)` drawer ID lookups in `Chateau`.** `Chateau` now maintains an in-memory `drawer_id -> path` index updated on save and delete, making `find_drawer()`, `pin_drawer()`, and `Searcher.get_by_id()` constant-time instead of scanning the château directory tree.

## 1.12.1

- **Pinned memories keep full recency boost.** Fixed a ranking bug in `Searcher.search()` where pinned drawers received `recency_boost = 0.0`, allowing brand-new unpinned drawers to outrank pinned ones with the same semantic score. Pinned drawers now receive the maximum recency boost (`decay_factor * decay_max_days`).
- **Exact keyword matches survive auto-recall.** `fuse_rankings()` now marks FTS5 keyword hits with `keyword_match` and `keyword_score`, and `engram.recall.select()` accepts hits that clear the relevance bar via either semantic or keyword score so exact identifiers (e.g. ticket numbers) are not dropped.
- **Faster `SqliteVecBackend` search.** Vectorized cosine similarity with NumPy when installed, with automatic fallback to pure Python when NumPy is unavailable.
- **Fast daemon path for auto-recall hooks.** `engram.recall.recall()` now checks for a running local `engram serve` instance (with a 400 ms timeout and automatic token auth) before falling back to in-process search, avoiding cold-start latency when the daemon is up. Disable with `recall_use_daemon: false`.

## 1.12.0

**Every memory now arrives with its truth status.** Before, search labelled
corrected memories but other read paths did not: fetching a memory by ID,
the wake-up note, room context and replay delivered outdated or disputed
memories as plain text, and recall showed disputes and unsupported
inferences with no label. All of them now go through one resolver
(`engram/trust.py`). Text gets a label (`OUTDATED`, `DISPUTED`,
`INFERENCE, NO EVIDENCE`, `NEEDS REVIEW`), and MCP results get a `trust`
field with `status`, `usable_as_current_fact`, `claim`, `source`, `warnings`
and, where relevant, `current_id` or `disputed_with`. A memory with no
recorded source is not flagged.

**Conflicts are caught when a memory is saved.** Before, a contradiction was
known only if someone marked it. `engram_add_memory` now returns
`possible_conflicts`: current memories in the same wing that are close in
meaning *and* make a competing claim about the same subject (a different
value for the same subject and predicate, a stated change such as "from
SQLite to PostgreSQL", opposite polarity, or a newer date for the same fact).
Each comes with its `kind`, both sentences, the two `values`, a `why`, a
`suggested_action` (`correct`, `dispute` or `unrelated`) and the call for
each choice. The checks are deterministic word rules in
`engram/contradiction.py`: no model, no network. Similarity only picks the
candidates and never makes a conflict on its own, and nothing is linked
until the agent or the user decides. It shares one search with
`possible_updates`, which is unchanged. The review also runs when the memory
is saved with `supersedes` (the replaced memory is left out).

**`engram add`** saves one memory from the command line (wing, room, hall,
`--pin`, `--supersedes`, `--source`, `--ref`, `--based-on`, `--json`) and
prints the possible conflicts with the command for each choice. MCP and CLI
now save through one function, `engram.lineage.add_memory`.

**Nothing built ahead of time repeats a corrected fact.** The wake-up facts
(L1) and room summaries (L2) were only rebuilt by hand, so after a
correction they kept serving the old fact. They now rebuild themselves when
a correction, dispute or evidence link changes. L1 keeps only facts usable as
current facts, and room summaries leave out replaced memories and label the
rest.

**A conclusion whose evidence was deleted says so.** Deleting a memory
(`engram forget`, `engram_delete_drawer`) dropped every evidence link to it,
so conclusions that rested on it came back as ordinary memories with nothing
to say their basis was gone (found by `benchmarks/trust_integrity.py`). The
deletion is now logged for each of them (`evidence_deleted`), they are
labelled `NEEDS REVIEW` with `usable_as_current_fact` false, even when other
evidence remains, `engram why` and `engram check` list them, and conclusions
above them follow. The note clears when the memory is given new evidence.
Backups carry it.

**A deleted memory no longer comes back from a room summary.** Deleting the
only memory in a hall left that hall's closet in place, so `engram_load_room`
kept delivering it (found by `benchmarks/trust_integrity.py`). Rebuilding a
room now empties a closet whose hall has no memories left.

**Correction history is kept.**

- Undoing a correction (`engram supersede <id> --undo`) used to erase the link
  and leave no trace. The two memories are now marked as disputed until
  someone decides, and the undo is logged with its reason.
- Removing a dispute, changing a memory's source and deleting a memory are
  logged too, in `lineage_events.jsonl`. `engram history` and `engram_history`
  show the log, and backups carry it.
- Deleting the middle of a chain (A replaced by B replaced by C) used to make
  A current again. A is now linked to C and stays outdated.
- When a disputed memory is corrected, the dispute moves to the correction
  instead of vanishing.

**Destructive tools ask first.** An agent could delete a memory, undo a
correction, remove a dispute or evidence link, or end a knowledge-graph fact
in one call, and ending a fact or removing an evidence link left no trace.
Now `engram_delete_drawer`, `engram_supersede` and `engram_link` with
`undo`, and `engram_kg_invalidate` return a preview of what would change
(`"preview": true`, `"would": {...}`) and change nothing, unless called with
`confirm: true` and a `reason` (a confirm without a reason is refused). Every
change they make is logged in `lineage_events.jsonl`: deletions now always
(before, only when the memory had links), with the reason, where it was filed
and what lost it as evidence, but never its text; knowledge-graph
invalidations (`kg_invalidated`, with each triple's previous end) and removed
evidence links (`unlinked`) for the first time. A source change also keeps
the reference it replaced. The CLI gains `--reason` on `engram forget` and
`engram kg invalidate`.

*Changed in what the tools accept:* these four tools take two new
parameters, `confirm` and `reason` (`engram_delete_drawer` and
`engram_kg_invalidate` had no `reason` before). An agent that calls them
the old way gets a preview instead of the change. To keep one-call deletes for
such agents, set `"confirm_destructive": false` in `~/.engram/config.json`:
`confirm` and `reason` become optional, the change is still logged, and
`confirm: false` still previews.

**Evidence problems are followed all the way down.**

- A decision two links above a corrected measurement is flagged; before, only
  direct evidence was checked.
- A conclusion that rests only on unsupported AI inferences is treated as an
  inference, not as supported.
- `engram check` also reports knowledge-graph facts with two current values,
  and inferences relabelled as a record with no reference.

**A benchmark for it.** `benchmarks/trust_integrity.py` (Trust Integrity
Benchmark) reads memories back through every read tool after corrections,
disputes, inferences, deletions and a backup round trip, and counts a *silent
trust failure* whenever an unreliable memory arrives without a label. It found
the two deletion problems above; with them fixed the Silent Trust Failure Rate
is 0% on all seven read tools (method and numbers: `benchmarks/TRUST.md`).

**Smaller fixes**

- The knowledge graph rejects dates it cannot read, and compares times as
  instants, so `2026-04-09T10:00Z` and `2026-04-09T12:00+02:00` are the same
  time. `engram_kg_query` and `engram_kg_timeline` mark values that conflict
  with another current value.
- Typed-memory validation matches whole words: "deciding" is no longer a
  decision, and "not decided yet" is not accepted as one. A typed
  memory's source now reaches `engram why`.

Recall is a little slower (74 → 89 ms at 2,000 memories), and `engram check`
is faster (4.3 → 2.5 s).

## 1.11.0

**`engram ui` now shows your real memory.** The page used to be a separate notes
app that kept its notes in the browser and never looked at `~/.engram/`. It is
now a live map of the château: wings are clusters, rooms are points (bigger
holds more, brighter was touched recently), a search lights up the rooms it
found, and opening a memory shows its source, the evidence it rests on, its
earlier versions and why search ranked it. You can save, pin and correct from
the page, and a health button lists what `engram check` finds. Notes written in
the old page are offered a one-click move into memory. The page loads nothing
from the internet (the old one fetched fonts and a script from two outside
sites), is served with a strict Content-Security-Policy, and goes through the
same local-only checks as `engram serve`. The old command also served every
file in Engram's install folder; it now serves the page and nothing else.

**Privacy and safety**

- `engram mine` and the Claude Code save hook no longer ingest credential files
  (`.env`, private keys, `.npmrc`, `.netrc`, `credentials.json`, Terraform state
  and similar), whatever the redaction setting, and skip links that lead out of
  the folder being mined. Previously `.env` files were mined as facts.
- `~/.engram` is made readable by its owner only (0700), and files Engram
  writes are created 0600. Before, other accounts on the same computer could
  read your memories wherever home folders are world-readable.
- The FAISS backend stores its metadata as JSON, not pickle. An old
  `metadata.pkl` is read once with an unpickler that refuses all code, then
  replaced.
- The reranker model is downloaded at a fixed revision and each file is checked
  against its SHA-256; a download that doesn't match is refused.
- The MCP server no longer sends Python stack traces (which contain file paths)
  to the client; they go to stderr.
- Text that an agent app inserts into its transcripts (`<system-reminder>`
  blocks, command echoes, compaction summaries) is no longer saved as memory
  when mining Claude Code sessions. It was crowding real memories out of
  recall and replaying an app's instructions to later sessions.

**Reliability**

- The ChromaDB index is now locked across processes as well as threads, so the
  MCP server, the hooks and `engram mine` take turns instead of writing at
  once (an interrupted, interleaved write is how an index gets corrupted). The
  lock is released by the operating system if a process dies, and nothing waits
  on it for more than 30 seconds.
- An unreadable vector index is no longer silent. Search used to return
  nothing; it now says once that the index needs `engram reindex` and answers
  from the keyword index meanwhile.
- `config.json`, backup imports, the recall state and the settings files that
  `engram connect` and `engram install-hooks` edit are written atomically, so a
  crash can't leave half a file. A `config.json` that can't be parsed is
  reported instead of being ignored.
- Files whose 512th byte falls inside a multi-byte character are no longer
  mistaken for binary and skipped by `engram mine`.

## 1.10.5

**`engram forget` deletes a memory for good.** It first shows what would change
(a memory that had been replaced becomes current again, and anything resting on
it loses that evidence). With `--yes` it removes the memory, its search entries,
its provenance record and every correction, conflict and evidence link that
mentioned it. The MCP delete tool now cleans up the same links. Found when a
test run left fictional preferences in a real memory.

## 1.10.4

**Saved preferences are no longer crowded out of a big index.** A live test with
a 10,778-chunk index (mostly a companion app's own chat logs) still missed a
saved preference: the words of an everyday request ("work", "tomorrow", "go")
matched the logs better, so the preference never reached the top results that
recall looks at. Recall now also searches the `preferences` hall on its own,
and the best matching preference keeps one of the note's slots when
conversation chatter would fill them all. In `trust_eval.py`'s `preferences`
part, with the 6 preferences buried in 2,500 chatty notes, it finds 4 of 9
questions (1.10.3: 2 of 9); false alarms are unchanged (3 of 12, caused by the
chatter). `--crowd N` changes the number of chatty notes.

## 1.10.3

**Saved preferences are found when you ask for a choice.** In a live test the
companion app had "Brian's favorite bakery is Rosewater Bakery and he always
gets the lemon scone" saved, and "I'm picking up pastries before work
tomorrow. Where should I go, and what should I get?" found nothing: that
question scores 0.205 against the preference, under the 0.30 bar for facts,
because a request for a choice rarely repeats the preference's words.
Memories in the `preferences` hall now need only
`recall_preference_min_relevance` (0.20). On `trust_eval.py`'s new
`preferences` part (6 preferences, 9 questions that should find one, 12 that
shouldn't), auto-recall finds 6 of 9 instead of 2 of 9, with one false alarm
either way ("where should I park downtown tomorrow?"). It still misses
questions that need reasoning (vegetarian -> choosing a restaurant); the
setting can be raised or lowered, and 0.30 restores the old behaviour.

## 1.10.2

**A recalled correction now says what it replaced, and why.** Found by running a
companion app through a live "I changed my coffee order" conversation: asked
"what was my old order, and why did it change?", the recall note showed only
the new order, so the model had to go and look the history up (and, in that
run, got lost doing so). A recalled memory that replaced another now carries
a short `(before, until <date>: <reason>: "<old text>")` tail, unless the old
version is already listed in the same note. Costs about 30 tokens, and only
for corrected memories.

## 1.10.1

**Claims checked against the code; the gaps fixed.** `benchmarks/trust_eval.py`
([results](benchmarks/TRUST.md)) measures corrections, the size and accuracy
of the notes handed to a model, and crash safety, and it found three problems:
- **A crash could silently lose a memory.** Memory files were written in
  place, so a write cut off part-way left a file that reading skipped without
  a word (10 of 40 forced crashes with large memories). Every file that holds
  a memory (memories, wings, rooms, summaries, tunnels, provenance, agent
  profiles, identity) is now written to a temporary file and renamed into
  place. `engram audit` reports unreadable memory files, and `audit --fix`
  removes interrupted-write leftovers older than an hour (never a memory).
- **The wake-up note was not ~170 tokens.** It measured 459 on a test set,
  and chose facts in folder order. It now uses pinned facts first, then the
  newest, skips corrected ones, and stays within `l1_budget_tokens` (120).
- **Auto-recall's relevance bar was too high.** At 0.35 it answered 15 of 20
  test questions, at 0.30 it answers 17 with no more false alarms
  (`recall_min_relevance` default 0.35 -> 0.30; the table is in TRUST.md,
  set from a small author-written test, so check it on your own memories).
- Wording: dropped "never forgets" as a tagline; the line count is about
  10,000; the README states that the LongMemEval and LoCoMo scores are not
  held-out and that raw search alone scores 96.8%;
  `BENCHMARKS.md` marks the latency and throughput goals as not measured.

## 1.10.0

**Engram for apps without MCP, other languages, and clearer errors.**
- **`engram serve`**: a local web API (`GET /openapi.json`, `POST /v1/tools/<name>`)
  with the same tools and rules as MCP, for Open WebUI, n8n and scripts.
  Strict by default: localhost only; without a token it refuses requests
  with a foreign `Origin`, a cross-site `Sec-Fetch-Site`, a non-localhost
  `Host` (DNS rebinding) or proxy headers; JSON-only POSTs, 1 MB bodies, no
  CORS headers, internal errors name only the error class. Listening on any
  other address always requires a token (`~/.engram/server/token`, mode
  0600, created on first use, its contents never printed, compared in
  constant time). Uses only the standard library.
- **Argument checks for every tool** (MCP and web): a wrong type, a value
  outside the allowed list, a missing required parameter or a misspelt one
  now returns an error that names the parameter (MCP code `-32602`) instead
  of a Python traceback. `"5"` for a number and `"false"` for a boolean are
  converted.
- **Embedding server.** Set `embedding_api_url` and `embedding_api_model`
  to use LM Studio, Ollama, llama.cpp, vLLM or any `/v1/embeddings` server
  (for other languages or larger models), then run `engram reindex`. The
  server must be on this computer or your network unless
  `embedding_api_allow_remote` is true, since memory text is sent to it.
  Each server and model gets its own index (your default index and your
  memories are never touched), and a server that is down is an error, not
  "no results". Works with the `chromadb` backend.
- `engram reindex` rebuilds the search index from the stored memories.
- `skills/engram/SKILL.md`: an agent skill (`npx skills add TushaeBXN/engram`)
  teaching recall, saving, correcting and explaining.
- Fix: the `sqlitevec` backend and the knowledge graph can be used from the
  web server's worker threads.

## 1.9.0

**Memories can explain themselves.**
- **Evidence links.** `engram link A based_on B` (B is evidence for A) and
  `A derived_from B` (A was inferred from B), stored in
  `chateau/relations.json`. `contradicts` and `supersedes` (or `updates`)
  use the existing correction ledger, so there is one vocabulary for every
  relationship. Links are checked: no missing memories, no evidence that
  leads back to itself, and repeating a link changes nothing.
- **Sources.** Every memory can say where it came from: `user`, `primary`,
  `secondary`, `tool` or `inference`, plus a citation or URL
  (`engram source`, or `source`/`source_ref` when saving). Older memories
  show "not recorded"; nothing is guessed. A correction keeps the old
  memory's source unless told otherwise.
- **`engram why <id>`** explains a memory: source and date, record or
  inference, the evidence tree (and whether any of it was since corrected or
  disputed), earlier versions with the evidence *they* rested on, what rests
  on this memory, conflicts, and with `--query` its rank and score parts.
- **`engram check`** lists what needs review: conclusions whose evidence was
  corrected or disputed, inferences with no evidence, unresolved conflicts,
  broken links. It never changes anything; an outdated position keeps the
  evidence it had.
- MCP: new tools `engram_link`, `engram_source`, `engram_why`, `engram_check`
  (31 tools); `engram_add_memory` takes `source`, `source_ref`, `based_on`
  and `derived_from`, and `engram_correct` takes `source` and `based_on`
  (all checked before anything is saved). The connect instructions tell the
  AI to record sources and evidence and to call `engram_why` before relying
  on a conclusion.
- Backups carry sources and evidence links (`relations`; backups from
  earlier versions import unchanged). Drawers without a source are written
  exactly as before, so older Engram versions read them unchanged.

## 1.8.0

**Engram for any AI app, not just Claude Code.**
- `engram connect <app>` adds Engram's MCP server to Claude Desktop, Cursor,
  Windsurf, VS Code (Copilot agent mode), Gemini CLI or Codex CLI, editing
  that app's own settings file (keeping everything else, with a `.bak`
  backup; running it again changes nothing). `engram connect all` does every
  installed app; `engram connect` lists them. Zed and LM Studio get the
  snippet to paste. The server runs with the Python that has Engram, so PATH
  doesn't matter.
- **Memory guidance for every client.** On connect, the MCP server now sends
  `instructions`: check memory (`engram_recall`) before answering anything
  that depends on past work, save decisions, and correct rather than
  contradict. Clients that pass server instructions to the model get Engram's
  "remember first" behaviour without a hook.
- New MCP tool `engram_recall`: the same filtered, project-aware recall the
  Claude Code hook uses, for any app (27 tools).

## 1.7.1

**Project-aware memory for Claude Code.**
- Auto-save and pre-compact now file memories under the project you're
  working in (the git repository's name, or the folder's), instead of one
  `default` wing, unless `ENGRAM_WING` is set. A `projects` setting maps
  folders to wings by hand.
- Auto-recall searches the current project first; memories from other
  projects appear only above `recall_other_min_relevance` (0.55). Memories
  already in `default` stay eligible. `engram recall --cwd FOLDER` previews it.

**Fix: hooks that silently did nothing.** The auto-save and pre-compact hooks
needed an `engram` command on PATH, which installs into a virtual environment
don't provide, so they exited without saving. `engram install-hooks` now
passes the Python that has Engram (`ENGRAM_PYTHON`), the hooks call
`python -m engram`, and re-running `engram install-hooks --apply` replaces
older Engram hook entries while keeping all your other hooks.

**MCP registry metadata.** `server.json` and the `mcp-name` marker in the
README let Engram be listed in the official MCP registry; a new
`engram-chateau` command starts the MCP server for clients that run the
package by name (`uvx engram-chateau`).

## 1.7.0

**Auto-recall for Claude Code** (`engram.recall`). A `UserPromptSubmit` hook
searches Engram each time you send Claude a message and, only when something
clearly matches, adds a short note to Claude's context: up to 3 memories
(`recall_max`), each trimmed, with where and when they're from, current
versions first and outdated ones labelled. It adds nothing when nothing
clears `recall_min_relevance` (0.35 meaning similarity), never repeats a
memory within a Claude session, skips short messages and slash commands,
never shows wings in `recall_exclude_wings` (default: `library`), and any
error simply adds nothing. About a second per message once warm. Each run is
logged to `~/.engram/recall.log` (counts and timing, not your text) so you
can judge whether it helps. Turn it off with `"recall": false`.

**Easier hook setup.** `engram install-hooks --apply` adds the auto-recall,
auto-save and pre-compact hooks to `~/.claude/settings.json` itself, keeping
your other settings and a `.bak` copy; running it again changes nothing.
`--no-recall` leaves auto-recall out. The recall hook runs with the same
Python that has Engram, so PATH differences can't break it. New:
`engram recall "message"` previews what Claude would be given, and an
`engram-recall` console script.

## 1.6.0

Memories can now be corrected, and Engram keeps track of which version is
current. The model stays the same: Engram does not decide on its own that one
note contradicts another. The agent or person using it records that decision,
and Engram keeps the links sound and makes search and history use them.

**Corrections and lineage** (`engram.lineage`).
- `engram correct <id> "new text"` (MCP: `engram_correct`) saves a
  correction in the same wing/room/hall and marks the old memory superseded.
- `engram supersede <old> <new>` (MCP: `engram_supersede`) links two stored
  memories, and `--undo` reverses that.
- `engram_dispute` marks two memories as conflicting, undecided.
- Links live in `<chateau>/lineage.json`. Every memory without a link is
  current, so existing data needs no migration.
- **Search is history-aware.** Each result has a `status` (`current`,
  `superseded` or `disputed`). An outdated memory is still returned, directly
  below its current replacement, with `superseded_by`, `current_id`,
  `replaced_at` and `reason`. If search found only the old memory, its
  replacement is added above it. Without any links, results are unchanged
  apart from `status: "current"`.
- `engram history <id>` (MCP: `engram_history`) shows a memory's status and
  the whole replacement chain, with dates and reasons.
- **Rules that keep history sound.** A memory is replaced by at most one
  other; only a current memory can be a replacement, so there are no cycles.
  Repeating a link or a correction is a no-op. Each change is a single atomic
  file replace under a lock. A correction whose link is refused removes the
  memory it just saved.
- `engram_add_memory` lists `possible_updates`: existing memories in the same
  wing the new one may replace. This is only a hint; nothing is linked until
  the agent says so. It also accepts `supersedes` and `reason`.
- `engram search` shows a short ID column and labels outdated, current and
  disputed memories. Commands accept a unique ID prefix of 4 or more characters.

**Backup and restore** (`engram.backup`).
- `engram export FILE[.gz]` writes every drawer (IDs, timestamps, tags, pinned
  state), wings, rooms, closets, tunnels, the lineage ledger, provenance, the
  knowledge graph, identity, and agent profiles and diaries to one JSON file.
- `engram import FILE` checks the whole file first: format version, names,
  duplicate IDs, clashes with stored memories, and that the merged lineage is
  sound. If anything fails, nothing is written. It then restores and rebuilds
  the search indexes.
- Re-importing is safe: identical items are skipped. `--dry-run` reports
  without writing; `--overwrite` replaces memories whose content differs.
- The format is documented in `docs/backup-format.md`.

**Compatibility.**
- Existing search, save and Python API calls behave as before, and the MCP
  server keeps its 22 tools (now 26).
- `Drawer.from_dict` ignores fields it doesn't know, so drawers written by a
  newer Engram still load.
- The `provenance/` folder is no longer listed as a wing.

## 1.5.2

**`engram-mcp` command.** Installing Engram now also installs `engram-mcp`,
which starts the MCP server. Connecting Claude Code is one line that works
however Engram was installed (pip, pipx or uv tool):
`claude mcp add engram -- engram-mcp`. `python -m engram.mcp_server` still
works.

**README rewritten** for people trying Engram for the first time: what
problem it solves, a real before-and-after example, a two-minute install, and
the benchmarks in plain terms. It now says up front that the embedding model
(about 80 MB) downloads on first use.

## 1.5.1

**Keyword index on by default.** `keyword_search` now defaults to `true`.
Measured on LongMemEval with the 1.5.0 code (`--hybrid --temporal
--preferences --keywords`): R@5 0.988 (1.4.0 default: 0.982), R@10 0.998,
R@1 0.900, with no question type worse. That matches the 1.4.0 default plus
the local reranker on R@5, without the reranker. On LoCoMo it gives R@10
0.921 and R@5 0.849. The index is built from your existing memories the
first time Engram starts after upgrading. Set `"keyword_search": false` in
`~/.engram/config.json` to turn it off. Code that builds its own backend with
`get_backend()` (rather than `backend_from_config()`) is unchanged.

## 1.5.0

Ideas adapted from [Hindsight](https://github.com/vectorize-io/hindsight),
kept local and LLM-free.

**Dates in questions.** "What happened in June?", "on May 8", "8 May 2023",
"in 2022" now steer the time boost the way "two weeks ago" already did
(`engram.temporal`). On by default as part of `temporal_weight`. LoCoMo R@10
rises from 0.874 to 0.901 with no other change.

**Keyword index (opt-in).** `"keyword_search": true` adds a full-text index
(SQLite FTS5 with BM25, part of Python; no download) next to the vector
index, kept in sync on every write and built from existing memories on first
use. Search runs both and merges them with reciprocal rank fusion. LoCoMo
R@10 0.921 and R@5 0.849 (other systems' hybrid setups report 0.889 / 0.837). Off until it
is measured on LongMemEval too. Both benchmark runners gained `--keywords`.

**Secret redaction (opt-in).** `"redact_secrets": true` replaces API keys,
tokens, private keys and `password=`-style values with `[REDACTED:<kind>]`
before a drawer is saved or indexed (`engram.redact`).

Internals: `backend_from_config()` builds the CLI/MCP/watcher backend in one
place; the MCP server, file miner and plugin import now index the saved
drawer text.

## 1.4.0

**98.8% R@5 on LongMemEval and 88.7% R@10 on LoCoMo with the optional local
reranker, no LLM and no API** (out of the box: 98.2% and 87.4%).
`engram setup-reranker` downloads the model once and turns it on;
`engram setup-reranker --disable` turns it off. It stays off by default, so
existing installs and apps behave exactly as before.

**Optional local reranker** (`engram.reranker`, off by default). A small
cross-encoder (ms-marco-MiniLM-L-6-v2, ONNX) re-reads the top results next to
the query and reorders them. It runs on onnxruntime and tokenizers, which
ChromaDB already installs: no PyTorch, no API key, nothing leaves the machine.
Turn it on with `"reranker": true` or `engram search --rerank`; the model
(~90 MB) is downloaded once to `~/.engram/models/` on first use, and never
while the reranker is off. If it cannot be loaded, search continues without
it. Both benchmark runners gained `--rerank`. On LoCoMo it raises R@10 from
0.874 to 0.887 and R@5 from 0.783 to 0.828 (other systems' hybrid setups report
0.889 / 0.837). Off by default.

**API contract tests** (`tests/test_public_api.py`) pin the Python calls apps
such as the Amy companion build on.

**LoCoMo benchmark.** `benchmarks/locomo_bench.py` replaces the old stub:
session recall@k over all 1,986 LoCoMo questions, computed the way other
systems' runners do. Engram scores R@10 0.874 with its defaults (0.844 with
semantic search alone; other systems report 0.603 raw and 0.889 hybrid).

## 1.3.0

**98.2% R@5 on LongMemEval (R@10 99.2%), with no AI model.** Two new search
signals, both on by default, raised the score from 97.4%:

- **Temporal boosting** (`temporal_weight`, default 0.4): when a query names
  a time ("two weeks ago", "last month", "yesterday"), memories dated near it
  get a boost (`engram.temporal`).
- **Preference summaries** (`preference_summaries`, default on): user
  messages that mention a preference, habit, concern or plan ("I prefer…",
  "I've been struggling with…", "I'm thinking about…") get a short "User has
  mentioned: …" summary indexed alongside them, so a later question on that
  topic finds the message. The stored drawer is unchanged
  (`engram.preferences`). Applies to conversations mined from now on;
  re-mine older ones to add summaries.

The benchmark runner gained `--temporal` and `--preferences`, and messages
now carry their session's date. 1.3.0 also contains everything listed under
1.2.0, which was never published to PyPI.

## 1.2.0

**Installs on any Python 3.9+.** ChromaDB depends on onnxruntime, which has no
build for Python 3.15 yet, so `pip install engram-chateau` failed there with a
`ResolutionImpossible` error (pip backtracked into old ChromaDB releases).
ChromaDB is now skipped on Python 3.15+, and Engram falls back to its built-in
sqlitevec backend with a one-line notice when ChromaDB is not installed. On
Python 3.9–3.14 nothing changes. The ChromaDB requirement now starts at 1.0.

**Faster indexing.** The embedding model is loaded once instead of on every
write, and drawers are indexed in batches: about 5.5× faster mining
(292 → 53 ms per message).

**Hybrid search, on by default.** Search results that share the query's
keywords get a boost (`hybrid_weight` 0.3). On LongMemEval it raised R@5 from
0.968 to 0.974 and made no question type worse. Turn it off with
`engram search --no-hybrid` or `"hybrid_weight": 0` in `~/.engram/config.json`.

**LongMemEval results published.** R@5 0.974 and R@10 0.988 on all 500
questions with the default setup (local embeddings, no LLM), against 0.966
reported by another system's raw mode; see `benchmarks/BENCHMARKS.md`. The runner gained `--hybrid`, `--resume`, and a
fix for long runs that crashed (thread exhaustion) or lost recall (reused
ChromaDB collections).

## 1.1.0

First release on PyPI as `engram-chateau`: verbatim drawers, chunked
indexing, working Claude Code hooks (`engram install-hooks`), safe ES
shorthand, ChromaDB filter fixes, path-traversal protection and the
LongMemEval runner.
