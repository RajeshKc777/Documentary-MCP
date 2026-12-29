"""End-to-end smoke build through the MCP tool functions (~80 s, network + ffmpeg required).

Run: python tests/smoke_e2e.py
"""
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from docmaker_mcp import server  # noqa: E402
from docmaker_mcp.jobs import JOBS  # noqa: E402


def wait_job(name: str, job_id: str, timeout: int = 600):
    t0 = time.time()
    while time.time() - t0 < timeout:
        j = JOBS.get(job_id, progress_tail=1)
        if j and j.get("status") in ("done", "error", "interrupted"):
            print(f"{name}: {j['status']} in {round(time.time() - t0, 1)}s")
            if j.get("status") != "done":
                print("  error:", j.get("error"))
                print("  last:", j.get("last_progress"))
            return j
        time.sleep(2)
    return JOBS.get(job_id)


def main():
    slug = f"smoke-e2e-{int(time.time())}"
    script = """# Origins
Every city wakes before the sun.
Light spills across the quiet streets.

# Night
At night the roads become rivers of gold.
A million lives move through the dark.
"""
    r = server.create_project(
        title="City of Light", script=script, subtitle="A short documentary", slug=slug,
        orientation="landscape", target_seconds=24, music="cinematic", voice="en-US-ChristopherNeural",
    )
    print("create:", r.get("ok"), r.get("error") or r.get("path"), "sentences:", r.get("sentence_count"))
    if not r.get("ok"):
        return 1
    r = server.synthesize_narration(slug)
    wait_job("narration", r["job_id"])
    r = server.build_final(slug)
    j = wait_job("build", r["job_id"])
    if j.get("status") == "done":
        print(json.dumps(j["result"], indent=2)[:1600])
        status = server.get_build_status(slug)
        print("project dir:", status["path"])
        return 0
    print("build failed")
    for p in j.get("progress_tail", [])[-10:]:
        print("  ", p)
    return 1


if __name__ == "__main__":
    sys.exit(main())
