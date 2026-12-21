import unittest

from stream_translator_gpt.llm_translator import LLMClient


def make_client(model="Hy-MT3", **options):
    return LLMClient(
        llm_type="GPT", model=model, model_family="hy_mt2",
        prompt="Translate to Traditional Chinese", history_size=3, proxy="",
        use_json_result=False, api_key="dummy", base_url="https://example.invalid/v1",
        **options)


def terms(client, source, **options):
    request, _ = client.prepare_translation_request(source, **options)
    return request.glossary


def prime_fps(client):
    terms(client, "敵が見えた")
    terms(client, "アーマー割った")


class ContextWiringTests(unittest.TestCase):
    def test_hy_mt2_context(self):
        options = dict(model="tencent/HY-MT1.5-7B", hy_mt2_optimizer_enabled=True,
                       hy_mt2_native_mt3=False, contextual_disambiguation=True)
        client = make_client(**options)
        self.assertIsNone(client.mt3_terms)
        terms(client, "敵が見えた", repair=True)
        self.assertIsNone(client._context_tracker)
        prime_fps(client)
        self.assertEqual(terms(client, "ピークしよう")["ピーク"], "探頭")
        self.assertNotIn("ピーク", terms(client, "ピークしよう", repair=True))
        client.reset_context()
        self.assertNotIn("ピーク", terms(client, "ピークしよう"))

        personal = make_client(glossary={"ピーク": "高峰"}, **options)
        prime_fps(personal)
        self.assertEqual(terms(personal, "ピークしよう")["ピーク"], "高峰")

    def test_default_off(self):
        client = make_client()
        self.assertIsNotNone(client.mt3_terms)
        prime_fps(client)
        self.assertNotIn("ピーク", terms(client, "ピークしよう"))
        self.assertIsNone(client._context_tracker)

    def test_current_turn_counts(self):
        client = make_client(contextual_disambiguation=True)
        terms(client, "敵が見えた")
        self.assertEqual(terms(client, "アーマー割った、ピークしよう")["ピーク"], "探頭")

    def test_fps_and_reset(self):
        client = make_client(contextual_disambiguation=True)
        prime_fps(client)
        self.assertEqual(terms(client, "ピークしよう")["ピーク"], "探頭")
        client.reset_context()
        self.assertIsNone(client._context_tracker.active_context)
        self.assertNotIn("ピーク", terms(client, "ピークしよう"))

    def test_personal_overrides_context(self):
        client = make_client(contextual_disambiguation=True, glossary={"ピーク": "高峰"})
        prime_fps(client)
        self.assertEqual(terms(client, "ピークしよう")["ピーク"], "高峰")

    def test_session_update_clear_and_priority(self):
        client = make_client(contextual_disambiguation=True, session_glossary={"チーム": "團隊"})
        self.assertEqual(terms(client, "チーム")["チーム"], "團隊")
        client.set_session_glossary({"チーム": "隊伍"})
        self.assertEqual(terms(client, "チーム")["チーム"], "隊伍")
        client.set_session_glossary(None)
        self.assertNotIn("チーム", terms(client, "チーム"))
        personal = make_client(contextual_disambiguation=True, glossary={"チーム": "團隊"})
        personal.set_session_glossary({"チーム": "隊伍"})
        self.assertEqual(terms(personal, "チーム")["チーム"], "團隊")

    def test_repair_skips_selection_and_tracking(self):
        client = make_client(contextual_disambiguation=True)
        terms(client, "敵が見えた")
        terms(client, "アーマー割った", repair=True)
        self.assertNotIn("ピーク", terms(client, "ピークしよう"))
        terms(client, "アーマー割った")
        self.assertEqual(client._context_tracker.active_context, "fps")
        self.assertNotIn("ピーク", terms(client, "ピークしよう", repair=True))
