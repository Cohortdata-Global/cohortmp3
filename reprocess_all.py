"""Re-cut every finished job on this computer with the current settings.
Use it after an update, e.g. to add PII beeps to videos processed before redaction existed.
Each old job costs one extra Deepgram pass (~$0.5 per video hour); Claude is NOT called again.

Usage:  python reprocess_all.py            (all jobs)
        python reprocess_all.py <job-id>   (one job, id = folder name in jobs/)"""
import json, sys, time
from pathlib import Path
import pipeline
from app import load_cfg, JOBS, status

cfg = load_cfg()
ids = sys.argv[1:] or sorted(d.name for d in JOBS.iterdir() if (d / "work" / "segments.json").exists())
for job in ids:
    d = JOBS / job
    seg_f = d / "work" / "segments.json"
    if not seg_f.exists():
        print(f"{job}: skipped (not finished)"); continue
    src_ok = (d / "work" / "audio_orig.wav").exists() or (d / "work" / "audio_clean.wav").exists()
    if not src_ok:
        print(f"{job}: skipped (working audio missing)"); continue
    t = time.time()
    print(f"{job}: re-cutting ...", flush=True)
    try:
        m = pipeline.reexport(d, json.loads(seg_f.read_text(encoding="utf-8")), cfg,
                              progress=lambda s: print("   ", s, flush=True))
        status(job, state="review", step="re-cut (reprocess_all)", patients=m["delivered"],
               camera=m["camera_excluded"], video_id=m["video_id"])
        print(f"   done: {m['video_id']} - {m['delivered']} patients, {m.get('pii_beeps', 0)} PII beeps "
              f"({time.time() - t:.0f}s)")
    except Exception as e:
        print(f"   FAILED: {e}")
