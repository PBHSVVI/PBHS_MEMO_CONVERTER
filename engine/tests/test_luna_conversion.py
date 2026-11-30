from engine.src.memo_engine.luna_conversion import CONVERTER_ISSUE, TEACHER_DECISION, _exception, _group_questions


def test_source_groups_preserve_neighbouring_questions_and_split_only_large_families():
    source = [{"question_id": f"{major}.{item}"} for major, length in ((3, 4), (4, 4), (19, 14))
              for item in range(1, length + 1)]
    groups = _group_questions(source)
    assert [len(group) for group in groups] == [8, 12, 2]
    assert [row for group in groups for row in group] == source


def test_only_an_independently_identified_source_decision_reaches_the_teacher():
    item = {"question_id": "8.2", "source_block_index": 3}
    asset = {"path": "internal/visual/regions/owned.png", "page": 2}
    proposed = {"decision": "teacher_decision", "explanation": "Confirm the tick at the conclusion.",
                "routes": [{"lines": [{"text": "The first quantity is greater."}]}]}
    assert _exception(item, asset, {"primary": proposed, "moderation": {"decision": "corrected"}})["category"] == CONVERTER_ISSUE
    review = {"decision": "teacher_decision", "explanation": "The last printed mark is missing a visible tick."}
    result = _exception(item, asset, {"primary": proposed, "moderation": review})
    assert result["category"] == TEACHER_DECISION
    assert result["suggestions"][0]["rendered_asset_ref"] == asset["path"]
    assert result["suggestions"][0]["clarification"]["routes"] == proposed["routes"]
