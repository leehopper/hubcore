from hubcore.versions import without_withheld


def test_withheld_turn_also_loses_the_old_title() -> None:
    old = "---\ntitle: remove this text\n---\n### 10:00 speaker [id 000000000001]\nremove this text\n"
    current = "---\nredacted: true\n---\n### 10:00 withheld: [id 000000000001]\nits text is not kept\n"
    turn = "### 10:01 speaker [id 000000000002]\n"
    assert without_withheld(old + turn + "earlier", current + turn + "later") == current + turn + "earlier"


def test_other_day_loses_the_old_title_and_keeps_its_turns() -> None:
    old = '---\ntype: session-day\ntitle: "a\\x7Fb"\n---\n'
    current = "---\ntype: session-day\n---\n"
    turns = "### 10:00 speaker [id 000000000001]\nfirst\n### 10:01 speaker [id 000000000002]\nsecond\n"
    earlier = "title: body text\n" + turns
    assert without_withheld(old + earlier, current + "edited\n" + turns.replace("first", "edited")) == current + earlier


def test_changed_title_keeps_the_older_version() -> None:
    old = "---\ntype: session-day\ntitle: old topic\n---\n### 10:00 speaker [id 000000000001]\nfirst\n"
    assert without_withheld(old, old.replace("old topic", '"a\\x7Fb"')) == old
