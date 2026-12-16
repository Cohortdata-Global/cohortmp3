"""
CohortMP3 Collection Platform - local web app.
Run:  ./run.sh  (Mac/Linux)  or  run.bat  (Windows), then open http://localhost:8765
Drag videos onto the page, or copy them into ./inbox and click "Scan inbox".
Finished files go to DATA_ROOT (set in .env - point it at your synced OneDrive/SharePoint folder).
"""
import json, os, shutil, threading, uuid, queue, time, zipfile
from pathlib import Path

from fastapi import FastAPI, UploadFile, File, HTTPException
from fastapi.responses import FileResponse, HTMLResponse
import pipeline
from pipeline import rt, wt

ROOT = Path(__file__).parent
VIDEO_EXT = {".mp4", ".mkv", ".webm", ".mov", ".avi", ".m4a", ".mp3", ".wav"}   # accepted by drag & drop
SCAN_EXT = {".mp4", ".mkv", ".webm", ".mov", ".avi", ".m4v", ".flv", ".wmv"}     # picked up by folder scan


def load_cfg():
    cfg = dict(os.environ)
    envf = ROOT / ".env"
    if envf.exists():
        for line in rt(envf).splitlines():
            if "=" in line and not line.strip().startswith("#"):
                k, v = line.split("=", 1); cfg.setdefault(k.strip(), v.strip().strip('"').strip("'"))
    return {k: v for k, v in cfg.items() if v}


def _dir(cfg, key, default):
    if not cfg.get(key): return default
    p = Path(os.path.expanduser(cfg[key]))
    return p if p.is_absolute() else ROOT / p


_C = load_cfg()
# INBOX_DIR: where your videos are (subfolders included, e.g. E:\ with Desk 5, Desk 7 ...). Videos are
#            read in place - never moved or copied. JOBS_DIR: working files (~0.6 GB per video hour),
#            put it on a big drive. Both stay local: only finished files go to DATA_ROOT.
INBOX, JOBS = _dir(_C, "INBOX_DIR", ROOT / "inbox"), _dir(_C, "JOBS_DIR", ROOT / "jobs")
JOBS.mkdir(parents=True, exist_ok=True)
try: INBOX.mkdir(parents=True, exist_ok=True)
except OSError: pass
WORKERS = max(1, int(_C.get("WORKERS", "1") or 1))


app = FastAPI(title="CohortMP3 Collection Platform")
work_q: "queue.Queue[str]" = queue.Queue()


def status(job, **kw):
    f = JOBS / job / "status.json"
    s = json.loads(rt(f)) if f.exists() else {}
    s.update(kw, updated=time.time()); wt(f, json.dumps(s))
    return s


def manifest(job):
    for f in (JOBS / job / "manifest.json", JOBS / job / "output" / "manifest.json"):  # new, then old layout
        if f.exists(): return json.loads(rt(f))
    return None


def worker():  # WORKERS in .env = how many videos run at the same time (2-3 is fine on a normal PC)
    while True:
        job = work_q.get()
        s = status(job, state="running", step="starting")
        try:
            video = Path(s["source_path"]) if s.get("source_path") else JOBS / job / s["file"]
            if not video.exists():
                raise RuntimeError(f"video not found: {video} (is the drive connected?)")
            m = pipeline.process(video, JOBS / job, load_cfg(), progress=lambda msg, j=job: status(j, step=msg),
                                 source_label=s.get("file"))
            status(job, state="review", step="ready for QA", patients=m["delivered"],
                   camera=m["camera_excluded"], video_id=m["video_id"])
        except Exception as e:
            status(job, state="error", step=str(e)[:500])


for _ in range(WORKERS):
    threading.Thread(target=worker, daemon=True).start()


def new_job(src: Path, move=False, ref=False, label=None):
    """ref=True: read the video where it is (no copy). Otherwise copy/move it into the job folder."""
    job = time.strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:4]; d = JOBS / job; d.mkdir()
    if ref:
        status(job, file=label or src.name, source_path=str(src), state="queued", step="queued", created=time.time())
    else:
        (shutil.move if move else shutil.copy)(str(src), str(d / src.name))
        status(job, file=label or src.name, state="queued", step="queued", created=time.time())
    work_q.put(job); return job


def known_sources():
    out = set()
    for d in JOBS.iterdir():
        f = d / "status.json"
        if f.exists():
            try: out.add(json.loads(rt(f)).get("source_path"))
            except Exception: pass
    return out


@app.get("/", response_class=HTMLResponse)
def index(): return rt(ROOT / "static" / "index.html")


@app.get("/api/config")
def config():
    cfg = load_cfg(); name, code = pipeline.person(cfg); root = pipeline.data_root(cfg)
    return {"person": name, "code": code, "data_root": str(root), "data_root_exists": root.exists(),
            "person_set": bool(cfg.get("PERSON_CODE")), "deepgram": bool(cfg.get("DEEPGRAM_API_KEY")),
            "claude": bool(cfg.get("ANTHROPIC_API_KEY")), "format": cfg.get("OUTPUT_FORMAT", "wav").upper(),
            "inbox": str(INBOX), "jobs_dir": str(JOBS), "workers": WORKERS}


@app.post("/api/upload")
async def upload(files: list[UploadFile] = File(...)):
    ids = []
    for f in files:
        tmp = INBOX / f".up_{uuid.uuid4().hex}_{Path(f.filename).name}"
        with open(tmp, "wb") as o: shutil.copyfileobj(f.file, o, 8 << 20)
        dst = tmp.with_name(Path(f.filename).name); tmp.rename(dst)
        ids.append(new_job(dst, move=True))
    return {"jobs": ids}


@app.post("/api/scan")
def scan():
    """Queue every video under INBOX_DIR, all subfolders included, read in place.
    Safe to click again: videos already queued or done are skipped, only new ones are added."""
    known, ids, skipped = known_sources(), [], 0
    # never scan our own working/output folders (they hold WAVs), nor Windows system folders
    skip_dirs = {str(JOBS.resolve()).lower(), str(pipeline.data_root(load_cfg()).resolve()).lower(),
                 str((ROOT / ".venv").resolve()).lower()}
    found = []
    for dirpath, dirnames, filenames in os.walk(INBOX, onerror=lambda e: None):
        dirnames[:] = [d for d in dirnames if not d.startswith(("$", ".")) and d != "System Volume Information"
                       and str(Path(dirpath, d).resolve()).lower() not in skip_dirs]
        found += [Path(dirpath, f) for f in filenames]
    for p in sorted(found, key=lambda x: str(x).lower()):
        if p.suffix.lower() not in SCAN_EXT or p.name.startswith((".up_", "._")):
            continue
        if str(p) in known:
            skipped += 1; continue
        label = str(p.relative_to(INBOX)).replace("\\", "/")      # e.g. "Desk 5/clinic day 1.mp4"
        ids.append(new_job(p, ref=True, label=label))
    return {"jobs": ids, "skipped": skipped, "inbox": str(INBOX)}


@app.get("/api/jobs")
def jobs():
    out = []
    for d in sorted(JOBS.iterdir(), key=lambda p: p.stat().st_mtime, reverse=True):
        if (d / "status.json").exists():
            out.append({"id": d.name, **json.loads(rt(d / "status.json"))})
    return out


@app.get("/api/jobs/{job}")
def job(job: str):
    d = JOBS / job; sf = d / "work" / "segments.json"
    return {"status": json.loads(rt(d / "status.json")), "manifest": manifest(job),
            "segments": json.loads(rt(sf)) if sf.exists() else None}


@app.post("/api/jobs/{job}/segments")
def save_segments(job: str, seg: dict):
    m = pipeline.reexport(JOBS / job, seg, load_cfg())
    status(job, state="review", step="re-cut after QA", patients=m["delivered"],
           camera=m["camera_excluded"], video_id=m["video_id"])
    return m


@app.post("/api/jobs/{job}/retry")
def retry(job: str):
    """Re-run a failed job. Finished steps (e.g. the paid transcript) are reused, not repeated."""
    if not (JOBS / job / "manifest.json").exists():   # failed before cutting: let Claude try again
        (JOBS / job / "work" / "segments.json").unlink(missing_ok=True)
    s = status(job, state="queued", step="queued (retry)")
    work_q.put(job); return s


@app.post("/api/jobs/{job}/approve")
def approve(job: str): return status(job, state="approved", step="approved")


@app.post("/api/master")
def master():
    return pipeline.build_master(pipeline.data_root(load_cfg()))


def base_dir(job):
    m = manifest(job) or {}
    return Path(m["video_dir"]) if m.get("video_dir") else JOBS / job / "output"


@app.get("/api/jobs/{job}/file/{name:path}")
def file(job: str, name: str):
    base = base_dir(job).resolve(); p = (base / name).resolve()
    if not p.is_relative_to(base) or not p.is_file(): raise HTTPException(404)
    return FileResponse(p)


@app.get("/api/jobs/{job}/zip")
def zipped(job: str):
    """Client package: audio/ transcripts/ metadata/ only (camera_excluded is NOT included)."""
    base = base_dir(job); m = manifest(job) or {}
    zp = JOBS / job / f"{m.get('video_id', job)}_client.zip"
    files = [p for sub in ("audio", "transcripts", "metadata") for p in (base / sub).glob("*") if p.is_file()] \
        or [p for p in base.iterdir() if p.is_file()]
    newest = max(p.stat().st_mtime for p in files)
    if not zp.exists() or zp.stat().st_mtime < newest:
        tmp = zp.with_suffix(".part")
        with zipfile.ZipFile(tmp, "w", zipfile.ZIP_STORED) as z:
            for p in files: z.write(p, str(p.relative_to(base)))
        tmp.replace(zp)
    return FileResponse(zp, media_type="application/zip", filename=zp.name)


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="127.0.0.1", port=int(os.environ.get("PORT", 8765)))
