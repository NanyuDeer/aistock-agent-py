"""Build an offline alert replay case from an existing local shadow archive."""

import argparse
import asyncio
import hashlib
import json
from pathlib import Path

from aistock_agent.agents.workers.alert_input import AlertReplayCase
from aistock_agent.iterate.adapters import get_adapter
from aistock_agent.iterate.case_builder import build_case
from aistock_agent.research.contracts import ShadowComparisonEnvelope


async def build_alert_replay_case(archive: Path, data_dir: Path) -> dict[str, object]:
    raw = archive.read_bytes()
    envelope = ShadowComparisonEnvelope.model_validate_json(raw)
    if envelope.feature_id != "alert" or envelope.comparison is None:
        raise ValueError("expected an alert shadow archive")
    frozen = AlertReplayCase.model_validate(envelope.comparison.get("alert_context"))
    card = frozen.inputs.card(frozen.proposal, evidence=frozen.inputs.evidence())
    if (
        envelope.run_id != frozen.inputs.run_id
        or envelope.baseline.content != frozen.baseline
        or envelope.candidate.content != card.model_dump(mode="json")
    ):
        raise ValueError("the frozen inputs do not reproduce the archived alert comparison")
    fingerprint = hashlib.sha256(raw).hexdigest()[:16]
    return await build_case(
        get_adapter("alert"),
        event_title=f"{frozen.inputs.symbol}-{fingerprint}",
        event_time=frozen.inputs.data_cutoff,
        telegraph_records=[],
        window_extra={"alert_context": frozen.model_dump(mode="json")},
        meta={"archive_fingerprint": fingerprint, "replay_scope": "frozen_proposal"},
        data_dir=data_dir,
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive", type=Path, required=True)
    parser.add_argument("--data-dir", type=Path, required=True)
    args = parser.parse_args()
    try:
        case = asyncio.run(build_alert_replay_case(args.archive, args.data_dir))
    except (OSError, ValueError) as exc:
        parser.exit(2, f"{exc}\n")
    print(json.dumps({"case_id": case["case_id"]}, ensure_ascii=False))


if __name__ == "__main__":
    main()
