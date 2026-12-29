"""Build orchestration: compose the pipeline steps into one call."""
from __future__ import annotations

import json
import time
from typing import Any, Callable

from . import assets, audio, planner, profiling, projects, render, runtime, timeline, tts

STEPS = ["narration", "timeline", "plan", "assets", "contact_sheet", "footage", "render", "audio", "concat", "credits", "verify"]

# Rough share of total build wall time used only for overall progress/ETA.
STEP_WEIGHTS = {
    "narration": 0.08,
    "timeline": 0.01,
    "plan": 0.35,
    "assets": 0.02,
    "contact_sheet": 0.04,
    "footage": 0.20,
    "render": 0.20,
    "audio": 0.06,
    "concat": 0.03,
    "credits": 0.005,
    "verify": 0.005,
}


def _step_bounds() -> dict[str, tuple[float, float]]:
    out: dict[str, tuple[float, float]] = {}
    cumulative = 0.0
    for step in STEPS:
        weight = float(STEP_WEIGHTS.get(step, 1.0 / len(STEPS)))
        out[step] = (cumulative, cumulative + weight)
        cumulative += weight
    if cumulative > 0 and abs(cumulative - 1.0) > 1e-9:
        out = {k: (a / cumulative, b / cumulative) for k, (a, b) in out.items()}
    return out


def run_step(
    slug: str,
    step: str,
    force: bool = False,
    providers_order: list[str] | None = None,
    plan_mode: str = "auto",
    progress: Callable[..., None] | None = None,
) -> dict[str, Any]:
    runtime.check_cancelled()
    projects.load_meta(slug)
    if step == "narration":
        return tts.synthesize_narration(slug, force=force, progress=progress)
    if step == "timeline":
        tl = timeline.compute_timeline(slug)
        return timeline.timeline_summary(slug)
    if step == "plan":
        d = projects.project_dir(slug)
        if plan_mode == "existing" and (d / "plan.json").exists():
            return {"ok": True, "skipped": "using existing plan.json"}
        return planner.auto_plan(slug, providers_order=providers_order, progress=progress)
    if step == "assets":
        return assets.make_assets(slug, progress=progress)
    if step == "contact_sheet":
        return planner.make_contact_sheet(slug, progress=progress)
    if step == "footage":
        return render.download_footage(slug, force=force, progress=progress)
    if step == "render":
        return render.render_segments(slug, force=force, progress=progress)
    if step == "audio":
        return audio.build_audio(slug, progress=progress)
    if step == "concat":
        return render.concat_and_mux(slug, progress=progress)
    if step == "credits":
        return render.write_credits(slug)
    if step == "verify":
        return render.verify(slug=slug)
    raise ValueError(f"Unknown step '{step}'. Valid: {', '.join(STEPS)}")


def full_build(
    slug: str,
    force: bool = False,
    providers_order: list[str] | None = None,
    plan_mode: str = "auto",
    progress: Callable[..., None] | None = None,
) -> dict[str, Any]:
    prof = profiling.StageProfiler()
    results: dict[str, Any] = {}
    bounds = _step_bounds()
    build_t0 = time.perf_counter()
    state: dict[str, Any] = {"base": 0.0, "weight": 0.0, "local": 0.0, "step": None}
    d = projects.project_dir(slug)
    profile: dict[str, Any] = {}
    profile_path = d / "build" / "profile.json"

    def wrapped(
        msg: str,
        fraction: float | None = None,
        eta_seconds: float | None = None,
        stage: str | None = None,
        **extra: Any,
    ) -> None:
        runtime.check_cancelled()
        if fraction is not None:
            try:
                state["local"] = max(0.0, min(1.0, float(fraction)))
            except (TypeError, ValueError):
                pass
        overall = float(state["base"]) + float(state["weight"]) * float(state["local"])
        elapsed = time.perf_counter() - build_t0
        eta = None
        if overall > 0.02 and elapsed > 0.5 and overall < 1.0:
            eta = elapsed * (1.0 - overall) / overall
        runtime.emit_progress(
            progress,
            msg,
            fraction=overall,
            eta_seconds=eta,
            stage=stage or state.get("step"),
        )

    try:
        for step in STEPS:
            runtime.check_cancelled()
            base, end = bounds[step]
            state["base"] = base
            state["weight"] = end - base
            state["local"] = 0.0
            state["step"] = step
            if progress is not None:
                elapsed = time.perf_counter() - build_t0
                eta = elapsed * (1.0 - base) / base if base > 0.02 and elapsed > 0.5 else None
                runtime.emit_progress(
                    progress,
                    f"=== step: {step} ===",
                    fraction=base,
                    eta_seconds=eta,
                    stage=step,
                )
            with prof.stage(step):
                res = run_step(
                    slug,
                    step,
                    force=force,
                    providers_order=providers_order,
                    plan_mode=plan_mode,
                    progress=wrapped,
                )
            results[step] = res
            state["local"] = 1.0
        runtime.emit_progress(
            progress,
            "=== build complete ===",
            fraction=1.0,
            eta_seconds=0.0,
            stage="complete",
        )
    finally:
        profile = prof.snapshot()
        profile["wall_seconds"] = round(time.perf_counter() - build_t0, 3)
        plan_result = results.get("plan")
        if isinstance(plan_result, dict) and isinstance(plan_result.get("profile"), dict):
            profile["plan"] = plan_result["profile"]
        try:
            profile_path.parent.mkdir(parents=True, exist_ok=True)
            profile_path.write_text(json.dumps(profile, indent=2, ensure_ascii=False), encoding="utf-8")
        except OSError:
            pass

    final = results.get("verify", {})
    return {
        "ok": bool(final.get("ok")),
        "project": slug,
        "out": final.get("path"),
        "verify": final,
        "steps": {k: {"ok": v.get("ok", True) if isinstance(v, dict) else True} for k, v in results.items()},
        "footage_errors": results.get("footage", {}).get("errors", []) if isinstance(results.get("footage"), dict) else [],
        "profile": profile,
        "profile_path": str(profile_path),
    }
