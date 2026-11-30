"""契约回归（评审 B5 修订）：锁定 tavily_finance_search 工具输出格式逐字节不变。"""

import asyncio
from unittest.mock import patch

import pytest

from aistock_agent.tools.search_tools import tavily_finance_search


def test_tavily_finance_search_output_format_stable():
    """固定 fixture 下输出格式 = `- {title}\n  {content[:200]}...\n  来源: {url}`。

    fixture content 不得以 `...` 结尾，否则 tool 会追加出 6 个点、断言错位。
    两个 `.search` 可用行都保留：一是 mock TavilyService.search 返回值形态，
    二是 rely on 现有 @safe_tool_call 对异常的降级（此处只验证成功路径）。
    """
    fixture_result = {
        "results": [
            {
                "title": "美联储加息",
                "content": "美联储宣布加息25个基点",
                "url": "https://example.com/1",
            }
        ],
        "provider": "tavily",
        "outcome": "ok",
    }

    def fake_search(query, *, topic="news", max_results=5):
        return fixture_result

    with patch("aistock_agent.tools.search_tools.TavilyService.search", side_effect=fake_search):
        text = asyncio.run(tavily_finance_search.ainvoke({"query": "美联储利率"}))

    assert text.startswith(
        "- 美联储加息\n  美联储宣布加息25个基点...\n  来源: https://example.com/1"
    )


def test_build_providers_respects_config_order(monkeypatch):
    """SEARCH_ENABLED_PROVIDERS 决定 provider 链顺序（anysearch 优先）。"""
    from aistock_agent.config import settings
    from aistock_agent.tools.data.tavily import _build_providers

    orig_enabled = settings.search_enabled_providers
    # 各 provider 需 key 非空才入链；显式铺开避免依赖部署环境 key 配置
    orig_keys = (
        settings.tavily_api_key,
        settings.tavily_api_keys,
        settings.doubao_api_key,
        settings.doubao_api_keys,
        settings.anysearch_api_key,
        settings.anysearch_api_keys,
    )
    try:
        settings.search_enabled_providers = "anysearch,tavily,doubao"
        settings.tavily_api_key = "k-t"
        settings.tavily_api_keys = ""
        settings.doubao_api_key = "k-d"
        settings.doubao_api_keys = ""
        settings.anysearch_api_key = "k-a"
        settings.anysearch_api_keys = ""
        providers = _build_providers()
        assert [p.name for p in providers] == ["anysearch", "tavily", "doubao"]
    finally:
        settings.search_enabled_providers = orig_enabled
        (
            settings.tavily_api_key,
            settings.tavily_api_keys,
            settings.doubao_api_key,
            settings.doubao_api_keys,
            settings.anysearch_api_key,
            settings.anysearch_api_keys,
        ) = orig_keys


@pytest.fixture
def _scope_settings(monkeypatch):
    """铺开三 provider 的 key 与固定链序，避免依赖部署环境配置。"""
    from aistock_agent.config import settings

    monkeypatch.setattr(settings, "search_enabled_providers", "tavily,doubao,anysearch")
    monkeypatch.setattr(settings, "tavily_api_key", "k-t")
    monkeypatch.setattr(settings, "tavily_api_keys", "")
    monkeypatch.setattr(settings, "doubao_api_key", "k-d")
    monkeypatch.setattr(settings, "doubao_api_keys", "")
    monkeypatch.setattr(settings, "anysearch_api_key", "k-a")
    monkeypatch.setattr(settings, "anysearch_api_keys", "")


def test_build_providers_scope_domestic_puts_anysearch_first(_scope_settings):
    """scope=domestic：国内政策/产业检索把 anysearch 排到链首。"""
    from aistock_agent.tools.data.tavily import _build_providers

    assert [p.name for p in _build_providers(scope="domestic")] == [
        "anysearch",
        "doubao",
        "tavily",
    ]


def test_build_providers_scope_global_puts_tavily_first(_scope_settings):
    """scope=global：海外资讯检索把 tavily 排到链首。"""
    from aistock_agent.tools.data.tavily import _build_providers

    assert [p.name for p in _build_providers(scope="global")] == [
        "tavily",
        "doubao",
        "anysearch",
    ]


def test_build_providers_scope_none_keeps_configured_order(_scope_settings):
    """不传 scope：保持 SEARCH_ENABLED_PROVIDERS 顺序（零回归）。"""
    from aistock_agent.tools.data.tavily import _build_providers

    assert [p.name for p in _build_providers()] == ["tavily", "doubao", "anysearch"]


def test_build_providers_dedups_duplicate_config_entries(monkeypatch):
    """重复配置项去重且保持首现顺序（anysearch,tavily,anysearch → anysearch,tavily）。"""
    from aistock_agent.config import settings
    from aistock_agent.tools.data.tavily import _build_providers

    orig_enabled = settings.search_enabled_providers
    orig_keys = (
        settings.tavily_api_key,
        settings.tavily_api_keys,
        settings.doubao_api_key,
        settings.doubao_api_keys,
        settings.anysearch_api_key,
        settings.anysearch_api_keys,
    )
    try:
        settings.search_enabled_providers = "anysearch,tavily,anysearch"
        settings.tavily_api_key = "k-t"
        settings.tavily_api_keys = ""
        settings.doubao_api_key = ""
        settings.doubao_api_keys = ""
        settings.anysearch_api_key = "k-a"
        settings.anysearch_api_keys = ""
        providers = _build_providers()
        assert [p.name for p in providers] == ["anysearch", "tavily"]
    finally:
        settings.search_enabled_providers = orig_enabled
        (
            settings.tavily_api_key,
            settings.tavily_api_keys,
            settings.doubao_api_key,
            settings.doubao_api_keys,
            settings.anysearch_api_key,
            settings.anysearch_api_keys,
        ) = orig_keys
