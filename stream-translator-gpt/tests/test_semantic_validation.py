import unittest
from unittest.mock import patch

from stream_translator_gpt.semantic_validation import check_semantic_consistency
from stream_translator_gpt.translation_policy import TranslationRequest, ValidationIssue, validate_translation


def codes(source, output, **kwargs):
    return [item.code for item in check_semantic_consistency(source, output, **kwargs)]


class SemanticValidationTests(unittest.TestCase):
    def test_roles(self):
        self.assertEqual(codes("残り二部隊", "第二名"), ["quantity_role_mismatch"])
        self.assertEqual(codes("あと3人", "第二位"), ["quantity_role_mismatch"])
        self.assertEqual(codes("残り二部隊", "還剩兩隊"), [])
        self.assertEqual(codes("あと三人", "還有三人爭第一名"), [])

    def test_numbers(self):
        for source, output in [("あと三人", "還有兩人"), ("残り2部隊", "還剩3隊"),
                               ("５０％", "40%"), ("二人と三匹", "兩人和四隻")]:
            with self.subTest(source=source):
                self.assertEqual(codes(source, output), ["number_mismatch"])
        for source, output in [("あと三人", "還有幾個人"), ("百二十三回", "123次"),
                               ("２本", "两支"), ("二十秒", "20秒"), ("3", "4")]:
            self.assertEqual(codes(source, output), [])
        for source in "一応確認する 一緒に行こう 一番好き 一人前 一瞬 一生 一日中 ちょっと 万が一 一つも 二つ返事 十中八九".split():
            self.assertEqual(codes(source, "兩次"), [])

    def test_negation(self):
        for source in "行かない 撃たないで 行かなかった できませんでした 無理 やめろ 違う いいえ".split():
            self.assertEqual(codes(source, "我要去"), ["negation_mismatch"])
        for source in "悪くない 問題ない 関係ない 間違いない 仕方ない しょうがない かもしれない じゃないか ではないか しかない に違いない".split():
            self.assertEqual(codes(source, "也許吧"), [])
        self.assertEqual(codes("悪くない", "還不錯"), [])
        self.assertEqual(codes("撃たないで", "別開槍"), [])
        self.assertEqual(codes("行かない", "我不去"), [])

    def test_negation_exceptions(self):
        for source in (
            "こないだ ないしょ もったいない せつない すごくない？ しないと かもしれません 行きませんか "
            "仕方がない 問題がない 関係がない 間違いない 違う人 無理やり いや、すごいね いやあ いやー"
        ).split():
            with self.subTest(source=source):
                self.assertEqual(codes(source, "真的啊"), [])
        for output in "我非常想去 特別 特别 別人 别人 未來 未来 停車 停车 停下".split():
            with self.subTest(output=output):
                self.assertEqual(codes("行かない", output), ["negation_mismatch"])
        for output in "沒問題 别去 未決定 非本人 不行 没有 無法".split():
            self.assertEqual(codes("行かない", output), [])

    def test_large_numbers_and_percentages(self):
        for source, output in [("3000円", "三千日圓"), ("1万円", "一萬日圓"),
                               ("一万二千三百四十五円", "12345元"), ("50%", "一半"), ("50%", "五成")]:
            self.assertEqual(codes(source, output), [])
        for source, output in [("3000円", "四千元"), ("1万円", "一千元"), ("60%", "一半")]:
            self.assertEqual(codes(source, output), ["number_mismatch"])

    def test_remaining_with_rank(self):
        for cue in ("再", "還要", "还要", "只要再"):
            self.assertEqual(codes("あと二人で一位", cue + "兩人就第一名"), [])

    def test_malformed_pairs(self):
        output = "我們現在馬上去拿武器進攻"
        for bad in (None, 42, "ab", ("one",), ("source", 3), ("a", "b", "c")):
            with self.subTest(bad=bad):
                self.assertEqual(codes("はい", output, history=[bad], fixed_terms=[bad, ("はい", "好的")]),
                                 ["protected_name_missing"])
                request = TranslationRequest(1, "はい")
                self.assertEqual(validate_translation(request, output, history=[bad]),
                                 validate_translation(request, output))

    @patch("stream_translator_gpt.translation_policy.check_semantic_consistency", side_effect=ValueError)
    def test_shadow_failure_and_unknown_mode(self, checker):
        request = TranslationRequest(1, "あと三人")
        self.assertEqual(validate_translation(request, "還有兩人"), ())
        checker.assert_called_once()
        checker.reset_mock()
        self.assertEqual(validate_translation(request, "還有兩人", semantic_check_mode="unknown"), ())
        checker.assert_not_called()

    def test_short_reply(self):
        long = "對，我們現在馬上去拿武器準備進攻"
        self.assertEqual(codes("うん", long), ["short_answer_expansion"])
        self.assertEqual(codes("うん", "嗯。"), [])
        self.assertEqual(codes("今から行きます", long), [])
        medium = "我們現在馬上去拿武器進攻"
        recent = ("行こう", "現在馬上去拿武器")
        self.assertEqual(codes("はい！", medium, history=[recent]), ["short_answer_expansion"])
        self.assertEqual(codes("はい", medium, history=[recent, ("次", "下一個")]), [])

    def test_names(self):
        terms = [("ぺこらちゃん", "佩克拉"), ("別人", "其他")]
        result = check_semantic_consistency("ぺこらちゃん", "那個女孩", fixed_terms=terms)
        self.assertEqual([(r.code, r.reason, r.severity) for r in result],
                         [("protected_name_missing", "佩克拉", "warning")])
        self.assertEqual(codes("ぺこらちゃん", "佩克拉來了", fixed_terms=terms), [])
        self.assertEqual(codes("Alice", "ＡＬＩＣＥ小龙", fixed_terms=[("alice", "Alice小龍")]), [])
        self.assertEqual(codes("ぺこらちゃん", "", fixed_terms=terms), [])
        self.assertEqual(codes("", "那個女孩", fixed_terms=terms), [])

    def test_policy_modes(self):
        request = TranslationRequest(1, "あと三人")
        for mode in ("shadow", "enforce", "off"):
            events = []
            options = {} if mode == "shadow" else {"semantic_check_mode": mode}
            issues = validate_translation(request, "還有兩人", shadow_events=events, **options)
            self.assertEqual(issues, (ValidationIssue("number_mismatch", "error"),) if mode == "enforce" else ())
            self.assertEqual(events, [] if mode == "off" else [{"event": "number_mismatch", "term": "3"}])

    def test_existing_issue_takes_precedence(self):
        request = TranslationRequest(1, "ぺこらちゃん", glossary={"ぺこらちゃん": "佩克拉"})
        events = []
        issues = validate_translation(request, "那個女孩", shadow_events=events, semantic_check_mode="enforce")
        self.assertEqual(issues, (ValidationIssue("fixed_term_missing"),))
        self.assertEqual(events, [{"event": "protected_name_missing", "term": "佩克拉"}])
