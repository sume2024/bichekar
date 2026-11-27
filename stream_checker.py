#!/usr/bin/env python3
"""
IreenTV Smart IPTV Stream Verifier (Updated for BDIX, Proxy & International Streams)
Accurately verifies HLS, raw MPEG-TS, HTTP-FLV, fMP4, and proxy-based live streams.
"""
import concurrent.futures
import ipaddress
import json
import os
import re
import shutil
import subprocess
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qsl, urljoin, urlparse

import requests
import urllib3
from requests.adapters import HTTPAdapter

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

ROOT = Path(__file__).resolve().parent
SOURCES_FILE = ROOT / "sources.json"
OUT = ROOT / "output"
OUT.mkdir(exist_ok=True)

CONNECT_TIMEOUT = float(os.getenv("CONNECT_TIMEOUT", "8"))
READ_TIMEOUT = float(os.getenv("REQUEST_TIMEOUT", "14"))
WORKERS = int(os.getenv("MAX_WORKERS", "16"))
RETRIES = int(os.getenv("RETRIES", "2"))
SEGMENTS_TO_TEST = int(os.getenv("SEGMENTS_TO_TEST", "2"))

VERIFY_TLS = os.getenv("VERIFY_TLS", "true").lower() == "true"
TLS_FALLBACK = os.getenv("TLS_FALLBACK", "true").lower() == "true"
INCLUDE_UNSTABLE_IN_WORKING = os.getenv("INCLUDE_UNSTABLE_IN_WORKING", "false").lower() == "true"

# Proxy settings (optional)
# Example: BDIX_PROXY="http://user:pass@bd-proxy:8080" or "socks5h://127.0.0.1:1080"
BDIX_PROXY = os.getenv("BDIX_PROXY", "").strip()
INTL_PROXY = os.getenv("INTL_PROXY", "").strip()
GLOBAL_PROXY = os.getenv("PROXY_URL", "").strip()
BYPASS_ENV_PROXY_FOR_BDIX = os.getenv("BYPASS_ENV_PROXY_FOR_BDIX", "true").lower() == "true"

# Optional ffprobe deep codec verification: "auto", "always", or "never"
USE_FFPROBE = os.getenv("USE_FFPROBE", "auto").lower()
FFPROBE_BIN = shutil.which("ffprobe")

DEFAULT_UA = os.getenv("USER_AGENT", "VLC/3.0.20 LibVLC/3.0.20")
FALLBACK_UAS = [
    DEFAULT_UA,
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
    "Lavf/60.16.100",
    "ExoPlayerLib/2.19.1",
]

_thread_local = threading.local()


def utc_now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def valid_http_url(url):
    try:
        p = urlparse(url.strip())
        return p.scheme in ("http", "https") and bool(p.netloc)
    except Exception:
        return False


def get_session(trust_env=True):
    attr = "sess_env" if trust_env else "sess_noenv"
    sess = getattr(_thread_local, attr, None)
    if sess is None:
        sess = requests.Session()
        sess.trust_env = trust_env
        adapter = HTTPAdapter(pool_connections=32, pool_maxsize=32)
        sess.mount("http://", adapter)
        sess.mount("https://", adapter)
        setattr(_thread_local, attr, sess)
    return sess


def merge_headers(base, extra):
    """Case-insensitive header merge."""
    merged = {}
    key_map = {}
    for src in (base or {}, extra or {}):
        for k, v in src.items():
            if not k or v is None:
                continue
            lk = k.strip().lower()
            if lk in key_map:
                del merged[key_map[lk]]
            clean_k = k.strip()
            key_map[lk] = clean_k
            merged[clean_k] = str(v).strip()
    return merged


def is_bdix_target(url, region="", source_name=""):
    reg = (region or "").lower()
    src = (source_name or "").lower()
    if any(k in reg for k in ("bdix", "bangladesh", "bd")) or "bdix" in src:
        return True
    host = (urlparse(url).hostname or "").lower()
    if "bdix" in host:
        return True
    try:
        ip = ipaddress.ip_address(host)
        return ip.is_private or ip.is_loopback or (
            ip.version == 4 and ipaddress.IPv4Address(ip) in ipaddress.IPv4Network("100.64.0.0/10")
        )
    except ValueError:
        return False


def resolve_proxy(item):
    if item.get("proxy"):
        p = item["proxy"].strip()
        return {"http": p, "https": p}, True
    bdix = is_bdix_target(item["url"], item.get("region", ""), item.get("source", ""))
    if bdix:
        if BDIX_PROXY:
            return {"http": BDIX_PROXY, "https": BDIX_PROXY}, True
        if BYPASS_ENV_PROXY_FOR_BDIX:
            return None, False
        return None, True
    p = INTL_PROXY or GLOBAL_PROXY
    if p:
        return {"http": p, "https": p}, True
    return None, True


def parse_stream_options(raw_line, extra_headers=None):
    """Parse M3U pipe options and #EXTVLCOPT / #KODIPROP headers."""
    parts = raw_line.strip().split("|", 1)
    url = parts[0].strip()
    headers = merge_headers({"Accept": "*/*", "Connection": "keep-alive"}, extra_headers)
    has_custom_ua = any(k.lower() == "user-agent" for k in headers)

    if len(parts) == 2:
        for key, value in parse_qsl(parts[1].replace("&amp;", "&"), keep_blank_values=False):
            lk = key.strip().lower()
            if lk in ("user-agent", "referer", "origin", "cookie", "authorization", "x-forwarded-for") and value:
                headers = merge_headers(headers, {key.strip(): value})
                if lk == "user-agent":
                    has_custom_ua = True

    if not has_custom_ua:
        headers = merge_headers(headers, {"User-Agent": DEFAULT_UA})
    return url, headers, has_custom_ua


def parse_m3u(text, source_name, region, source_proxy=None, source_headers=None):
    """Parse M3U entries while retaining each complete original entry block."""
    lines = text.splitlines(keepends=True)
    entries = []
    blocks = []
    current = []
    preamble = []
    started = False

    for raw in lines:
        line = raw.rstrip("\r\n").strip()
        if line.startswith("#EXTINF"):
            if current:
                blocks.append(current)
            current = [raw]
            started = True
        elif started:
            current.append(raw)
        else:
            preamble.append(raw)

    if current:
        blocks.append(current)

    playlist_header = "".join(preamble) if preamble else "#EXTM3U\n"

    for block in blocks:
        block_text = "".join(block)
        block_lines = [x.strip() for x in block_text.splitlines() if x.strip()]
        extinf = next((x for x in block_lines if x.startswith("#EXTINF")), "")
        name = extinf.split(",", 1)[-1].strip() if "," in extinf else "Unknown channel"
        tvg = re.search(r'tvg-id="([^"]*)"', extinf)
        logo = re.search(r'tvg-logo="([^"]*)"', extinf)
        group = re.search(r'group-title="([^"]*)"', extinf)

        # Extract headers from #EXTVLCOPT and #KODIPROP
        block_headers = dict(source_headers or {})
        for bl in block_lines:
            if bl.startswith("#EXTVLCOPT:"):
                opt = bl.split(":", 1)[1].strip()
                if "=" in opt:
                    ok, ov = opt.split("=", 1)
                    ok = ok.strip().lower()
                    if ok == "http-user-agent":
                        block_headers["User-Agent"] = ov.strip()
                    elif ok == "http-referrer":
                        block_headers["Referer"] = ov.strip()
                    elif ok == "http-origin":
                        block_headers["Origin"] = ov.strip()
            elif bl.startswith("#KODIPROP:inputstream.adaptive.stream_headers="):
                hdr_str = bl.split("=", 1)[1].strip()
                for hk, hv in parse_qsl(hdr_str, keep_blank_values=False):
                    block_headers[hk.strip()] = hv.strip()

        raw_url_line = next(
            (x for x in block_lines if not x.startswith("#") and valid_http_url(x.split("|", 1)[0])),
            None,
        )
        if not raw_url_line:
            continue

        url, headers, has_custom_ua = parse_stream_options(raw_url_line, block_headers)
        entries.append({
            "name": name or "Unknown channel",
            "tvg_id": tvg.group(1) if tvg else "",
            "logo": logo.group(1) if logo else "",
            "group": group.group(1) if group else "",
            "source": source_name,
            "region": region,
            "url": url,
            "headers": headers,
            "has_custom_ua": has_custom_ua,
            "proxy": source_proxy,
            "raw_block": block_text,
            "playlist_header": playlist_header,
        })
    return entries, playlist_header


def open_stream(url, headers=None, proxies=None, trust_env=True, allow_ua_fallback=True):
    """Open HTTP GET stream with retries, TLS fallback, and User-Agent fallback."""
    last_exc = None
    ua_candidates = [None]
    if allow_ua_fallback:
        ua_candidates = FALLBACK_UAS

    sess = get_session(trust_env=trust_env)
    verify_ssl = VERIFY_TLS

    for ua_idx, ua in enumerate(ua_candidates):
        hdrs = dict(headers or {})
        if ua is not None:
            hdrs = merge_headers(hdrs, {"User-Agent": ua})

        for attempt in range(RETRIES + 1):
            try:
                r = sess.get(
                    url,
                    headers=hdrs,
                    proxies=proxies,
                    timeout=(CONNECT_TIMEOUT, READ_TIMEOUT),
                    allow_redirects=True,
                    verify=verify_ssl,
                    stream=True,
                )
                if r.status_code in (403, 406) and allow_ua_fallback and ua_idx < len(ua_candidates) - 1:
                    r.close()
                    break  # Try next User-Agent
                r.raise_for_status()
                return r
            except requests.exceptions.SSLError as e:
                last_exc = e
                if verify_ssl and TLS_FALLBACK:
                    verify_ssl = False
                    continue
                if attempt < RETRIES:
                    time.sleep(1.0 * (attempt + 1))
            except requests.exceptions.HTTPError as e:
                last_exc = e
                code = e.response.status_code if e.response is not None else None
                if code in (404, 410):
                    raise
                if code in (401, 403) and not allow_ua_fallback:
                    raise
                if attempt < RETRIES:
                    time.sleep(1.0 * (attempt + 1))
            except Exception as e:
                last_exc = e
                if attempt < RETRIES:
                    time.sleep(1.0 * (attempt + 1))
        else:
            # Exhausted retries for this UA; only continue UA loop on 403/406
            break

    raise last_exc if last_exc else RuntimeError("Request failed")


def read_head_and_detect(response, max_head=8192, max_text=8 * 1024 * 1024):
    """
    Read only a small initial chunk to detect binary streams WITHOUT hanging on infinite live streams.
    Only reads full body if content is an HLS/M3U text playlist.
    """
    chunks = []
    total = 0
    for chunk in response.iter_content(chunk_size=4096):
        if chunk:
            chunks.append(chunk)
            total += len(chunk)
            if total >= max_head:
                break

    head = b"".join(chunks)
    if not head:
        return "EMPTY", head, ""

    ctype = (response.headers.get("Content-Type") or "").lower()
    head_text = head.decode("utf-8-sig", errors="ignore").lstrip()

    is_hls_header = head_text.startswith("#EXTM3U")
    is_hls_mime = any(m in ctype for m in ("mpegurl", "x-mpegurl", "vnd.apple.mpegurl"))

    if is_hls_header or (is_hls_mime and not head_text.startswith("<")):
        for chunk in response.iter_content(chunk_size=65536):
            if chunk:
                total += len(chunk)
                if total > max_text:
                    raise ValueError("Playlist exceeds 8 MB limit")
                chunks.append(chunk)
        full_text = b"".join(chunks).decode("utf-8-sig", errors="replace")
        return "HLS", head, full_text

    return "OTHER", head, head_text


def check_mpeg_ts(data):
    """Detect 188-byte TS or 192-byte M2TS sync byte (0x47) at any starting offset."""
    n = len(data)
    if n < 188:
        return False, ""
    for stride, label in ((188, "MPEG-TS"), (192, "M2TS")):
        limit = min(n - stride, stride * 2)
        for offset in range(limit):
            if data[offset] == 0x47:
                hits = 1
                pos = offset + stride
                while pos < n and hits < 5:
                    if data[pos] == 0x47:
                        hits += 1
                        pos += stride
                    else:
                        break
                if hits >= 3 or (n < stride * 3 and hits >= 2):
                    return True, f"{label} sync confirmed ({hits} packets at offset {offset})"
    return False, ""


def check_media_magic(data, content_type=""):
    """Identify non-TS live/VOD media stream formats by magic bytes."""
    ctype = (content_type or "").lower()
    if data.startswith(b"FLV\x01"):
        return "FLV", "HTTP-FLV stream signature detected"
    if data.startswith(b"\x1a\x45\xdf\xa3"):
        return "MKV_WEBM", "Matroska/WebM stream signature detected"
    if len(data) >= 8 and data[4:8] in (b"ftyp", b"styp", b"moov", b"moof", b"sidx"):
        return "MP4_FMP4", f"MP4/fMP4 box ({data[4:8].decode('ascii', errors='ignore')}) detected"
    if data.startswith(b"OggS"):
        return "OGG", "Ogg stream signature detected"
    if data.startswith(b"\x00\x00\x01\xba"):
        return "MPEG_PS", "MPEG Program Stream signature detected"
    if data.startswith(b"ID3") or (len(data) >= 2 and data[0] == 0xFF and (data[1] & 0xF0) == 0xF0):
        return "AUDIO_STREAM", "AAC/MP3 audio stream signature detected"
    if any(x in ctype for x in ("video/", "audio/")) and not any(t in ctype for t in ("text/", "html", "json")):
        if len(data) >= 512:
            return "MEDIA_STREAM", f"Media Content-Type ({ctype}) with binary payload"
    return None, ""


def run_ffprobe(url, headers=None, proxies=None):
    """Optional ffprobe verification for stream codecs."""
    if not FFPROBE_BIN:
        return False, "ffprobe not installed"

    cmd = [
        FFPROBE_BIN,
        "-v", "error",
        "-rw_timeout", str(int(READ_TIMEOUT * 1_000_000)),
        "-analyzeduration", "3000000",
        "-probesize", "1000000",
        "-show_entries", "stream=codec_type,codec_name",
        "-of", "json",
    ]
    if headers:
        ua = next((v for k, v in headers.items() if k.lower() == "user-agent"), None)
        if ua:
            cmd.extend(["-user_agent", ua])
        hdr_lines = "".join(
            f"{k}: {v}\r\n" for k, v in headers.items()
            if k.lower() not in ("user-agent", "connection", "accept")
        )
        if hdr_lines:
            cmd.extend(["-headers", hdr_lines])
    if proxies and proxies.get("http"):
        cmd.extend(["-http_proxy", proxies["http"]])
    cmd.append(url)

    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=READ_TIMEOUT + 5)
        if proc.returncode == 0 and proc.stdout:
            info = json.loads(proc.stdout)
            streams = info.get("streams", [])
            codecs = [f"{s.get('codec_type')}:{s.get('codec_name')}" for s in streams]
            if codecs:
                return True, f"ffprobe decoded: {', '.join(codecs[:4])}"
        return False, (proc.stderr or "ffprobe found no valid streams")[:200]
    except Exception as e:
        return False, str(e)[:200]


def verify_hls_segment(seg_url, headers, proxies, trust_env, allow_ua_fallback, encrypted=False):
    """Fetch initial bytes of an HLS segment WITHOUT sending Range header."""
    with open_stream(
        seg_url, headers=headers, proxies=proxies, trust_env=trust_env, allow_ua_fallback=allow_ua_fallback
    ) as r:
        chunks = []
        total = 0
        for chunk in r.iter_content(chunk_size=8192):
            if chunk:
                chunks.append(chunk)
                total += len(chunk)
                if total >= 8192:
                    break
        data = b"".join(chunks)
        if not data:
            return False, "Empty segment"
        preview = data[:256].decode("utf-8", errors="ignore").lstrip().lower()
        if preview.startswith(("<!doctype", "<html", "<xml", '{"error', '{"message')):
            return False, "Segment returned HTML/error page instead of media"
        if not encrypted:
            ts_ok, _ = check_mpeg_ts(data)
            fmt, _ = check_media_magic(data, r.headers.get("Content-Type", ""))
            if ts_ok or fmt:
                return True, "Valid media segment"
        # Encrypted or raw fMP4 segment with non-empty binary payload
        if len(data) >= 188:
            return True, "Binary segment data received"
        return False, f"Unexpected small segment ({len(data)} bytes)"


def parse_hls_playlist(body, base_url):
    lines = [x.strip() for x in body.splitlines() if x.strip()]
    variants, segments = [], []
    is_live = "#EXT-X-ENDLIST" not in body
    encrypted = "#EXT-X-KEY:" in body and "METHOD=NONE" not in body

    for i, line in enumerate(lines):
        if line.startswith("#EXT-X-MAP:") and 'URI="' in line:
            m = re.search(r'URI="([^"]+)"', line)
            if m:
                segments.append(urljoin(base_url, m.group(1)))
        elif line.startswith("#EXT-X-STREAM-INF") and i + 1 < len(lines):
            cand = lines[i + 1]
            if cand and not cand.startswith("#"):
                variants.append(urljoin(base_url, cand))
        elif not line.startswith("#"):
            segments.append(urljoin(base_url, line))

    return variants, segments, is_live, encrypted


def verify_hls(body, final_url, headers, proxies, trust_env, allow_ua_fallback, result):
    variants, segments, is_live, encrypted = parse_hls_playlist(body, final_url)

    # If master playlist, inspect up to 3 variants until one works
    if variants and not segments:
        variant_errors = []
        for vurl in variants[:3]:
            try:
                with open_stream(
                    vurl, headers=headers, proxies=proxies, trust_env=trust_env, allow_ua_fallback=allow_ua_fallback
                ) as vr:
                    kind, _, vbody = read_head_and_detect(vr)
                    v_final = vr.url
                if kind != "HLS":
                    variant_errors.append("Variant was not M3U8")
                    continue
                _, v_segs, v_live, v_enc = parse_hls_playlist(vbody, v_final)
                if v_segs:
                    segments = v_segs
                    is_live = v_live
                    encrypted = encrypted or v_enc
                    final_url = v_final
                    break
                variant_errors.append("Variant playlist contained no segments")
            except Exception as e:
                variant_errors.append(str(e)[:120])

        if not segments:
            result["status"] = "UNSTABLE"
            result["detail"] = "Master playlist OK, variant check failed: " + "; ".join(variant_errors[:2])
            return

    if not segments:
        result["status"] = "UNSTABLE"
        result["detail"] = "M3U8 playlist received, but no media segments were listed"
        return

    # For live HLS sliding windows, test the newest (last) segments first to avoid expired edges
    if is_live and len(segments) > SEGMENTS_TO_TEST:
        sample = segments[-SEGMENTS_TO_TEST:]
    else:
        sample = segments[:SEGMENTS_TO_TEST]

    good = 0
    errors = []
    for seg in sample:
        try:
            ok, msg = verify_hls_segment(seg, headers, proxies, trust_env, allow_ua_fallback, encrypted=encrypted)
            if ok:
                good += 1
            else:
                errors.append(msg)
        except Exception as e:
            errors.append(str(e)[:120])

    result["segments_checked"] = len(sample)
    if good > 0:
        if USE_FFPROBE == "always" and FFPROBE_BIN:
            ok_ff, msg_ff = run_ffprobe(final_url, headers=headers, proxies=proxies)
            result["decode"] = "verified" if ok_ff else "failed"
            if not ok_ff:
                result["status"] = "UNSTABLE"
                result["detail"] = f"HLS segments responded, but {msg_ff}"
                return
        result["status"] = "WORKING" if good == len(sample) or (is_live and good >= 1) else "UNSTABLE"
        result["detail"] = f"HLS verified ({good}/{len(sample)} segment(s) valid)"
    else:
        result["status"] = "UNSTABLE"
        result["detail"] = "HLS playlist valid, but segments failed: " + "; ".join(errors[:2])


def check_url(item):
    url = item["url"]
    headers = item.get("headers", {})
    allow_ua_fallback = not item.get("has_custom_ua", False)
    proxies, trust_env = resolve_proxy(item)

    safe_item = {
        k: v for k, v in item.items()
        if k not in ("headers", "has_custom_ua", "proxy", "playlist_header")
    }
    result = {
        **safe_item,
        "status": "OFFLINE",
        "http_status": None,
        "content_type": "",
        "detail": "",
        "checked_at": utc_now(),
        "final_url": url,
        "segments_checked": 0,
        "decode": "not_tested",
        "detected_type": "UNKNOWN",
        "is_bdix": is_bdix_target(url, item.get("region", ""), item.get("source", "")),
    }

    try:
        with open_stream(
            url, headers=headers, proxies=proxies, trust_env=trust_env, allow_ua_fallback=allow_ua_fallback
        ) as r:
            result["final_url"] = r.url
            result["http_status"] = r.status_code
            result["content_type"] = r.headers.get("Content-Type", "")
            kind, head, text_data = read_head_and_detect(r)

        if kind == "EMPTY":
            result["status"] = "OFFLINE"
            result["detail"] = "Server returned an empty 0-byte response"
            return result

        if kind == "HLS":
            result["detected_type"] = "HLS"
            verify_hls(text_data, result["final_url"], headers, proxies, trust_env, allow_ua_fallback, result)
            return result

        # Check raw MPEG-TS / M2TS (works for BDIX & proxy URLs without .ts extension!)
        ts_ok, ts_detail = check_mpeg_ts(head)
        if ts_ok:
            result["detected_type"] = "TS"
            if USE_FFPROBE == "always" and FFPROBE_BIN:
                ok_ff, msg_ff = run_ffprobe(result["final_url"], headers=headers, proxies=proxies)
                result["decode"] = "verified" if ok_ff else "failed"
                result["status"] = "WORKING" if ok_ff else "UNSTABLE"
                result["detail"] = f"{ts_detail}; {msg_ff}"
            else:
                result["status"] = "WORKING"
                result["detail"] = ts_detail
            return result

        # Check FLV, MP4/fMP4, MKV, Audio streams
        fmt, fmt_detail = check_media_magic(head, result["content_type"])
        if fmt:
            result["detected_type"] = fmt
            if USE_FFPROBE == "always" and FFPROBE_BIN:
                ok_ff, msg_ff = run_ffprobe(result["final_url"], headers=headers, proxies=proxies)
                result["decode"] = "verified" if ok_ff else "failed"
                result["status"] = "WORKING" if ok_ff else "UNSTABLE"
                result["detail"] = f"{fmt_detail}; {msg_ff}"
            else:
                result["status"] = "WORKING"
                result["detail"] = fmt_detail
            return result

        # Web / HTML / JSON responses
        ctype = result["content_type"].lower()
        stripped_low = text_data[:500].lower()
        if "text/html" in ctype or stripped_low.startswith(("<!doctype", "<html")):
            result["detected_type"] = "WEB_PAGE"
            result["status"] = "UNSTABLE"
            result["detail"] = "HTML page returned (possible player page, Cloudflare challenge, or login)"
            return result

        if "json" in ctype or stripped_low.startswith(("{", "[")):
            result["detected_type"] = "JSON_RESPONSE"
            result["status"] = "UNSTABLE"
            result["detail"] = f"JSON returned instead of media stream: {text_data[:120]}"
            return result

        # Fallback to ffprobe for unknown binary streams if available
        if USE_FFPROBE in ("auto", "always") and FFPROBE_BIN:
            ok_ff, msg_ff = run_ffprobe(result["final_url"], headers=headers, proxies=proxies)
            if ok_ff:
                result["detected_type"] = "FFPROBE_STREAM"
                result["decode"] = "verified"
                result["status"] = "WORKING"
                result["detail"] = msg_ff
                return result

        result["detected_type"] = "UNKNOWN_BINARY"
        result["status"] = "UNSTABLE"
        result["detail"] = f"Stream responded ({len(head)} bytes), but format signature was unrecognized"

    except requests.exceptions.HTTPError as e:
        code = e.response.status_code if e.response is not None else None
        result["http_status"] = code
        if code in (401, 403, 429):
            result["status"] = "UNSTABLE"
            result["detail"] = f"HTTP {code}: auth/token/geo-block/proxy policy"
        elif code in (404, 410, 451, 500, 502, 503, 504, 520, 521, 522, 523, 524):
            result["status"] = "OFFLINE"
            result["detail"] = f"HTTP {code}: stream unavailable/dead"
        else:
            result["status"] = "UNSTABLE"
            result["detail"] = f"HTTP {code}: {str(e)[:250]}"
    except (
        requests.exceptions.ConnectionError,
        requests.exceptions.Timeout,
        requests.exceptions.TooManyRedirects,
    ) as e:
        result["status"] = "OFFLINE"
        result["detail"] = f"Network unreachable/timeout: {str(e)[:300]}"
    except Exception as e:
        result["status"] = "OFFLINE"
        result["detail"] = str(e)[:300]

    return result


def make_m3u(rows, default_header="#EXTM3U\n"):
    header = default_header or "#EXTM3U\n"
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
    if not SOURCES_FILE.exists():
        raise SystemExit("sources.json is missing")
    data = json.loads(SOURCES_FILE.read_text(encoding="utf-8"))
    sources = data.get("sources", [])
    entries, errors = [], []
    default_header = "#EXTM3U\n"

    for src in sources:
        name = src.get("name", "Unnamed source")
        region = src.get("region", "International")
        url = src.get("url", "").strip()
        src_proxy = src.get("proxy")
        src_headers = src.get("headers") or {}

        if not valid_http_url(url):
            errors.append({"source": name, "error": "Invalid HTTP/HTTPS source URL"})
            continue
        try:
            dummy_item = {"url": url, "region": region, "source": name, "proxy": src_proxy}
            proxies, trust_env = resolve_proxy(dummy_item)
            req_headers = merge_headers({"User-Agent": DEFAULT_UA, "Accept": "*/*"}, src_headers)
            with open_stream(url, headers=req_headers, proxies=proxies, trust_env=trust_env) as r:
                chunks, total = [], 0
                for chunk in r.iter_content(chunk_size=65536):
                    if chunk:
                        total += len(chunk)
                        if total > 16 * 1024 * 1024:
                            raise ValueError("Source playlist exceeds 16 MB limit")
                        chunks.append(chunk)
                content = b"".join(chunks).decode("utf-8-sig", errors="replace")

            found, header = parse_m3u(content, name, region, source_proxy=src_proxy, source_headers=src_headers)
            if header and default_header == "#EXTM3U\n":
                default_header = header
            if not found:
                errors.append({"source": name, "error": "No valid channel entries found"})
            entries.extend(found)
        except Exception as e:
            errors.append({"source": name, "error": str(e)[:400]})
    return entries, errors, default_header


def main():
    started = utc_now()
    entries, source_errors, default_header = load_sources()

    # De-duplicate by (url, headers)
    unique = {}
    for item in entries:
        key = (item["url"], tuple(sorted(item["headers"].items())))
        unique.setdefault(key, item)
    entries = list(unique.values())

    results = []
    if entries:
        with concurrent.futures.ThreadPoolExecutor(max_workers=WORKERS) as pool:
            results = list(pool.map(check_url, entries))

    confirmed_working = [x for x in results if x["status"] == "WORKING"]
    unstable = [x for x in results if x["status"] == "UNSTABLE"]
    offline = [x for x in results if x["status"] == "OFFLINE"]

    working_playlist = confirmed_working if not INCLUDE_UNSTABLE_IN_WORKING else (confirmed_working + unstable)

    (OUT / "working.m3u").write_text(make_m3u(working_playlist, default_header), encoding="utf-8")
    (OUT / "unstable.m3u").write_text(make_m3u(unstable, default_header), encoding="utf-8")
    (OUT / "offline.m3u").write_text(make_m3u(offline, default_header), encoding="utf-8")

    summary = {
        "sources_with_errors": len(source_errors),
        "channels_checked": len(results),
        "working": len(confirmed_working),
        "working_playlist_total": len(working_playlist),
        "unstable": len(unstable),
        "offline": len(offline),
        "bdix_working": sum(1 for x in confirmed_working if x.get("is_bdix")),
        "bdix_total": sum(1 for x in results if x.get("is_bdix")),
    }

    status_text = (
        "IreenTV Stream Verification Status\n"
        f"Confirmed working channels: {summary['working']} (BDIX: {summary['bdix_working']}/{summary['bdix_total']})\n"
        f"Total entries in working.m3u: {summary['working_playlist_total']}\n"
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
    }
    (OUT / "verification_report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(status_text)
    print(json.dumps(report["summary"], ensure_ascii=False))


if __name__ == "__main__":
    main()
