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
from urllib.parse import urlparse, urljoin, parse_qsl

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
        raw_url_line = next((x for x in block_lines if not x.startswith("#") and valid_http_url(x.split("|", 1)[0])), None)
        if not raw_url_line:
            continue
        url, headers = parse_stream_url(raw_url_line)
        entries.append({
            "name": name or "Unknown channel",
            "tvg_id": tvg.group(1) if tvg else "",
            "logo": logo.group(1) if logo else "",
            "group": group.group(1) if group else "",
            "source": source_name,
            "region": region,
            "url": url,
            "headers": headers,
            "raw_block": block_text,
        })
    return entries

def parse_stream_url(raw_line):
    """Parse common IPTV pipe options without changing the original M3U block."""
    parts = raw_line.strip().split("|", 1)
    url = parts[0].strip()
    headers = dict(SESSION_HEADERS)
    if len(parts) == 2:
        # M3U convention: URL|Referer=...&User-Agent=...&Origin=...
        for key, value in parse_qsl(parts[1].replace("&amp;", "&"), keep_blank_values=False):
            key = key.strip()
            if key.lower() in ("user-agent", "referer", "origin", "cookie", "authorization") and value:
                headers[key] = value
    return url, headers

def request_stream(url, headers=None, stream=True, method="GET"):
    last_error = None
    hdrs = dict(SESSION_HEADERS)
    if headers:
        hdrs.update(headers)
    for attempt in range(RETRIES + 1):
        try:
            r = requests.request(method, url, headers=hdrs, timeout=TIMEOUT,
                                 allow_redirects=True, verify=VERIFY_TLS, stream=stream)
            r.raise_for_status()
            return r
        except Exception as e:
            last_error = str(e)
            if attempt < RETRIES:
                time.sleep(1.5 * (attempt + 1))
    raise RuntimeError(last_error or "Request failed")

def fetch_text(url, headers=None):
    with request_stream(url, headers=headers, stream=True) as r:
        chunks, total = [], 0
        for chunk in r.iter_content(chunk_size=65536):
            if chunk:
                total += len(chunk)
                if total > 8 * 1024 * 1024:
                    raise ValueError("Playlist exceeds 8 MB limit")
                chunks.append(chunk)
        return r.url, b"".join(chunks).decode("utf-8-sig", errors="replace"), r.status_code, r.headers.get("Content-Type", "")

def detect_kind(url, content_type=""):
    path = urlparse(url).path.lower()
    ctype = (content_type or "").lower()
    if path.endswith((".m3u8", ".m3u")) or "mpegurl" in ctype:
        return "HLS"
    if path.endswith(".ts") or "mp2t" in ctype:
        return "TS"
    if any(x in path for x in ("/live/", "/play/", "/stream/")):
        return "OTT_OR_STREAM"
    return "WEB_OR_UNKNOWN"

def test_ts(url, headers, result):
    hdrs = dict(headers or {})
    hdrs["Range"] = "bytes=0-1023"
    with request_stream(url, headers=hdrs, stream=True) as r:
        result["http_status"] = r.status_code
        result["content_type"] = r.headers.get("Content-Type", "")
        data = next(r.iter_content(chunk_size=1024), b"")
        if not data:
            result["status"] = "UNSTABLE"
            result["detail"] = "TS endpoint responded but returned an empty body"
            return
        # MPEG-TS packets normally begin with sync byte 0x47 every 188 bytes.
        sync_hits = sum(1 for offset in (0, 188, 376, 564, 752) if offset < len(data) and data[offset] == 0x47)
        if sync_hits >= 2:
            result["status"] = "WORKING"
            result["detail"] = f"TS response received; MPEG-TS sync pattern detected ({sync_hits} packet positions)"
        else:
            result["status"] = "UNSTABLE"
            result["detail"] = "Endpoint responded, but MPEG-TS signature was not confirmed"

def check_url(item):
    url = item["url"]
    headers = item.get("headers", {})
    safe_item = {k: v for k, v in item.items() if k != "headers"}
    result = {
        **safe_item, "status": "OFFLINE", "http_status": None,
        "content_type": "", "detail": "", "checked_at": utc_now(),
        "final_url": url, "segments_checked": 0, "decode": "not_tested",
        "detected_type": "UNKNOWN"
    }
    try:
        # A URL with a .ts path or TS MIME type needs a binary probe, not text decoding.
        path = urlparse(url).path.lower()
        if path.endswith(".ts"):
            result["detected_type"] = "TS"
            test_ts(url, headers, result)
            return result

        final_url, body, status_code, content_type = fetch_text(url, headers=headers)
        result["final_url"] = final_url
        result["http_status"] = status_code
        result["content_type"] = content_type
        stripped = body.lstrip("\ufeff \r\n\t")
        kind = detect_kind(final_url, content_type)
        result["detected_type"] = kind

        if stripped.startswith("#EXTM3U"):
            result["detected_type"] = "HLS"
            lines = [x.strip() for x in stripped.splitlines() if x.strip()]
            segment_urls, variant_urls = [], []
            for i, line in enumerate(lines):
                if line.startswith("#EXT-X-STREAM-INF") and i + 1 < len(lines):
                    candidate = lines[i + 1].strip()
                    if candidate and not candidate.startswith("#"):
                        variant_urls.append(urljoin(final_url, candidate))
                elif not line.startswith("#"):
                    segment_urls.append(urljoin(final_url, line))

            if variant_urls:
                variant_ok, variant_errors = False, []
                for vurl in variant_urls[:3]:
                    try:
                        _, vbody, _, _ = fetch_text(vurl, headers=headers)
                        if vbody.lstrip().startswith("#EXTM3U"):
                            variant_ok = True
                            # If the variant is a media playlist, sample its segments too.
                            vlines = [x.strip() for x in vbody.splitlines() if x.strip() and not x.strip().startswith("#")]
                            segment_urls.extend(urljoin(vurl, x) for x in vlines[:SEGMENTS_TO_TEST])
                            result["detail"] = "Master playlist and variant playlist responded"
                            break
                        variant_errors.append("Variant response was not M3U")
                    except Exception as e:
                        variant_errors.append(str(e))
                if not variant_ok:
                    result["status"] = "UNSTABLE"
                    result["detail"] = "Master playlist received, but variants could not be verified: " + "; ".join(variant_errors[:2])
                    return result

            if segment_urls:
                good, errors = 0, []
                sample = segment_urls[:SEGMENTS_TO_TEST]
                for seg in sample:
                    try:
                        seg_headers = dict(headers or {})
                        seg_headers["Range"] = "bytes=0-1023"
                        with request_stream(seg, headers=seg_headers, stream=True) as r:
                            chunk = next(r.iter_content(chunk_size=2048), b"")
                            if chunk:
                                good += 1
                            else:
                                errors.append("Empty segment")
                    except Exception as e:
                        errors.append(str(e))
                result["segments_checked"] = len(sample)
                if good:
                    result["status"] = "WORKING" if good == len(sample) else "UNSTABLE"
                    result["detail"] = f"HLS playlist valid; {good}/{len(sample)} sampled segment(s) returned data"
                else:
                    result["status"] = "UNSTABLE"
                    result["detail"] = "HLS playlist valid, but sampled segments failed: " + "; ".join(errors[:2])
            elif variant_urls:
                result["status"] = "WORKING"
                result["detail"] = result["detail"] or "Master and variant playlists responded"
            else:
                result["status"] = "UNSTABLE"
                result["detail"] = "M3U playlist received, but no media segment or variant URI was found"
            return result

        # Web/OTT endpoints may return HTML or a JSON bootstrap page, not media.
        # Keep accessible pages as UNSTABLE (never call them playable video).
        if "text/html" in (content_type or "").lower() or "<html" in stripped[:500].lower():
            result["detected_type"] = "WEB_PAGE"
            result["status"] = "UNSTABLE"
            result["detail"] = "Web page is reachable, but this check cannot confirm the embedded player or OTT playback"
            return result

        # Some OTT endpoints return a TS payload without a .ts suffix.
        if "mp2t" in (content_type or "").lower() or (len(body.encode("utf-8", errors="ignore")) > 188 and body.encode("utf-8", errors="ignore")[0] == 0x47):
            result["detected_type"] = "TS_OR_BINARY_STREAM"
            result["status"] = "UNSTABLE"
            result["detail"] = "Binary stream endpoint responded; use TS packet probe for full confirmation"
            return result

        result["detected_type"] = "OTT_OR_UNKNOWN"
        result["status"] = "UNSTABLE"
        result["detail"] = "Endpoint responded, but content was neither a recognized HLS playlist nor a verifiable TS stream"
    except Exception as e:
        # 401/403 often mean expired tokens, geo restrictions, missing headers,
        # or proxy policy—not proof that the channel itself is offline.
        code = getattr(getattr(e, "response", None), "status_code", None)
        if code in (404, 410):
            result["status"] = "OFFLINE"
            result["detail"] = f"HTTP {code}: resource not found/gone after retries"
        else:
            result["status"] = "UNSTABLE"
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
            final_url, content, _, _ = fetch_text(url)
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

    confirmed_working = [x for x in results if x["status"] == "WORKING"]
    # working.m3u intentionally retains UNSTABLE entries as well as confirmed WORKING ones.
    summary = {
        "sources_with_errors": len(source_errors),
        "channels_checked": len(results),
        "working": len(confirmed_working),
        "working_playlist_total": len(working),
        "unstable": len(unstable),
        "offline": len(offline),
    }

    status_text = (
        "IreenTV Stream Verification Status\n"
        f"Confirmed working channels: {summary['working']}\n"
        f"Total entries in working.m3u (working + unstable): {summary['working_playlist_total']}\n"
        f"Unstable channels: {summary['unstable']}\n"
        f"Offline channels removed: {summary['offline']}\n"
        f"Total checked: {summary['channels_checked']}\n"
        f"Sources with errors: {summary['sources_with_errors']}\n"
        f"Updated at (UTC): {utc_now()}\n"
    )
    (OUT / "status.txt").write_text(status_text, encoding="utf-8")

    report = {
        "project": "IreenTV Smart IPTV Stream Verifier",
        "started_at": started,
        "completed_at": utc_now(),
        "summary": summary,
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
    print(status_text)
    print(json.dumps(report["summary"], ensure_ascii=False))
    # Fail the run only for operational configuration problems, not because streams are offline.
    if not SOURCES_FILE.exists():
        raise SystemExit("sources.json is missing")

if __name__ == "__main__":
    main()
