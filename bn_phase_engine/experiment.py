"""Stable experiment identity, including settings that alter the observed universe."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

FEATURE_REVISION = "raw_oi_closed_daily_v3_causal_quality"


def config_hash(strategy, revision, thresholds, config, code_revision=None):
    payload = {"strategy": strategy, "revision": revision,
               "thresholds": thresholds, "config": config,
               "code_revision": code_revision}
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"),
                     ensure_ascii=False, allow_nan=False).encode()
    return hashlib.sha256(raw).hexdigest()


def code_revision():
    root = Path(__file__).resolve().parent
    digest = hashlib.sha256()
    sources = [p for p in root.glob("*.py") if not p.name.startswith("test_")]
    sources += list((root / "strategies").glob("*.py"))
    for path in sorted(sources):
        digest.update(str(path.relative_to(root)).encode())
        digest.update(path.read_bytes())
    return digest.hexdigest()
