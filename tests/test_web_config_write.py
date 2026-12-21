"""Loopback destination validation at load time and transport construction."""
from dataclasses import replace

import pytest

from src.web.config import load_web_settings
from src.web.write_client import WriteClient, validate_api_base_url
from tests.test_web_security import _make_settings


@pytest.mark.parametrize('url', [
    'https://127.0.0.1:8765', 'http://localhost:8765', 'http://example.com:8765',
    'http://10.0.0.1:8765', 'http://8.8.8.8:8765', 'http://127.0.0.1',
    'http://127.0.0.1:0', 'http://127.0.0.1:65536', 'http://127.0.0.1:8767',
    'http://user@127.0.0.1:8765', 'http://127.0.0.1:8765/',
    'http://127.0.0.1:8765?x', 'http://127.0.0.1:8765#x',
    'http://[::1%lo0]:8765', 'http://2130706433:8765', 'http://127.1:8765',
    'http://127.0.0.1:8765?', 'http://127.0.0.1:8765#',
])
def test_ssrf_fail_closed(tmp_path, url):
    with pytest.raises(ValueError):
        WriteClient(url, 8767)
    with pytest.raises(ValueError):
        replace(_make_settings(tmp_path), api_base_url=url)
    with pytest.raises(ValueError):
        load_web_settings(repo_root=tmp_path, environ={'PM_WEB_API_BASE_URL': url})


@pytest.mark.parametrize('url', ['http://127.0.0.1:8765', 'http://[::1]:8765'])
def test_loopback_and_environment_override(tmp_path, url):
    assert validate_api_base_url(url, 8767) == url
    config = tmp_path/'config.yaml'
    config.write_text('web:\n  api_base_url: "http://127.0.0.1:8877"\n')
    assert load_web_settings(config, repo_root=tmp_path, environ={}).api_base_url.endswith(':8877')
    assert load_web_settings(config, repo_root=tmp_path, environ={'PM_WEB_API_BASE_URL': url}).api_base_url == url


def test_r2_yaml_null_uses_default_and_empty_env_fails_closed(tmp_path):
    config = tmp_path/'config.yaml'
    config.write_text('web:\n  api_base_url: null\n')
    assert load_web_settings(config, repo_root=tmp_path, environ={}).api_base_url == 'http://127.0.0.1:8765'
    with pytest.raises(ValueError):
        load_web_settings(config, repo_root=tmp_path, environ={'PM_WEB_API_BASE_URL': ''})
