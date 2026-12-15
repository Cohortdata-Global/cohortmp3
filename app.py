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
INBOX, JOBS = ROOT / "inbox", ROOT / "jobs"          # local only: big working files never go to the shared folder
INBOX.mkdir(exist_ok=True); JOBS.mkdir(exist_ok=True)
VIDEO_EXT = {".mp4", ".mkv", ".webm", ".mov", ".avi", ".m4a", ".mp3", ".wav"}


def load_cfg():
    cfg = dict(os.environ)
    envf = ROOT / ".env"
    if envf.exists():
        for line in rt(envf).splitlines():
            if "=" in line and not line.strip().startswith("#"):
                k, v = line.split("=", 1); cfg.setdefault(k.strip(), v.strip().strip('"').strip("'"))
    return {k: v for k, v in cfg.items() if v}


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


def worker():  # one video at a time; run more workers on a bigger machine
    while True:
        job = work_q.get()
        s = status(job, state="running", step="starting")
        try:
            m = pipeline.process(JOBS / job / s["file"], JOBS / job, load_cfg(),
                                 progress=lambda msg: status(job, step=msg))
            status(job, state="review", step="ready for QA", patients=m["delivered"],
                   camera=m["camera_excluded"], video_id=m["video_id"])
        except Exception as e:
            status(job, state="error", step=str(e)[:500])


threading.Thread(target=worker, daemon=True).start()


def new_job(src: Path, move=False):
    job = time.strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:4]; d = JOBS / job; d.mkdir()
    (shutil.move if move else shutil.copy)(str(src), str(d / src.name))
    status(job, file=src.name, state="queued", step="queued", created=time.time())
    work_q.put(job); return job


@app.get("/", response_class=HTMLResponse)
def index(): return rt(ROOT / "static" / "index.html")


@app.get("/api/config")
def config():
    cfg = load_cfg(); name, code = pipeline.person(cfg); root = pipeline.data_root(cfg)
    return {"person": name, "code": code, "data_root": str(root), "data_root_exists": root.exists(),
            "person_set": bool(cfg.get("PERSON_CODE")), "deepgram": bool(cfg.get("DEEPGRAM_API_KEY")),
            "claude": bool(cfg.get("ANTHROPIC_API_KEY")), "format": cfg.get("OUTPUT_FORMAT", "wav").upper()}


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
    ids = [new_job(p, move=True) for p in sorted(INBOX.iterdir())
           if p.suffix.lower() in VIDEO_EXT and not p.name.startswith(".up_")]
    return {"jobs": ids}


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
