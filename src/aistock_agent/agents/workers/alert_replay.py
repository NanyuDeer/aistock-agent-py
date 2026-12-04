"""Re-run AlertCard construction with frozen inputs and the recorded model proposal."""

from aistock_agent.agents.workers.alert_input import AlertReplayCase


async def replay(state: dict[str, object]) -> dict[str, object]:
    frozen = state.get("alert_context")
    if not isinstance(frozen, AlertReplayCase):
        return {"final_response": "", "structured": {"status": "insufficient"}}
    if state.get("alert_mode") != "shadow":
        return {"final_response": frozen.baseline}

    card = frozen.inputs.card(frozen.proposal, evidence=frozen.inputs.evidence())
    structured = card.model_dump(mode="json")
    if card.primary_cause:
        structured["report_text"] = card.primary_cause
    return {"final_response": card.primary_cause or "", "structured": structured}
