"""Chamber-specific fingerprints for DCGEO calibration parameters."""
from __future__ import annotations

import hashlib
from pathlib import Path


_CHAMBER_PREFIX = {"BcIn": "BLC1", "BcOut": "BLC2"}


#_____________________________________________________________________________
def snapshot(path) -> dict[str, dict[str, object]]:
    """Return stable row fingerprints for both chambers in a DCGEO file."""
    rows = {"BcIn": [], "BcOut": []}
    ids = {"BcIn": set(), "BcOut": set()}
    for line_number, line in enumerate(Path(path).read_text(encoding="utf-8").splitlines(), 1):
        content = line.split("#", 1)[0].strip()
        if not content:
            continue
        fields = content.split()
        if len(fields) < 13:
            continue
        detector = fields[1]
        for chamber, prefix in _CHAMBER_PREFIX.items():
            if not detector.startswith(prefix):
                continue
            if fields[0] in ids[chamber]:
                raise ValueError(
                    f"duplicate DCGEO row id {fields[0]!r} at line {line_number}"
                )
            ids[chamber].add(fields[0])
            rows[chamber].append(" ".join(fields))
            break
    result = {}
    for chamber, chamber_rows in rows.items():
        if not chamber_rows:
            raise ValueError(f"no {chamber} rows found in DCGEO: {path}")
        canonical = "\n".join(chamber_rows) + "\n"
        result[chamber] = {
            "row_count": len(chamber_rows),
            "sha256": hashlib.sha256(canonical.encode()).hexdigest(),
        }
    return result


#_____________________________________________________________________________
def manifest_scope(path) -> dict[str, object]:
    """Return the schema-tagged chamber scopes stored in DC QA manifests."""
    return {"schema": 1, "chambers": snapshot(path)}


#_____________________________________________________________________________
def for_chamber(path, chamber: str) -> dict[str, object]:
    """Return the verified fingerprint for one named chamber."""
    try:
        return {"chamber": chamber, **snapshot(path)[chamber]}
    except KeyError as error:
        raise ValueError(f"unsupported DC chamber {chamber!r}") from error
