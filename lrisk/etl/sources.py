"""Extract: fetch a source from the approved list and turn it into rows of strings.

Nothing here decides what the data means; that is the mapping's job. Rules:
- Only URLs in sources.json are fetched. The agent can name a source id, never a URL.
- The raw bytes are saved unchanged, with their SHA-256, before anything else happens,
  so every loaded row can be traced back to the exact file it came from.
"""
from __future__ import annotations

import csv
import hashlib
import io
import json
import zipfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse
import urllib.request

REGISTRY = Path(__file__).parent / "sources.json"
MAX_BYTES = 50 * 1024 * 1024


class SourceError(Exception):
    """A source could not be fetched or parsed. The message says what to do."""


@dataclass
class Raw:
    source_id: str
    path: str
    sha256: str
    fetched_at: str
    columns: list[str]
    rows: list[dict]          # each value is a string, exactly as in the file (after decoding)


def registry() -> dict:
    return json.loads(REGISTRY.read_text())["sources"]


def get_source(source_id: str) -> dict:
    srcs = registry()
    if source_id not in srcs:
        raise SourceError(f"'{source_id}' is not an approved source. Approved: {', '.join(srcs)}. "
                          "Adding one is a reviewed change to lrisk/etl/sources.json.")
    return {"id": source_id, **srcs[source_id]}


def _download(url: str, timeout: int = 60, user_agent: str | None = None) -> bytes:
    if urlparse(url).scheme != "https":
        raise SourceError(f"Refusing non-HTTPS URL {url}")
    # Sites filter on User-Agent differently (FRED refuses unknown agents, Kaggle refuses Python's default),
    # so a source may name its own. Either way it is generic: no user or project details.
    headers = {"User-Agent": user_agent} if user_agent else {}
    with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=timeout) as r:
        data = r.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise SourceError(f"{url} is larger than {MAX_BYTES // 2**20} MB; refusing to load it.")
    return data


def fetch(source_id: str, raw_dir: str | Path = "data/raw", file: str | Path | None = None,
          downloader=_download) -> Raw:
    """Fetch (or read from `file`), save the raw bytes, and parse them into rows."""
    src = get_source(source_id)
    if file:
        data = Path(file).read_bytes()
        origin = str(file)
    elif src.get("url"):
        try:
            data = downloader(src["url"], user_agent=src.get("user_agent"))
        except SourceError:
            raise
        except Exception as e:
            raise SourceError(f"Could not download {source_id} from {src['url']}: {e!r}. "
                              "Check your connection, or download it yourself and pass --file.") from e
        origin = src["url"]
    else:
        raise SourceError(f"{source_id} has no URL; pass the file with --file.")

    sha = hashlib.sha256(data).hexdigest()
    now = datetime.now(timezone.utc)
    ext = {"zip_csv": "zip"}.get(src["format"], "csv")
    out = Path(raw_dir) / source_id / f"{now:%Y%m%dT%H%M%SZ}-{sha[:8]}.{ext}"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_bytes(data)
    (out.with_suffix(out.suffix + ".json")).write_text(json.dumps(
        {"source_id": source_id, "origin": origin, "sha256": sha, "fetched_at": now.isoformat(timespec="seconds")},
        indent=2))

    columns, rows = parse(src, data)
    if not rows:
        raise SourceError(f"{source_id}: no data rows found in {origin}.")
    return Raw(source_id, str(out), sha, now.isoformat(timespec="seconds"), columns, rows)


# ------------------------------------------------------------------ parsers
def parse(src: dict, data: bytes) -> tuple[list[str], list[dict]]:
    fmt = src["format"]
    if fmt == "csv":
        return _csv(data.decode(src.get("encoding", "utf-8-sig"), errors="replace"))
    if fmt == "zip_csv":
        if not data.startswith(b"PK"):   # someone unzipped it first and passed the CSV with --file: fine
            return _csv(data.decode(src.get("encoding", "utf-8-sig"), errors="replace"))
        try:
            z = zipfile.ZipFile(io.BytesIO(data))
        except zipfile.BadZipFile as e:
            raise SourceError(f"{src['id']}: expected a zip file but got something else.") from e
        names = z.namelist()
        member = src.get("member") if src.get("member") in names else next((n for n in names if n.endswith(".csv")), None)
        if not member:
            raise SourceError(f"{src['id']}: no CSV inside the zip (found {names}).")
        return _csv(z.read(member).decode(src.get("encoding", "utf-8-sig"), errors="replace"))
    if fmt == "gscpi_vintages":
        return _gscpi(data.decode("utf-8-sig", errors="replace"))
    raise SourceError(f"Unknown format '{fmt}' for {src['id']}")


def _csv(text: str) -> tuple[list[str], list[dict]]:
    reader = csv.DictReader(io.StringIO(text))
    cols = [c.strip() for c in (reader.fieldnames or [])]
    rows = [{c: (r.get(k) or "").strip() for c, k in zip(cols, reader.fieldnames)} for r in reader]
    return cols, rows


def _gscpi(text: str) -> tuple[list[str], list[dict]]:
    """The NY Fed file has one row per month and one column per published vintage.
    The latest estimate for a month is the right-most cell that is not #N/A."""
    rows = list(csv.reader(io.StringIO(text)))
    if not rows or rows[0][0].strip().lower() != "date":
        raise SourceError("nyfed_gscpi: unexpected layout (first header should be 'Date'). The format may have changed.")
    out = []
    for r in rows[1:]:
        vals = [v.strip() for v in r[1:] if v.strip() and v.strip() != "#N/A"]
        if r and r[0].strip() and vals:
            out.append({"Date": r[0].strip(), "GSCPI": vals[-1]})
    return ["Date", "GSCPI"], out
