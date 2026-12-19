"""config.py 配置测试 — 验证新增字段默认值 + env 覆盖 + llm.py 读取配置

测试覆盖：
- 新增配置字段的默认值
- 环境变量覆盖默认值
- get_quick_think / get_deep_think 从 config 读取 temperature/max_tokens
- get_quick_think 在 env 覆盖时读取覆盖值（验收标准）
"""

from unittest.mock import patch

from aistock_agent.config import Settings


def test_settings_ignores_legacy_langfuse_configuration(tmp_path, monkeypatch):
    env_file = tmp_path / ".env.production"
    env_file.write_text(
        "LANGFUSE_ENABLED=true\nLANGFUSE_HOST=http://127.0.0.1:3020\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "obsolete")

    config = Settings(_env_file=env_file).model_dump()

    assert not any(key.startswith("langfuse_") for key in config)

# =============================================================================
# 默认值测试
# =============================================================================


class TestConfigDefaults:
    """验证新增字段的默认值"""

    def test_quick_think_temperature_default(self):
        s = Settings()
        assert s.quick_think_temperature == 0.1

    def test_quick_think_max_tokens_default(self):
        s = Settings()
        assert s.quick_think_max_tokens == 2000

    def test_deep_think_temperature_default(self):
        s = Settings()
        assert s.deep_think_temperature == 0.3

    def test_deep_think_max_tokens_default(self):
        s = Settings()
        assert s.deep_think_max_tokens == 4000

    def test_redis_max_connections_default(self):
        s = Settings()
        assert s.redis_max_connections == 10

    def test_http_timeout_seconds_default(self):
        s = Settings()
        assert s.http_timeout_seconds == 10.0

    def test_langsmith_enabled_default(self):
        s = Settings()
        assert s.langsmith_enabled is False

    def test_langsmith_api_key_default(self):
        s = Settings()
        assert s.langsmith_api_key is None

    def test_langsmith_project_default(self):
        s = Settings()
        assert s.langsmith_project == "aistock-agent"

    def test_node_api_base_url_default(self):
        """node_api_base_url 已存在，验证默认值不变"""
        s = Settings()
        assert s.node_api_base_url == "http://localhost:3000"

    def test_cors_origins_default(self):
        """cors_origins 默认值为 ["*"]（允许所有源）"""
        s = Settings()
        assert s.cors_origins == ["*"]

    def test_log_level_exists(self):
        """log_level 已存在，验证可访问；默认值必须为大写 INFO。

        Python 的 logging.basicConfig(level=...) 对级别名大小写敏感，
        小写 "info" 会导致级别解析失败（logging.getLevelName("info") 返回字符串而非整数）。
        Task 4 的 structlog 配置也期望大写级别名，故默认值必须为 "INFO"。
        """
        s = Settings()
        assert isinstance(s.log_level, str)
        assert s.log_level == "INFO"

    # ---- 自选股洞察（watchlist insight）----
    def test_insight_redis_url_default(self):
        """insight 独立 Redis db=3，与 stock_trace db=2 隔离"""
        s = Settings()
        assert s.insight_redis_url == "redis://localhost:6379/3"

    def test_insight_consumer_group_default(self):
        s = Settings()
        assert s.insight_consumer_group == "watchlist-insight-workers"

    def test_insight_consumer_block_ms_default(self):
        s = Settings()
        assert s.insight_consumer_block_ms == 1000

    def test_insight_pending_claim_idle_ms_default(self):
        s = Settings()
        assert s.insight_pending_claim_idle_ms == 3000

    def test_insight_max_attempts_default(self):
        s = Settings()
        assert s.insight_max_attempts == 3

    def test_insight_consumer_enabled_default(self):
        s = Settings()
        assert s.insight_consumer_enabled is True

    def test_insight_structured_output_method_default(self):
        """归因 LLM 结构化输出默认 json_mode"""
        s = Settings()
        assert s.insight_structured_output_method == "json_mode"

    def test_insight_label_max_chars_default(self):
        s = Settings()
        assert s.insight_label_max_chars == 12

    def test_insight_llm_model_default(self):
        """归因任务轻，默认 quick_think"""
        s = Settings()
        assert s.insight_llm_model == "quick_think"


# =============================================================================
# 现象发现阈值默认值测试
# =============================================================================


class TestPhenomenonThresholdDefaults:
    """验证 16 个现象发现阈值字段的默认值"""

    def test_phenomenon_broad_index_count_default(self):
        s = Settings()
        assert s.phenomenon_broad_index_count == 4

    def test_phenomenon_broad_index_change_pct_default(self):
        s = Settings()
        assert s.phenomenon_broad_index_change_pct == 0.8

    def test_phenomenon_broad_all_index_change_pct_default(self):
        s = Settings()
        assert s.phenomenon_broad_all_index_change_pct == 1.5

    def test_phenomenon_broad_breadth_ratio_default(self):
        s = Settings()
        assert s.phenomenon_broad_breadth_ratio == 0.55

    def test_phenomenon_broad_limit_count_gap_default(self):
        s = Settings()
        assert s.phenomenon_broad_limit_count_gap == 20

    def test_phenomenon_broad_turnover_change_pct_default(self):
        s = Settings()
        assert s.phenomenon_broad_turnover_change_pct == 10.0

    def test_phenomenon_style_divergence_change_pct_default(self):
        s = Settings()
        assert s.phenomenon_style_divergence_change_pct == 0.5

    def test_phenomenon_sector_abs_change_pct_default(self):
        s = Settings()
        assert s.phenomenon_sector_abs_change_pct == 3.0

    def test_phenomenon_sector_neutral_breadth_min_ratio_default(self):
        s = Settings()
        assert s.phenomenon_sector_neutral_breadth_min_ratio == 0.40

    def test_phenomenon_sector_neutral_breadth_max_ratio_default(self):
        s = Settings()
        assert s.phenomenon_sector_neutral_breadth_max_ratio == 0.60

    def test_phenomenon_sentiment_limit_up_count_default(self):
        s = Settings()
        assert s.phenomenon_sentiment_limit_up_count == 50

    def test_phenomenon_sentiment_limit_down_count_default(self):
        s = Settings()
        assert s.phenomenon_sentiment_limit_down_count == 30

    def test_phenomenon_sentiment_broken_ratio_default(self):
        s = Settings()
        assert s.phenomenon_sentiment_broken_ratio == 0.35

    def test_phenomenon_sentiment_highest_board_default(self):
        s = Settings()
        assert s.phenomenon_sentiment_highest_board == 5

    def test_phenomenon_min_match_score_default(self):
        s = Settings()
        assert s.phenomenon_min_match_score == 2

    def test_phenomenon_high_severity_score_default(self):
        s = Settings()
        assert s.phenomenon_high_severity_score == 3


# =============================================================================
# 环境变量覆盖测试
# =============================================================================


class TestConfigEnvOverride:
    """验证环境变量可覆盖默认值"""

    def test_phenomenon_threshold_env_override(self, monkeypatch):
        """验证现象发现阈值可通过环境变量覆盖"""
        monkeypatch.setenv("PHENOMENON_BROAD_INDEX_CHANGE_PCT", "1.25")
        monkeypatch.setenv("PHENOMENON_SENTIMENT_BROKEN_RATIO", "0.50")
        s = Settings()
        assert s.phenomenon_broad_index_change_pct == 1.25
        assert s.phenomenon_sentiment_broken_ratio == 0.50

    def test_smtp_qq_env_alias(self, monkeypatch):
        """QQ_SMTP_* 环境变量映射到 iterate_smtp_* 字段。

        2026-08-14 事故：.env.development 用 QQ_SMTP_USER/AUTH/TO 键名，
        与字段 iterate_smtp_user/password/mail_to（env 名 ITERATE_SMTP_*）
        不匹配 → settings 读不到 → mail_not_configured → 报告无法发送
        （LLM key 正常因为 OPENAI_API_KEY 与字段名恰好匹配）。
        """
        monkeypatch.setenv("QQ_SMTP_USER", "sender@qq.com")
        monkeypatch.setenv("QQ_SMTP_AUTH", "authcode123")
        monkeypatch.setenv("QQ_SMTP_TO", "receiver@qq.com")
        s = Settings()
        assert s.iterate_smtp_user == "sender@qq.com"
        assert s.iterate_smtp_password == "authcode123"
        assert s.iterate_mail_to == "receiver@qq.com"

    def test_quick_think_temperature_override(self, monkeypatch):
        monkeypatch.setenv("QUICK_THINK_TEMPERATURE", "0.5")
        assert Settings().quick_think_temperature == 0.5

    def test_quick_think_max_tokens_override(self, monkeypatch):
        monkeypatch.setenv("QUICK_THINK_MAX_TOKENS", "3000")
        assert Settings().quick_think_max_tokens == 3000

    def test_deep_think_temperature_override(self, monkeypatch):
        monkeypatch.setenv("DEEP_THINK_TEMPERATURE", "0.7")
        assert Settings().deep_think_temperature == 0.7

    def test_deep_think_max_tokens_override(self, monkeypatch):
        monkeypatch.setenv("DEEP_THINK_MAX_TOKENS", "8000")
        assert Settings().deep_think_max_tokens == 8000

    def test_redis_max_connections_override(self, monkeypatch):
        monkeypatch.setenv("REDIS_MAX_CONNECTIONS", "50")
        assert Settings().redis_max_connections == 50

    def test_http_timeout_seconds_override(self, monkeypatch):
        monkeypatch.setenv("HTTP_TIMEOUT_SECONDS", "30.0")
        assert Settings().http_timeout_seconds == 30.0

    def test_langsmith_enabled_override(self, monkeypatch):
        monkeypatch.setenv("LANGSMITH_ENABLED", "true")
        assert Settings().langsmith_enabled is True

    def test_langsmith_api_key_override(self, monkeypatch):
        monkeypatch.setenv("LANGSMITH_API_KEY", "ls_xxx")
        assert Settings().langsmith_api_key == "ls_xxx"

    def test_langsmith_project_override(self, monkeypatch):
        monkeypatch.setenv("LANGSMITH_PROJECT", "my-project")
        assert Settings().langsmith_project == "my-project"

    def test_cors_origins_override_comma_separated(self, monkeypatch):
        """逗号分隔格式：CORS_ORIGINS=http://a,http://b → ["http://a", "http://b"]"""
        monkeypatch.setenv("CORS_ORIGINS", "http://localhost:3000,http://localhost:5173")
        assert Settings().cors_origins == [
            "http://localhost:3000",
            "http://localhost:5173",
        ]

    def test_cors_origins_override_json_array(self, monkeypatch):
        """JSON 数组格式：CORS_ORIGINS=["http://a"] → ["http://a"]"""
        monkeypatch.setenv("CORS_ORIGINS", '["http://localhost:3000"]')
        assert Settings().cors_origins == ["http://localhost:3000"]

    def test_cors_origins_override_single_value(self, monkeypatch):
        """单个值（无逗号）：CORS_ORIGINS=http://a → ["http://a"]"""
        monkeypatch.setenv("CORS_ORIGINS", "http://localhost:3000")
        assert Settings().cors_origins == ["http://localhost:3000"]

    def test_qa_mode_only_accepts_exact_lowercase_true(self, monkeypatch):
        """两端 QA_MODE 必须同义：仅精确字符串 true 才能开启。"""
        monkeypatch.setenv("QA_MODE", "true")
        assert Settings().qa_mode_enabled is True

        monkeypatch.setenv("QA_MODE", "TRUE")
        assert Settings().qa_mode_enabled is False

        monkeypatch.setenv("QA_MODE", "1")
        assert Settings().qa_mode_enabled is False


# =============================================================================
# HOLIDAYS_EXTRA 补充节假日表测试
# =============================================================================


class TestHolidaysExtra:
    """验证 holidays_extra 默认空列表 + env 解析（复用 cors_origins 解析模式）"""

    def test_holidays_extra_default_empty(self):
        """默认空列表：未配置时 is_trading_day 行为与拆分前逐字节一致"""
        s = Settings()
        assert s.holidays_extra == []

    def test_holidays_extra_comma_separated(self, monkeypatch):
        """逗号分隔格式：HOLIDAYS_EXTRA=2027-01-01,2027-10-01 → list"""
        monkeypatch.setenv("HOLIDAYS_EXTRA", "2027-01-01,2027-10-01")
        assert Settings().holidays_extra == ["2027-01-01", "2027-10-01"]

    def test_holidays_extra_json_array(self, monkeypatch):
        """JSON 数组格式：HOLIDAYS_EXTRA=["2027-01-01"] → ["2027-01-01"]"""
        monkeypatch.setenv("HOLIDAYS_EXTRA", '["2027-01-01"]')
        assert Settings().holidays_extra == ["2027-01-01"]


# =============================================================================
# LLM 工厂读取配置测试
# =============================================================================


class TestLlmFactoryReadsConfig:
    """验证 get_quick_think / get_deep_think 从 config 读取 temperature/max_tokens"""

    def test_get_quick_think_passes_config_temperature(self):
        """get_quick_think 将 settings.quick_think_temperature 传给 ChatOpenAI"""
        from aistock_agent.model.llm import get_quick_think

        with patch("aistock_agent.model.llm.ChatOpenAI") as mock_chat, \
             patch("aistock_agent.model.llm.settings") as mock_settings:
            mock_settings.quick_think_model = "gpt-4o-mini"
            mock_settings.openai_api_key = "sk-test"
            mock_settings.openai_base_url = "https://api.openai.com/v1"
            mock_settings.quick_think_temperature = 0.1
            mock_settings.quick_think_max_tokens = 2000

            get_quick_think()

            mock_chat.assert_called_once()
            _, kwargs = mock_chat.call_args
            assert kwargs["temperature"] == 0.1
            assert kwargs["max_tokens"] == 2000

    def test_get_deep_think_passes_config_temperature(self):
        """get_deep_think 将 settings.deep_think_temperature 传给 ChatOpenAI"""
        from aistock_agent.model.llm import get_deep_think

        with patch("aistock_agent.model.llm.ChatOpenAI") as mock_chat, \
             patch("aistock_agent.model.llm.settings") as mock_settings:
            mock_settings.deep_think_model = "gpt-4o"
            mock_settings.openai_api_key = "sk-test"
            mock_settings.openai_base_url = "https://api.openai.com/v1"
            mock_settings.deep_think_temperature = 0.3
            mock_settings.deep_think_max_tokens = 4000

            get_deep_think()

            mock_chat.assert_called_once()
            _, kwargs = mock_chat.call_args
            assert kwargs["temperature"] == 0.3
            assert kwargs["max_tokens"] == 4000

    def test_get_quick_think_env_override_temperature(self, monkeypatch):
        """验收标准: env QUICK_THINK_TEMPERATURE=0.5 → ChatOpenAI temperature=0.5"""
        monkeypatch.setenv("QUICK_THINK_TEMPERATURE", "0.5")
        test_settings = Settings()

        from aistock_agent.model.llm import get_quick_think

        with patch("aistock_agent.model.llm.settings", test_settings), \
             patch("aistock_agent.model.llm.ChatOpenAI") as mock_chat:
            get_quick_think()

            _, kwargs = mock_chat.call_args
            assert kwargs["temperature"] == 0.5

    def test_get_quick_think_env_override_max_tokens(self, monkeypatch):
        """env QUICK_THINK_MAX_TOKENS=5000 → ChatOpenAI max_tokens=5000"""
        monkeypatch.setenv("QUICK_THINK_MAX_TOKENS", "5000")
        test_settings = Settings()

        from aistock_agent.model.llm import get_quick_think

        with patch("aistock_agent.model.llm.settings", test_settings), \
             patch("aistock_agent.model.llm.ChatOpenAI") as mock_chat:
            get_quick_think()

            _, kwargs = mock_chat.call_args
            assert kwargs["max_tokens"] == 5000

    def test_get_deep_think_env_override_temperature(self, monkeypatch):
        """env DEEP_THINK_TEMPERATURE=0.9 → ChatOpenAI temperature=0.9"""
        monkeypatch.setenv("DEEP_THINK_TEMPERATURE", "0.9")
        test_settings = Settings()

        from aistock_agent.model.llm import get_deep_think

        with patch("aistock_agent.model.llm.settings", test_settings), \
             patch("aistock_agent.model.llm.ChatOpenAI") as mock_chat:
            get_deep_think()

            _, kwargs = mock_chat.call_args
            assert kwargs["temperature"] == 0.9
