"""Stands in for the AI writer: reads the hub's prompt and returns a reply written in advance.

A real hub runs a model here. The hub treats this reply exactly as it treats a model's, checks included.
Two first tries are wrong on purpose: one changes a quote and one files the garden's fact under the museum's project.
"""

import json
import re
import sys

REPLIES = {
    "Planning call, Harbor Museum": [
        # The source says "goes live on April 10". This quote says "will be live by".
        [("Ticketing page", "decision", "Priya Nair set April 10 as the ticketing page's launch date.",
          "the ticketing page will be live by April 10, a week ahead")],
        [("Ticketing page", "decision", "Priya Nair set April 10 as the ticketing page's launch date.",
          "let's say the ticketing page goes live on April 10, a week ahead"),
         ("Ticketing page", "commitment", "Tom Alder will send a draft of the ticketing page by March 13.",
          "I'll send a draft of the page by March 13"),
         ("Ticketing page", "decision", "The museum's board ruled out a third-party checkout.",
          "no third-party checkout. The board said no to it twice")],
    ],
    "Guest tickets": [
        [("Ticketing page", "decision", "Members can bring one guest free on every visit.",
          "Members can bring one guest free on every visit"),
         ("Ticketing page", "ask", "Priya Nair asked whether the page can check a membership number by itself.",
          "Can the page check a membership number by itself")],
    ],
    "Leaking tap": [
        [("Ticketing page", "commitment", "Tom Alder will fix the garden's leaking tap on Tuesday, March 10.",
          "I'll fix it on Tuesday")],
        [("Garden watering", "commitment", "Tom Alder will fix the garden's leaking tap on Tuesday, March 10.",
          "I'll fix it on Tuesday")],
    ],
    "Launch date": [
        [("Ticketing page", "decision", "Priya Nair moved the ticketing page's launch from April 10 to April 17.",
          "Let's move the ticketing page to April 17 to match")],
    ],
}  # fmt: skip


def main() -> None:
    prompt = sys.stdin.read()
    title = re.findall(r"^title: (.+)$", prompt, re.M)[-1]
    day = re.findall(r"^date: (\S+)$", prompt, re.M)[-1]
    tries = REPLIES.get(title)
    if tries is None:
        print(json.dumps({"outcome": "skip", "skip_reason": "A thank-you with nothing to find later.", "records": []}))
        return
    subjects = {
        name: uid for uid, name in re.findall(r"^- (M\d+) \| [^|]+ \| [^|]+ \| ([^|\n]+?) (?:\||$)", prompt, re.M)
    }
    refused = "Your last reply was rejected" in prompt
    records = [
        {"subject": subjects.get(subject, subject), "topic": None, "date": day, "kind": kind,
         "statement": statement, "quote": quote, "sensitive": False}
        for subject, kind, statement, quote in tries[min(int(refused), len(tries) - 1)]
    ]  # fmt: skip
    print(json.dumps({"outcome": "records", "skip_reason": None, "records": records}))


if __name__ == "__main__":
    main()
