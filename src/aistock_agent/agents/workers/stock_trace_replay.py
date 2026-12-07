"""Rebuild Stock Trace attribution from a validated local case."""



from aistock_agent.agents.workers.stock_trace_attribution import StockTraceReplayCase


async def replay(state: dict[str, object]) -> dict[str, object]:
    frozen = state.get("stock_trace_context")
    if not isinstance(frozen, StockTraceReplayCase):
        return {"final_response": "", "structured": {"status": "invalid", "reason": state.get("reason")}}
    if state.get("stock_trace_mode") != "shadow":
        baseline = frozen.baseline
        return {
            "final_response": baseline["primary_phrase"],
            "structured": baseline,
        }

    artifact = frozen.build_artifact()
    structured = artifact.model_dump(mode="json")
    structured["report_text"] = artifact.primary_cause
    return {"final_response": artifact.primary_cause, "structured": structured}
