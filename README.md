# CohortMP3 Collection Platform

Turns long doctor-patient videos into **one original-quality WAV per patient**, with a transcript and an Excel
metadata sheet. Patients whose conversation mentions the film camera are kept aside, not delivered.

## What you get per video
```
<DATA_ROOT>/
├── videos/
│   └── SS-V0001_video-1/                 SS = your initials, V0001 = your video number
│       ├── audio/            SS-V0001-P001.wav …      → for the client
│       ├── transcripts/      SS-V0001-P001.txt …      → for the client
│       ├── metadata/         SS-V0001_metadata.xlsx   → for the client
│       └── camera_excluded/  audio/ transcripts/ SS-V0001_camera_excluded.xlsx   → kept, NOT sent
└── master_metadata.xlsx      every patient of every video (rebuilt automatically)
```
Excel columns: No · Patient No · Patient Name · Doctor Name · Duration · Topic · Audio Format.

## Setup (once per computer)
1. Install **Python 3.9+** (python.org; on Windows tick *Add python.exe to PATH*) and **Git**.
2. Get the code:
   ```
   git clone https://github.com/<owner>/cohortmp3.git
   cd cohortmp3
   ```
3. Start it once: **Mac** `bash run.sh` · **Windows** double-click `run.bat`.
   It installs ffmpeg + Python packages and creates a `.env` file.
4. Open `.env` and fill in:
   - `PERSON_NAME` and `PERSON_CODE` (your initials, **different for every team member**)
   - `DATA_ROOT` = the synced shared folder (see below)
   - `DEEPGRAM_API_KEY` and `ANTHROPIC_API_KEY` (ask the project owner; never share them in chat/email)
5. Run `bash run.sh` / `run.bat` again → the browser opens at http://localhost:8765

## Big batches (many folders, 100+ hours)
In `.env`: `INBOX_DIR=E:\` (or the folder holding your video folders), `JOBS_DIR=E:\cohortmp3_jobs`,
`WORKERS=2`. Click **Scan inbox folder** once: every video in every subfolder is queued and read in place
(never moved or copied). The folder name is kept, e.g. `SS-V0013_desk-5-clinic-day-1`. Clicking Scan again
only adds new videos. Leave the app running; check Jobs for any `error` and click **Retry**.

## Daily use
- Drag videos onto the page, or copy many into the `inbox/` folder and click **Scan inbox folder**.
- When a job says **review**: play each patient, fix any start/end time, click **Re-cut with edits**, then **Approve**.
- **Client ZIP** = audio + transcripts + metadata only (camera_excluded is never included).
- **Rebuild master Excel** after colleagues' files have synced (or run `python build_master.py`).

## Shared folder for the team (OneDrive / SharePoint)
1. Owner creates a SharePoint/Teams folder `CohortMP3_Data` and shares it with the team.
2. Each person opens it in the browser → **Sync** (or *Add shortcut to My files*).
3. Put the local path in `.env`, for example
   - Mac: `DATA_ROOT=~/Library/CloudStorage/OneDrive-CohortData/CohortMP3_Data`
   - Windows: `DATA_ROOT=C:\Users\you\OneDrive - Cohort Data\CohortMP3_Data`
4. Turn on OneDrive **Files On-Demand / Free up space**: WAVs are ~10 MB per minute (~300 GB for 500 hours).

Only finished files go to the shared folder. Videos and working audio stay in `jobs/` on your own computer.
IDs start with your initials, so two people can never create the same file name.

## PII redaction (beep)
Names, dates, ages, hospitals/clinics, places, phone numbers, emails, ID/account/card numbers are
**beeped** in every patient WAV (1 kHz tone) and shown as `[NAME]`, `[LOCATION]`, `[DATE]`… in transcripts.
The Excel keeps patient and doctor names. Detection comes from the same Deepgram call (no extra API);
the list of types is `PII_ENTITIES` in `.env`. Everything outside the beeps stays bit-for-bit original.

Videos processed **before** this update have no beeps yet. Add them with:
```
python reprocess_all.py          # all jobs on this computer (one extra Deepgram pass each, Claude not called)
```
(Windows: first `.venv\Scripts\activate`, Mac: `. .venv/bin/activate`.)

## Camera filter
A patient goes to `camera_excluded/` when their conversation contains a word from `CAMERA_WORDS`
(camera, filming, film crew, on TV, documentary…) **or** Claude says they talk about being filmed.
"Camera" next to medical words (camera *test*, camera *inside*, *scope*, *bowel*…) is a medical camera and is ignored.
Both lists can be edited in `.env`.

## Cost (approx.)
Deepgram ~$0.40–0.60 + Claude Sonnet ~$0.05–0.10 per video hour. Each job's `jobs/<id>/manifest.json`
records minutes transcribed and Claude tokens.

## Files
`app.py` web app · `pipeline.py` processing · `static/index.html` UI · `build_master.py` master Excel ·
`run.sh` / `run.bat` launchers · `.env.example` settings template. `.env`, `jobs/`, `inbox/`, media and
Excel files are git-ignored: **never commit patient audio or API keys**.
