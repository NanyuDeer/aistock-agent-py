from aistock_agent.domain.event.event_consumers import should_run_sector_prediction
from aistock_agent.schemas.sector_trace import (
    SectorChainResult,
    SectorStage,
    SourceRef,
    derive_sector_confidence,
)


def _result(*, status: str, urls: list[str]) -> SectorChainResult:
    return SectorChainResult(
        chain_id="c1",
        sector="半导体",
        attribution_status=status,  # type: ignore[arg-type]
        stages=[
            SectorStage(
                kind="trigger",
                headline="事件",
                evidence=[SourceRef(url=url, title="t") for url in urls],
            )
        ],
    )


def test_confidence_high_when_two_independent_urls() -> None:
    result = _result(status="sufficient", urls=["https://a", "https://b"])
    assert derive_sector_confidence(result) == "high"


def test_confidence_medium_when_one_url() -> None:
    result = _result(status="sufficient", urls=["https://a"])
    assert derive_sector_confidence(result) == "medium"


def test_confidence_low_when_insufficient() -> None:
    result = _result(status="insufficient", urls=["https://a", "https://b"])
    assert derive_sector_confidence(result) == "low"


def test_confidence_low_when_missing_evidence() -> None:
    result = _result(status="sufficient", urls=["https://a", "https://b"])
    result.missing_evidence = ["trigger:缺事件证据"]
    assert derive_sector_confidence(result) == "low"


# --- Task 3：板块预见 confidence 门（默认关闭） ---


def test_gate_off_always_runs() -> None:
    assert should_run_sector_prediction("low", gate_enabled=False) is True


def test_gate_on_runs_high_and_medium() -> None:
    assert should_run_sector_prediction("high", gate_enabled=True) is True
    assert should_run_sector_prediction("medium", gate_enabled=True) is True


def test_gate_on_skips_low() -> None:
    assert should_run_sector_prediction("low", gate_enabled=True) is False
