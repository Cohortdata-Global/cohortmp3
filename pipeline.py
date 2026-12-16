"""
CohortMP3 Collection Platform - processing pipeline.

Video (MP4/MKV/WEBM...) ->
  1. extract the ORIGINAL audio, untouched (ffmpeg)
  2. transcribe + speaker labels        : Deepgram API  (or free local Whisper)
  3. find each doctor-patient consultation, patient/doctor name, topic : Claude API
  4. camera filter: patients whose conversation mentions the camera/filming go to camera_excluded/
  5. export to the shared data folder:

     <DATA_ROOT>/videos/<SS-V0001>_<video-name>/
         audio/            SS-V0001-P001.wav ...      (delivered to client)
         transcripts/      SS-V0001-P001.txt ...
         metadata/         SS-V0001_metadata.xlsx
         camera_excluded/  audio/ transcripts/ SS-V0001_camera_excluded.xlsx  (kept, not delivered)
     <DATA_ROOT>/master_metadata.xlsx   (all videos, rebuilt automatically)
"""
import json, os, re, shutil, subprocess, time, getpass, threading
from datetime import datetime
from pathlib import Path

import requests

ROOT = Path(__file__).parent
CHUNK_SEC = 600  # local whisper works in 10-min chunks to keep RAM low

DEFAULT_CAMERA_WORDS = ("camera,cameras,cameraman,cameramen,camera crew,film crew,filming,filmed,"
                        "being filmed,on film,on tv,on television,documentary,tv crew")


# ---------------------------------------------------------------- utils
def run(cmd):
    p = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if p.returncode != 0:
        raise RuntimeError(f"command failed: {' '.join(map(str, cmd))}\n{p.stderr[-2000:]}")
    return p.stdout


def rt(p): return Path(p).read_text(encoding="utf-8")
def wt(p, s): Path(p).write_text(s, encoding="utf-8")


def duration(path):
    return float(run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                      "-of", "default=nw=1:nk=1", str(path)]).strip())


def hms(t):
    t = int(round(t)); return f"{t//3600:02d}:{t%3600//60:02d}:{t%60:02d}"


def slug(name, n=50):
    """'Desk 5/clinic day 1.mp4' -> 'desk-5-clinic-day-1' (folder name kept so you can trace the source)."""
    base = re.sub(r"\.[A-Za-z0-9]{2,4}$", "", str(name).replace("\\", "/"))
    s = re.sub(r"[^A-Za-z0-9]+", "-", base).strip("-").lower()
    return s[:n].strip("-") or "video"


_ID_LOCK = threading.Lock()      # several videos can finish at the same moment (WORKERS > 1)


# ---------------------------------------------------------------- settings
def data_root(cfg):
    p = Path(os.path.expanduser(cfg.get("DATA_ROOT", "CohortMP3_Data")))
    return p if p.is_absolute() else ROOT / p


def person(cfg):
    name = cfg.get("PERSON_NAME") or getpass.getuser()
    code = (cfg.get("PERSON_CODE") or re.sub(r"[^A-Za-z]", "", name)[:2] or "XX").upper()
    return name, code


def camera_regex(cfg):
    words = [w.strip() for w in cfg.get("CAMERA_WORDS", DEFAULT_CAMERA_WORDS).split(",") if w.strip()]
    return re.compile(r"\b(" + "|".join(re.escape(w).replace(r"\ ", r"\s+") for w in words) + r")\b", re.I)


# "camera" also means a medical scope ("the camera test", "put a camera inside me", "camera down your throat").
# A hit with one of these words within a few words either side is treated as medical, not filming.
DEFAULT_MEDICAL_NEAR = ("test,tests,inside,down,scope,endoscopy,colonoscopy,gastroscopy,bowel,stomach,"
                        "throat,pipe,bladder,swallow,internal,probe,tube,biopsy,examination,investigation,procedure")


def camera_hits(lines, cfg):
    """Words that show the conversation mentions the filming camera (medical 'camera test' etc. ignored)."""
    cam_re = camera_regex(cfg)
    near = {w.strip().lower() for w in cfg.get("CAMERA_IGNORE_NEAR", DEFAULT_MEDICAL_NEAR).split(",") if w.strip()}
    hits = set()
    for t in lines:
        text = t["text"]
        for m in cam_re.finditer(text):
            window = re.findall(r"[a-z']+", (text[max(0, m.start() - 45):m.end() + 45]).lower())
            if m.group(1).lower().startswith("camera") and near & set(window):
                continue
            hits.add(m.group(1).lower())
    return sorted(hits)


def new_video_id(root, code):
    """Next free id for this person, e.g. SS-V0007. Unique across the team because of the initials;
    the folder is created at once so two videos on one PC can never get the same number."""
    vids = root / "videos"; vids.mkdir(parents=True, exist_ok=True)
    pat = re.compile(rf"^{re.escape(code)}-V(\d{{4}})")
    n = max([int(m.group(1)) for d in vids.iterdir() if (m := pat.match(d.name))] or [0])
    while True:
        n += 1
        vid = f"{code}-V{n:04d}"
        if not any(d.name.startswith(vid) for d in vids.iterdir()):
            return vid


# ---------------------------------------------------------------- 1 audio
def extract_audio(video, out_dir, clean_audio=False):
    """16 kHz mono WAV for the AI + the deliverable source audio.
    Default (client requirement): ORIGINAL audio, untouched - same sample rate and channels,
    no denoise / normalise / fades. CLEAN_AUDIO=true gives a cleaned version instead."""
    raw = out_dir / "audio_16k.wav"
    run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-i", str(video), "-vn",
         "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", str(raw)])
    if not clean_audio:
        orig = out_dir / "audio_orig.wav"
        run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-i", str(video), "-vn",
             "-c:a", "pcm_s16le", str(orig)])
        return raw, orig
    clean = out_dir / "audio_clean.wav"
    run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-i", str(video), "-vn", "-ac", "1",
         "-af", "highpass=f=80,lowpass=f=8000,afftdn=nr=12:nf=-30,loudnorm=I=-18:TP=-2:LRA=11",
         "-ar", "44100", "-c:a", "pcm_s16le", str(clean)])
    return raw, clean


# ---------------------------------------------------------------- 2 transcription
def transcribe_deepgram(audio, api_key, model="nova-3-medical", cfg=None):
    """ONE Deepgram call gives: transcript + speaker labels + word timings + PII entities.
    Returns (tx, pii). tx lines keep their words so transcripts can be redacted word by word."""
    mp3 = audio.with_suffix(".upload.mp3")
    run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-i", str(audio), "-c:a", "libmp3lame",
         "-b:a", "48k", str(mp3)])
    url = (f"https://api.deepgram.com/v1/listen?model={model}&diarize=true"
           "&utterances=true&smart_format=true&punctuate=true&detect_entities=true")
    with open(mp3, "rb") as f:
        r = requests.post(url, data=f, timeout=3600,
                          headers={"Authorization": f"Token {api_key}", "Content-Type": "audio/mpeg"})
    if r.status_code != 200:
        raise RuntimeError(f"Deepgram API {r.status_code}: {r.text[:300]}")
    mp3.unlink(missing_ok=True)
    res = r.json()["results"]
    tx = [{"start": round(u["start"], 2), "end": round(u["end"], 2),
           "speaker": f"S{u.get('speaker', 0)}", "text": u["transcript"],
           "words": [[round(w["start"], 3), round(w["end"], 3), w.get("punctuated_word") or w["word"]]
                     for w in u.get("words", [])]}
          for u in res.get("utterances", [])]
    alt = res["channels"][0]["alternatives"][0]
    return tx, pii_spans(alt.get("words", []), alt.get("entities", []), cfg or {})


# ---------------------------------------------------------------- PII (beeped in audio, tagged in transcripts)
# Deepgram entity labels to remove (client list). A label also matches its subtypes:
# NAME -> NAME_GIVEN, NAME_FAMILY, NAME_MEDICAL_PROFESSIONAL; LOCATION -> LOCATION_CITY, _ADDRESS, _COUNTRY ...
# Driver's licence numbers have no own label; Deepgram reports them as NUMERICAL_PII.
DEFAULT_PII = ("name,date,date_interval,age,organization,phone_number,email_address,location,dob,"
               "healthcare_number,ssn,account_number,ip_address,credit_card,credit_card_expiration,cvv,"
               "bank_account,routing_number,passport_number,numerical_pii,url,username,password")
TITLES = {"doctor", "dr", "dr.", "mr", "mr.", "mrs", "mrs.", "ms", "ms.", "miss", "nurse", "sister", "professor"}


def pii_enabled(cfg):
    return str(cfg.get("PII_REDACTION", "true")).lower() != "false"


def pii_spans(words, entities, cfg):
    """[{start, end, label, text}] in seconds of the source audio, for the entity types we must remove."""
    want = [w.strip().upper() for w in cfg.get("PII_ENTITIES", DEFAULT_PII).split(",") if w.strip()]
    out = []
    for e in entities:
        lab = e.get("label", "").upper()
        if not any(lab == w or lab.startswith(w + "_") for w in want):
            continue
        s, en = int(e["start_word"]), min(int(e["end_word"]), len(words))   # end_word is exclusive
        ws = words[s:en]
        while ws and ws[0]["word"].lower().strip(".") in TITLES and len(ws) > 1:   # keep "Doctor" audible
            ws = ws[1:]
        if not ws:
            continue
        out.append({"start": round(ws[0]["start"], 3), "end": round(ws[-1]["end"], 3),
                    "label": lab.split("_")[0] if lab.startswith(("NAME", "LOCATION")) else lab,
                    "text": " ".join(w.get("punctuated_word") or w["word"] for w in ws)})
    return sorted(out, key=lambda x: x["start"])


def apply_beeps(wav_path, spans, cfg):
    """Replace each [start, end] (seconds within this file) with a censor beep, in place.
    Everything outside the spans stays bit-for-bit original."""
    import wave
    import numpy as np
    if not spans:
        return 0
    pad = float(cfg.get("PII_PAD_MS", 80)) / 1000
    hz = float(cfg.get("BEEP_HZ", 1000))
    amp = 10 ** (float(cfg.get("BEEP_DBFS", -14)) / 20)
    with wave.open(str(wav_path), "rb") as w:
        p = w.getparams(); raw = w.readframes(p.nframes)
    if p.sampwidth != 2:
        raise RuntimeError("beep needs 16-bit WAV")
    a = np.frombuffer(raw, dtype=np.int16).reshape(-1, p.nchannels).copy()
    n, sr, done = len(a), p.framerate, 0
    for s, e in spans:
        i0, i1 = max(0, int((s - pad) * sr)), min(n, int((e + pad) * sr))
        if i1 - i0 < 10:
            continue
        t = np.arange(i1 - i0) / sr
        tone = np.sin(2 * np.pi * hz * t) * amp * 32767
        f = min(int(0.005 * sr), (i1 - i0) // 2)                     # 5 ms fade, no clicks
        if f:
            ramp = np.linspace(0, 1, f); tone[:f] *= ramp; tone[-f:] *= ramp[::-1]
        a[i0:i1, :] = tone.astype(np.int16)[:, None]
        done += 1
    with wave.open(str(wav_path), "wb") as w:
        w.setparams(p); w.writeframes(a.tobytes())
    return done


def redact_line(t, spans):
    """Transcript line with PII words replaced by [NAME], [LOCATION], [DATE] ..."""
    if not spans or not t.get("words"):
        return t["text"]
    out, last = [], None
    for ws, we, word in t["words"]:
        hit = next((sp for sp in spans if ws < sp["end"] + 0.02 and we > sp["start"] - 0.02), None)
        if hit:
            if last is not hit: out.append(f"[{hit['label']}]")
            last = hit
        else:
            out.append(word); last = None
    return " ".join(out)


def ensure_pii(work, source, cfg, progress=lambda m: None):
    """PII spans for this job. Jobs made before redaction existed get one new Deepgram pass
    (the transcript is replaced by the new one, which carries word timings)."""
    pf = work / "pii.json"
    if pf.exists():
        return json.loads(rt(pf))
    if not cfg.get("DEEPGRAM_API_KEY"):
        raise RuntimeError("PII redaction needs DEEPGRAM_API_KEY (or set PII_REDACTION=false in .env)")
    progress("finding names, dates, places to beep (Deepgram)")
    raw = work / "audio_16k_pii.wav"
    run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-i", str(source), "-ac", "1", "-ar", "16000",
         "-c:a", "pcm_s16le", str(raw)])
    tx, pii = transcribe_deepgram(raw, cfg["DEEPGRAM_API_KEY"], cfg.get("DEEPGRAM_MODEL", "nova-3-medical"), cfg)
    raw.unlink(missing_ok=True)
    txf = work / "transcript.json"
    if txf.exists() and not (work / "transcript_before_pii.json").exists():
        shutil.copy(txf, work / "transcript_before_pii.json")
    wt(txf, json.dumps(tx)); wt(pf, json.dumps(pii, indent=1))
    return pii


def transcribe_local(audio, work, model="base.en", progress=None):
    """Free, offline Whisper (no speaker labels). Needs: pip install -r requirements-whisper.txt"""
    from faster_whisper import WhisperModel
    cdir = work / "chunks"; cdir.mkdir(exist_ok=True)
    run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-i", str(audio), "-f", "segment",
         "-segment_time", str(CHUNK_SEC), "-c", "copy", str(cdir / "c%03d.wav")])
    m = WhisperModel(model, device="cpu", compute_type="int8")
    files = sorted(cdir.glob("c*.wav")); out = []
    for i, f in enumerate(files):
        segs, _ = m.transcribe(str(f), vad_filter=True, beam_size=1)
        for s in segs:
            out.append({"start": round(s.start + i * CHUNK_SEC, 2), "end": round(s.end + i * CHUNK_SEC, 2),
                        "speaker": "", "text": s.text.strip()})
        if progress: progress(f"transcribing {i+1}/{len(files)}")
    shutil.rmtree(cdir, ignore_errors=True)
    return out


# ---------------------------------------------------------------- 3 segmentation
SEG_PROMPT = """You are cleaning a dataset of doctor-patient consultation recordings taken from YouTube.
Below is a timestamped transcript (seconds, with speaker labels). Identify each separate DOCTOR-PATIENT CONSULTATION.

Rules:
- One entry per patient consultation: from the first words of that consultation to its last words.
- EXCLUDE anything that is not a doctor-patient conversation: channel intros/outros, narrator voice-over,
  sponsor/ads, "subscribe" talk, interviews with the doctor alone, music, chatter between staff, reception desk calls.
- If one consultation is interrupted by narration or another patient, split it into several ranges with the SAME patient number.
- Times must come from the transcript timestamps.
- patient_name / doctor_name: only if actually said in the conversation (e.g. "Mr Robert Tyler, please", "I'm Dr. Ahmed"), else "Unknown".
- topic: 2-6 words, the medical reason for the visit, e.g. "Knee joint pain".
- mentions_filming: true ONLY if, during this consultation, anyone talks about the film/TV camera, the film crew
  or being recorded for the programme (e.g. "look at the camera", "are they filming?"). A medical camera
  (endoscopy, "camera test", "camera inside me") is NOT filming. filming_quote: the short quote, else "".

Return ONLY JSON:
{"consultations":[{"patient":1,"start":12.3,"end":410.0,"patient_name":"Robert Tyler","doctor_name":"Dr. Ahmed",
   "topic":"Dizziness when exercising","mentions_filming":false,"filming_quote":"","confidence":0.0-1.0}],
 "excluded":[{"start":0,"end":12.3,"reason":"channel intro"}]}

Transcript:
"""


def transcript_text(tx):
    return "\n".join(f"[{t['start']:.0f}-{t['end']:.0f}]{(' '+t['speaker']) if t.get('speaker') else ''} {t['text']}"
                     for t in tx)


def segment_claude(tx, api_key, model="claude-sonnet-5-5"):
    r = requests.post("https://api.anthropic.com/v1/messages", timeout=900, headers={
        "x-api-key": api_key, "anthropic-version": "2023-06-01", "content-type": "application/json"},
        json={"model": model, "max_tokens": 16000,
              "messages": [{"role": "user", "content": SEG_PROMPT + transcript_text(tx)}]})
    if r.status_code != 200:
        raise RuntimeError(f"Claude API {r.status_code}: {r.text[:300]}")
    data = r.json()
    # the reply can hold several blocks (e.g. thinking + text); keep only text blocks
    txt = "".join(b.get("text", "") for b in data.get("content", []) if b.get("type") == "text")
    if data.get("stop_reason") == "max_tokens":
        raise RuntimeError("Claude reply was cut off (max_tokens) - video has too many segments for one call")
    if "{" not in txt:
        raise RuntimeError(f"Claude returned no JSON (stop_reason={data.get('stop_reason')}): {json.dumps(data)[:300]}")
    seg = json.loads(txt[txt.find("{"): txt.rfind("}") + 1])
    u = data.get("usage", {})
    seg["claude_usage"] = {"model": model, "input_tokens": u.get("input_tokens", 0),
                           "output_tokens": u.get("output_tokens", 0)}
    return seg


CUES = re.compile(r"\b(what brings you|how can i help|come on in|have a seat|nice to meet you|"
                  r"what seems to be|next patient|how are you feeling|what's going on today)\b", re.I)


def segment_heuristic(tx, min_len=60, gap=8.0):
    """No-AI fallback: start a new consultation at long silences or greeting phrases."""
    cons, cur = [], None
    for i, t in enumerate(tx):
        prev_end = tx[i - 1]["end"] if i else 0
        new = cur is None or (t["start"] - prev_end > gap) or (CUES.search(t["text"]) and t["start"] - cur["start"] > min_len)
        if new:
            if cur: cons.append(cur)
            cur = {"start": t["start"], "end": t["end"]}
        else:
            cur["end"] = t["end"]
    if cur: cons.append(cur)
    cons = [c for c in cons if c["end"] - c["start"] >= min_len]
    return {"consultations": [dict(patient=i + 1, topic="", confidence=0.4, **c) for i, c in enumerate(cons)],
            "excluded": []}


def names_and_topic(first):
    """Patient name, doctor name, topic. Older results only have a 'summary' like 'Tinnitus (James Francis)'."""
    topic = first.get("topic") or first.get("summary", "")
    pname = first.get("patient_name") or ""
    m = re.search(r"\(([^()]+)\)\s*$", topic)
    if m:
        inner = m.group(1).strip()
        if not pname and re.fullmatch(r"(Mr|Mrs|Ms|Miss)?\.?\s*[A-Z][a-z]+( [A-Z][a-z]+)?", inner):
            pname = inner
        if pname and inner == pname:
            topic = topic[:m.start()].strip()
    return (pname or "Unknown"), (first.get("doctor_name") or "Unknown"), topic


# ---------------------------------------------------------------- 4+5 export
HEAD = ["No", "Patient No", "Patient Name", "Doctor Name", "Duration", "Topic", "Audio Format"]


def write_xlsx(path, rows, video_info, extra=None):
    """rows: list of dicts with HEAD keys (+ extra columns). video_info: dict shown on a 2nd sheet."""
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill
    head = HEAD + (extra or [])
    wb = Workbook(); ws = wb.active; ws.title = "Patients"
    ws.append(head)
    for r in rows: ws.append([r.get(h, "") for h in head])
    for c in ws[1]:
        c.font = Font(bold=True); c.fill = PatternFill("solid", fgColor="E8EEF9")
    ws.freeze_panes = "A2"
    for i, h in enumerate(head, 1):
        w = max([len(str(h))] + [len(str(r.get(h, ""))) for r in rows]) + 2
        ws.column_dimensions[ws.cell(1, i).column_letter].width = min(max(w, 8), 60)
    info = wb.create_sheet("Video info")
    for k, v in video_info.items(): info.append([k, v])
    info.column_dimensions["A"].width = 22; info.column_dimensions["B"].width = 60
    tmp = Path(str(path) + ".tmp"); wb.save(tmp); os.replace(tmp, path)


def export(seg, tx, source, video_dir, video_id, info, cfg, pad=0.3, fmt="wav", tmp_dir=None, pii=None):
    """Cut each patient's ranges from `source`, beep PII, join them into one file per patient, run the
    camera filter and write audio/ transcripts/ metadata/ camera_excluded/ under video_dir.
    pii: list of {start,end,label,text} in source seconds (None = no redaction)."""
    D = {"audio": video_dir / "audio", "tx": video_dir / "transcripts", "meta": video_dir / "metadata",
         "cam": video_dir / "camera_excluded"}
    D["cam_audio"], D["cam_tx"] = D["cam"] / "audio", D["cam"] / "transcripts"
    for d in D.values():
        d.mkdir(parents=True, exist_ok=True)
        for old in d.glob(f"{video_id}*"):
            if old.is_file(): old.unlink()
    tmp = Path(tmp_dir or video_dir / ".tmp"); tmp.mkdir(parents=True, exist_ok=True)
    total = duration(source); rows = []
    by_patient = {}
    for c in seg["consultations"]:
        by_patient.setdefault(int(c["patient"]), []).append(c)
    for p, ranges in sorted(by_patient.items()):
        ranges = sorted(ranges, key=lambda r: float(r["start"]))
        pid = f"{video_id}-P{p:03d}"
        lines = [t for t in tx if any(t["start"] >= float(c["start"]) - 1 and t["end"] <= float(c["end"]) + 1
                                      for c in ranges)]
        hits = camera_hits(lines, cfg)
        if any(c.get("mentions_filming") for c in ranges):   # Claude's second check
            hits = sorted(set(hits) | {"filming (Claude: " + (next((c.get("filming_quote") for c in ranges
                                                                     if c.get("filming_quote")), "") or "mentioned")[:60] + ")"})
        is_cam = bool(hits)
        adir, tdir = (D["cam_audio"], D["cam_tx"]) if is_cam else (D["audio"], D["tx"])
        parts, beeps, beep_items = [], 0, []
        for k, c in enumerate(ranges):
            s, e = max(0, float(c["start"]) - pad), min(total, float(c["end"]) + pad)
            part = tmp / f"{pid}_part{k}.wav"
            run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-ss", f"{s:.3f}", "-to", f"{e:.3f}",
                 "-i", str(source), "-c:a", "pcm_s16le", str(part)])
            if pii:   # spans inside this piece, shifted to the piece's own clock
                inside = [sp for sp in pii if sp["end"] > s and sp["start"] < e]
                beeps += apply_beeps(part, [(max(0, sp["start"] - s), sp["end"] - s) for sp in inside], cfg)
                beep_items += inside
            parts.append(part)
        lst = tmp / f"{pid}_concat.txt"
        wt(lst, "".join(f"file '{x.name}'\n" for x in parts))
        out = adir / f"{pid}.{fmt}"
        codec = ["-c:a", "pcm_s16le"] if fmt == "wav" else ["-c:a", "libmp3lame", "-b:a", "128k"]
        run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-f", "concat", "-safe", "0", "-i", str(lst), *codec, str(out)])
        for x in parts: x.unlink()
        lst.unlink()
        wt(tdir / f"{pid}.txt", "\n".join(
            f"[{hms(t['start'])}]{(' '+t['speaker']) if t.get('speaker') else ''} {redact_line(t, beep_items)}"
            for t in lines))
        pname, dname, topic = names_and_topic(ranges[0])
        secs = round(duration(out), 1)
        rows.append({"patient": p, "patient_id": pid, "file": str(out.relative_to(video_dir)).replace("\\", "/"),
                     "transcript": str((tdir / f"{pid}.txt").relative_to(video_dir)).replace("\\", "/"),
                     "camera": is_cam, "camera_words": ", ".join(hits),
                     "ranges": [[float(c["start"]), float(c["end"])] for c in ranges],
                     "source_start": hms(float(ranges[0]["start"])), "source_end": hms(float(ranges[-1]["end"])),
                     "seconds": secs, "patient_name": pname, "doctor_name": dname, "topic": topic,
                     "confidence": ranges[0].get("confidence"),
                     "pii_beeps": beeps, "pii_labels": ", ".join(sorted({b["label"].lower() for b in beep_items}))})
    shutil.rmtree(tmp, ignore_errors=True)

    def xl(rs):
        return [{"No": i, "Patient No": r["patient_id"], "Patient Name": r["patient_name"],
                 "Doctor Name": r["doctor_name"], "Duration": hms(r["seconds"]), "Topic": r["topic"],
                 "Audio Format": fmt.upper(), "Camera words": r["camera_words"],
                 "Start in video": r["source_start"], "End in video": r["source_end"]}
                for i, r in enumerate(rs, 1)]
    keep = [r for r in rows if not r["camera"]]; cam = [r for r in rows if r["camera"]]
    vinfo = dict(info, **{"Video ID": video_id, "Patients delivered": len(keep), "Camera excluded": len(cam),
                          "Delivered audio": hms(sum(r["seconds"] for r in keep)),
                          "PII redaction": (f"on - {sum(r['pii_beeps'] for r in rows)} beeps" if pii is not None
                                            else "OFF - audio NOT redacted")})
    write_xlsx(D["meta"] / f"{video_id}_metadata.xlsx", xl(keep), vinfo)
    write_xlsx(D["cam"] / f"{video_id}_camera_excluded.xlsx", xl(cam), vinfo,
               extra=["Camera words", "Start in video", "End in video"])
    return rows


def build_master(root):
    """Combine every video's metadata into <DATA_ROOT>/master_metadata.xlsx (safe to re-run any time)."""
    with _ID_LOCK:
        return _build_master(root)


def _build_master(root):
    from openpyxl import load_workbook
    keep, cam = [], []
    for vd in sorted((root / "videos").glob("*-V*")):
        for f, bucket in ((vd / "metadata" / f"{vd.name.split('_')[0]}_metadata.xlsx", keep),
                          (vd / "camera_excluded" / f"{vd.name.split('_')[0]}_camera_excluded.xlsx", cam)):
            if not f.exists(): continue
            try:
                wb = load_workbook(f, read_only=True)
                info = {r[0]: r[1] for r in wb["Video info"].iter_rows(values_only=True) if r and r[0]}
                rws = list(wb["Patients"].iter_rows(values_only=True)); wb.close()
            except Exception:
                continue  # file still syncing / open elsewhere: picked up next time
            head = rws[0] if rws else []
            for r in rws[1:]:
                d = dict(zip(head, r))
                d.update({"Video ID": info.get("Video ID"), "Source Video": info.get("Source video"),
                          "Processed By": info.get("Processed by"), "Processed On": info.get("Processed on")})
                bucket.append(d)
    for i, r in enumerate(keep, 1): r["No"] = i
    for i, r in enumerate(cam, 1): r["No"] = i
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill
    wb = Workbook(); wb.remove(wb.active)
    extra = ["Video ID", "Source Video", "Processed By", "Processed On"]
    for title, rs, ex in (("All patients", keep, extra), ("Camera excluded", cam, ["Camera words"] + extra)):
        ws = wb.create_sheet(title); head = HEAD + ex; ws.append(head)
        for r in rs: ws.append([r.get(h, "") for h in head])
        for c in ws[1]: c.font = Font(bold=True); c.fill = PatternFill("solid", fgColor="E8EEF9")
        ws.freeze_panes = "A2"
        for i, h in enumerate(head, 1):
            w = max([len(str(h))] + [len(str(r.get(h, "") or "")) for r in rs]) + 2
            ws.column_dimensions[ws.cell(1, i).column_letter].width = min(max(w, 8), 50)
    out = root / "master_metadata.xlsx"; tmp = root / ".master_metadata.tmp.xlsx"
    wb.save(tmp)
    try:
        os.replace(tmp, out)
    except PermissionError:  # someone has it open in Excel - keep the new one beside it
        os.replace(tmp, root / f"master_metadata_{datetime.now():%Y%m%d_%H%M%S}.xlsx")
    return {"patients": len(keep), "camera_excluded": len(cam)}


# ---------------------------------------------------------------- orchestration
def video_folder(cfg, manifest, source_name):
    """Reuse the video's folder on re-cut, otherwise reserve a new team-safe id."""
    root = data_root(cfg)
    if manifest.get("video_id") and manifest.get("video_dir") and Path(manifest["video_dir"]).exists():
        return root, manifest["video_id"], Path(manifest["video_dir"])
    _, code = person(cfg)
    with _ID_LOCK:
        vid = new_video_id(root, code)
        vdir = root / "videos" / f"{vid}_{slug(source_name)}"
        vdir.mkdir(parents=True)
    return root, vid, vdir


def finish(job_dir, seg, tx, source, cfg, manifest, progress=lambda m: None):
    """Export + PII beeps + metadata + master sheet. Used by the first run and by every re-cut."""
    fmt = cfg.get("OUTPUT_FORMAT", "wav").lower()
    work = Path(job_dir) / "work"
    pii = None
    if pii_enabled(cfg):
        pii = ensure_pii(work, source, cfg, progress)
        tx = json.loads(rt(work / "transcript.json"))   # may have been refreshed with word timings
    progress("cutting patient files + PII beeps + camera filter + Excel")
    root, vid, vdir = video_folder(cfg, manifest, manifest.get("source", "video"))
    pname, code = person(cfg)
    info = {"Source video": manifest.get("source"), "Processed by": f"{pname} ({code})",
            "Processed on": datetime.now().strftime("%Y-%m-%d %H:%M"),
            "Source length": hms(manifest.get("source_seconds", 0))}
    rows = export(seg, tx, source, vdir, vid, info, cfg, fmt=fmt, tmp_dir=work / "tmp", pii=pii)
    keep = [r for r in rows if not r["camera"]]
    manifest.update(video_id=vid, video_dir=str(vdir), data_root=str(root), format=fmt, patients=rows,
                    pii_redaction=pii is not None, pii_beeps=sum(r["pii_beeps"] for r in rows),
                    excluded=seg.get("excluded", []),
                    delivered=len(keep), camera_excluded=len(rows) - len(keep),
                    kept_seconds=round(sum(r["seconds"] for r in keep), 1))
    wt(Path(job_dir) / "manifest.json", json.dumps(manifest, indent=1))
    manifest["master"] = build_master(root)
    return manifest


def process(video, job_dir, cfg, progress=lambda m: None, source_label=None):
    """source_label: how the video is named in folders/Excel, e.g. 'Desk 5/clinic day 1.mp4'."""
    video, job_dir = Path(video), Path(job_dir)
    work = job_dir / "work"; work.mkdir(parents=True, exist_ok=True)
    t0 = time.time()
    clean_audio = str(cfg.get("CLEAN_AUDIO", "false")).lower() == "true"
    progress("extracting audio" + (" + cleaning" if clean_audio else " (original, untouched)"))
    src = work / ("audio_clean.wav" if clean_audio else "audio_orig.wav")
    raw = work / "audio_16k.wav"
    if not (src.exists() and (raw.exists() or (work / "transcript.json").exists())):
        raw, src = extract_audio(video, work, clean_audio)

    txf = work / "transcript.json"
    if txf.exists():
        tx = json.loads(rt(txf))
    else:
        if cfg.get("DEEPGRAM_API_KEY"):
            progress("transcribing + speaker labels + PII detection (Deepgram)")
            tx, pii = transcribe_deepgram(raw, cfg["DEEPGRAM_API_KEY"], cfg.get("DEEPGRAM_MODEL", "nova-3-medical"), cfg)
            wt(work / "pii.json", json.dumps(pii, indent=1))
        else:
            progress("transcribing (local Whisper)")
            tx = transcribe_local(raw, work, cfg.get("WHISPER_MODEL", "base.en"), progress)
        wt(txf, json.dumps(tx))

    segf = work / "segments.json"
    if segf.exists():
        seg = json.loads(rt(segf))
    elif cfg.get("ANTHROPIC_API_KEY"):
        progress("finding patients, names and topics (Claude)")
        seg = segment_claude(tx, cfg["ANTHROPIC_API_KEY"], cfg.get("CLAUDE_MODEL", "claude-sonnet-5-5"))
    else:
        progress("finding patients (heuristic - add ANTHROPIC_API_KEY for accuracy)")
        seg = segment_heuristic(tx)
    wt(segf, json.dumps(seg, indent=1))

    mf = job_dir / "manifest.json"
    manifest = json.loads(rt(mf)) if mf.exists() else {}
    manifest.update(source=source_label or video.name, source_seconds=round(duration(src), 1),
                    processing_started=t0,
                    audio_minutes_transcribed=round(duration(src) / 60, 1),
                    speech_to_text="deepgram" if cfg.get("DEEPGRAM_API_KEY") else "local whisper",
                    claude_usage=seg.get("claude_usage"))
    manifest = finish(job_dir, seg, tx, src, cfg, manifest, progress)
    manifest["processing_seconds"] = round(time.time() - t0, 1)
    wt(mf, json.dumps(manifest, indent=1))
    raw.unlink(missing_ok=True)
    progress("done")
    return manifest


def reexport(job_dir, seg, cfg, progress=lambda m: None):
    """Called from the review screen after a human fixes boundaries, and by reprocess_all.py.
    Jobs made before PII redaction existed get their beeps added here (one extra Deepgram pass)."""
    job_dir = Path(job_dir); work = job_dir / "work"
    wt(work / "segments.json", json.dumps(seg, indent=1))
    tx = json.loads(rt(work / "transcript.json"))
    src = work / "audio_orig.wav" if (work / "audio_orig.wav").exists() else work / "audio_clean.wav"
    mf = job_dir / "manifest.json"
    manifest = json.loads(rt(mf)) if mf.exists() else {}
    if not manifest.get("source"):  # job from the first prototype version
        old = job_dir / "output" / "manifest.json"
        if old.exists():
            o = json.loads(rt(old)); manifest.update(source=o.get("source"), source_seconds=o.get("source_seconds"))
    manifest = finish(job_dir, seg, tx, src, cfg, manifest, progress)
    manifest["reviewed"] = True
    wt(mf, json.dumps(manifest, indent=1))
    return manifest
