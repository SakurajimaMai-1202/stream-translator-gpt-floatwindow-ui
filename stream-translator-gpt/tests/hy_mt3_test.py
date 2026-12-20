import json
from types import SimpleNamespace

import pytest

from stream_translator_gpt.hy_mt3 import TermIndex, language_name
from stream_translator_gpt.llm_translator import LLMClient
from stream_translator_gpt.translation_policy import validate_translation


def client(**kwargs):
    options = dict(llm_type=LLMClient.LLM_TYPE.GPT, model="tencent/Hy-MT3-7B",
                   prompt="翻譯成繁體中文", history_size=3, proxy=None, use_json_result=False,
                   provider="llama_cpp", hy_mt2_optimizer_enabled=True)
    options.update(kwargs)
    return LLMClient(**options)


def test_mt3_http_payload(monkeypatch):
    import httpx

    sent = []

    def reply(request):
        sent.append(json.loads(request.content))
        return httpx.Response(200, json={"id": "fixture", "object": "chat.completion", "created": 0,
            "model": "fixture", "choices": [{"index": 0, "finish_reason": "stop",
            "message": {"role": "assistant", "content": "彗星來了"}}]})

    class FixtureClient(httpx.Client):
        def __init__(self, **kwargs):
            super().__init__(transport=httpx.MockTransport(reply), **kwargs)

    monkeypatch.setattr(httpx, "Client", FixtureClient)
    c = client(model="localllm", model_family="hy_mt2", hy_mt2_native_mt3=True,
               api_key="fixture", base_url="http://127.0.0.1:8080/v1", max_output_tokens=96,
               glossary={"すい": "彗星"})
    try:
        result = c.translate_preview("スイが来た")
        assert result["translation"] == "彗星來了"
        assert result["glossary_hits"] == {"スイ": "彗星"}
        body, = sent
        assert [m["role"] for m in body["messages"]] == ["user"]
        assert "スイ 翻译成 彗星" in body["messages"][0]["content"]
        assert (body["temperature"], body["top_p"], body["top_k"], body["repeat_penalty"],
                body["max_tokens"]) == (0.7, 0.6, 20, 1.05, 96)
    finally:
        c.close()


def test_native_defaults_and_sampling():
    c = client(glossary={"星街": "星街彗星"})
    _, p = c.prepare_translation_request("星街です")
    assert p.system_instruction is None
    assert (p.temperature, p.top_p, p.top_k, p.repetition_penalty) == (0.7, 0.6, 20, 1.05)
    assert p.user_content == ("参考下面的翻译：\n星街 翻译成 星街彗星\n"
                              "将以下文本翻译为 繁体中文，注意只需要输出翻译后的结果，不要额外解释：\n\n星街です")
    assert c.prepare_translation_request("こんばんは")[1].user_content.startswith("将以下文本")


@pytest.mark.parametrize("code,name", [("ja", "日语"), ("zh-Hant-TW", "繁体中文"),
                                       ("English", "英语"), ("zh_CN", "简体中文"), ("ko", "韩语")])
def test_language(code, name):
    assert language_name(code) == name


def test_surface_overlap_quota_boundaries_and_conflict():
    index = TermIndex({"すい": "短", "すいちゃん": "星街", "彗星": "星街", "AI": "人工智慧",
                       "が": "濁音", "ABC": "甲", "ａｂｃ": "乙"})
    assert index.match("ｽｲﾁｬﾝ 彗星 PAID AI_2 ＡＩとｶﾞ", 4) == {
        "ｽｲﾁｬﾝ": "星街", "彗星": "星街", "ＡＩ": "人工智慧", "ｶﾞ": "濁音"}
    assert index.match("すいちゃん すい", 5) == {"すいちゃん": "星街", "すい": "短"}
    assert not index.match("abc PAID AI2", 2)
    assert index.match("ABC", 2) == {"ABC": "甲"}
    assert not index.match("すい", 0)


def test_context_is_soft_and_bounded_repair_is_clean():
    c = client(glossary={"ミコ": "小櫻", "すい": "彗星", "古い": "舊"},
               hy_mt2_max_terms=2, hy_mt2_max_context_chars=3)
    kwargs = dict(previous_sources=("古い", "すい"))
    r, p = c.prepare_translation_request("ミコと彼女", **kwargs)
    assert r.glossary == {"ミコ": "小櫻"}
    assert "【背景信息】\nすい\n\n背景术语（仅供理解）：\nすい 翻译成 彗星" in p.user_content
    assert "【待翻译文本】\nミコと彼女" in p.user_content and "古い" not in p.user_content
    assert not validate_translation(r, "小櫻和她")
    assert "彗星" not in c.prepare_translation_request("ミコと彼女", repair=True, **kwargs)[1].user_content


def test_alias_folder_opencc_validation_and_audit(tmp_path, monkeypatch):
    monkeypatch.setenv("STREAM_TRANSLATOR_LOG_DIR", str(tmp_path / "logs"))
    (tmp_path / "terms.json").write_text(json.dumps(
        {"星街": {"target": "软件 ABC", "aliases": ["すいちゃん"]}}), encoding="utf8")
    c = client(hy_mt2_glossary_folder=str(tmp_path), glossary_audit_enabled=True)
    r, p = c.prepare_translation_request("スイチャンです")
    assert "スイチャン 翻译成 软件 ABC" in p.user_content
    output = "軟件ａｂｃ"
    assert not validate_translation(r, output)
    assert "fixed_term_missing" in [i.code for i in validate_translation(r, "無關")]
    assert "prompt_leakage" in [i.code for i in validate_translation(r, "【待翻译文本】" + output)]
    task = SimpleNamespace(transcript=r.source_text, translation=output, _family_request=r)
    assert c.glossary_auditor.audit(task)[0]["compliant"]
    c.close()


def test_protection_style_and_candidates():
    c = client(glossary={"AI": "人工智慧"}, hy_mt2_style_text="口語", hy_mt2_preferences="精簡")
    r, p = c.prepare_translation_request("これは @AI", candidates={"これ": "それ"})
    assert not r.glossary
    for token in ("【翻译任务】", "【口語】", "精簡", "可能为それ", "原样保留：@AI"):
        assert token in p.user_content
    assert "〖" not in p.user_content
    assert "preserve_element_changed" in [i.code for i in validate_translation(r, "這是")]


def test_custom_prompt_and_no_background_on_retry():
    c = client(prompt="人名保留原文", translation_target_language="ja")
    _, p = c.prepare_translation_request("Hello")
    assert "1、人名保留原文" in p.user_content
    assert "翻译为 日语" in p.user_content
    _, retry = c.prepare_translation_request("Hello", previous_sources=("prior",), repair=True)
    assert "prior" not in retry.user_content and "人名保留原文" not in retry.user_content


def test_legacy_model_is_unchanged():
    c = client(model="Hy-MT2", glossary={"星街": "彗星"})
    assert "〖術語〗" in c.prepare_translation_request("星街")[1].user_content


def test_multiple_surfaces_and_duplicate_source():
    c = client(glossary={"スイちゃん": "彗醬", "水星さん": "彗醬", "みこちゃん": "35"})
    source = "スイちゃんと水星さんがメン限でマシュマロ読みながらスパチャに反応してたの草。"
    r, p = c.prepare_translation_request(source, previous_sources=("みこちゃん", " " + source))
    assert r.glossary == {"スイちゃん": "彗醬", "水星さん": "彗醬"}
    assert p.user_content.count(source) == 1
    assert p.user_content.count("翻译成 彗醬") == 2
    assert r.mt3_context_terms == {"みこちゃん": "35"}
    assert "【背景信息】" not in c.prepare_translation_request(source, previous_sources=(source,))[1].user_content
    assert TermIndex({"すい": "彗醬"}).match("すいすいスイ", 3) == {"すい": "彗醬", "スイ": "彗醬"}
    assert "prompt_leakage" in {i.code for i in validate_translation(r, "背景術語（僅供理解）：彗醬")}


@pytest.mark.parametrize("quote", ["《だって僕は》", "『だって僕は』", "「だって僕は」"])
def test_quoted_title_only(quote):
    from stream_translator_gpt.translation_policy import residual_kana_runs, localize_residual_kana

    r, _ = client(translation_target_language="zh-TR").prepare_translation_request(
        "Studio STELLAR立ち上げてから、Echoesで『だって僕は』を出せて本当に嬉しい！")
    output = f"Studio STELLAR成立之後，能在Echoes推出{quote}，我真的好開心！"
    assert not validate_translation(r, output)
    assert not validate_translation(r, quote)
    assert residual_kana_runs(r, output + "よ") == ("よ",)
    assert quote in localize_residual_kana(r, output + "よ")
    for bad in (output + "よ", output.replace(quote, quote[:-1]), output.replace("僕", "君"),
                output.replace(quote, "だって僕は"), output.replace(quote, "《だって僕は」")):
        assert "residual_kana" in {i.code for i in validate_translation(r, bad)}


def test_native_subtitle_validation():
    c = client(glossary={"姉街": "姊街"}, translation_target_language="zh-TR")
    source = "姉街にすいこパスって言われたんだけど、金の斧持ってるだけじゃん！"
    r, _ = c.prepare_translation_request(source)
    task = SimpleNamespace(_family_request=r, translation="姉街叫我星式變態，姉只是漢字。", start_time=None)
    assert c._validate_hy_mt2_output(task) is None
    assert task.translation == "姊街叫我星式變態，姉只是漢字。"
    r_compound, _ = client(
        glossary={"姉街飯": "姊街的飯", "姉街のご飯本": "姊街的食譜"},
        translation_target_language="Traditional Chinese",
    ).prepare_translation_request("姉街飯と姉街のご飯本")
    t_compound = SimpleNamespace(
        _family_request=r_compound,
        translation="我還沒吃過姉街的飯，姉街的食譜出了嗎？",
        start_time=None,
    )
    assert c._validate_hy_mt2_output(t_compound) is None
    assert t_compound.translation == "我還沒吃過姊街的飯，姊街的食譜出了嗎？"
    assert "fixed_term_missing" in {i.code for i in validate_translation(r, "姐姐說的")}
    assert "逐字保留" in c.prepare_translation_request(source, repair=True)[1].user_content
    source = "絶対怖い。 いや、こんなあんた何が怖いねん。一体怖い。"
    output = "絕對怕。  \n欸，像你這樣的，有什麼好怕的啊。  \n到底就是怕。"
    for original in (source, source.replace(" ", "\n")):
        task._family_request, _ = c.prepare_translation_request(original, previous_sources=("前文",))
        task.translation = output
        assert c._validate_hy_mt2_output(task) is None
        assert task.translation == (output if "\n" in original else output.replace("  \n", " "))


def test_native_wrap_preserves_echo_check_and_custom_terms():
    from stream_translator_gpt.hy_mt3 import normalize_subtitle

    c = client(glossary={"姉街": "私人譯名"})
    r, _ = c.prepare_translation_request("姉街です", previous_sources=("前の話",))
    assert normalize_subtitle(r, "姉街") == "姉街"
    c.history_pairs.append(("前の話", "前面說過的話"))
    task = SimpleNamespace(_family_request=r, translation="前面說過的話\n私人譯名", start_time=None,
                           transcript=r.source_text, segment_id=1)
    c._validate_hy_mt2_output(task)
    assert "context_echo_rejected" in task.translation_validation_reasons


def test_concurrent_subtitle_wrap_checks_history_at_retirement(monkeypatch):
    from stream_translator_gpt.common import TranslationTask

    c = client()
    task = TranslationTask(None, (0, 0))
    task.transcript = "次の話に行こう"
    c.submit_source(task)
    task._translation_attempts = 1

    def translate(owner, current):
        owner._prepare_prompt(current)
        current.translation = "先前的話題。\n聊下一個吧。"
        assert owner._validate_hy_mt2_output(current) is None

    c.provider_adapter = SimpleNamespace(translate=translate)
    monkeypatch.setattr(c, "_report_attempt", lambda *args: None)
    c.translate(task)
    assert task.translation == "先前的話題。 聊下一個吧。"
    c.history_pairs.append(("前の話", "先前的話題。"))
    c.retire_translation(task)
    assert task.translation_error == "context_echo_rejected"
