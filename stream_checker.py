#!/usr/bin/env python3
"""
IreenTV Smart IPTV Stream Verifier (Updated for BDIX, Proxy, HLS & VIP M3U)
"""
import concurrent.futures
import ipaddress
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from collections import Counter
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
SEGMENTS_TO_TEST = int(os.getenv("SEGMENTS_TO_TEST", "3"))

VERIFY_TLS = os.getenv("VERIFY_TLS", "true").lower() == "true"
TLS_FALLBACK = os.getenv("TLS_FALLBACK", "true").lower() == "true"
INCLUDE_UNSTABLE_IN_WORKING = os.getenv("INCLUDE_UNSTABLE_IN_WORKING", "false").lower() == "true"

PLAYLIST_URL = os.getenv("PLAYLIST_URL", "").strip()
PLAYLIST_FILE = os.getenv("PLAYLIST_FILE", "").strip()

BDIX_PROXY = os.getenv("BDIX_PROXY", "").strip()
INTL_PROXY = os.getenv("INTL_PROXY", "").strip()
GLOBAL_PROXY = os.getenv("PROXY_URL", "").strip()
BYPASS_ENV_PROXY_FOR_BDIX = os.getenv("BYPASS_ENV_PROXY_FOR_BDIX", "true").lower() == "true"

USE_FFPROBE = os.getenv("USE_FFPROBE", "auto").lower()
USE_CURL_FALLBACK = os.getenv("USE_CURL_FALLBACK", "true").lower() == "true"
FFPROBE_BIN = shutil.which("ffprobe")
CURL_BIN = shutil.which("curl")

DEFAULT_UA = os.getenv(
    "USER_AGENT",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
)
FALLBACK_UAS = [
    DEFAULT_UA,
    "VLC/3.0.20 LibVLC/3.0.20",
    "okhttp/4.12.0",
    "Dalvik/2.1.0 (Linux; U; Android 13; SM-G991B Build/TP1A.220624.014)",
    "Lavf/60.16.100",
]

STREAM_SCHEMES = ("http", "https", "rtmp", "rtmps", "rtsp", "udp", "rtp", "mms")
_thread_local = threading.local()


def utc_now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def valid_http_url(url):
    try:
        p = urlparse(url.strip())
        return p.scheme in ("http", "https") and bool(p.netloc)
    except Exception:
        return False


def valid_stream_url(url):
    try:
        p = urlparse(url.strip())
        return p.scheme.lower() in STREAM_SCHEMES and bool(p.netloc)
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


def strip_referer_headers(headers):
    return {k: v for k, v in (headers or {}).items() if k.lower() not in ("referer", "origin")}


def is_bdix_target(url, region="", source_name=""):
    reg = (region or "").lower()
    src = (source_name or "").lower()
    if any(k in reg for k in ("bdix", "bangladesh", "bd")) or "bdix" in src:
        return True
    host = (urlparse(url).hostname or "").lower()
    if "bdix" in host or host.endswith(".bd"):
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
    parts = raw_line.strip().split("|", 1)
    url = parts[0].strip()
    headers = merge_headers({"Accept": "*/*"}, extra_headers)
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

    extm3u_line = "#EXTM3U\n"
    for p in preamble:
        if p.strip().startswith("#EXTM3U"):
            extm3u_line = p if p.endswith("\n") else (p + "\n")
            break

    for block in blocks:
        block_text = "".join(block)
        block_lines = [x.strip() for x in block_text.splitlines() if x.strip()]
        extinf = next((x for x in block_lines if x.startswith("#EXTINF")), "")
        name = extinf.split(",", 1)[-1].strip() if "," in extinf else "Unknown channel"
        tvg = re.search(r'tvg-id="([^"]*)"', extinf)
        logo = re.search(r'tvg-logo="([^"]*)"', extinf)
        group = re.search(r'group-title="([^"]*)"', extinf)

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
            elif bl.startswith("#EXTHTTP:"):
                raw_json = bl.split(":", 1)[1].strip()
                try:
                    parsed_hdrs = json.loads(raw_json)
                    if isinstance(parsed_hdrs, dict):
                        for hk, hv in parsed_hdrs.items():
                            block_headers[str(hk)] = str(hv)
                except Exception:
                    pass

        raw_url_line = next(
            (x for x in block_lines if not x.startswith("#") and valid_stream_url(x.split("|", 1)[0])),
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
        })

    # Bare URL list fallback (without #EXTINF)
    if not entries:
        for raw in lines:
            line = raw.strip()
            if line and not line.startswith("#") and valid_stream_url(line.split("|", 1)[0]):
                url, headers, has_custom_ua = parse_stream_options(line, source_headers)
                entries.append({
                    "name": urlparse(url).path.rsplit("/", 1)[-1] or urlparse(url).netloc,
                    "tvg_id": "",
                    "logo": "",
                    "group": "",
                    "source": source_name,
                    "region": region,
                    "url": url,
                    "headers": headers,
                    "has_custom_ua": has_custom_ua,
                    "proxy": source_proxy,
                    "raw_block": f"#EXTINF:-1,{url}\n{line}\n",
                })

    return entries, extm3u_line


def open_stream(url, headers=None, proxies=None, trust_env=True, allow_ua_fallback=True):
    last_exc = None
    ua_candidates = FALLBACK_UAS if allow_ua_fallback else [None]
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
                if r.status_code in (400, 401, 403, 406) and allow_ua_fallback and ua_idx < len(ua_candidates) - 1:
                    r.close()
                    break
                r.raise_for_status()
                return r
            except requests.exceptions.SSLError as e:
                last_exc = e
                if verify_ssl and TLS_FALLBACK:
                    verify_ssl = False
                    continue
                if attempt < RETRIES:
                    time.sleep(0.8 * (attempt + 1))
            except requests.exceptions.HTTPError as e:
                last_exc = e
                code = e.response.status_code if e.response is not None else None
                if code in (404, 410):
                    raise
                if code in (400, 401, 403, 406) and not allow_ua_fallback:
                    raise
                if attempt < RETRIES:
                    time.sleep(0.8 * (attempt + 1))
            except Exception as e:
                last_exc = e
                if attempt < RETRIES:
                    time.sleep(0.8 * (attempt + 1))
        else:
            break

    raise last_exc if last_exc else RuntimeError("Request failed")


def curl_fetch(url, headers=None, proxies=None, max_bytes=4 * 1024 * 1024):
    if not CURL_BIN:
        return None, None, b""
    cmd = [
        CURL_BIN, "-sSL",
        "--connect-timeout", str(int(CONNECT_TIMEOUT)),
        "--max-time", str(int(READ_TIMEOUT)),
        "-w", "\n__CURL_META__%{http_code}|%{url_effective}|%{content_type}",
    ]
    if not VERIFY_TLS or TLS_FALLBACK:
        cmd.append("-k")
    if proxies and proxies.get("http"):
        cmd.extend(["-x", proxies["http"]])
    for k, v in (headers or {}).items():
        cmd.extend(["-H", f"{k}: {v}"])
    cmd.append(url)
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=READ_TIMEOUT + 4)
        raw = proc.stdout[:max_bytes]
        marker = b"\n__CURL_META__"
        if marker in raw:
            body_bytes, meta_bytes = raw.rsplit(marker, 1)
            meta = meta_bytes.decode("utf-8", errors="ignore").split("|")
            code = int(meta[0]) if meta and meta[0].isdigit() else 0
            eff_url = meta[1] if len(meta) > 1 and meta[1] else url
            ctype = meta[2] if len(meta) > 2 else ""
            if 200 <= code < 400:
                return eff_url, ctype, body_bytes
    except Exception:
        pass
    return None, None, b""


def read_head_and_detect(response, max_head=6144, max_text=8 * 1024 * 1024):
    """Single-pass stream reader: never triggers StreamConsumedError on small HLS playlists."""
    chunks = []
    total = 0
    is_hls = None
    ctype = (response.headers.get("Content-Type") or "").lower()
    is_hls_mime = any(m in ctype for m in ("mpegurl", "x-mpegurl", "vnd.apple.mpegurl"))

    for chunk in response.iter_content(chunk_size=2048):
        if not chunk:
            continue
        chunks.append(chunk)
        total += len(chunk)

        if is_hls is None and total >= 512:
            head_preview = b"".join(chunks).decode("utf-8-sig", errors="ignore").lstrip()
            is_hls = ("#EXTM3U" in head_preview[:512]) or (is_hls_mime and not head_preview.startswith("<"))
            if not is_hls and total >= max_head:
                break
        elif is_hls is False and total >= max_head:
            break
        elif is_hls is True and total > max_text:
            raise ValueError("Playlist exceeds 8 MB limit")

    data = b"".join(chunks)
    if not data:
        return "EMPTY", b"", ""

    head = data[:max_head]
    head_text = head.decode("utf-8-sig", errors="ignore").lstrip()
    if is_hls is None:
        is_hls = ("#EXTM3U" in head_text[:512]) or (is_hls_mime and not head_text.startswith("<"))

    if is_hls:
        return "HLS", head, data.decode("utf-8-sig", errors="replace")
    return "OTHER", head, head_text


def check_mpeg_ts(data):
    n = len(data)
    if n < 188:
        return False, ""
    for stride, label in ((188, "MPEG-TS"), (192, "M2TS")):
        limit = max(0, n - stride * 2)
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
    if data.startswith(b"ICY 200") or data.startswith(b"ID3") or (
        len(data) >= 2 and data[0] == 0xFF and (data[1] & 0xF0) == 0xF0
    ):
        return "AUDIO_STREAM", "AAC/MP3/ICY audio stream signature detected"
    if any(x in ctype for x in ("video/", "audio/")) and not any(t in ctype for t in ("text/", "html", "json")):
        if len(data) >= 256:
            return "MEDIA_STREAM", f"Media Content-Type ({ctype}) with binary payload"
    return None, ""


def run_ffprobe(url, headers=None, proxies=None):
    if not FFPROBE_BIN:
        return False, "ffprobe not installed"

    cmd = [
        FFPROBE_BIN,
        "-v", "error",
        "-rw_timeout", str(int(READ_TIMEOUT * 1_000_000)),
        "-analyzeduration", "4000000",
        "-probesize", "1500000",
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
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=READ_TIMEOUT + 6)
        if proc.returncode == 0 and proc.stdout:
            info = json.loads(proc.stdout)
            streams = info.get("streams", [])
            codecs = [f"{s.get('codec_type')}:{s.get('codec_name')}" for s in streams]
            if codecs:
                return True, f"ffprobe decoded: {', '.join(codecs[:4])}"
        return False, (proc.stderr or "ffprobe found no valid streams")[:200]
    except Exception as e:
        return False, str(e)[:200]


def validate_segment_bytes(data, ctype="", encrypted=False):
    if not data:
        return False, "Empty segment"
    preview = data[:256].decode("utf-8", errors="ignore").lstrip().lower()
    if preview.startswith(("<!doctype", "<html", "<xml", '{"error', '{"message')):
        return False, "Segment returned HTML/error instead of media"
    if preview.startswith("#extm3u"):
        return False, "Segment URL returned another M3U playlist"
    if not encrypted:
        ts_ok, _ = check_mpeg_ts(data)
        fmt, _ = check_media_magic(data, ctype)
        if ts_ok or fmt:
            return True, "Valid media segment"
    if len(data) >= 188:
        return True, "Binary segment data received"
    return False, f"Unexpected tiny segment ({len(data)} bytes)"


def verify_hls_segment(seg_url, headers, proxies, trust_env, allow_ua_fallback, encrypted=False):
    header_attempts = [headers]
    stripped = strip_referer_headers(headers)
    if len(stripped) < len(headers or {}):
        header_attempts.append(stripped)

    last_err = None
    for hdr_try in header_attempts:
        try:
            with open_stream(
                seg_url, headers=hdr_try, proxies=proxies, trust_env=trust_env, allow_ua_fallback=allow_ua_fallback
            ) as r:
                chunks = []
                total = 0
                for chunk in r.iter_content(chunk_size=4096):
                    if chunk:
                        chunks.append(chunk)
                        total += len(chunk)
                        if total >= 4096:
                            break
                return validate_segment_bytes(b"".join(chunks), r.headers.get("Content-Type", ""), encrypted=encrypted)
        except requests.exceptions.HTTPError as e:
            last_err = e
            code = e.response.status_code if e.response is not None else None
            if code in (403, 406):
                if USE_CURL_FALLBACK and CURL_BIN:
                    _, ctype, cdata = curl_fetch(seg_url, headers=hdr_try, proxies=proxies, max_bytes=8192)
                    if cdata:
                        return validate_segment_bytes(cdata, ctype, encrypted=encrypted)
                continue
            raise
    if last_err:
        raise last_err
    return False, "Segment failed"


def parse_hls_playlist(body, base_url):
    lines = [x.strip() for x in body.splitlines() if x.strip()]
    stream_variants, media_variants, segments, init_maps = [], [], [], []
    is_live = "#EXT-X-ENDLIST" not in body
    encrypted = "#EXT-X-KEY:" in body and "METHOD=NONE" not in body
    is_m3u_wrapper = ("#EXTINF:" in body) and ("#EXT-X-TARGETDURATION" not in body) and ("#EXT-X-STREAM-INF" not in body)

    for i, line in enumerate(lines):
        if line.startswith("#EXT-X-MAP:") and 'URI="' in line:
            m = re.search(r'URI="([^"]+)"', line)
            if m:
                init_maps.append(urljoin(base_url, m.group(1)))
        elif line.startswith("#EXT-X-STREAM-INF") and i + 1 < len(lines):
            cand = lines[i + 1]
            if cand and not cand.startswith("#"):
                stream_variants.append(urljoin(base_url, cand))
        elif line.startswith("#EXT-X-MEDIA:") and 'URI="' in line:
            m = re.search(r'URI="([^"]+)"', line)
            if m:
                media_variants.append(urljoin(base_url, m.group(1)))
        elif not line.startswith("#"):
            segments.append(urljoin(base_url, line))

    variants = stream_variants + media_variants
    return variants, segments, init_maps, is_live, encrypted, is_m3u_wrapper


def pick_sample_segments(segments, count=3):
    if len(segments) <= count:
        return list(segments)
    picks = [segments[-1], segments[0], segments[len(segments) // 2]]
    seen = []
    for s in picks:
        if s not in seen:
            seen.append(s)
    return seen[:count]


def fetch_hls_text(url, headers, proxies, trust_env, allow_ua_fallback):
    try:
        with open_stream(
            url, headers=headers, proxies=proxies, trust_env=trust_env, allow_ua_fallback=allow_ua_fallback
        ) as r:
            kind, _, body = read_head_and_detect(r)
            return kind, r.url, body
    except requests.exceptions.HTTPError as e:
        code = e.response.status_code if e.response is not None else None
        if code in (401, 403, 406) and USE_CURL_FALLBACK and CURL_BIN:
            eff_url, _, cbytes = curl_fetch(url, headers=headers, proxies=proxies)
            if cbytes:
                txt = cbytes.decode("utf-8-sig", errors="replace")
                if "#EXTM3U" in txt[:512]:
                    return "HLS", eff_url, txt
        raise


def verify_hls(body, final_url, headers, proxies, trust_env, allow_ua_fallback, result, depth=0):
    variants, segments, init_maps, is_live, encrypted, is_m3u_wrapper = parse_hls_playlist(body, final_url)

    # M3U wrapper/redirect (#EXTM3U + #EXTINF pointing to actual stream URL)
    if is_m3u_wrapper and segments and depth < 2:
        inner_url = segments[0]
        inner_item = {
            "name": result["name"],
            "source": result["source"],
            "region": result["region"],
            "url": inner_url,
            "headers": headers,
            "has_custom_ua": not allow_ua_fallback,
            "proxy": None,
        }
        inner_res = check_url(inner_item, _depth=depth + 1)
        result.update({k: v for k, v in inner_res.items() if k not in ("raw_block", "name", "source", "region", "url")})
        return

    # Master playlist -> inspect up to 3 variants
    if variants and not segments:
        variant_errors = []
        for vurl in variants[:3]:
            try:
                kind, v_final, vbody = fetch_hls_text(vurl, headers, proxies, trust_env, allow_ua_fallback)
                if kind == "HLS":
                    v_vars, v_segs, v_maps, v_live, v_enc, _ = parse_hls_playlist(vbody, v_final)
                    if v_segs:
                        segments = v_segs
                        init_maps = v_maps
                        is_live = v_live
                        encrypted = encrypted or v_enc
                        final_url = v_final
                        break
                    if v_vars and depth < 2:
                        verify_hls(vbody, v_final, headers, proxies, trust_env, allow_ua_fallback, result, depth + 1)
                        return
                    variant_errors.append("Variant playlist empty")
                else:
                    variant_errors.append("Variant was not M3U8")
            except Exception as e:
                variant_errors.append(str(e)[:120])

        if not segments:
            if USE_FFPROBE in ("auto", "always") and FFPROBE_BIN:
                ok_ff, msg_ff = run_ffprobe(final_url, headers=headers, proxies=proxies)
                if ok_ff:
                    result["status"] = "WORKING"
                    result["decode"] = "verified"
                    result["detail"] = msg_ff
                    return
            result["status"] = "UNSTABLE"
            result["detail"] = "Master playlist OK, variant check failed: " + "; ".join(variant_errors[:2])
            return

    all_targets = segments if segments else init_maps
    if not all_targets:
        result["status"] = "UNSTABLE"
        result["detail"] = "M3U8 playlist received, but no segments or variants were listed"
        return

    sample = pick_sample_segments(all_targets, SEGMENTS_TO_TEST)
    good = 0
    errors = []
    for seg in sample:
        try:
            ok, msg = verify_hls_segment(seg, headers, proxies, trust_env, allow_ua_fallback, encrypted=encrypted)
            if ok:
                good += 1
                if is_live and good >= 1:
                    break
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
        result["status"] = "WORKING"
        result["detail"] = f"HLS verified ({good}/{len(sample)} sampled segment(s) valid)"
    else:
        if USE_FFPROBE in ("auto", "always") and FFPROBE_BIN:
            ok_ff, msg_ff = run_ffprobe(final_url, headers=headers, proxies=proxies)
            if ok_ff:
                result["status"] = "WORKING"
                result["decode"] = "verified"
                result["detail"] = msg_ff
                return
        result["status"] = "UNSTABLE"
        result["detail"] = "HLS playlist valid, but segments failed: " + "; ".join(errors[:2])


def check_url(item, _depth=0):
    url = item["url"]
    headers = item.get("headers", {})
    allow_ua_fallback = not item.get("has_custom_ua", False)
    proxies, trust_env = resolve_proxy(item)

    safe_item = {
        k: v for k, v in item.items()
        if k not in ("headers", "has_custom_ua", "proxy")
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

    scheme = urlparse(url).scheme.lower()
    if scheme not in ("http", "https"):
        result["detected_type"] = scheme.upper()
        if FFPROBE_BIN:
            ok_ff, msg_ff = run_ffprobe(url, headers=headers, proxies=proxies)
            result["decode"] = "verified" if ok_ff else "failed"
            result["status"] = "WORKING" if ok_ff else "OFFLINE"
            result["detail"] = msg_ff
        else:
            result["status"] = "UNSTABLE"
            result["detail"] = f"{scheme.upper()} stream requires ffprobe installed to verify"
        return result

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
            verify_hls(text_data, result["final_url"], headers, proxies, trust_env, allow_ua_fallback, result, _depth)
            return result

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

        ctype = result["content_type"].lower()
        stripped_low = text_data[:500].lower()
        if ("json" in ctype or stripped_low.startswith("{")) and _depth < 2:
            try:
                jdata = json.loads(text_data)
                if isinstance(jdata, dict):
                    for key in ("url", "stream", "stream_url", "hls", "m3u8", "play_url", "src"):
                        cand = jdata.get(key)
                        if isinstance(cand, str) and valid_http_url(cand):
                            inner_item = {**item, "url": cand}
                            inner_res = check_url(inner_item, _depth=_depth + 1)
                            result.update({k: v for k, v in inner_res.items() if k not in ("raw_block", "name", "source", "region", "url")})
                            return result
            except Exception:
                pass
            result["detected_type"] = "JSON_RESPONSE"
            result["status"] = "UNSTABLE"
            result["detail"] = f"JSON returned instead of media stream: {text_data[:120]}"
            return result

        if "text/html" in ctype or stripped_low.startswith(("<!doctype", "<html")):
            if USE_FFPROBE in ("auto", "always") and FFPROBE_BIN:
                ok_ff, msg_ff = run_ffprobe(result["final_url"], headers=headers, proxies=proxies)
                if ok_ff:
                    result["detected_type"] = "FFPROBE_STREAM"
                    result["decode"] = "verified"
                    result["status"] = "WORKING"
                    result["detail"] = msg_ff
                    return result
            result["detected_type"] = "WEB_PAGE"
            result["status"] = "UNSTABLE"
            result["detail"] = "HTML page returned (Cloudflare challenge, player page, or token expired)"
            return result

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
        result["detail"] = f"Responded ({len(head)} bytes, {ctype or 'no content-type'}), format unrecognized"

    except requests.exceptions.HTTPError as e:
        code = e.response.status_code if e.response is not None else None
        result["http_status"] = code

        if code in (401, 403, 406):
            if USE_CURL_FALLBACK and CURL_BIN and _depth < 2:
                eff_url, c_ctype, cbytes = curl_fetch(url, headers=headers, proxies=proxies)
                if cbytes:
                    c_txt = cbytes.decode("utf-8-sig", errors="replace")
                    if "#EXTM3U" in c_txt[:512]:
                        result["detected_type"] = "HLS"
                        result["http_status"] = 200
                        result["final_url"] = eff_url
                        result["content_type"] = c_ctype
                        verify_hls(c_txt, eff_url, headers, proxies, trust_env, allow_ua_fallback, result, _depth)
                        return result
                    ts_ok, ts_detail = check_mpeg_ts(cbytes[:6144])
                    if ts_ok:
                        result["detected_type"] = "TS"
                        result["http_status"] = 200
                        result["status"] = "WORKING"
                        result["detail"] = f"{ts_detail} (via curl)"
                        return result
            if USE_FFPROBE in ("auto", "always") and FFPROBE_BIN:
                ok_ff, msg_ff = run_ffprobe(url, headers=headers, proxies=proxies)
                if ok_ff:
                    result["detected_type"] = "FFPROBE_STREAM"
                    result["decode"] = "verified"
                    result["status"] = "WORKING"
                    result["detail"] = msg_ff
                    return result
            result["status"] = "UNSTABLE"
            result["detail"] = f"HTTP {code}: auth/token/geo-block/Cloudflare policy"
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
        result["detail"] = f"{type(e).__name__}: {str(e)[:260]}"

    return result


def make_m3u(rows, extm3u_line="#EXTM3U\n", status_comments=None):
    header = extm3u_line or "#EXTM3U\n"
    if not header.endswith(("\n", "\r")):
        header += "\n"
    pieces = [header]
    for comment in (status_comments or []):
        line = comment if comment.startswith("#") else f"# {comment}"
        if not line.endswith("\n"):
            line += "\n"
        pieces.append(line)
    for item in rows:
        block = item.get("raw_block", "")
        if block:
            pieces.append(block)
            if not block.endswith(("\n", "\r")):
                pieces.append("\n")
    return "".join(pieces)


def load_sources():
    cli_path = sys.argv[1] if len(sys.argv) > 1 else ""
    local_file = cli_path or PLAYLIST_FILE

    if local_file:
        p = Path(local_file).expanduser()
        if not p.exists():
            raise SystemExit(f"Local playlist file not found: {p}")
        content = p.read_text(encoding="utf-8-sig", errors="replace")
        found, header = parse_m3u(content, p.name, "Local")
        return found, ([] if found else [{"source": str(p), "error": "No valid entries found"}]), header

    if PLAYLIST_URL:
        sources = [{"name": "Direct Playlist", "region": "International", "url": PLAYLIST_URL}]
    else:
        if not SOURCES_FILE.exists():
            raise SystemExit("sources.json is missing (or pass a local .m3u file path / PLAYLIST_URL)")
        data = json.loads(SOURCES_FILE.read_text(encoding="utf-8"))
        sources = data.get("sources", [])

    entries, errors = [], []
    extm3u_header = "#EXTM3U\n"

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
            if header and extm3u_header == "#EXTM3U\n":
                extm3u_header = header
            if not found:
                errors.append({"source": name, "error": "No valid channel entries found"})
            entries.extend(found)
        except Exception as e:
            errors.append({"source": name, "error": str(e)[:400]})
    return entries, errors, extm3u_header


def main():
    started = utc_now()
    entries, source_errors, extm3u_header = load_sources()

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
    type_counts = dict(Counter(x.get("detected_type", "UNKNOWN") for x in confirmed_working))

    summary = {
        "sources_with_errors": len(source_errors),
        "channels_checked": len(results),
        "working": len(confirmed_working),
        "working_playlist_total": len(working_playlist),
        "unstable": len(unstable),
        "offline": len(offline),
        "bdix_working": sum(1 for x in confirmed_working if x.get("is_bdix")),
        "bdix_total": sum(1 for x in results if x.get("is_bdix")),
        "working_by_type": type_counts,
    }

    now_utc = utc_now()
    playlist_status_comments = [
        f"# Status: {summary['working']} working channel(s) out of {summary['channels_checked']} checked",
        f"# Breakdown: BDIX Working={summary['bdix_working']}/{summary['bdix_total']} | Unstable={summary['unstable']} | Offline={summary['offline']}",
        f"# Working Types: {json.dumps(type_counts)}",
        f"# Updated (UTC): {now_utc}",
    ]

    (OUT / "working.m3u").write_text(
        make_m3u(working_playlist, extm3u_header, status_comments=playlist_status_comments),
        encoding="utf-8",
    )
    (OUT / "unstable.m3u").write_text(
        make_m3u(unstable, extm3u_header, status_comments=[f"# Unstable channels: {summary['unstable']} | Updated: {now_utc}"]),
        encoding="utf-8",
    )
    (OUT / "offline.m3u").write_text(
        make_m3u(offline, extm3u_header, status_comments=[f"# Offline channels: {summary['offline']} | Updated: {now_utc}"]),
        encoding="utf-8",
    )

    top_failures = dict(Counter(x.get("detail", "unknown")[:80] for x in (unstable + offline)).most_common(10))

    status_text = (
        "IreenTV Stream Verification Status\n"
        f"Confirmed working channels: {summary['working']} (BDIX: {summary['bdix_working']}/{summary['bdix_total']})\n"
        f"Working by stream type: {json.dumps(type_counts)}\n"
        f"Total entries in working.m3u: {summary['working_playlist_total']}\n"
        f"Unstable channels: {summary['unstable']}\n"
        f"Offline channels removed: {summary['offline']}\n"
        f"Total checked: {summary['channels_checked']}\n"
        f"Sources with errors: {summary['sources_with_errors']}\n"
        f"Updated at (UTC): {now_utc}\n"
    )
    (OUT / "status.txt").write_text(status_text, encoding="utf-8")

    report = {
        "project": "IreenTV Smart IPTV Stream Verifier",
        "started_at": started,
        "completed_at": now_utc,
        "summary": summary,
        "top_failure_reasons": top_failures,
        "source_errors": source_errors,
        "results": results,
    }
    (OUT / "verification_report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(status_text)
    print("Top failure reasons:", json.dumps(top_failures, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
