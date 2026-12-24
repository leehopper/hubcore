# Hubcore

**A knowledge hub for AI agents, where every fact carries a quote that code has checked against its source.**

Hubcore collects your mail, chats, meetings, documents and texts into a git repository of plain Markdown. A model reads each new source and writes short dated records from it. Code then checks every record before it is filed, so your agent answers from facts it can cite and you can check.

The repo is general. A setup skill interviews you and writes the private files that make a hub yours.

```mermaid
flowchart LR
    A["A message, call<br/>or document"] --> B["Source file<br/>kept in git"]
    B --> C["Writer<br/>a model"]
    C --> D{"Checks<br/>plain code"}
    D -- "quote not in the source,<br/>wrong project, bad date" --> C
    D -- passes --> E["Dated record<br/>statement, quote, citation"]
    E --> F["Subject timeline"]
    E --> G["Search"]
    B --> G
    F --> H["Your agent's<br/>cited answer"]
    G --> H
    E -. "weekly sample" .-> I["Judge<br/>another model family"]
    I -. "doubts reopen the source" .-> C
```

## See it work

You need git and Python 3.11.5 or newer, with the SQLite it normally ships with. There is nothing to install and no account to create.

```sh
git clone https://github.com/leehopper/hubcore.git
cd hubcore
python3 examples/sample-hub/run.py
```

This builds a small made-up hub in a temporary folder. A script stands in for the model, and two of its first tries are wrong on purpose. The hub refuses both:

```text
The writer was called 7 times. 4 sources gave records and 1 had nothing worth keeping.
2 first tries were refused and written again: one had changed the words of a quote, and one
filed the garden's work under the museum's project.

$ hub timeline 'Ticketing page' --since 2026-03-01 --until 2026-03-31
  2026-03-02  decision    Priya Nair set April 10 as the ticketing page's launch date.
              "let's say the ticketing page goes live on April 10, a week ahead"
              sample:1-planning-call@26a3161f19bf9aba
  ...
  2026-03-19  decision    Priya Nair moved the ticketing page's launch from April 10 to April 17.
              "Let's move the ticketing page to April 17 to match"
              sample:4-date-moves@56117ba8b02c0fa3
```

## Set up your own

Open the checkout in Claude Code or Codex and ask it to set you up. The [setup-hub skill](.claude/skills/setup-hub/SKILL.md) asks what your hub is for, which parts of your life or work must stay apart, what is worth remembering, what is private, and which accounts to read. It writes two files outside the repo:

- `hub.toml` holds your accounts, areas, models and schedule.
- `brief.toml` holds what the models are told to record, leave out and treat as sensitive. It replaces named sections of the [packaged prompts](src/hubcore/prompts), so you can tune a hub without editing the code, and an update never overwrites your words.

Then it files one real source, shows you the records, and adjusts the brief until they look right.

I tried it with a made-up potter who sells to three cafés and teaches an evening class. This is one section of the brief it wrote for her:

```toml
party = "buyer"

[writer]
leave-out = """
Leave out small talk, step-by-step detail and anything that only repeats an earlier point. Leave out
supplier newsletters and offers, chit-chat from the evening class, and praise for photos such as
"so pretty!". A glaze recipe or a firing temperature is not step-by-step detail: record it.
"""
```

From one email and one page of notes the hub then filed ten records. Among them were the glaze the café chose, the price agreed and the delivery date she promised. It skipped the newsletter.

| To do this | You need |
| --- | --- |
| Run the example | git and Python |
| File and search your own sources | uv, gitleaks and one model command. Claude Code's works as it is. |
| Keep the open list and the weekly check | A second model command, from another family |
| Collect mail, chats and calendars | macOS and a sign-in for each account. Some sources also need Hermes. |

## What is unusual about it

- **A record needs a real quote.** If the quote is not in the source, the record is refused and the writer gets one more try with the reason. Only typography may differ: case, spacing, dashes, quote marks and Markdown marks. ([publish.py](src/hubcore/publish.py), [records.py](src/hubcore/records.py))
- **The model proposes and code decides.** The writer returns JSON and code does the filing. The Claude writer that comes with it runs with no tools, so a bad reply or an instruction hidden in an email can at most propose a record, which still has to pass the checks. ([librarian.py](src/hubcore/librarian.py))
- **A project's source stays with that project.** Once code has settled which area of work a source belongs to, its records can go only to that area's subjects or to shared ones. This keeps the filing straight. It does not control who can read what. ([scope.py](src/hubcore/scope.py))
- **A correction sticks.** What the owner says is filed as a source of its own. The source it corrects is read again with the correction beside it, so the wrong record is replaced and a later reread does not bring it back. Git keeps the old text. ([corrections.py](src/hubcore/corrections.py))
- **One model family checks another.** On a weekly schedule, a judge reads a sample of new records against their sources. It comes from a different family than the writer when both are labeled. A failed record sends its source back to be read again. ([sample.py](src/hubcore/sample.py))
- **Open items close on evidence.** The open list tracks what you owe and what you are waiting for. The model can close an item only by quoting a message that settles it, and a second model checks that. You can also close one yourself, and stale ones expire. ([openlist.py](src/hubcore/openlist.py))
- **The core has no dependencies.** It is Python's standard library, SQLite and git. Local embeddings are optional, and search falls back to keywords without them. ([search.py](src/hubcore/search.py))

## How it was tested

I tested the design on a large private hub, so these are totals you cannot rerun.

| Question | Result |
| --- | --- |
| Does search find the right page? | In the top five for 39 of 58 hard questions. Keywords alone found 34. A search takes under a second. |
| Do the writer's quotes hold up? | 4.3% of calls were refused on the first try, all for an inexact quote. One retry fixed every one. |
| Do the records say what the source says? | One reader found 59 of 59 supported. A second, told to refute them, found 85 of 96 fully supported and 11 with a detail overstated. |

The prompts used in those tests had their own brief. The code has about 2,000 tests, which use made-up data and need no network or accounts.

## What it does not do well

- **Search depends on what the agent types.** With search strings an agent wrote itself, the right source came up in the first results 44% of the time.
- **Finding a fact is not the same as using it.** In a test of 12 requests, the agent left out about three in four of the needed facts it had already opened.
- **A true quote can sit under an overstated sentence.** Code cannot catch that. The weekly judge samples for it and will miss some.
- **Capture takes work to set up.** It runs on macOS, and the scheduled jobs and plugins expect [Hermes](https://github.com/NousResearch/hermes-agent). The core runs without Hermes, and every account needs its own sign-in.
- **There is no app to look at.** The readers are AI agents, over a command line or MCP.

## Find your way around

| Folder | What is in it |
| --- | --- |
| [src/hubcore](src/hubcore) | The core: records, checks, the librarian, search, the open list |
| [src/hubcore/prompts](src/hubcore/prompts) | The prompts, with the sections a brief can replace |
| [src/hubhost](src/hubhost) | Capture from Gmail, Calendar, Drive, Slack, GitHub, texts and meetings, the read-only MCP server, and a connector for the Claude apps |
| [profile](profile) | The Hermes jobs and plugins |
| [.claude/skills/setup-hub](.claude/skills/setup-hub) | The setup interview and two starting briefs |
| [docs/manual.md](docs/manual.md) | How a hub works and every core setting and command |
| [docs/sources.md](docs/sources.md) | Setting up each source |

This is shared as it is, with no promise of support. It is licensed under [Apache 2.0](LICENSE).
