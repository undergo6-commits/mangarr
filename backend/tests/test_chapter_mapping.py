from mangarr.chapter_mapping import assess_release


def test_number_agreement_is_not_confirmation():
    assert assess_release("1.5", [1, 1.5, 2]).state == "provisional"


def test_unknown_number():
    assert assess_release(3, [1, 2]).state == "unmapped"


def test_explicit_number_translation():
    result = assess_release(10, [1, 2], approved_numbers=[2])
    assert result.state == "confirmed"
    assert result.canonical_numbers == (2,)


def test_combined_release():
    assert assess_release(1, [1, 2], approved_numbers=[1, 2]).state == "combined"


def test_conflicting_mapping():
    assert assess_release(1, [1, 2], approved_numbers=[3]).state == "conflicting"


def test_duplicate_mapping():
    assert assess_release(1, [1, 2], approved_numbers=[1, 1]).state == "conflicting"
