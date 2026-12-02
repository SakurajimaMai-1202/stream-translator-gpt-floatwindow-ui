import sys
from types import SimpleNamespace
from unittest.mock import Mock

import numpy as np
import pytest

from stream_translator_gpt.audio_getter import _LoopbackDecimator
from stream_translator_gpt.common import ApiKeyPool, ClientPool


@pytest.mark.parametrize('proxy', [None, 'http://proxy.example:8080'])
@pytest.mark.parametrize('base_url', [None, 'https://google.example'])
def test_clients_keep_tls_defaults(monkeypatch, proxy, base_url):
    class Pool(ClientPool):
        pass

    openai, transport, google = Mock(), Mock(), Mock()
    monkeypatch.setattr(ApiKeyPool, 'init', Mock())
    monkeypatch.setitem(sys.modules, 'openai', SimpleNamespace(OpenAI=openai))
    monkeypatch.setitem(sys.modules, 'httpx', SimpleNamespace(Client=transport))
    monkeypatch.setitem(sys.modules, 'google', SimpleNamespace(genai=SimpleNamespace(Client=google)))

    Pool.init('openai-key', 'google-key', proxy, base_url)
    transport.assert_called_once_with(proxy=proxy)
    openai.assert_called_once_with(api_key='openai-key', http_client=transport.return_value)
    options = {'client_args': {'proxy': proxy}} if proxy else {}
    if base_url:
        options['base_url'] = base_url
    google.assert_called_once_with(api_key='google-key', http_options=options)


def test_hf_proxy_preserves_session_verification(monkeypatch):
    from stream_translator_gpt.audio_transcriber import _apply_hf_proxy

    session = SimpleNamespace(verify='custom-ca.pem')
    hub = SimpleNamespace(utils=SimpleNamespace(get_session=lambda: session))
    monkeypatch.setitem(sys.modules, 'huggingface_hub', hub)
    proxy = 'http://proxy.example:8080'
    _apply_hf_proxy(proxy)
    assert session.proxies == {'http': proxy, 'https': proxy}
    assert session.verify == 'custom-ca.pem'


def test_loopback_decimation_matches_continuous_fir():
    source = np.random.default_rng(42).normal(size=4097).astype(np.float32)
    taps = np.sinc(0.3 * (np.arange(63) - 31)) * np.hamming(63)
    expected = np.convolve(source, taps / taps.sum())[:len(source):3]
    one_shot = _LoopbackDecimator().process(source)
    np.testing.assert_allclose(one_shot, expected, atol=1e-7)

    decimator = _LoopbackDecimator()
    chunks = np.split(source, [0, 1, 2, 63, 64, 1535, 1536, 1538])
    outputs = []
    consumed = produced = 0
    for chunk in chunks:
        output = decimator.process(chunk)
        outputs.append(output)
        consumed += len(chunk)
        produced += len(output)
        assert produced == (consumed + 2) // 3
    np.testing.assert_array_equal(np.concatenate(outputs), one_shot)
