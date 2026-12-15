"""Download and unzip one DE-SynPUF sample from CMS (about 1.2 GB unzipped for sample 1).

    python -m mca.download            # sample 1
    python -m mca.download --sample 2
"""
from __future__ import annotations

import argparse
import shutil
import urllib.request
import zipfile
from pathlib import Path

from .config import RAW_DIR, SAMPLE, source_files


def _have_csv(folder: Path, stem: str) -> bool:
    return any(p.suffix.lower() == ".csv" and p.stem.lower() == stem.lower() for p in folder.iterdir())


def download(sample: int = SAMPLE, dest: Path = RAW_DIR) -> Path:
    out = dest / f"sample_{sample}"
    out.mkdir(parents=True, exist_ok=True)
    for name, url in source_files(sample).items():
        stem = name[:-4]
        if _have_csv(out, stem):
            continue
        zpath = out / name
        if not zpath.exists():
            print(f"downloading {name}")
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=900) as r, open(zpath, "wb") as fh:
                shutil.copyfileobj(r, fh)
        with zipfile.ZipFile(zpath) as z:
            for member in z.namelist():
                if member.lower().endswith(".csv"):
                    with z.open(member) as src, open(out / Path(member).name, "wb") as dst:
                        shutil.copyfileobj(src, dst)
        zpath.unlink()
    return out


def find(folder: Path, keyword: str) -> list[Path]:
    """Unzipped CSVs whose name contains a keyword (case-insensitive), e.g. 'Carrier_Claims'."""
    return sorted(p for p in folder.iterdir() if p.suffix.lower() == ".csv" and keyword.lower() in p.name.lower())


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--sample", type=int, default=SAMPLE)
    print(download(ap.parse_args().sample))
