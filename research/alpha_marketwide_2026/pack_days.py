"""Pack checksummed Binance daily files for a partial month into a dedicated study cache."""
import argparse
from collections import defaultdict
from datetime import date
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import ZipFile, ZipInfo, ZIP_DEFLATED


def pack(source, destination, step):
    """Keep original CSVs (including headers), never synthesize missing bars."""
    groups = defaultdict(list)
    for path in sorted(source.glob(f"*-{step}-????-??-??.zip")):
        symbol, day = path.stem.rsplit(f"-{step}-", 1)
        groups[symbol, date.fromisoformat(day).strftime("%Y-%m")].append(path)
    if not groups:
        raise ValueError("No daily archives found")
    destination.mkdir(exist_ok=True, parents=True)
    manifest = destination/f"manifest-{step}.json"
    records = json.loads(manifest.read_text()) if manifest.exists() else []
    with TemporaryDirectory(dir=destination) as workspace:
        staging = Path(workspace)
        for (symbol, month), paths in groups.items():
            name = f"{symbol}-{step}-{month}.zip"
            target = destination/name
            if target.exists() or any(r["file"] == name for r in records):
                raise ValueError("Use a separate cache for partial months: "+name)
            sources, csv = {}, bytearray()
            for path in paths:
                raw = path.read_bytes()
                digest = sha256(raw).hexdigest()
                expected = Path(str(path)+".CHECKSUM").read_text().split()
                if not expected or digest != expected[0].lower():
                    raise ValueError("Checksum mismatch: "+path.name)
                sources[path.name] = digest
                with ZipFile(BytesIO(raw)) as archive:
                    part = archive.read(path.stem+".csv")
                csv.extend(part.rstrip(b"\r\n")+b"\n")
            with ZipFile(staging/name, "x") as archive:
                archive.writestr(ZipInfo(name[:-4]+".csv"), csv, compress_type=ZIP_DEFLATED)
            records.append(dict(file=name, month=month, symbol=symbol, interval=step, status="ok",
                                sha256=sha256((staging/name).read_bytes()).hexdigest(), daily_inputs=sources))
        (staging/manifest.name).write_text(json.dumps(records, indent=2, ensure_ascii=False))
        for path in staging.glob("*.zip"):
            path.rename(destination/path.name)
        (staging/manifest.name).replace(manifest)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("daily", type=Path)
    parser.add_argument("cache", type=Path)
    parser.add_argument("interval", choices=["1m", "5m"])
    args = parser.parse_args()
    pack(args.daily, args.cache, args.interval)
