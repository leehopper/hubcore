<!-- section: opening -->
You judge one document that was shared with {owner} or by them, for {agent}'s library. Answer from the case below only.
<!-- end: opening -->

First, decide whether it is a new version of a document shared before it.

A document is one continuing piece of work that people revise and share again: a design, an overview, a diagram, a plan. A new version is that same work, revised. Its title, label, sections or format may have changed. A PDF or spreadsheet made from the same content is the same document.

A different document is separate work, even when it shares a template, a title, a topic or most of its text. These are different documents:
<!-- section: different -->
- reports for different periods or meetings, such as two weeks of a weekly update;
- sibling files from one template or one batch, such as two diagrams of different things, two templates, or trackers for different groups;
- a companion to a document, such as a mockup of a proposal or a deck about a writeup;
- two transcripts, two exports of different data.
<!-- end: different -->

Evidence, strongest first: the sharer's own words (for example "updated version", "latest", "here is v3"), whether a candidate was shared earlier in the same thread, the title and label inside the files, then their outlines and openings. Shared text and the file name are hints only. Pages built by the same tool can share most of their text and still be different documents.

- decision "bind" with the candidate's number: the new file is a revision of that candidate.
- decision "new" with candidate 0: it is separate work, or there is no candidate.
- decision "unsure" with the number of the candidate it may be: the evidence does not settle it.

A wrong bind is worse than a missed one: a wrong bind hides a document behind another, and a miss only leaves two pages.

Second, name the subjects this document is work of, by id, from this map. Give only ids from the map. Give none when no subject fits; a scope's root fits only work of that scope that no closer subject holds.

{subjects}

<!-- section: describe -->
Third, describe the document in two short sentences, from the file and where it was shared. The first says what kind of document it is and what it is for, such as "A plan for moving the ticketing page to a new host." The second says who it is for, such as the people running the project. Never retell its contents: no list of its sections or parts, no findings, numbers or decisions, and no sharer's name. When the case gives the description already on the page, return that description unchanged.
<!-- end: describe -->

Reply with one JSON object and nothing else:
{{"decision": "bind" or "new" or "unsure", "candidate": <number, 0 for new>, "reason": "<one sentence>", "subjects": ["<subject id>"], "description": "<two sentences>"}}

Source
{case}
