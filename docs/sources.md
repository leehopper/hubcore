# Sources

Start with a [working hub](manual.md#a-new-hub). Choose one source, decide which conversations or files to keep and try a small run. Capture writes a source file and commits it before offering that version for reading. A successful capture can leave work for `hub intake`. Check `hub status` after each step.

Run examples with `HUB_SETTINGS` set to the absolute path of `hub.toml`. For a one-time choice pass `--settings /path/to/hub.toml`. Use dates in the hub's time zone unless the command specifies UTC. A preview may read from the service. Check the proposed dates, accounts, paths and source count before filing.

Each source table is optional. Required means the source needs that field when enabled. A value of “None” means you can omit the setting. Use absolute paths to programs and private data. Raw trees and filing trees are relative to the hub root. Pick separate folders for the readable text and the original files.

[Mail](#mail) · [Calendar](#calendar) · [Drive](#drive) · [GitHub](#github) · [Slack](#slack) · [Meetings](#meetings) · [Notes](#notes) · [Texts](#texts) · [Chat sessions](#chat-sessions) · [Claude reports and export](#claude-reports-and-export) · [People](#people)

### Shared capture settings

The ledger holds checkpoints and file receipts. Give each account or collector a distinct family in the ledger. Keep the database outside the Git tree. A retry uses it to find work that failed after a fetch. A committed file can be waiting for a queue offer even when the service has no changes to send.

**[capture]**

| Setting | Default | Example | Use |
| --- | --- | --- | --- |
| `ledger` | Required for mail, Drive, GitHub and native attachments | `"/path/to/state/capture.sqlite"` | Database for versions, retries and file receipts. Slack can supply its own path. |
| `bin_dir` | Process PATH | `"/path/to/bin"` | Look here first for Git, Gitleaks and related tools. |
| `make_people` | false | `true` | Let trusted evidence create person pages. By default offers can add details to known people. |

When the same document appears in mail and chat, offer the shares together in time order. Check the extracted text before quoting a table or caption. A picture, font or clip written into a page as base64 text is left out of its extract. Where the original file is kept, it still has it.

**[extract]**

| Setting | Default | Example | Use |
| --- | --- | --- | --- |
| `pdftotext` | No override | `"/path/to/pdftotext"` | Read the text layer of PDFs. |
| `textutil` | No override | `"/path/to/textutil"` | Convert supported office files with the macOS utility. |
| `renderer_python` | None | `"/path/to/renderer/bin/python"` | Python with Playwright for local HTML rendering. Supply browsers too. |
| `browsers` | None | `"/path/to/browsers"` | Playwright browser directory for that interpreter. |
| `mermaid` | None | `"/path/to/mermaid"` | Local diagram bundles for rendered pages. |

## Mail

Choose the Gmail accounts whose authored threads belong in the hub. Give each one an authorized user file with read access. Keep these files outside the hub. Configure the owner's aliases once so the mail, calendar and meeting readers can recognize them. Include any address they use to share Drive files.

```toml
[capture]
ledger = "/path/to/state/capture.sqlite"

[mail]
own_addresses = ["owner@example.org"]
own_domains = ["example.org"]

[[mail.accounts]]
credentials = "/path/to/garden-mail.json"
ledger_family = "garden_mail"
```

**[mail] and [[mail.accounts]]**

| Setting | Default | Example | Use |
| --- | --- | --- | --- |
| `own_org` | Empty string | `"Garden"` | Organization name for attendee matching. |
| `own_addresses` | [] plus account addresses | `["owner@example.org"]` | Other mailboxes that identify the owner. |
| `own_domains` | [] | `["example.org"]` | Mail domains that belong to their organization. |
| `first_days` | 90 | `30` | Days to read on the first run for an account. Later runs read seven days. |
| `accounts` | Required for Gmail | `[{credentials = "/path/to/mail.json", ledger_family = "mail"}]` | One row per mailbox. |
| `accounts.credentials` | Required | `"/path/to/mail.json"` | Google authorized user file for this account. |
| `accounts.ledger_family` | Required | `"garden_mail"` | Unique queue of mail receipts. Use letters, digits, underscores or dashes. |
| `accounts.automated_family` | None | `"notice"` | Also file automated mail, under this source family. By default it is left out. |

Try `hub-mail --dry-run`, then `hub-mail`. For a local date range use `hub-mail --since 2026-01-01 --until 2026-01-31`. Both dates count. Use `--until` with `--since`.

A matching message selects the whole thread. The collector filters automated messages, list traffic and invitations. It queues the thread and offers attachments separately. A refusal for one file can retry by itself.

A bill, a renewal or a government notice is automated mail too. Set `accounts.automated_family` to let the writer judge threads where only machines wrote. Gmail's Promotions and Social mail still stays out, and so do invitations when `[calendar]` reads the same account. A thread with a sign-in code stays out as well, found by its wording, so an unusual one can get through. Links are cut to their site, because some of them reset a password. Attachments are named in the thread and not filed.

Expect many more writer calls, most of them ending in a skip, and say in the brief which notices are worth a record. The [open list](manual.md#open-list) reads only the families you name for it, so it leaves these threads out. A thread becomes ordinary mail once someone else writes in it or the owner answers it. An account that is already running reads seven days back when you add the setting. Use `--since` for older mail.

Open a thread to compare the sender's words with the quoted messages below them. For example, when Sam forwards a seed order, the owner can be the recipient without having placed the order. The participant keys also help match people. A role address alone gives little evidence of a person's name.

## Calendar

Choose one calendar. Match invitations, changes and cancellations to meeting notes. Attendee lists show invitations. A named turn shows who spoke.

**[calendar]**

| Setting | Default | Example | Use |
| --- | --- | --- | --- |
| `credentials` | Required unless `--tokens` supplies it | `"/path/to/calendar.json"` | Google authorized user file with calendar read access. |
| `calendar_id` | `"primary"` | `"garden@example.org"` | Calendar to read. |
| `days_back` | 7 | `14` | Local days to include before today. |
| `days_ahead` | 14 | `30` | Local days to include after today. |
| `raw_tree` | `"raw/calendar"` | `"raw/garden-calendar"` | Event pages under the hub root. |

`hub-calendar --dry-run` previews changes. `hub-calendar --since 2026-06-01 --until 2026-06-30` files June, including cancellations. Recurrences expand to individual events. Moving an event preserves its first path.

## Drive

Use `hubhost.drive.capture_drive` in a document job. Build the configuration with `hubhost.drive.read_drive_settings(settings)`. Supply the shared capture ledger. Use an account that can read the files you want to file. Include the Drive account in `mail.own_addresses` to identify shares by the owner.

**[drive]**

| Setting | Default | Example | Use |
| --- | --- | --- | --- |
| `credentials` | Required | `"/path/to/drive.json"` | Google authorized user file. |
| `first_days` | 90 | `30` | First scan window in days. |
| `later_days` | 7 | `3` | Repeat scan window in days. |
| `raw_tree` | `"raw/drive"` | `"raw/garden-drive"` | Text extracts and headers. |
| `originals_tree` | `"originals/drive"` | `"originals/garden-drive"` | Retained file bytes. |
| `ledger_family` | `"drive_slides"` | `"garden_slides"` | Track slide export failures for retry. |

Call `capture_drive(settings, config, dry_run=True)` and inspect the offered rows. Run with `dry_run=False` to write the extracts. Pass rows to the common file offer in share order. Clear recovered slide failures only after the offer succeeds. Use `offer_drive_people` with the full ordered batch and its result. This lets the hub place the document before deciding where the people belong.

A connected Google Sheet can log every refresh. When the only difference is refresh log rows that say what earlier ones said, apart from the time, no new version is filed. A chart or comment changed along with such rows is filed with the next version.

The owner, editor and sharer can differ. The owner’s domain helps choose a scope. Check a slide deck with `hub read PATH --version HASH --view source` when a summary leaves out a table.

## GitHub

Capture issues and pull requests with `hubhost.github.read_github_settings(settings)` and `hubhost.github.capture_github(settings, config, binary, settings_path, dry_run=True)`. Pass the path to `hub` as `binary`. The caller needs `gh` on PATH and a capture ledger. This adapter queues conversations before the caller offers shared documents.

**[github]**

| Setting | Default | Example | Use |
| --- | --- | --- | --- |
| `first_days` | 90 | `60` | Days to search on first use. |
| `later_days` | 3 | `7` | Days to revisit per scan. |
| `raw_tree` | `"raw/github"` | `"raw/forge"` | One page per repository and issue number. |
| `ledger_family` | `"github"` | `"garden_git"` | Track checks, pending IDs and refusals. |
| `redact_command` | Required | `["/path/to/redact"]` | Read an array of strings and print a JSON array with private text removed in the same order. |
| `redact_home` | No override | `"/path/to/profile"` | Set `HERMES_HOME` for the redactor. |
| `identities` | Required | `[{token_env = "GARDEN_READ_TOKEN"}]` | Read identities in lookup order. Supply exactly one field per row. |

**Rows in `[[github.identities]]`**

| Setting | Default | Example | Use |
| --- | --- | --- | --- |
| `credentials` | Choose one | `"/path/to/github-read"` | File holding one read token. Required unless you choose `token_env`. |
| `token_env` | Choose one | `"GARDEN_READ_TOKEN"` | Use this variable instead of a file. |

Search uses all available identities. The first supplies the owner login. Unset variables drop out. With no active variable, `gh` uses its configured account.

Use `summary(result)` for preview counts and check `result.lines` for problems. Pass a common `now` to collectors that share a batch. A page such as `raw/github/example/garden/12.md` keeps the ID `github:example/garden#12` across edits. The hub checks changes to known issues along with new search results. A receipt settles when the offer succeeds.

## Slack

Name the conversations to keep. For example, choose a garden channel by ID. The example uses a user token supplied by the process. Put just the variable name in the file.

```toml
[slack]
workspace_url = "https://example.slack.com"
token_env = "SLACK_USER_TOKEN"
pins = ["C000000001"]
blocks = ["C000000002"]

[slack.author_names]
U000000003 = "Sam Reed"
```

Use an allowlist file or inline rules. Supply at least one of `pins`, `blocks`, `forced_dms` and `personal_phrases` when you omit the file. Blocks override pins and forced DMs, including blocked members of group DMs.

**[slack]**

| Setting | Default | Example | Use |
| --- | --- | --- | --- |
| `workspace_url` | Required | `"https://example.slack.com"` | Workspace HTTPS origin without a path. |
| `token_env` | Required | `"SLACK_USER_TOKEN"` | Name of the variable for Slack reads. |
| `bot_token_env` | None | `"SLACK_BOT_TOKEN"` | Check membership before revisiting replies. |
| `allowlist` | None | `"/path/to/allowlist.md"` | Read conversation and privacy rules from this file. |
| `pins` | [] | `["C000000001"]` | Include chosen conversations. |
| `blocks` | [] | `["C000000002", "U000000004"]` | Exclude conversations or people. |
| `forced_dms` | [] | `["D000000001"]` | Add direct chats by ID. |
| `personal_phrases` | [] | `["private garden diary"]` | Filter personal text by phrase. |
| `blocked_bots` | [] | `["B000000001"]` | Exclude these bots. |
| `coverage_segments` | [] | `["garden"]` | Match a whole channel name segment split on dash or underscore. |
| `coverage_aliases` | [] | `["seed-exchange"]` | Match a whole channel name for reply coverage. |
| `party_prefix` | `"project-"` | `"garden-"` | Read the outside party from a channel name with this prefix. |
| `agent_dm_id` | None | `"D000000002"` | Agent DM to omit from chat. Also supply owner_user_id. |
| `owner_user_id` | None | `"U000000001"` | Identify messages written by the owner. |
| `owner_aliases` | [] | `["U000000002"]` | Other IDs the owner uses. |
| `author_names` | {} | `{U000000003 = "Sam Reed"}` | Set a display name for a Slack ID. |
| `budget_seconds` | 2400 | `1200` | Seconds for each pass. Zero removes the deadline. |

Supply the Slack JSON directory of conversation IDs, names and types before the first run. Chat settings below use defaults under `hub.state`. Changing `cache_dir` leaves the individual cache locations independent.

**Slack files in [slack]**

| Setting | Default | Example | Use |
| --- | --- | --- | --- |
| `cache_dir` | `slack` | `"/path/to/chat"` | Working folder for activity checks. |
| `channels_cache` | `slack/channels_cache_v2.json` | `"/path/to/channels.json"` | Channel directory and DM mappings. |
| `users_cache` | `slack/users_cache.json` | `"/path/to/users.json"` | Workspace user directory. |
| `author_cache` | `slack/slack-authors.json` | `"/path/to/authors.json"` | Saved speaker names. |
| `fetch_lock` | `slack-fetch.lock` | `"/path/to/chat.lock"` | Keep two fetches from running together. |
| `ledger` | Capture ledger or `capture.sqlite` | `"/path/to/state/chat.sqlite"` | Store capture receipts. |

Preview with `hub-chat --sync --dry-run`. Use `hub-chat --sync` for a full pass and `hub-chat --cron` for scheduled runs. In Hermes enable `hub-slack` and run `hermes -p garden hub-slack --settings /path/to/hub.toml -- --sync`.

A channel supplies a scope key. A DM has no channel key. The agent DM contributes only the owner’s file shares. Chat paths use the parent message’s UTC date under `raw/slack`.

For an edited reply, `hub-chat --queue-edit C000000001 1780272000.000001` marks the parent for refresh. `--refetch-edit` takes the same two arguments and reads the edit now. `hub-chat --map-authors` refreshes author names. A single gateway can request these updates while the scheduled job retries them.

### Shared files and links

Build `config` with `hubhost.slack_artifact_settings.read_slack_artifact_settings(settings)`. Call `hubhost.slack_artifact_fetch.capture_slack_shares(settings, config, channels, dry_run=True)` with the chat channel directory. Sort the rows with all file shares by `shared_at` before binding.

**[slack_artifacts]**

| Setting | Default | Example | Use |
| --- | --- | --- | --- |
| `ledger` | Slack ledger | `"/path/to/state/files.sqlite"` | Track file retries and scan refusals. |
| `lock` | `hub.state/slack-artifact-fetch.lock` | `"/path/to/state/files.lock"` | Serialize downloads. |
| `budget_seconds` | 600 | `300` | Time limit in seconds. Zero allows the whole batch. |
| `drive_credentials` | Drive credentials or none | `"/path/to/drive.json"` | Read linked Google files. |
| `image_command` | [] | `["/path/to/describe", "{image}"]` | Describe pictures. Include the placeholder exactly once. |
| `image_home` | No override | `"/path/to/profile"` | Set `HERMES_HOME` for descriptions. |
| `sips` | None | `"/usr/bin/sips"` | Convert HEIC files, and images over 25 MB, to JPEG. Required for HEIC. Without it a larger image goes to `image_command` as it is. |

Use the shared extraction tools for PDFs and diagrams. For a preview with one conversation, run `python -m hubhost.slack_artifact_fetch --settings /path/to/hub.toml --channel C000000001 --dry-run`. Add `--ts` to select one parent. If a share fails, read its reason before retrying. A time limit can leave files for the next pass. A refused share needs a decision about the content.

## Meetings

Choose a Hermes profile for Wispr. Set `HUB_CORE` to your checkout. Grant the `hub-wispr` plugin access to the `wispr` server in the profile's MCP allowlist.

```sh
hermes -p garden mcp add wispr --url https://api.wisprflow.ai/connect/mcp --auth oauth
hermes -p garden mcp list
hermes -p garden plugins enable hub-wispr
```

**[meetings]**

| Setting | Default | Example | Use |
| --- | --- | --- | --- |
| `wispr_profile` | Required | `"garden"` | Profile that can read meetings and notes. |
| `quarantine` | Required | `"/path/to/quarantine"` | Private folder outside the hub for refused captures. |
| `raw_tree` | `"raw/wispr"` | `"raw/meetings"` | Store meeting headers and transcripts here. |
| `cursor` | `"_meta/state/wispr-sync.json"` | `"_meta/meetings.json"` | Save fetch progress outside the raw tree. |
| `offer_trees` | List containing raw_tree | `["raw/meetings"]` | Select committed folders to offer for reading. |
| `calendar_tree` | None | `"raw/calendar"` | Use calendar events to help identify attendees and scope. |
| `timezone` | Hub zone | `"Etc/UTC"` | Choose the day for transcripts and event matches. |

Preview with `hub-meetings --dry-run`. Fetch with `hub-meetings --sync`. Use `hub-meetings --since 2026-06-01 --until 2026-06-07` for an inclusive span. The first fetch and regular offers cover the previous seven days and today. Each run also offers everything it files.

`hub-meetings --status` returns queue counts. Add `--source-id meeting:ID` for a receipt.

A title can name a scope. A calendar event on the same day with a matching title can add names and outside domains. Configure [the owner's addresses](#mail) to help with matching. A label like “Speaker 2” supplies no name. Review uncertain matches with [people](#people). A failed fetch can retry on the next run. Check quarantine separately when a scan refuses a file.

## Notes

`hub-notes` uses `meetings.wispr_profile` to read Wispr scratchpad notes. Try `hub-notes --dry-run`, then `hub-notes`. Use `hub-notes --since 2026-06-01` to start on a particular local day. The command offers changed nonempty notes as family `note`. Each edit keeps the path assigned on first filing. A scope name in the title can guide placement.

**[notes]**

| Setting | Default | Example | Use |
| --- | --- | --- | --- |
| `days_back` | 7 | `14` | How many local days to look back. |
| `raw_tree` | `"raw/wispr-notes"` | `"raw/notes"` | Directory for dated Markdown notes. |

For note search add `{path = "raw/wispr-notes", kind = "source"}` to `search.folders`. Keep every other folder you want indexed. Run `hub index` and search for a phrase from a note.

## Texts

On the Mac that runs Messages, install `imsg` and the [guest gate](../guest/README.md). Set the gate as the forced SSH command for a dedicated key. Choose a destination the job can reach without a prompt.

**[texts]**

| Setting | Default | Example | Use |
| --- | --- | --- | --- |
| `guest` | Required for pull | `"messages"` | SSH destination of the Messages account. |
| `quiet_minutes` | 15 | `30` | Wait this many minutes after the last edit before filing today. |
| `history_before` | None | `"2026-01-01"` | File earlier days for search and `hub history`. The cutoff day and later days go to intake. Omit to send all days to intake. |
| `default_country_code` | `"1"` | `"44"` | Prefix for ten-digit phone numbers. |
| `people_scope` | `"shared"` | `"garden"` | Scope to use for new people from contact cards. |
| `picture_command` | [] | `["/path/to/describe", "{image}"]` | Turn picture descriptions on. Give the temporary image path to this program. |
| `picture_prompt` | Required with picture_command | `"/path/to/picture.md"` | Absolute file of instructions for pictures. |
| `pictures_since` | Required with picture_command | `"2026-01-01"` | First local day to describe. |

`hub-texts pull` saves messages and reactions in `hub.state/texts/texts.sqlite`. It retries missing files for a week. `hub-texts show --since 2026-06-01` prints JSON lines in time order. Times without an offset use UTC.

`hub-texts file` groups messages by conversation and local day. For an inclusive first day, run `hub-texts file --since 2026-06-01`. Otherwise the first run starts at the current store position. Later messages, edits and withdrawals can change a day. Repeat the command to file those changes. A regular job should pull first, then file.

Check shared phone numbers against the contact card before joining people. Run `hub texts pictures PATH` on a filed day for JPEG paths or a reason a file could not open.

macOS `sips` creates a JPEG up to 1600 pixels on its longest side. The command receives nearby messages, instructions and people context on stdin. Print one to three short sentences or exactly `nothing to keep`.

## Chat sessions

Choose the profile that owns the conversation store. Install and enable the supplied `hub-sessions` plugin there with `hermes -p garden plugins enable hub-sessions`. Choose at least one of Telegram, Hermes display inputs or Claude Code. Try `hub-sessions --dry-run` before `hub-sessions`. Check a day when the owner wrote something distinctive. Make sure excluded users have no turns in it.

**[sessions]**

| Setting | Default | Example | Use |
| --- | --- | --- | --- |
| `profile` | Required | `"garden"` | Read the session store of this Hermes profile. |
| `platform` | None | `"telegram"` | Enable direct Telegram conversations. |
| `owner_user_ids` | Required for Telegram | `["100001"]` | Quoted numeric account IDs to admit. |
| `excluded_user_ids` | Required for Telegram | `["100002"]` | Quoted IDs to omit. Supply a nonempty list separate from owner IDs. |
| `hermes_bin` | `hermes` on PATH | `"/path/to/hermes"` | CLI for profile exports and redaction. |
| `hermes_home` | Profile environment | `"/path/to/profile"` | Set the profile home for calls. |
| `other_agents` | [] | `[{profile = "books", agent = "Books", desktop_uid = 501}]` | Include selected desktop chats from other profiles. Requires Hermes inputs. |

Hermes verifies who sent each Telegram turn and pairs it with the completed reply. A forwarded message has a different evidentiary value from the owner's own words. Text the exporter cannot safely attribute gets a marker. Replies and attachments keep their position in the day. A reset starts another conversation.

**[sessions.hermes]**

| Setting | Default | Example | Use |
| --- | --- | --- | --- |
| `inputs` | Required | `["desktop", "cli"]` | Choose among `slack`, `desktop`, `cli`, `acp` and `phone`. |
| `slack_owner_ids` | Required for Slack, otherwise [] | `["U000000001"]` | Identify the owner's Slack turns. Include their other workspace IDs. |
| `desktop_uid` | Required for desktop, otherwise none | `501` | Numeric operating system UID recorded by Hermes. |

For Slack, supply `[slack]`. Desktop capture includes all conversations stamped with the selected UID in that profile.

**[[sessions.other_agents]]**

| Setting | Default | Example | Use |
| --- | --- | --- | --- |
| `profile` | Required | `"books"` | Hermes profile for another agent. |
| `agent` | Required | `"Books"` | Name to print on their replies. |
| `desktop_uid` | Required | `502` | Owner UID for that profile. |
| `hermes_home` | Profile environment | `"/path/to/books"` | Override the additional profile home. |

**[sessions.claude]**

| Setting | Default | Example | Use |
| --- | --- | --- | --- |
| `projects` | Required | `["/path/to/projects"]` | One absolute Claude Code projects directory or a list of them. |
| `history` | None | `"/path/to/history.jsonl"` | Prompt log to help distinguish pasted words. |
| `project_scopes` | Required | `{"-path-to-garden-*" = "garden"}` | Map project folder patterns to scopes. |
| `from_day` | None | `"2026-01-01"` | Earliest scheduled coding day. An explicit date overrides it. |

Match the project directory name saved by Claude Code. Check the scope on a preview before offering code days. The exporter redacts text before shortening commands and pastes. Read quoted output as evidence about a command. Only words attributed to the owner support a claim about what they asked for.

`hub-sessions --since 2026-06-01 --until 2026-06-07 --dry-run` checks an inclusive week. `--offer hermes` queues display turns, `--offer cc` queues coding days and `--offer none` files without queue offers. These flags leave capture selection to the input tables.

Mark a Telegram or desktop turn with `hub-sessions withhold --turn TURN_ID`. Use `--latest-owner-turn` for the most recent verified owner turn. The next run takes a marked turn out of a day already filed and removes the records that quote it. A record that quotes another turn stays, and so does a file shared in the turn that was filed before you marked it, with the turn's words in its header. Git retains committed words.

### Desktop and board files

Build `config` with `hubhost.attachments.read_attachment_settings(settings)`. Preview with `hubhost.attachments.capture_attachments(settings, config, channels, dry_run=True)`. Pass the Slack channel dictionary with `kind` and `party` for each ID. The collector reads owner file references and default Kanban uploads.

**[attachments]**

| Setting | Default | Example | Use |
| --- | --- | --- | --- |
| `runtime_home` | Required | `"/path/to/runtime"` | Hermes and Kanban runtime folder. |
| `desktop_home` | Required | `"/path/to/profile"` | Hermes home for desktop export. |
| `desktop_profile` | Required | `"garden"` | Profile to export. |
| `desktop_export` | Required | `["hub-sessions", "display", "--profile", "garden"]` | Hermes subcommand and arguments that print redacted JSONL. |
| `desktop_ref_prefix` | Empty string | `"garden"` | Strip a leading directory from relative file references. |
| `owner_user_id` | `uid:` plus running UID | `"uid:501"` | Read references in this user's turns. |
| `hermes_bin` | `hermes` on PATH | `"/path/to/hermes"` | CLI for the exporter and board. |
| `kanban_attachments_root` | `runtime_home/kanban/attachments` | `"/path/to/uploads"` | Limit board reads to this directory. |
| `raw_tree` | `"raw/attachments"` | `"raw/uploads"` | Filed extracts. |
| `originals_tree` | `"originals/attachments"` | `"originals/uploads"` | Copied originals. |
| `ledger_family` | `"native_attachments"` | `"garden_uploads"` | Track retries in the capture ledger. |

The exporter must accept `--since` and `--source` and supply owner IDs, message IDs and timestamps. Choose regular files under `attachments`, `desktop-attachments` or `composer-pastes` in either home. A reference in a model reply gives no permission to open a local file.

## Claude reports and export

Choose daily reports to record a conversation while the owner can identify its subject. Use the importer for an account download. A report is Claude's account of a day. A direct turn gives you the words to check a claim.

### File a report

Choose a staging folder outside the destination and state. Use one subfolder per Claude Project.

**[rundowns]**

| Setting | Default | Example | Use |
| --- | --- | --- | --- |
| `root` | Required | `"/path/to/projects"` | Folder to scan for staged reports and Project summaries. |
| `folders` | {} | `{Garden = "garden"}` | Map Project folder names to scopes other than shared. An empty map files staged reports only. |

`hub-rundowns file --dry-run` previews dated Markdown files under `/path/to/projects/Garden/rundowns/YYYY-MM-DD.md`. `hub-rundowns file` commits them and offers them in the mapped scope. Put the project title in a scalar `project` header or let it follow the folder name. Use UTF-8 and keep each file within 200 KB. Allow ten minutes after the last edit before filing.

The `file_claude_report` tool stages a single conversation day. An integration can call `hubhost.rundowns.stage_report` with a `Report` and its `ReportTurn` rows. The staging path is `reports/KEY/YYYY-MM-DD.md` under the configured root. Keep the returned conversation ID for another report from that conversation. Without an ID the hub derives one from the normalized title.

The hub keeps distinct timed turns and the latest summary. For an open list with `"rundowns"` in its families, quote the owner exactly and include the time. An agent summary alone cannot prove a promise.

### Connect Claude

For reports alone set `served_tools = ["file_claude_report"]` and configure `[rundowns]`. If you select any agent tool, supply all five agent fields.

**[connector]**

| Setting | Default | Example | Use |
| --- | --- | --- | --- |
| `agent_name` | Required | `"Garden"` | Short display name used to build the tool names. |
| `state_dir` | Required | `"/path/to/private/connector"` | Private state outside the hub. |
| `passphrase_file` | Required | `"/path/to/private/signin.json"` | Hash file outside the hub. |
| `resource_url` | Required | `"https://garden.example.org/mcp"` | Public HTTPS endpoint ending in `/mcp`. |
| `bind_host` | Required | `"127.0.0.1"` | Loopback address for the local listener. |
| `bind_port` | Required | `8640` | Local port for the service. |
| `instructions_file` | Required | `"/path/to/instructions.md"` | Markdown instructions for the tool server. |
| `served_tools` | Three agent tools | `["file_claude_report"]` | Enable the listed tool names. |
| `report_description` | File one Claude conversation day for agent_name | `"File one garden chat day."` | Tell Claude when to file a report. |
| `report_scopes` | All available | `["garden"]` | Limit scopes offered and accepted for reports. |
| `profile` | Required for agent tools | `"garden"` | Hermes profile to answer requests. |
| `api_base_url` | Required for agent tools | `"http://127.0.0.1:8642"` | Loopback HTTP gateway with port. |
| `api_key_env` | Required for agent tools | `"GARDEN_API_KEY"` | Variable holding the gateway key. |
| `delivery_target` | Required for agent tools | `"telegram:100001"` | Platform and chat for deferred answers. |

Garden exposes `ask_garden`, `garden_result` and `tell_garden`. An ask waits up to 20 seconds. Poll with the result tool if it returns a run ID. A tell starts background work. Reuse a thread label or session ID to continue a chat.

Run `hub-connector --settings /path/to/hub.toml passphrase set` once. Start with `hub-connector --settings /path/to/hub.toml serve`. Use a local tunnel that sets `X-Forwarded-For` for sign-in limits. In Claude, use the public resource URL and automatic registration. All apps signed in here act for the same owner. `off` stops calls and requests cancellations. `on` resumes calls. `revoke-all` clears sign-ins, grants and registrations.

### Import an export

Unpack a copy of the account export outside the hub. Choose one mode per run. `--scope` defaults to `shared`. Choose the filing scope before importing. A path belongs to a single scope. Use separate files for separate areas.

```sh
hub-claude-import --memory /path/to/claude-memory-2026-06-01.zip --scope garden --dry-run
hub-claude-import --export /path/to/export --since 2026-06-01 --until 2026-06-30 --dry-run
hub-claude-import --projects /path/to/export --scope garden --dry-run
```

The preview counts pending characters before scanning. Repeat without `--dry-run` to file. Only conversations take date filters.

- Memory uses Markdown paths under the memory folder. The ZIP or containing folder gives the capture day. A summary can describe many months. Use the capture day to find the summary and check a conversation for the date of an event.
- Account conversations use local days and speaker roles. Treat a suggestion by Claude as a draft until the owner accepts it. Search for the next turn where they took a decision.
- Projects can supply knowledge files and instructions apart from conversations. The importer accepts a Projects archive, `projects.json` or a directory of JSON files. Look under `sources/claude/projects` for each project's text. Duplicate names can include the project UUID.

## People

Match people by address, phone or Slack ID. Two people can both sign a message “Sam”. Check the key and the source before merging.

**[people]**

| Setting | Default | Example | Use |
| --- | --- | --- | --- |
| `meeting_trees` | [] | `["raw/wispr"]` | Ordered meeting folders under the hub root for roster matches. |
| `roster_path` | None | `"/path/to/private/roster.json"` | Roster file outside the hub. Required for automatic refresh. |
| `roster_command` | None | `["/path/to/print-roster"]` | Run this absolute program with optional arguments and read JSON from stdout. |

When `roster_path` is missing or more than six days old, the hub runs `roster_command`. Include Slack or the chosen meeting trees in the pass. Print one JSON object on stdout.

```json
{"people":{"sam-reed":{"name":"Sam Reed","role":"Seed keeper"}}}
```

Preview with the saved roster. Put the report outside root and state. Omit `--dry-run` to refresh the roster and apply matches.

```sh
hub people pass --dry-run --report /path/to/review/people.jsonl
hub people pass --family meetings --family slack --quiet
hub subject same-names --scope garden
```

Omit `--family` for all families. Choices are `mail`, `calendar`, `meetings`, `slack` and `files`, which is any other filed page whose header has a `people` list of names and addresses. Repeat it to combine sources. The hub checks known owner addresses and names before it offers a person. Set `capture.make_people` if trusted captures should create pages. Review the result with `hub subjects --type person`.

For a name you can verify, create the page yourself.

```sh
hub subject add --title "Sam Reed" --type person --scope garden --key email:sam@example.org --about "Keeps the seed list"
```

Use the returned ID to check `hub timeline UID --since 2026-01-01 --until 2026-06-30` before correcting a match.

- `hub subject aliases UID --alias "Sam R"` adds another name. `hub subject attach UID --key email:sam@example.org` confirms a key.
- `hub subject org UID Garden` sets the organization. `hub subject org UID --clear` removes the label. The organization and filing scope can differ.
- `hub subject retire UID --key email:sam@example.org` records a mistaken match. Use `--alias "Sam R"` instead for a name. Add `--restore` to allow it again. `hub recheck --dry-run` shows which records need another look.
- `hub subject merge UID --into TARGET` keeps the target's choices when names or keys conflict. `hub fold --subject UID --into TARGET` combines subjects for the same work. Check the scope and target first. Their timelines include the records in place.
- `hub subject archive UID --dry-run` checks references to an unused page. Remove the preview flag to archive it. Root pages stay active.

Use `person` for an individual and `project` for anything else. A brief can name more types with `kinds`.

## Settings for hubs with older files

These settings are optional.

| Setting | Default | Example | Use |
| --- | --- | --- | --- |
| `meetings.legacy_slugs` | false | `true` | Read attendee slug keys. |
| `sessions.claude.owner_paste_prefix` | Empty string | `"PASTE:"` | Identify an owner paste by its first line. |
| `slack.historical_agent_dm_ids` | [] | `["D000000003"]` | Skip chat intake for past agent DMs. |
| `slack.detect_rule` | `activity_v3` or a label from segments and aliases | `"garden-cache-v1"` | Use a saved activity rule ID. |
| `sample.judges.workers` | 1 | `2` | Validate a saved pool size. Sampling uses the librarian's workers. |
| `reader.retired_tree` | Empty string | `"refs/tags/retired"` | Git revision holding retired pages. |
| `reader.archive_pattern` | None | `'(.+)-archive'` | Capture the parent stem of an archive page. |
| `reader.citation_rewrites` | [] | `[{pattern = "^raw/", replacement = "sources/"}]` | Ordered changes to citation paths. |
| `reader.citation_rewrites.pattern` | Required per row | `"^raw/"` | Regular expression to match. |
| `reader.citation_rewrites.replacement` | Required per row | `"sources/"` | Text to substitute. |
