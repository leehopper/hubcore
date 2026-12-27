from hubcore.versions import without_withheld


def test_withheld_turn_also_loses_the_old_title() -> None:
    old = "---\ntitle: remove this text\n---\n### 10:00 speaker [id 000000000001]\nremove this text\n"
    current = "---\nredacted: true\n---\n### 10:00 withheld: [id 000000000001]\nits text is not kept\n"
    turn = "### 10:01 speaker [id 000000000002]\n"
    assert without_withheld(old + turn + "earlier", current + turn + "later") == current + turn + "earlier"
