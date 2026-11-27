#!/usr/bin/env python3
"""
IreenTV Smart IPTV Stream Verifier
Checks authorized/public M3U and HLS URLs, classifies results, and writes reports.
A successful HTTP response alone is NOT proof of playable video.
"""
import concurrent.futures
import json
import os
import re
import subprocess
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

import requests

ROOT = Path(__file__).resolve().parent
SOURCES_FILE = ROOT / "sources.json"
OUT = ROOT / "output"
OUT.mkdir(exist_ok=True)

TIMEOUT = int(os.getenv("REQUEST_TIMEOUT", "12"))
WORKERS = int(os.getenv("MAX_WORKERS", "12"))
RETRIES = int(os.getenv("RETRIES", "2"))
SEGMENTS_TO_TEST = int(os.getenv("SEGMENTS_TO_TEST", "2"))
VERIFY_TLS = os.getenv("VERIFY_TLS", "true").lower() == "true"
USER_AGENT = os.getenv("USER_AGENT", "IreenTV-Stream-Checker/1.0")

SESSION_HEADERS = {"User-Agent": USER_AGENT, "Accept": "*/*"}

def utc_now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")

def valid_http_url(url):
    try:
        p = urlparse(url.strip())
        return p.scheme in ("http", "https") and bool(p.netloc)
    except Exception:
        return False

PLAYLIST_HEADER = "#EXTM3U\n"

def parse_m3u(text, source_name, region):
    """Parse entries but retain each complete original entry block byte-for-text."""
    global PLAYLIST_HEADER
    lines = text.splitlines(keepends=True)
    entries = []
    blocks = []
    current = []
    preamble = []
    started = False

    for raw in lines:
        line = raw.rstrip("\r\n")
        if line.strip().startswith("#EXTINF"):
            if current:
                blocks.append(current)
            else:
                preamble = preamble or []
            current = [raw]
            started = True
        elif started:
            current.append(raw)
        else:
            preamble.append(raw)

    if current:
        blocks.append(current)

    # Preserve the source's original playlist header/comments before first EXTINF.
    if preamble:
        PLAYLIST_HEADER = "".join(preamble)
    elif not PLAYLIST_HEADER:
        PLAYLIST_HEADER = "#EXTM3U\n"

    for block in blocks:
        block_text = "".join(block)
        block_lines = [x.strip() for x in block_text.splitlines() if x.strip()]
        extinf = next((x for x in block_lines if x.startswith("#EXTINF")), "")
        name = extinf.split(",", 1)[-1].strip() if "," in extinf else "Unknown channel"
        tvg = re.search(r'tvg-id="([^"]*)"', extinf)
        logo = re.search(r'tvg-logo="([^"]*)"', extinf)
        group = re.search(r'group-title="([^"]*)"', extinf)
        url = next((x for x in block_lines if not x.startswith("#") and valid_http_url(x)), None)
        if not url:
            continue
        entries.append({
            "name": name or "Unknown channel",
            "tvg_id": tvg.group(1) if tvg else "",
            "logo": logo.group(1) if logo else "",
            "group": group.group(1) if group else "",
            "source": source_name,
            "region": region,
            "url": url,
            "raw_block": block_text,
        })
    return entries

def fetch_text(url):
    last_error = None
    for attempt in range(RETRIES + 1):
        try:
            with requests.get(url, headers=SESSION_HEADERS, timeout=TIMEOUT,
                              allow_redirects=True, verify=VERIFY_TLS, stream=True) as r:
                r.raise_for_status()
                chunks, total = [], 0
                for chunk in r.iter_content(chunk_size=65536):
                    if chunk:
                        total += len(chunk)
                        if total > 8 * 1024 * 1024:
                            raise ValueError("Playlist exceeds 8 MB limit")
                        chunks.append(chunk)
                return r.url, b"".join(chunks).decode("utf-8-sig", errors="replace")
        except Exception as e:
            last_error = str(e)
            if attempt < RETRIES:
                time.sleep(1.5 * (attempt + 1))
    raise RuntimeError(last_error or "Fetch failed")

def check_url(item):
    url = item["url"]
    result = {
        **item, "status": "OFFLINE", "http_status": None,
        "content_type": "", "detail": "", "checked_at": utc_now(),
        "final_url": url, "segments_checked": 0, "decode": "not_tested"
    }
    try:
        final_url, body = fetch_text(url)
        result["final_url"] = final_url
        # For a channel URL, expect an HLS playlist, not an arbitrary HTML page.
        stripped = body.lstrip("\ufeff \r\n\t")
        if not stripped.startswith("#EXTM3U"):
            result["status"] = "UNSTABLE"
            result["detail"] = "HTTP response received, but body is not an M3U/HLS playlist"
            return result

        lines = [x.strip() for x in stripped.splitlines() if x.strip()]
        segment_urls = []
        variant_urls = []
        from urllib.parse import urljoin
        for i, line in enumerate(lines):
            if line.startswith("#"):
                if line.startswith("#EXT-X-STREAM-INF") and i + 1 < len(lines):
                    candidate = lines[i + 1].strip()
                    if not candidate.startswith("#"):
                        variant_urls.append(urljoin(final_url, candidate))
            else:
                segment_urls.append(urljoin(final_url, line))

        # A master playlist is useful if at least one variant playlist can be fetched.
        if variant_urls:
            variant_ok = False
            variant_errors = []
            for vurl in variant_urls[:3]:
                try:
                    _, vbody = fetch_text(vurl)
                    if vbody.lstrip().startswith("#EXTM3U"):
                        variant_ok = True
                        result["detail"] = "Master playlist and variant playlist responded"
                        break
                    variant_errors.append("Variant response was not M3U")
                except Exception as e:
                    variant_errors.append(str(e))
            if not variant_ok:
                result["status"] = "UNSTABLE"
                result["detail"] = "Master playlist found, but variants failed: " + "; ".join(variant_errors[:2])
                return result

        # Test a small number of media segments if available.
        if segment_urls:
            good = 0
            errors = []
            for seg in segment_urls[:SEGMENTS_TO_TEST]:
                try:
                    with requests.get(seg, headers=SESSION_HEADERS, timeout=TIMEOUT,
                                      allow_redirects=True, verify=VERIFY_TLS, stream=True) as r:
                        result["http_status"] = r.status_code
                        r.raise_for_status()
                        first = next(r.iter_content(chunk_size=2048), b"")
                        if first:
                            good += 1
                except Exception as e:
                    errors.append(str(e))
            result["segments_checked"] = min(len(segment_urls), SEGMENTS_TO_TEST)
            if good:
                result["status"] = "WORKING" if good == min(len(segment_urls), SEGMENTS_TO_TEST) else "UNSTABLE"
                result["detail"] = f"HLS playlist valid; {good}/{result['segments_checked']} sampled segment(s) responded"
            else:
                result["status"] = "UNSTABLE"
                result["detail"] = "Playlist valid, but sampled media segments failed: " + "; ".join(errors[:2])
        elif variant_urls:
            result["status"] = "WORKING"
            result["detail"] = result["detail"] or "Master and variant playlists responded; no segment URI listed"
        else:
            result["status"] = "UNSTABLE"
            result["detail"] = "M3U playlist received, but no media segment or variant URI was found"
    except Exception as e:
        result["detail"] = str(e)[:500]
    return result

def make_m3u(rows):
    """Write the original M3U header and original channel blocks without rewriting metadata."""
    header = PLAYLIST_HEADER or "#EXTM3U\n"
    if not header.endswith(("\n", "\r")):
        header += "\n"
    pieces = [header]
    for item in rows:
        block = item.get("raw_block", "")
        if block:
            pieces.append(block)
            if not block.endswith(("\n", "\r")):
                pieces.append("\n")
    return "".join(pieces)

def load_sources():
    data = json.loads(SOURCES_FILE.read_text(encoding="utf-8"))
    sources = data.get("sources", [])
    entries, errors = [], []
    for src in sources:
        name = src.get("name", "Unnamed source")
        region = src.get("region", "International")
        url = src.get("url", "").strip()
        if not valid_http_url(url):
            errors.append({"source": name, "error": "Invalid HTTP/HTTPS source URL"})
            continue
        try:
            final_url, content = fetch_text(url)
            found = parse_m3u(content, name, region)
            if not found and valid_http_url(final_url) and final_url.lower().endswith((".m3u", ".m3u8")):
                errors.append({"source": name, "error": "No valid channel entries found"})
            entries.extend(found)
        except Exception as e:
            errors.append({"source": name, "error": str(e)[:500]})
    return entries, errors

def main():
    started = utc_now()
    entries, source_errors = load_sources()
    # De-duplicate exact URLs while preserving first occurrence.
    unique = {}
    for item in entries:
        unique.setdefault(item["url"], item)
    entries = list(unique.values())

    results = []
    if entries:
        with concurrent.futures.ThreadPoolExecutor(max_workers=WORKERS) as pool:
            results = list(pool.map(check_url, entries))

    # Keep every entry that is not confirmed OFFLINE. UNSTABLE entries are retained
    # to avoid deleting channels because of temporary/partial segment failures.
    working = [x for x in results if x["status"] != "OFFLINE"]
    unstable = [x for x in results if x["status"] == "UNSTABLE"]
    offline = [x for x in results if x["status"] == "OFFLINE"]

    (OUT / "working.m3u").write_text(make_m3u(working), encoding="utf-8")
    (OUT / "unstable.m3u").write_text(make_m3u(unstable), encoding="utf-8")
    (OUT / "offline.m3u").write_text(make_m3u(offline), encoding="utf-8")

    report = {
        "project": "IreenTV Smart IPTV Stream Verifier",
        "started_at": started,
        "completed_at": utc_now(),
        "summary": {
            "sources_with_errors": len(source_errors),
            "channels_checked": len(results),
            "working": len(working),
            "unstable": len(unstable),
            "offline": len(offline),
        },
        "source_errors": source_errors,
        "results": results,
        "limitations": [
            "A stream can change state after this check; results are a point-in-time observation.",
            "HTTP success alone does not prove end-to-end playback.",
            "This checker samples HLS playlists and media segments; it does not guarantee playback on every device or ISP.",
            "Some streams require authorized cookies, tokens, geographic access, or DRM and may not be testable here."
        ]
    }
    (OUT / "verification_report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(json.dumps(report["summary"], ensure_ascii=False))
    # Fail the run only for operational configuration problems, not because streams are offline.
    if not SOURCES_FILE.exists():
        raise SystemExit("sources.json is missing")

if __name__ == "__main__":
    main()
