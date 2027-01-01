# Hub manual

A hub gives an agent a place to look up what the owner said, what other people reported and where each claim came from. Suppose Sam Reed sends a note about ordering seeds. The note is a **source**. The garden is a **subject**. A dated **record** on that subject might say that Sam will order peas. It cites the version of the note that supports it. An agent can follow the citation to check the wording.

The hub keeps pages and records in Git. It keeps a queue and a search index in a separate state folder. Capture programs save sources and offer them to the queue. The librarian reads each version and files records or gives a reason to skip it. A separate open list tracks what needs attention.

Use this guide for setup, reading and repairs. Choose what goes in the hub in [Sources](sources.md).

## Machine setup

Install Git and uv. On macOS, `xcode-select --install` supplies Git. Configure a Git name and email for commits. Run these commands from the checkout.

```sh
uv sync --extra capture --extra vectors --extra host --frozen
export PATH="$PWD/.venv/bin:$PATH"
hub --help
```

uv uses the pinned Python and locked packages. The core needs Python 3.11.5 or later. Choose `capture` for the source adapters, `vectors` for embedding search and `host` for the connector. For core commands alone use `uv sync --frozen`.

Put Gitleaks on PATH for capture and owner corrections. Capture scans files before staging them. To scan other commits, install a pre-commit hook in the hub repository. Check that scheduled jobs can find the same tools as your shell.

For vector search, choose a server that accepts batches of text. For example, install Ollama, run `ollama pull embeddinggemma:300m` and start `ollama serve`. Set the service to start at login if scheduled jobs use it. Try a keyword search before adding vectors so you can check each step separately.

### Private names in a fork

To check changes to a public fork, generate rules outside the checkout. Run this in the code repository once the hub has people in it.

```sh
.venv/bin/python scripts/private-names-rules --hub /path/to/hub.toml --allow "Owner Name" > /path/to/rules.toml
git config hub.privateNames /path/to/rules.toml
lefthook install
```

Use `--word` to add a name such as Garden. Regenerate the rules when the people list changes. The commit hook checks staged edits. The push hook checks outgoing commits and messages.

## A new hub

The `setup-hub` skill asks the setup questions and writes both `hub.toml` and `brief.toml`. Give it the owner's name, the agent's name, a time zone and the areas they want to keep separate. For a Hermes profile, install the distribution with `hermes profile install /path/to/hubcore/profile --name garden`. Point `HUB_CORE` at the checkout for the profile scripts.

For manual setup, start with this file or edit a copy of [hub.toml.example](../profile/hub.toml.example). Replace the paths and choose a branch. Use an empty folder for the hub and a private folder outside it for state.

```toml
[hub]
name = "garden"
root = "/path/to/garden"
state = "/path/to/state"
branch = "main"
timezone = "Etc/UTC"

[owner]
name = "Owner Name"
agent = "Garden Guide"

[scopes]
names = ["garden", "volunteering"]

[scopes.roots]
garden = "Community garden"
shared = "Shared notes"
```

Run the following from a shell with the virtual environment on PATH. The examples in both guides use `HUB_SETTINGS`. You can also pass `hub --settings /path/to/hub.toml status`.

```sh
export HUB_SETTINGS=/path/to/hub.toml
hub init
hub subjects
hub status
hub health
```

`init` prepares the Git repository, queue, index and root pages. You can repeat it after adding a scope. Check that `subjects` lists a root for each area. `status` prints queue counts as JSON. A healthy hub prints nothing for `health`.

Try one source before setting up a schedule. Save a note as `sources/seed-order.md` under the hub root. Write “Sam Reed will order peas on 1 June.” Commit the file in that repository. Set up a [writer](#the-librarian-and-its-models) before running intake.

```sh
hub enqueue --family notes --source-id notes:seed-order --path sources/seed-order.md --scope garden
hub intake --limit 1 --stats
hub index
hub search "order peas"
```

Open the returned path with `hub read PATH`. If you find the note but no record, inspect `hub status` and the intake result. Search covers source text even when the writer skips it.

## Core settings

All tables after the first three are optional unless you enable a feature that needs them. “Required” means supply the value in that table. “None” means you can omit the key. Examples show TOML values. Use absolute paths for programs and private files. Use relative paths inside the hub for content trees.

**[hub], [owner] and [scopes]**

| Setting | Default | Example | Use |
| --- | --- | --- | --- |
| `hub.name` | Required | `"garden"` | Short ID. Start with a letter or digit. Dots, underscores and dashes are allowed. |
| `hub.root` | Required | `"/path/to/garden"` | Git working tree. |
| `hub.state` | Required | `"/path/to/state"` | Queue, indexes and locks outside the working tree. |
| `hub.branch` | Required | `"main"` | Branch for hub commits. |
| `hub.timezone` | Required | `"Etc/UTC"` | IANA time zone for local days and nightly work. |
| `hub.brief` | None | `"/path/to/brief.toml"` | Absolute path to [prompt section choices](#the-brief). |
| `owner.name` | Required | `"Owner Name"` | Name used to identify the person the hub serves. |
| `owner.agent` | Required | `"Garden Guide"` | Name of the agent that reads for them. |
| `scopes.names` | Required | `["garden"]` | Areas to create. The hub adds `shared` automatically. |
| `scopes.roots` | Scope names | `{garden = "Garden notes"}` | Choose a title for each root page. |

A scope groups related subjects. A source in a named scope can file under its own subjects and shared subjects. The shared root is reserved for shared sources. Its root takes records with no closer match. A shared source can file in any scope. Give each record at a root a topic so the librarian can group it with later records.

The hub uses keys such as email domains and channel IDs to place a source. A key on a root or a known subject can settle the scope. A name can also match a scope or a `name:` key. A new named party can get a scope of its own. If keys disagree or give no answer, the writer gets a shared source. Give an area the keys that belong to it, so its mail and channels land there: `hub subjects --type root` lists the root IDs, and `hub subject attach ROOT_ID --key domain:garden.example` adds one.

**[layout], [queue] and [health]**

| Setting | Default | Example | Use |
| --- | --- | --- | --- |
| `layout.sources` | `"sources"` | `"captures"` | Folder for filed sources. |
| `layout.records` | `"records"` | `"entries"` | Dated files of statements and quotes. |
| `layout.subjects` | `["subjects"]` | `["pages", "people"]` | At least one subject directory. |
| `layout.documents` | `"documents"` | `"files"` | Generated page for each shared file. |
| `queue.max_attempts` | 4 | `3` | Failed reads before a version needs attention. |
| `health.due_hours` | 24 | `12` | Age in hours at which due work triggers a warning. |
| `health.gaps` | {} | `{meeting = "4d"}` | Maximum silence per source family. Use whole hours or days. |

### Search

Run `hub index` after edits. Try `hub search peas --scope sources --k 5`. A scope here is a folder prefix or one file. Use `--earlier` to include prior document versions and `--as-of 2026-06-01` for a ranking date.

**[search] and [search.ranking]**

| Setting | Default | Example | Use |
| --- | --- | --- | --- |
| `search.same_document` | `['\.part-\d+']` | `['-copy-\d+']` | Group paths by removing regex matches. |
| `search.folders` | Layout sources, records and all subject folders | `[{path = "notes", kind = "page"}]` | Replace the full list of indexed folders. |
| `search.folders.path` | Required per row | `"notes"` | Folder under the root. |
| `search.folders.kind` | Required per row | `"page"` | Hit label. The built-in labels are `source`, `record` and `page`. |
| `search.ranking.recency_half_life` | 0 | `30` | Days for the bonus to halve. Set both this and the weight above zero to enable it. |
| `search.ranking.recency_weight` | 0 | `0.2` | Strength of the date bonus. |
| `search.ranking.candidates` | 50 | `80` | Number of candidates to consider for ranking. |

Ranking keys go in `[search.ranking]`. Repeat `[[search.folders]]` to index several trees. If you choose your own list, include every folder you want to search. Add the following table to enable vector search. Run `hub index` and then `hub embed`. Repeat the embedding step after indexing changes.

**[search.vectors]**

| Setting | Default | Example | Use |
| --- | --- | --- | --- |
| `endpoint` | Required | `"http://127.0.0.1:11434/api/embed"` | HTTP endpoint for embeddings. |
| `model` | Required | `"embeddinggemma:300m"` | Model served there. |
| `query_prompt` | Required | `"query: {q}"` | Format a search string with `{q}`. |
| `document_prompt` | Required | `"{title} {text}"` | Format each chunk with both fields. |
| `chunks_per_file` | 60 | `30` | Maximum chunks to embed per file. |

The endpoint receives `{"model":"embeddinggemma:300m","input":["peas"],"truncate":true}` and returns one vector per input in `{"embeddings":[[0.1,0.2]]}`. Keep the vector width constant. Changing the model or document format resets vectors on the next embed pass. Search combines keyword and vector ranks. If the service fails, check the note on the keyword results.

### Reading and citations

`hub resolve garden` lists candidates. Open the chosen path with `hub read PATH --offset 1 --limit 40`. The core reads from line one in windows of 400 lines. For a document add `--version HASH` and `--view text`, `source` or `image`. `hub related garden` follows links. `hub timeline ID --since 2026-01-01 --until 2026-01-31` includes both dates.

For agent access use `hub-read --settings /path/to/hub.toml search peas` or launch the read-only MCP server with `hub-reader --settings /path/to/hub.toml`. The host confines reads to the hub and refuses dot paths and `_pending`. Use `hub-read --settings /path/to/hub.toml list sources` to browse and `header sources/seed-order.md` to inspect a header.

Subject pages and timelines list mentions from the search index, newest first, with the title each record was filed under. Run `hub index` after filing. The statement must contain the title or an alias as whole words, ignoring case, or those of a subject folded into this one. People require a full name. Single words shorter than five characters are skipped. Records filed under a subject whose own title or alias holds the name, a namesake or a longer title, are left out. A timeline prints without mentions, with a line on stderr, when the index cannot be read. The source version must qualify for filing under the subject. If its scope is unavailable, both subjects must have the same scope.

For citations into saved revisions see [reader settings](sources.md#settings-for-hubs-with-older-files).

**[reader] and [host]**

| Setting | Default | Example | Use |
| --- | --- | --- | --- |
| `reader.records` | 0 | `6` | Matching records beside search hits. |
| `reader.latest` | 0 | `20` | Recent records at the start of a subject. |
| `reader.mentions` | 10 | `5` | Newest records filed elsewhere that name the subject. Set to 0 to hide them. |
| `reader.documents` | 0 | `5` | Recent documents on a subject. |
| `host.refused` | [] | `["private"]` | Extra path prefixes to exclude. |
| `host.night_log` | `hub.state/nightly.jsonl` | `"/path/to/log/night.jsonl"` | Nightly results file. |

## The librarian and its models

Pass the prompt on stdin. Print the requested JSON on stdout, diagnostics on stderr and exit zero on success. Put each command argument in its own list element. The prompt writes the `@` of a reference in a source as `＠`; quote it as you see it, and the hub changes it back.

When the prompt asks for records, `HUB_REPLY_SCHEMA` in the command's environment holds the reply's shape as a JSON Schema. It is empty for other prompts. Pass it to a model that can follow one, or ignore it: the hub checks every reply either way.

`hub-claude` runs `claude` and passes the schema with `--json-schema`. It defaults to `--model claude-sonnet-5-5`, `--effort high` and `--timeout 900`. `--claude-bin /path/to/claude` selects a binary. `--addendum /path/to/rules.md` adds instructions. `--usage-log /path/to/log/usage.jsonl` saves usage per call.

### The brief

Set `brief = "/path/to/brief.toml"` under `[hub]` to use a custom brief. At the top, set `party = "sponsor"` to choose what the prompts call a group outside the owner's own that a matter can belong to. The default is `"sponsor"`. Use the same word throughout the brief. Set `kinds = ["project", "trip"]` there to give subjects more types than `project`; the nightly pass chooses among them, so say in `[nightly] subject` when to use each.

Choose the prompt by its filename in `src/hubcore/prompts/`. For example, edit `[writer]` for `writer.md`, `[nightly]` for topic decisions, `[sample]` for review, `[open]` for list reading or `[history]` for dated conversations. Each key is the exact name between `<!-- section: NAME -->` and `<!-- end: NAME -->` in that prompt. Its value replaces the section. Leave out a key to keep the packaged words. Set it to `""` to drop that section. An unknown table or key is an error.

```toml
party = "sponsor"

[writer]
# Copy a section name from writer.md in place of NAME.
NAME = "Use the garden name printed in the source."
```

Copy a section name from the prompt in place of `NAME`. `hub prompt` lists every prompt and its sections, and `hub prompt writer` prints one as this hub reads it. A `*` marks a section the brief replaces. The setup skill has two [starting briefs](../.claude/skills/setup-hub/assets) to work from.

### Writers

Run `hub intake` to read due versions. Use `--limit 10` to take a small batch and `--stats` to see the outcome. Calls can run together. The hub publishes one result at a time. A quote has to match the cited text. If a part fails validation, the writer gets the reason and a chance to fix the reply.

**[librarian]**

| Setting | Default | Example | Use |
| --- | --- | --- | --- |
| `command` | Required for intake and nightly | `["/path/to/hub-claude"]` | Default writer and topic reviewer. |
| `model_family` | Unset | `"oak"` | Label the model behind the command. |
| `workers` | 5 | `2` | Maximum parallel calls in this pool. |
| `timeout` | 900 | `600` | Seconds per model call. |
| `part_chars` | 40000 | `20000` | Split long sources near this character count at headings or paragraph breaks. |
| `people_in_map` | `"all"` | `"keyed"` | Limit the people shown to intake using source and participant keys. |
| `fallback` | None | `"reserve"` | Named writer to try on command failure. |
| `read_documents_from` | Unset | `"2025-01-01"` | First local share day to include in document reads. |
| `settle_by_code` | [] | `["calendar:"]` | Skip first reads with these source ID prefixes. The source remains searchable. |
| `writer_prompt` | Packaged writer | `"/path/to/write.md"` | Absolute path for a complete intake template. |
| `nightly_prompt` | Packaged nightly | `"/path/to/review.md"` | Absolute path for the topic template. |
| `writers` | [] | `[{name = "reserve", command = ["/path/to/write"]}]` | Extra writers in match order. |

A family label starts with a lowercase letter or digit and can contain underscores and dashes. Give two wrappers around the same model the same label. The judge uses it to avoid reviewing work by its own family.

**[[librarian.writers]]**

| Setting | Default | Example | Use |
| --- | --- | --- | --- |
| `command` | Required | `["/path/to/read-chat"]` | Writer for these sources. |
| `prefixes` | [] | `["slack:"]` | Take IDs starting with any listed prefix. |
| `name` | None | `"chat"` | Unique name for routing. Supply a name or prefixes. |
| `model_family` | Unset | `"elm"` | Family to record on publication. |
| `workers` | Librarian workers | `2` | Parallel calls for this writer. |
| `fallback` | None | `"default"` | Another named writer or the main command. |

Intake, corrections and document binding take the first prefix match. You can give a writer just a name to reserve it for a fallback or an independent check. A fallback needs a different family. The hub tries one fallback if the first command fails to start or exits unsuccessfully. With no answer the source stays due. Timeouts, unreadable files and invalid replies count against the attempt limit.

`hub nightly` reads topics and flags, then updates the map. It can join a topic to a subject or make a subject when three sources on at least two days support the choice. A join needs no minimum. Records keep their paths. The subject's timeline includes records that came in under its topics. Use `hub nightly --flags /path/to/flags.json` to supply a review file. Run `hub map` to refresh the map alone.

### Check the writing

Use `hub sample --dry-run --stats` to inspect a weekly draw. It shares places among source families and includes skipped versions whose files match. A judge can flag a claim or a skip. Run without `--dry-run` to queue doubts. For a focused check, run `hub sample --family meeting --since 2026-01-01 --until 2026-01-31`. You can also select `--subject-type`, `--subject`, `--record` and `--version`. Repeat a filter to include alternatives. A focused check reads all matching records.

**[sample]**

| Setting | Default | Example | Use |
| --- | --- | --- | --- |
| `command` | None | `["/path/to/judge"]` | Default judge. Supply a command or judges to sample. |
| `model_family` | Unset | `"ash"` | Judge family for independent review. |
| `size` | 30 | `20` | Maximum weekly draw. |
| `every_days` | 7 | `14` | Days without a sample before `hub health` reports it. Schedule `hub sample` itself. |
| `unsupported` | 2 | `1` | Alert threshold for claims without support. |
| `overstated` | 3 | `2` | Alert threshold for claims stronger than the source. |
| `wrong_scope` | 1 | `2` | Alert threshold for filing in the wrong area. |
| `prompt` | Packaged sample | `"/path/to/judge.md"` | Full record review instructions. |
| `skip_prompt` | Packaged skip prompt | `"/path/to/skips.md"` | Full instructions to review a skip. |
| `judges` | [] | `[{command = ["/path/to/check"], model_family = "ash"}]` | Try these judges in order before the default. |

**[[sample.judges]]**

| Setting | Default | Example | Use |
| --- | --- | --- | --- |
| `command` | Required | `["/path/to/judge"]` | Review one item. |
| `model_family` | Unset | `"ash"` | Choose a judge outside the family that wrote the record, or outside every family on its version when history cannot say which. |
| `prefixes` | [] | `["meeting:"]` | Match source IDs when writer family is unknown. Supply prefixes or a family. |

If a judge flags a topic, the nightly pass looks for another family to confirm it. It tries the main writer, writers without prefixes, judges and the default sample command. A flag waits if none can check it. This makes the model labels part of the review process. For example, two wrappers around the same model should both say `"oak"`.

### Reading a date range

Choose this pass for filed conversation days that belong in a timeline. The reader groups consecutive days and checks that the owner spoke during the range. It reads the oldest day first and cites each quote on the day it appeared. A long day forms its own group. The hub publishes a group together so a later run can pick up at the next one.

**[history]**

| Setting | Default | Example | Use |
| --- | --- | --- | --- |
| `command` | None | `["/path/to/history"]` | Writer for the history pass. Supply it to read a range. |
| `model_family` | Unset | `"elm"` | Writer family saved with the result. |
| `since` | Required for a run or via CLI | `"2025-01-01"` | First local day to include. |
| `until` | Required for a run or via CLI | `"2025-12-31"` | Last local day to include. |
| `workers` | 5 | `2` | Groups to process in parallel. |
| `timeout` | 900 | `600` | Maximum seconds per call. |
| `part_chars` | 40000 | `30000` | Conversation text per group in characters. |
| `writer_prompt` | Packaged history | `"/path/to/history.md"` | Full instructions for this reader. |

Supply both dates here or on the command line. Try `hub history --since 2025-01-01 --until 2025-01-31 --limit 2 --workers 1 --dry-run --stats`. The limit counts stretches. The preview calls the model and checks its answers. Set both dates in the file to include history in `hub-job nightly`.

## Open list

Enable `[open]` when the owner wants a list of requests, promises and plans. Begin with a single family. A message such as “I will bring the seeds on 1 June” gives a speaker, an action and a date. The reader must quote the speaker's words. A separate checker reviews proposed closures and changes in wording.

**[open]**

| Setting | Default | Example | Use |
| --- | --- | --- | --- |
| `families` | `["texts"]` | `["texts", "mail", "meeting"]` | Filed conversations to read. Include at least one family. |
| `first_days` | 90 | `30` | Initial window in local days. |
| `ask_after_days` | 21 | `14` | Days of silence before an overdue or undated item moves to the age review view. |
| `page` | `"open.md"` | `"lists/garden.md"` | Generated Markdown page under the hub root. |
| `waiting_alert_hours` | 6 | `12` | Wait before reporting a stalled read. Model failures have a seven-day alert window. |
| `read_chars` | 40000 | `20000` | Characters of messages and context per call. |
| `workers` | 1 | `2` | Parallel readers. Results apply in input order. |
| `wishes_apart` | false | `true` | Group quiet undated wants under wishes after three days. Owner additions, kept items, lists and brought items stay active. |
| `rules_prompt` | None | `"/path/to/list-rules.md"` | Additional instructions from the owner. |
| `reader_prompt` | Packaged reader | `"/path/to/list.md"` | Full reader instructions. |

Add both `[open.reader]` and `[open.check]`. The reader suggests items and the checker reviews closes and rewrites. Add `[open.fallback]` for failed reads, `[open.second]` for a separate ledger and `[open.misses]` for a weekly check. The checker and weekly reviewer each need a family different from both reading routes.

```toml
[open.reader]
command = ["/path/to/read-list"]
model_family = "oak"

[open.check]
command = ["/path/to/check-list"]
model_family = "ash"
```

Both settings below are required in every model table you add.

**Each open model**

| Setting | Default | Example | Use |
| --- | --- | --- | --- |
| `command` | Required | `["/path/to/read-list"]` | Read the request from stdin and print a reply. Calls use the librarian timeout. |
| `model_family` | Required | `"elm"` | Model family used for independence checks. |

Try `hub open --limit 5 --dry-run --stats`, then `hub open` and `hub read open.md`. The pass reads local days in order. It saves each conversation’s position, changes and evidence in one commit. When a check call fails, that conversation stays due. Later passes leave it unread until the checker answers, and read the others. The page shows overdue, week and new entries.

Try `hub open show --view later --evidence` for upcoming entries and `--view urgent` for the three main groups. Filter by `--id`, `--kind`, `--person` or `--list`. Use `--closed --since 2026-06-01` for closures and `--json` for structured output. In the JSON, `next_look` on a line's `look` is the day it comes back.

```sh
hub open add --kind owes --statement "Order peas" --due 2026-06-01 --person "Sam Reed" --list garden
hub open show --list garden --json
hub open due --limit 5 --json
```

Use `owes` for the owner's next move, `waiting` for someone else's, `coming` for an event and `wants` for a wish. `--words` saves the owner's exact wording. `--sensitive` marks a private entry. `--lapses` lets an item expire after its due date. Events also expire. A request to order seeds can remain open past its due date.

Use the ID in the response to manage an item. `hub open show --id ID --evidence` includes the evidence IDs for a split.

- `hub open keep ID` marks it for attention. `hub open close ID --on 2026-06-01 --note "Seeds ordered"` records a decision. `hub open reopen ID --said "Please order another packet"` requires fresh evidence for the next close.
- `hub open file ID --list garden` adds it to a list. Add `--off` to remove that membership.
- `hub open join KEEP_ID RETIRE_ID` combines two lines. `hub open split ID EVIDENCE_ID` moves separate evidence to its own line. `hub open --tidy` asks the reader to find duplicates.
- `hub open --second` runs the second reader with its own ledger. `hub open --look` searches later messages for evidence about outstanding items. Run `hub index` first.
- `hub open misses --week 2026-06-01 --dry-run --stats` checks a week starting on Monday. The default is the last full week. The reviewer reads sent messages without seeing the list, then compares what it found with the list and with what was said later in the same conversations.

An agent can record a check with `hub open look ID --outcome settled --where sources/seed-order.md --quote "Sam Reed ordered peas"`. Use a real quote from the named file. A promise to order does not prove that Sam placed the order. Use `moved` with `--proves` to record progress or `brought` with `--proves` and `--next YYYY-MM-DD` to set a later check. Use `could_not_look` to explain a blocker with `--proves`. Use `let_go` with `--rule` to close under a rule. `hub open due` gives scheduled checks first, then up to twelve items without dates.

For a sheet, put entry IDs in column A and reserve a column for the last written status. This preview checks the list against the sheet and skips hand edits.

```sh
python -m hubcore.list_to_sheet --settings /path/to/hub.toml --list garden \
  --sheet-id SHEET_ID --tab Garden --id-column A --status-column C \
  --last-status-column D --credentials /path/to/sheets.json --dry-run
```

## Daily running

Choose sources in [the source guide](sources.md). Run each capture by hand first. Check a filed page, then its queue entry, record and search result. A source can have several versions. Use `hub seen --prefix mail:` to check IDs before looking for a problem in the writer.

1. Run capture. For a custom source, commit its text before you enqueue it. Use a stable ID even when the text changes. Supply a scope or repeat `--key` with a value such as `domain:example.org`.
2. Use `hub intake` for the queue and `hub bind` for shared files. Both take `--limit` and `--stats`. Run `hub open` if you chose a list.
3. Run `hub nightly` to review topics, `hub index` to refresh search and `hub embed` for vectors. Use `hub sample` for a quality check.
4. Read `hub health` for late work, missing roots, conflicting keys, queue gaps and uncommitted paths. Read the output even if the command exits zero.

For larger imports use `hub enqueue --batch /path/to/rows.jsonl`. Give one JSON object per line. A row can be as small as `{"family":"notes","source_id":"notes:seeds","path":"sources/seeds.md","scope":"garden"}`. Optional fields include `context`, `keys`, `fingerprint` and `recapture`. If a file changes after capture, offer the new bytes so the queue can identify the right version.

Use `hub documents --batch /path/to/shares.jsonl --dry-run` to preview shared files. Supply one row per occurrence, in share order. Include `token`, `sha`, `shared_at`, `place`, `by`, `extract` and `title`. The token identifies where a version appeared. Use the original file's SHA-256 digest and a timestamp with an offset. The place names the thread page. Give paths relative to the hub. You can add `words`, `label`, `original`, `upstream`, `sensitive` and scope or keys. A stable upstream ID groups revisions of a file.

### Records from shared files

Set `read_documents_from = "2025-01-01"` under `[librarian]`. Run `hub bind`, then `hub intake`. The hub offers the newest version of a settled document. For a first read, that version must have been first shared on or after the configured day in the hub's time zone. Once a read finishes, the hub can offer the newest revision on a later local day, regardless of its share date. The day counts from when the hub queued the read. Moving the date back includes older documents. Removing the setting stops new offers. Queued reads still run.

The hub compares the newest text with the last version read, including reads on pages joined into this one. If nothing was added or changed, it skips the writer. Otherwise the writer sees the new lines marked, the wording they replaced and earlier records and owner corrections from all joined pages. The writer files only additions and changes. If the earlier extract is gone, the writer sees the whole text without marks.

The same bytes get one read per scope. A version read before its page was joined is not read again. A document goes to the writer whole in one call, so the limit of twelve records is the document's. Extracts over six times `part_chars` in bytes stay searchable without a read. Match `prefixes = ["document-text:"]` in `[[librarian.writers]]` or use the default writer. Open a citation with `hub read document-text:ID@VERSION`.

### Run jobs

`hub-job intake` takes up to 18 due sources. Add `--all` for all due sources within the time limit. `hub-job index` runs index and embed. Other steps include `nightly`, `sample`, `open`, `open-look`, `misses` and `health`. Keep stdout quiet on success. Watch reports every line.

For macOS launchd, put one row per script in `hub.toml`. A bare name refers to the `scripts` folder beside the settings file.

```toml
[schedule]
label_prefix = "org.example.hub"
profile = "garden"

[[schedule.jobs]]
name = "index"
cron = "0 8 * * *"
command = ["hub-index.sh"]
credentials = false
```

**[schedule] and [[schedule.jobs]]**

| Setting | Default | Example | Use |
| --- | --- | --- | --- |
| `label_prefix` | Required | `"org.example.hub"` | Start each launchd label with this string. |
| `profile` | Required | `"garden"` | Hermes profile to run. |
| `hermes_home` | Settings directory | `"/path/to/profile"` | Set the profile home. |
| `path` | See below | `["/path/to/bin", "/usr/bin", "/bin"]` | Directories after the hub executable directory. |
| `jobs` | [] | `[{name = "index", cron = "0 8 * * *", command = ["hub-index.sh"], credentials = false}]` | Jobs to install. |
| `jobs.name` | Required | `"index"` | Unique name in the schedule. |
| `jobs.cron` | Required | `"0 8 * * *"` | Five fields for local launch times. |
| `jobs.command` | Required | `["hub-index.sh"]` | Program and its arguments. Use an absolute path or a bare script name. |
| `jobs.timeout` | 3600 | `1800` | Seconds before stopping a run. |
| `jobs.credentials` | Required | `false` | Whether to load the profile's private job environment. |

`schedule.path` defaults to `["~/.local/bin", "/opt/homebrew/bin", "/usr/bin", "/bin", "/usr/sbin", "/sbin"]`. The executable folder comes first. Enable `hub-run` in the named profile for jobs with `credentials = true`.

Render with `hub-job schedule render --dry-run`. `hub-job schedule load index` installs the job. `hub-job run index` runs it once. `hub-job schedule unload index` removes it. Wait for a run to end before loading again. Choose one scheduler per job.

### Check a run

`hub-job health` prints findings and exits zero when the check completes. `hub-job watch` reads and clears pending reports. Running it by hand consumes those reports. A continuing problem repeats at most once a day.

If a capture is missing, start at the source. Use `hub seen --prefix notes:` to check what entered the queue. Match a citation with its ID and hash. A queued version can be waiting for another attempt, a skipped source can appear in search, and a record can be missing from search until the next index pass.

## Recovery

Check `hub read PATH --version V` against the record before you edit.

- `hub recheck --dry-run` lists versions that fail citation checks. Run `hub recheck` to reopen them.
- `hub reread ID` reads the newest version of a source again under the brief you have now. Any record it gave can change, stay or go, and a source that was skipped gets another chance. Run `hub intake` after it. Dated history is read again with `hub history`, and a shared file with `hub bind`.
- `hub reopen --source-id ID --version V --reason RECORD_ID` asks the writer to review one record. Repeat `--reason` to challenge several. Add `--context "Check the delivery day"` to guide the read. On a dated history day only the named records are reread, and nothing new is added.
- `hub correct --source-id ID --version V --reason "Corrects r-ID: The owner ordered peas on 1 June."` files the owner's words as evidence and withdraws the named record. Use the exact IDs and the owner's full sentence. If another librarian pass holds the lock, exit 3 means try again when it ends.
- `hub check-retirement sources/notes` lists pages whose citations lack queue outcomes. Check those paths before removing a source folder.

For manual filing use `hub publish --source-id ID --version V --records /path/to/records.json`. Supply a nonempty JSON list. Each row needs `subject`, `day`, `kind`, `statement` and `quote`. Include `sensitive` when needed and `topic` at a root. Use `hub skip --source-id ID --version V --reason "No new facts"` for a deliberate skip.

If search fails, rebuild it with `hub index` and `hub embed`. Check the endpoint and model if keyword results lack vectors. If the queue is lost, pause capture and restore the Git working tree on the configured branch. Restore private state from backup where possible. Then run the following in order.

```sh
hub requeue
hub index
hub embed
hub status
hub health
```

`requeue` reads citations and marks published versions as landed without calling a model. Check `no_path` for citations it could not link to files. Versions that produced no record may need another offer. Resume one source and check its queue counts before enabling the rest. Keep a separate backup of state and original files outside Git. A citation can recover a filing decision only when the underlying bytes are available for a full read.
