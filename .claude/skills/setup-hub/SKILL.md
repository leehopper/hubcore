---
name: setup-hub
description: Set up a hub for a new owner, or change how an existing hub reads and files things. Interviews the owner, writes the hub's private settings and brief, creates the vault, files a first source and shows the records. Use when someone clones this repo and wants a hub, says "set me up", or wants their hub to remember different things.
---

# Set up a hub

The repo is the same for everyone. What makes a hub somebody's own is two private files: `hub.toml` (accounts, areas, models, schedule) and `brief.toml` (what the models are told to record, leave out and treat as sensitive). You write both from a conversation with the owner.

Setup is done when a source the owner recognizes has been filed, they have read the records it gave and said they are right, and `hub health` prints nothing wrong.

## What to know first

- The settings folder must be outside this repo, because it describes a person. Use the Hermes profile folder when Hermes is installed (`hermes profile install <checkout>/profile --name <name>`), and otherwise a folder such as `~/.config/hub/<name>`. The vault is its own private git repository in a third place. If the owner wants the vault or settings on a remote, that remote must be private.
- `docs/manual.md` and `docs/sources.md` hold every setting. `profile/hub.toml.example` is the starting `hub.toml`. Read the section for a source when you configure it.
- `.venv/bin/hub prompt` lists the prompts and their sections, and `hub prompt writer` prints one. With `--settings PATH` you see them as that hub reads them, and a `*` marks each section its brief replaces.
- With one model family, the hub files and searches. The open list and the weekly check stay off until a command from a second family is there to check the first. Tell the owner that when they ask for the list.
- Passwords, tokens and sign-ins are the owner's to enter. Tell them where each goes and never ask them to paste one into the chat.

## Talk with the owner

Ask in small groups and let them skip. Use what they already said, and offer a default when the answer is only a preference. You need:

1. **Who.** Their name, their time zone, and what their assistant is called.
2. **What the hub is for.** Work, home or both. What they would ask an assistant months later and hope it knew. Their own examples are the best material for the brief.
3. **Areas.** The two to eight parts of their life or work that must not be mixed up. Each becomes a scope, with a plain name such as `cafe-rosa`. Areas keep the filing straight and do not hide anything from an agent that reads the hub, so say that when the owner's reason is secrecy. Whatever spans areas or fits none goes in `shared`. If some areas belong to a group outside their own, such as a school, a club or a museum, ask what they call one. That word is `party`.
4. **What to record and what to leave alone.** What matters most, what is noise, and which topics are private enough to mark sensitive so that an assistant uses them without bringing them up.
5. **Open items.** Whether the hub should keep a list of what they owe and are waiting for, and what does not belong on it.
6. **Sources.** Which of mail, calendar, documents, chat, texts, meetings, notes and AI sessions to read, and which accounts, channels or people to leave out. Start with one or two. The rest can follow once the first records look right. A plain folder of files has no collector: commit the files to the vault and enqueue them, or write a small script for it.
7. **Models.** Which model writes and which one checks it. The checker should come from a different family. Any command works that reads a prompt on stdin and prints the reply; `hub-claude` is included and uses the owner's own Claude sign-in.
8. **When.** How often to collect and file, and the hours the machine is awake.

Then show a short recap in plain words and write the files once they agree.

## Write the brief

Start from the packaged text and replace only the sections where this owner differs. An empty brief is a good hub, so each section you replace should trace to something they told you. Two briefs show the shape: `assets/brief-work.toml` for a job, and `assets/brief-home.toml` for home life. Take the sections that fit from either, reword them in the owner's terms, and leave the rest out. When both have a section, write one that covers both kinds of life, with one `party` word.

- Keep the shape of the text a section replaces. Most sections are one bullet that begins with a field name the code reads, such as `- sensitive:`.
- Several prompts apply the same rule, and they must agree or the judge keeps reopening records that are right by the owner's rules. Privacy is `sensitive` in `[writer]`, `[sample]`, `[open]` and `[history]`. Where a record belongs is `subject` in `[writer]` and `scope` and `place` in `[sample]`. What is worth keeping is `records`, `leave-out` and `skip` in `[writer]` and `worth` in `[sample]` and `[sample-skip]`. What makes one whole piece of work, rather than a part of one, is `topic` in `[writer]` and `subject` and `size` in `[nightly]`.
- Change them together even while the judge or the open list is off, so that they are right on the day it is turned on.
- `{owner}`, `{agent}` and `{party}` are filled in for you. Write a literal brace twice.

## Start it

1. In the checkout, run `uv sync --extra capture --extra vectors --extra host --frozen` and put `.venv/bin` on `PATH`. Install `gitleaks` for the secret scan.
2. Write `brief.toml`, then `hub.toml` with `[hub] brief` set to its absolute path. Export `HUB_SETTINGS` with the path of `hub.toml`, then run `hub prompt writer` and read it as the model will. Leave out the tables the owner does not use yet. Search works on keywords until `[search.vectors]` points at an embedding server. It covers `sources`, the records and the subjects. When a source files elsewhere, such as `raw/calendar`, list that folder in `search.folders` with the three defaults.
3. `hub init`, then `hub index`. Unless the owner has a secret scan of their own, give the vault a `.git/hooks/pre-commit` that runs `gitleaks git --staged --redact --no-banner`.
4. Give each area its keys: `hub subjects --type root` lists the root IDs, and `hub subject attach ROOT_ID --key domain:…` adds a mail domain, `slack:C…` a Slack channel by its ID. `hub subject retire ROOT_ID --key …` takes one off again. A mail domain or channel whose name is an area's name counts for that area without a key, and one that names an outside party no area has makes a new area. For mail, `[mail] own_domains` has to name the owner's own domains first. A source that matches one area's key can file only there and in shared, whatever the brief says. Leave a key off when what arrives that way often belongs to several areas. The writer then places each record itself.
5. Check each model command by piping it a one-line prompt.
6. Take one real source the owner picks. Prefer one file or one day over a whole account, whose first run can bring in months. Copy a file into the vault, commit it and enqueue it: `hub enqueue --family meeting --source-id meeting:2026-03-02-planning --path sources/planning.md --scope AREA --context "title: Planning"`. The family is the kind of source, such as `mail`, `meeting`, `chat`, `session` or `notes`. The ID has no spaces and stays the same when the file changes. Use `--scope shared` for a source that touches several areas. Run `hub intake --limit 1`, then show them the records (`git show` in the vault prints the ones just filed) next to the source.
7. Ask what is missing, wrong or not worth keeping. Put the answer in the brief, run `hub reread SOURCE_ID` and `hub intake`, and look again. A reread keeps the source's area. Two or three rounds on different sources settle most of it.
8. Turn on the schedule. With Hermes, use `[schedule]` and the profile's scripts, which look for the checkout at `~/hubcore` unless `HUB_CORE` in the profile's environment names another place. Without it, have the machine's own scheduler (launchd, cron or systemd) run the capture commands, `hub intake`, `hub nightly`, `hub index` and `hub health`, and `hub open`, `hub sample` and `hub bind` for the parts that are on, in the hours the machine is awake, and tell the owner where the output of `hub health` goes. Then tell them how to correct a record later (the manual's Recovery section).

Leave the owner with the paths of their two files and what is still to connect. Update them later the same way: change the brief, read the prompt, reread one source.
