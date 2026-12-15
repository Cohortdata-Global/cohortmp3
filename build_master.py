"""Rebuild <DATA_ROOT>/master_metadata.xlsx from every video's metadata.
Usage:  python build_master.py            (uses DATA_ROOT from .env)
        python build_master.py <folder>   (any CohortMP3_Data folder)"""
import os, sys
from pathlib import Path
import pipeline

cfg = dict(os.environ)
env = Path(__file__).parent / ".env"
if env.exists():
    for line in env.read_text(encoding="utf-8").splitlines():
        if "=" in line and not line.strip().startswith("#"):
            k, v = line.split("=", 1); cfg.setdefault(k.strip(), v.strip().strip('"').strip("'"))
cfg = {k: v for k, v in cfg.items() if v}

root = Path(sys.argv[1]).expanduser() if len(sys.argv) > 1 else pipeline.data_root(cfg)
r = pipeline.build_master(root)
print(f"{root / 'master_metadata.xlsx'}: {r['patients']} patients, {r['camera_excluded']} camera-excluded")
