"""Native Atlas proposal, review, and synthesis workflow."""
from __future__ import annotations
import asyncio
import time
import uuid
from dataclasses import dataclass, field
from typing import Any
from atlas.models.usage_meter import TokenMeter

from .completion import complete_routed, until_cancelled

@dataclass
class MoaTrace:
    trace_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    stages: list[dict[str, Any]] = field(default_factory=list)
    def add(self, stage: str, model: str, *, text: str = "", error: str = "", elapsed_ms: int = 0) -> None:
        self.stages.append({"stage": stage, "model": model, "text": text[:6000], "error": error, "elapsed_ms": elapsed_ms})

async def run_moa(model_router: Any, prompt: str, proposal_models: list[str], reviewer_models: list[str],
                  synthesis_model: str, *, max_parallel: int = 4, cancelled: asyncio.Event | None = None) -> dict[str, Any]:
    """Call only the specifically selected routes; keep trace in the isolated result."""
    if cancelled is not None:
        if cancelled.is_set():
            raise asyncio.CancelledError
        return await until_cancelled(
            run_moa(model_router, prompt, proposal_models, reviewer_models, synthesis_model,
                    max_parallel=max_parallel), cancelled.wait(),
        )
    if not prompt.strip() or not synthesis_model.strip():
        raise ValueError("prompt and synthesis_model are required")
    proposals = list(dict.fromkeys(m.strip() for m in proposal_models if m.strip()))[:8]
    reviewers = list(dict.fromkeys(m.strip() for m in reviewer_models if m.strip()))[:8] or proposals
    if not proposals:
        raise ValueError("at least one proposal model is required")
    trace, meter = MoaTrace(), TokenMeter(purpose="moa")
    semaphore = asyncio.Semaphore(max(1, min(8, int(max_parallel))))

    async def invoke(stage: str, model: str, messages: list[dict[str, str]], cap: int) -> str:
        started = time.perf_counter()
        async with semaphore:
            result = await complete_routed(model_router, model, "moa", messages, max_tokens=cap)
        text = str(result.text or "")
        usage = getattr(result, "usage", None)
        if usage:
            meter.record(f"{trace.trace_id}:{len(trace.stages)}", usage, kind=stage)
        trace.add(stage, model, text=text, elapsed_ms=int((time.perf_counter() - started) * 1000))
        return text

    async def run_stage(stage: str, model: str, messages: list[dict[str, str]], cap: int) -> tuple[str, str, str]:
        try:
            return model, (await invoke(stage, model, messages, cap))[:6000], ""
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            trace.add(stage, model, error=type(exc).__name__)
            return model, "", type(exc).__name__

    proposal_rows = await asyncio.gather(*(run_stage("proposal", model, [
        {"role": "system", "content": "Independently propose an answer. State assumptions and uncertainty."},
        {"role": "user", "content": prompt}], 1200) for model in proposals))
    successful = [(model, text) for model, text, _error in proposal_rows if text]
    if not successful:
        raise RuntimeError("All MoA proposal routes failed")
    proposal_context = "\n\n".join(f"[{model}]\n{text}" for model, text in successful)
    review_rows = await asyncio.gather(*(run_stage("review", model, [
        {"role": "system", "content": "Review proposals for errors, disagreement, and missing caveats."},
        {"role": "user", "content": f"Request:\n{prompt}\n\nProposals:\n{proposal_context}"}], 900) for model in reviewers))
    reviews = [(model, text) for model, text, _error in review_rows if text]
    review_context = "\n\nReviews:\n" + "\n\n".join(f"[{model}]\n{text}" for model, text in reviews) if reviews else ""
    try:
        answer = await invoke("synthesis", synthesis_model, [
            {"role": "system", "content": (
                "Synthesize proposals and reviews into a direct answer; resolve disagreement carefully."
            )},
            {"role": "user", "content": f"Original request:\n{prompt}\n\n{proposal_context}{review_context}"},
        ], 1800)
    except Exception as exc:
        raise RuntimeError(f"MoA synthesis failed: {type(exc).__name__}") from exc
    proposal_stages = [stage for stage in trace.stages if stage["stage"] == "proposal"]
    samples = [{"model": model, "text": text,
                "latency_ms": next((stage["elapsed_ms"] for stage in proposal_stages if stage["model"] == model), 0),
                **({"error": error} if error else {})}
               for model, text, error in proposal_rows]
    return {"answer": answer, "synthesis_model": synthesis_model, "samples": samples,
            "trace": {"trace_id": trace.trace_id, "stages": trace.stages}, "usage": meter.snapshot()}


async def run_cli_moa(model_manager: Any, prompt: str, sample_models: list[str],
                      synthesis_model: str, *, max_parallel: int = 4) -> dict[str, Any]:
    """Map the existing CLI's configured ids and route aliases to the native workflow."""
    configured = model_manager.list_models()

    def resolve(requested: str) -> tuple[str, str]:
        key = requested.strip()
        for item in configured:
            model_id = str(item.get("id") or "")
            route_name = str(item.get("litellm_model") or model_id)
            if key in {model_id, route_name}:
                return model_id or key, route_name
        raise ValueError(f"\u672a\u77e5\u6a21\u578b\uff1a{key}")

    synthesis_id, synthesis_route = resolve(synthesis_model)
    selected: list[str] = []
    seen = {synthesis_route}
    for requested in sample_models:
        model_id, route_name = resolve(requested)
        if route_name not in seen:
            selected.append(model_id)
            seen.add(route_name)
        if len(selected) == 8:
            break
    if not selected:
        raise ValueError("MoA \u81f3\u5c11\u9700\u8981\u4e00\u4e2a\u4e0d\u540c\u4e8e\u5408\u6210\u6a21\u578b\u7684 --sample-model")
    return await run_moa(model_manager.model_router, prompt, selected, selected,
                         synthesis_id, max_parallel=max_parallel)
