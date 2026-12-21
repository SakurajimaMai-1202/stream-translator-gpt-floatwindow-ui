from subtitle_history import classify_subtitle_update, find_subtitle_index


def test_translation_update_merges_one_millisecond_timestamp_drift():
    lines = [{
        "timestamp": "00:02:10,015 -> 00:02:11,936",
        "original": "新たな未来",
        "translated": "",
    }]
    translated = {
        "timestamp": "00:02:10,016 -> 00:02:11,936",
        "segment_id": 23,
        "original": "新たな未来",
        "translated": "新的未來",
    }

    assert find_subtitle_index(lines, translated) == 0


def test_similar_timestamp_does_not_merge_different_text():
    lines = [{
        "timestamp": "00:02:10,015 -> 00:02:11,936",
        "original": "新たな未来",
    }]
    next_line = {
        "timestamp": "00:02:10,016 -> 00:02:11,936",
        "original": "別の文",
    }

    assert find_subtitle_index(lines, next_line) == -1


def test_same_text_outside_timestamp_tolerance_stays_separate():
    lines = [{
        "timestamp": "00:02:10,015 -> 00:02:11,936",
        "original": "新たな未来",
    }]
    repeated_later = {
        "timestamp": "00:02:10,100 -> 00:02:12,021",
        "original": "新たな未来",
    }

    assert find_subtitle_index(lines, repeated_later) == -1


def test_classify_subtitle_update_handles_provisional_lifecycle():
    assert classify_subtitle_update(None, {"state": "provisional", "revision": 1}) == "insert"
    assert classify_subtitle_update(None, {"state": "cancelled", "revision": 2}) == "ignore"

    provisional_r1 = {"segment_id": 1, "state": "provisional", "revision": 1}
    assert classify_subtitle_update(provisional_r1, {"segment_id": 1, "state": "provisional", "revision": 2}) == "update"
    assert classify_subtitle_update(provisional_r1, {"segment_id": 1, "state": "final"}) == "update"
    assert classify_subtitle_update(provisional_r1, {"segment_id": 1, "state": "cancelled", "revision": 1}) == "remove"
    assert classify_subtitle_update(provisional_r1, {"segment_id": 1, "state": "cancelled", "revision": 0}) == "ignore"

    provisional_r2 = {"segment_id": 1, "state": "provisional", "revision": 2}
    assert classify_subtitle_update(provisional_r2, {"segment_id": 1, "state": "provisional", "revision": 1}) == "ignore"

    final_row = {"segment_id": 1, "state": "final"}
    assert classify_subtitle_update(final_row, {"segment_id": 1, "state": "provisional", "revision": 9}) == "ignore"
    assert classify_subtitle_update(final_row, {"segment_id": 1, "state": "cancelled", "revision": 9}) == "ignore"

