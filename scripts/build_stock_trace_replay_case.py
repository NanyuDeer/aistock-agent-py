"""Build a Stock Trace replay case from a local shadow archive."""

import argparse
import asyncio
import hashlib
import json
from pathlib import Path

from aistock_agent.agents.workers.stock_trace_attribution import StockTraceReplayCase
from aistock_agent.iterate.adapters import get_adapter
from aistock_agent.iterate.case_builder import build_case
from aistock_agent.research.contracts import ShadowComparisonEnvelope


async def build_stock_trace_replay_case(archive: Path, data_dir: Path) -> dict[str, object]:
    raw = archive.read_bytes()
    envelope = ShadowComparisonEnvelope.model_validate_json(raw)
    if envelope.feature_id != "stock_trace" or envelope.comparison is None:
        raise ValueError("expected a Stock Trace shadow archive")
    frozen = StockTraceReplayCase.model_validate(envelope.comparison.get("stock_trace_context"))
    artifact = frozen.build_artifact()
    if (
        envelope.profile != "stock_trace"
        or envelope.run_id != frozen.run_id
        or envelope.report_date != frozen.report_date.isoformat()
        or envelope.baseline.content != frozen.baseline
        or envelope.candidate.content != artifact.model_dump(mode="json")
    ):
        raise ValueError("the frozen inputs do not reproduce the archived Stock Trace comparison")
    return await build_case(
        get_adapter("stock_trace"),
        event_title=frozen.run_id,
        event_time=frozen.data_cutoff,
        telegraph_records=[],
        window_extra={"stock_trace_context": frozen.model_dump(mode="json")},
        meta={"archive_fingerprint": hashlib.sha256(raw).hexdigest(), "replay_scope": "frozen_result"},
        data_dir=data_dir,
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive", type=Path, required=True)
    parser.add_argument("--data-dir", type=Path, required=True)
    args = parser.parse_args()
    try:
        case = asyncio.run(build_stock_trace_replay_case(args.archive, args.data_dir))
    except (OSError, ValueError) as exc:
        parser.exit(2, f"{exc}\n")
    print(json.dumps({"case_id": case["case_id"]}, ensure_ascii=False))


if __name__ == "__main__":
    main()
