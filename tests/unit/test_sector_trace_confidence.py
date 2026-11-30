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
