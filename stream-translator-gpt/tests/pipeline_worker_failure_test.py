from unittest.mock import Mock

import pytest

from stream_translator_gpt import pipeline_runner
from stream_translator_gpt.common import PipelineWorkers


def test_worker_failure_reaches_owner_with_original_cause():
    workers = PipelineWorkers()
    original = RuntimeError('mat1 and mat2 must have the same dtype')

    def fail():
        raise original

    workers.start(fail).join(timeout=2)
    with pytest.raises(RuntimeError, match='Pipeline worker') as caught:
        workers.raise_if_failed()
    assert caught.value.__cause__ is original


@pytest.mark.parametrize('fail', [True, False])
def test_pipeline_does_not_wait_forever_after_asr_failure(monkeypatch, fail):
    class Getter:
        stopped = False

        def loop(self, output_queue):
            output_queue.put('audio')
            output_queue.put(None)

        def stop(self):
            self.stopped = True

    class Forward:
        def loop(self, input_queue, output_queue):
            while True:
                item = input_queue.get()
                output_queue.put(item)
                if item is None:
                    return

    class ASR(Forward):
        def loop(self, input_queue, output_queue):
            if fail:
                input_queue.get()
                raise RuntimeError('ASR failed')
            super().loop(input_queue, output_queue)

    class Exporter:
        def loop(self, input_queue):
            while input_queue.get() is not None:
                pass

    getter = Getter()
    monkeypatch.setattr(pipeline_runner.ClientPool, 'init', lambda **_: None)
    monkeypatch.setattr(pipeline_runner, 'create_audio_getter', lambda *_: getter)
    monkeypatch.setattr(pipeline_runner, 'create_slicer', lambda *_: Forward())
    monkeypatch.setattr(pipeline_runner, 'create_subtitle_segmenter', lambda *_: Forward())
    monkeypatch.setattr(pipeline_runner, 'create_translator', lambda *_: None)
    monkeypatch.setattr(pipeline_runner, 'create_exporter', lambda *_: Exporter())
    if fail:
        with pytest.raises(RuntimeError, match='ASR failed'):
            pipeline_runner.run_inprocess_pipeline('test.wav', {}, ASR())
    else:
        assert pipeline_runner.run_inprocess_pipeline('test.wav', {}, ASR()) == 0
    assert getter.stopped


def test_pipeline_resets_translation_session_before_capture(monkeypatch):
    from types import SimpleNamespace
    events = []
    monkeypatch.setattr(pipeline_runner.ClientPool, 'init', lambda **_: None)
    monkeypatch.setattr(pipeline_runner, 'create_slicer', lambda *_: object())
    monkeypatch.setattr(pipeline_runner, 'create_translator', lambda *_: SimpleNamespace(
        llm_client=SimpleNamespace(reset_context=lambda: events.append('reset'))))
    monkeypatch.setattr(pipeline_runner, 'create_subtitle_segmenter', lambda *_: object())
    monkeypatch.setattr(pipeline_runner, 'create_exporter', lambda *_: object())
    def capture(*_):
        events.append('capture')
        raise RuntimeError('stop before workers')
    monkeypatch.setattr(pipeline_runner, 'create_audio_getter', capture)
    for source in ('first.wav', 'second.wav'):
        with pytest.raises(RuntimeError, match='stop before workers'):
            pipeline_runner.run_inprocess_pipeline(source, {}, SimpleNamespace())
    assert events == ['reset', 'capture', 'reset', 'capture']


@pytest.mark.parametrize("provider", ["gemini", "openai"])
def test_preload_translator_passes_glossary_audit_option(monkeypatch, provider):
    from stream_translator_gpt import llm_translator

    client_class = Mock(LLM_TYPE=llm_translator.LLMClient.LLM_TYPE)
    monkeypatch.setattr(llm_translator, "LLMClient", client_class)
    monkeypatch.setattr(llm_translator, "ParallelTranslator", Mock())

    pipeline_runner.create_translator({
        "translation_prompt": "Translate",
        "translation_provider": provider,
        "translation_glossary_audit_enabled": True,
    })

    client_class.assert_called_once()
    assert client_class.call_args.kwargs["glossary_audit_enabled"] is True
