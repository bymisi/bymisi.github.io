#!/usr/bin/env python3
"""
media_places_gallery.py

Scans a folder (recursively) for PHOTOS and VIDEOS, reads the GPS location
stored inside each file, finds the nearest city offline and builds ONE HTML
page grouped by country and city. Photos and videos share the same city group;
a filter lets you show all / photos only / videos only.

The output HTML (and the media_thumbs folder) is created in the same folder
where this script is located, unless -o is given.

Usage:
    python media_places_gallery.py /storage/emulated/0/DCIM/Camera
    python media_places_gallery.py /storage/emulated/0/DCIM -o media_places.html
    python media_places_gallery.py /storage/emulated/0/DCIM --no-thumbs

Requirements:
    - reverse_geocoder  (offline city lookup)
    - Pillow            (optional, photo thumbnails): pkg install python-pillow
    - ffmpeg            (optional, video thumbnails): pkg install ffmpeg

Optional --guess-location: files WITHOUT GPS (e.g. photos taken in an underground
garage) get an ESTIMATED city from the nearest-in-time file that has GPS, as long as
it is within --max-gap-minutes (default 180). They are shown in that city with an
"estimated" badge; everything else stays in the "No GPS data" group.

Incremental: results are cached in media_places_cache.json next to the HTML. On the
next run only NEW or CHANGED files are read; unchanged files are skipped instantly.
Use --rebuild to ignore the cache and scan everything again.

Photo EXIF and video GPS are parsed here in pure Python, so no exiftool/ffprobe
is needed. Thumbnails are cached in a folder next to the HTML, so later runs
are fast.
"""

import argparse
import bisect
import hashlib
import glob
import json
import os
import shutil
import struct
import subprocess
import sys
import urllib.parse
from collections import defaultdict
from datetime import datetime

PHOTO_EXTENSIONS = {".jpg", ".jpeg"}
VIDEO_EXTENSIONS = {".mp4", ".mov", ".m4v", ".3gp", ".3g2"}
MANUAL_NAME = "media_places_manual.json"
MAX_IMAGE_PIXELS = 200_000_000  # decompression-bomb limit for photo thumbnails (200 MP)
SKIP_DIRS = {"media_thumbs", "Android", "LOST.DIR", "System Volume Information"}

import re

# ISO 6709 location string, e.g. "+47.4979+019.0402/" or "+47.4979+019.0402+120.5/"
ISO6709_RE = re.compile(rb"([+-]\d{1,3}(?:\.\d+)?)([+-]\d{1,3}(?:\.\d+)?)")


# --------------------------------------------------------------------------
# Video GPS (MP4 / MOV / 3GP metadata)
# --------------------------------------------------------------------------

def find_moov_bytes(path, max_size=64 * 1024 * 1024):
    """Walk the top-level MP4 boxes and return the raw bytes of the 'moov' box."""
    try:
        file_size = os.path.getsize(path)
        with open(path, "rb") as f:
            pos = 0
            while pos + 8 <= file_size:
                f.seek(pos)
                header = f.read(8)
                if len(header) < 8:
                    return None
                size, box_type = struct.unpack(">I4s", header)
                header_len = 8
                if size == 1:  # 64-bit size follows
                    size = struct.unpack(">Q", f.read(8))[0]
                    header_len = 16
                elif size == 0:  # box extends to end of file
                    size = file_size - pos
                if size < header_len:
                    return None
                if box_type == b"moov":
                    payload = size - header_len
                    if payload > max_size:
                        return None
                    return f.read(payload)
                pos += size
    except (OSError, struct.error):
        return None
    return None


def parse_video_gps(moov):
    """Return (lat, lon) from the moov box bytes, or None if there is no GPS."""
    if not moov:
        return None
    # Android and most cameras: the '(c)xyz' atom. Apple: ISO6709 in the metadata keys.
    for marker in (b"\xa9xyz", b"com.apple.quicktime.location.ISO6709"):
        start = 0
        while True:
            idx = moov.find(marker, start)
            if idx < 0:
                break
            chunk = moov[idx + len(marker): idx + len(marker) + 200]
            match = ISO6709_RE.search(chunk)
            if match:
                lat = float(match.group(1))
                lon = float(match.group(2))
                # Many phones write 0,0 when there was no fix: ignore that.
                if (lat, lon) != (0.0, 0.0) and abs(lat) <= 90 and abs(lon) <= 180:
                    return lat, lon
            start = idx + 1
    return None


def get_video_gps(path):
    return parse_video_gps(find_moov_bytes(path))


# --------------------------------------------------------------------------
# Photo GPS (JPEG EXIF, pure Python)
# --------------------------------------------------------------------------

TYPE_SIZES = {1: 1, 2: 1, 3: 2, 4: 4, 5: 8, 7: 1, 9: 4, 10: 8}


def read_ifd(tiff, endian, offset):
    """Return {tag: (type, count, position_of_value_field)} for one IFD."""
    entries = {}
    if offset + 2 > len(tiff):
        return entries
    count = struct.unpack(endian + "H", tiff[offset:offset + 2])[0]
    for i in range(count):
        pos = offset + 2 + i * 12
        if pos + 12 > len(tiff):
            break
        tag, typ, num = struct.unpack(endian + "HHI", tiff[pos:pos + 8])
        entries[tag] = (typ, num, pos + 8)
    return entries


def entry_data(tiff, endian, entry):
    typ, num, value_pos = entry
    size = TYPE_SIZES.get(typ, 1) * num
    if size <= 4:
        start = value_pos
    else:
        start = struct.unpack(endian + "I", tiff[value_pos:value_pos + 4])[0]
    return tiff[start:start + size]


def dms_to_degrees(endian, data):
    vals = struct.unpack(endian + "6I", data[:24])
    parts = []
    for i in (0, 2, 4):
        parts.append(vals[i] / vals[i + 1] if vals[i + 1] else 0.0)
    return parts[0] + parts[1] / 60.0 + parts[2] / 3600.0


def parse_tiff_gps(tiff):
    if tiff[:2] == b"II":
        endian = "<"
    elif tiff[:2] == b"MM":
        endian = ">"
    else:
        return None
    if struct.unpack(endian + "H", tiff[2:4])[0] != 42:
        return None
    ifd0_offset = struct.unpack(endian + "I", tiff[4:8])[0]
    ifd0 = read_ifd(tiff, endian, ifd0_offset)
    if 0x8825 not in ifd0:
        return None
    gps_offset = struct.unpack(endian + "I", entry_data(tiff, endian, ifd0[0x8825])[:4])[0]
    gps = read_ifd(tiff, endian, gps_offset)
    if not all(tag in gps for tag in (1, 2, 3, 4)):
        return None
    lat = dms_to_degrees(endian, entry_data(tiff, endian, gps[2]))
    lon = dms_to_degrees(endian, entry_data(tiff, endian, gps[4]))
    if entry_data(tiff, endian, gps[1])[:1] == b"S":
        lat = -lat
    if entry_data(tiff, endian, gps[3])[:1] == b"W":
        lon = -lon
    if (lat, lon) == (0.0, 0.0) or abs(lat) > 90 or abs(lon) > 180:
        return None
    return lat, lon


def get_photo_gps(path):
    """Read GPS from the EXIF block of a JPEG. Returns (lat, lon) or None."""
    try:
        with open(path, "rb") as f:
            if f.read(2) != b"\xff\xd8":
                return None
            while True:
                marker = f.read(2)
                if len(marker) < 2 or marker[0] != 0xFF:
                    return None
                if marker[1] in (0xDA, 0xD9):  # start of scan / end of image
                    return None
                size_bytes = f.read(2)
                if len(size_bytes) < 2:
                    return None
                size = struct.unpack(">H", size_bytes)[0]
                if marker[1] == 0xE1:
                    data = f.read(size - 2)
                    if data[:6] == b"Exif\x00\x00":
                        return parse_tiff_gps(data[6:])
                else:
                    f.seek(size - 2, 1)
    except (OSError, struct.error, IndexError, ZeroDivisionError):
        return None


# --------------------------------------------------------------------------
# Thumbnails
# --------------------------------------------------------------------------

def ffmpeg_works():
    """True only if ffmpeg exists AND actually starts (broken Termux installs fail here)."""
    if shutil.which("ffmpeg") is None:
        return False
    try:
        subprocess.run(["ffmpeg", "-version"], check=True, timeout=20,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return True
    except (subprocess.SubprocessError, OSError):
        return False


def make_video_thumbnail(video_path, thumb_path):
    """Grab one frame near the start of the video with ffmpeg."""
    if os.path.exists(thumb_path):
        return True
    for seek in ("1", "0"):  # very short videos: retry from the first frame
        cmd = ["ffmpeg", "-y", "-loglevel", "error", "-ss", seek, "-i", video_path,
               "-frames:v", "1", "-vf", "scale=320:-2", thumb_path]
        try:
            subprocess.run(cmd, check=True, timeout=60, stderr=subprocess.DEVNULL)
            if os.path.exists(thumb_path):
                return True
        except (subprocess.SubprocessError, OSError):
            pass
    return False


def make_photo_thumbnail(photo_path, thumb_path):
    """Create a small JPEG thumbnail with Pillow."""
    if os.path.exists(thumb_path):
        return True
    try:
        from PIL import Image, ImageOps
    except ImportError:
        return False
    # Pillow's decompression-bomb protection warns above ~89 megapixels (and fails above
    # twice that). 108 MP phone cameras exceed it, so the limit is raised to 200 MP.
    # The protection stays active: anything above 200 MP still triggers the warning.
    Image.MAX_IMAGE_PIXELS = MAX_IMAGE_PIXELS
    try:
        with Image.open(photo_path) as img:
            img.draft("RGB", (640, 640))  # fast JPEG downscaling while decoding
            img = ImageOps.exif_transpose(img)
            img.thumbnail((320, 320))
            img.convert("RGB").save(thumb_path, "JPEG", quality=70)
        return True
    except Exception:
        return False


def pillow_available():
    try:
        import PIL  # noqa: F401
        return True
    except ImportError:
        return False


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------

def collect_media(folder):
    """Return a sorted list of (kind, path); kind is 'p' (photo) or 'v' (video)."""
    items = []
    for root, dirs, files in os.walk(folder):
        # Skip our own thumbnails, hidden folders and Android system folders
        # (important when scanning the root of a microSD card or USB stick).
        dirs[:] = [d for d in dirs
                   if not d.startswith(".") and d not in SKIP_DIRS]
        for name in files:
            ext = os.path.splitext(name)[1].lower()
            if ext in PHOTO_EXTENSIONS:
                items.append(("p", os.path.join(root, name)))
            elif ext in VIDEO_EXTENSIONS:
                items.append(("v", os.path.join(root, name)))
    items.sort(key=lambda it: it[1])
    return items


def file_id(entry):
    """Stable id of a file that survives moving folders: 'name|size_in_bytes'."""
    return f"{os.path.basename(entry['path'])}|{entry['sig'][1]}"


def load_manual(out_dir):
    """Read hand-made places from media_places_manual*.json next to the script.

    Format: {"IMG_1.jpg|123456": {"cc": "NL", "city": "Amsterdam"}, ...}
    All matching files are merged (newer file wins), so a browser download such as
    'media_places_manual (1).json' can simply be dropped next to the script.
    Returns ({file_id: (CC, City)}, [files read]).
    """
    files = sorted(glob.glob(os.path.join(out_dir, "media_places_manual*.json")),
                   key=os.path.getmtime)
    merged = {}
    for fp in files:
        try:
            with open(fp, "r", encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError):
            print(f"Warning: could not read {os.path.basename(fp)}, skipped.")
            continue
        if not isinstance(data, dict):
            continue
        for fid, val in data.items():
            if isinstance(val, dict):
                cc, city = val.get("cc"), val.get("city")
            elif isinstance(val, (list, tuple)) and len(val) == 2:
                cc, city = val
            else:
                continue
            cc, city = str(cc or "").strip().upper(), str(city or "").strip()
            if len(cc) == 2 and city:
                merged[fid] = (cc, city)
    return merged, files


def save_manual(out_dir, merged):
    """Write the merged places into media_places_manual.json (the one main file)."""
    data = {fid: {"cc": cc, "city": city} for fid, (cc, city) in sorted(merged.items())}
    path = os.path.join(out_dir, MANUAL_NAME)
    try:
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=1)
    except OSError as err:
        print(f"Warning: could not save {MANUAL_NAME}: {err}")


def load_cache(cache_path):
    """Load the scan cache {path: {sig, time, gps, key}}; empty dict if missing or broken."""
    try:
        with open(cache_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_cache(cache_path, entries):
    """Write the scan cache. Files that no longer exist are dropped automatically."""
    data = {}
    for e in entries:
        data[e["path"]] = {
            "sig": e["sig"],
            "time": e["time"],
            "gps": [e["lat"], e["lon"]] if "lat" in e else None,
            "key": list(e["key"]) if "key" in e else None,
        }
    tmp = cache_path + ".tmp"
    try:
        os.makedirs(os.path.dirname(cache_path), exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
        os.replace(tmp, cache_path)
    except OSError as err:
        print(f"Warning: could not save cache: {err}")


FILENAME_TIME_RE = re.compile(r"(20\d{2})(\d{2})(\d{2})[_-]?(\d{2})(\d{2})(\d{2})")


def get_media_time(path):
    """Capture time as a timestamp: from the file name (IMG_20261028_150407...) or the file's mtime."""
    match = FILENAME_TIME_RE.search(os.path.basename(path))
    if match:
        try:
            return datetime(*[int(g) for g in match.groups()]).timestamp()
        except ValueError:
            pass
    return os.path.getmtime(path)


def human_size(num_bytes):
    value = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024


def rel_url(path, out_dir):
    return urllib.parse.quote(os.path.relpath(path, out_dir).replace(os.sep, "/"))


# --------------------------------------------------------------------------
# HTML template (data is embedded as JSON, cards are rendered on demand)
# --------------------------------------------------------------------------

PAGE = """<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Photos and videos by country and city</title>
<style>
body{font-family:system-ui,sans-serif;margin:0;background:#12161c;color:#e8ecf1}
header{padding:12px 16px;background:#1b222c;position:sticky;top:0;z-index:5}
h1{margin:0 0 8px;font-size:20px;padding-right:44px}
.tiny{width:36px;height:36px;border:0;border-radius:50%;background:rgba(42,53,68,.92);
color:#e8ecf1;font-size:16px;line-height:1;padding:0}
#hideBtn{position:absolute;top:8px;right:12px}
#showBtn{display:none;position:fixed;top:6px;right:6px;z-index:6;opacity:.75;
box-shadow:0 1px 4px rgba(0,0,0,.5)}
body.nohead header{display:none}
body.nohead #showBtn{display:block}
input{width:100%;box-sizing:border-box;padding:10px;border-radius:8px;border:0;font-size:16px}
.filters{display:flex;gap:8px;margin-top:8px}
.filters button{flex:1;padding:8px;border:0;border-radius:8px;background:#2a3544;
color:#e8ecf1;font-size:14px}
.filters button.on{background:#3b82f6}
details{margin:10px 12px;background:#1b222c;border-radius:10px}
summary{padding:12px;cursor:pointer;font-weight:600}
summary small{color:#8fa0b3;font-weight:400}
details.country>summary{font-size:18px;padding:16px 12px}
details.country>.body{padding-bottom:4px}
details.country details{background:#232c38}
details.country .card{background:#2b3645}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(150px,1fr));gap:8px;padding:8px 12px 12px}
.card{display:flex;flex-direction:column;background:#232c38;border-radius:8px;
overflow:hidden;color:inherit;text-decoration:none}
.th{position:relative;width:100%;aspect-ratio:16/9;background:#000}
.th img,.th video{width:100%;height:100%;object-fit:cover;pointer-events:none}
.badge{position:absolute;right:6px;bottom:6px;background:rgba(0,0,0,.65);
border-radius:6px;padding:2px 6px;font-size:12px}
.badge.est{right:auto;left:6px;background:rgba(180,110,0,.85)}
.name{padding:6px 8px 0;font-size:12px;word-break:break-all}
.meta{padding:2px 8px 8px;font-size:11px;color:#8fa0b3}
#lb{display:none;position:fixed;inset:0;z-index:20;background:rgba(0,0,0,.92);
flex-direction:column;align-items:center;justify-content:center}
#lbBody{flex:1;width:100%;display:flex;flex-direction:column;align-items:center;
justify-content:center;min-height:0}
#lbBody video,#lbBody img{max-width:100%;max-height:100%;object-fit:contain}
#lbBody p{color:#f0b429;padding:12px;text-align:center}
#lbBar{display:flex;gap:10px;padding:10px;width:100%;box-sizing:border-box}
#lbBar button,#lbBar a{flex:1;padding:12px;border:0;border-radius:8px;background:#2a3544;
color:#e8ecf1;font-size:15px;text-align:center;text-decoration:none}
.filters .vb{flex:none;padding:8px 12px;white-space:nowrap}
#list.compact details{margin:6px 3px}
#list.compact details.country>summary{padding:12px 10px}
.compact .grid{grid-template-columns:repeat(auto-fill,minmax(78px,1fr));gap:6px;padding:8px 6px 10px}
#list.compact details.country .card{background:none;border-radius:0}
.compact .th{aspect-ratio:1/1;border-radius:12px;overflow:hidden}
.compact .name{padding:3px 1px 0;font-size:10px;line-height:1.2;display:-webkit-box;
-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden}
.compact .meta{display:none}
.compact .badge{font-size:9px;padding:1px 4px;right:4px;bottom:4px}
.compact .badge.est{left:4px}
#manualBar{display:none;margin-top:8px;font-size:13px;color:#8fa0b3;align-items:center;gap:8px}
#manualBar button{border:0;border-radius:8px;background:#2a3544;color:#e8ecf1;padding:6px 10px;font-size:13px}
#lbPlaceRow{width:100%;box-sizing:border-box;padding:8px 10px 0;color:#e8ecf1;font-size:13px}
#lbWhere{color:#8fa0b3;margin-bottom:6px}
.prow{display:flex;gap:8px}
.prow input{flex:1;width:auto;min-width:0}
.prow button{padding:10px 16px;border:0;border-radius:8px;background:#3b82f6;color:#fff;font-size:15px}
#lbPlaceRow label{display:block;margin-top:6px}
#lbDay{width:auto;padding:0;margin-right:6px}
#lbMsg{color:#f0b429;min-height:16px;margin-top:4px}
#ex{display:none;position:fixed;inset:0;z-index:30;background:rgba(0,0,0,.95);flex-direction:column;
padding:12px;box-sizing:border-box;color:#e8ecf1;font-size:13px}
#ex textarea{flex:1;width:100%;box-sizing:border-box;background:#1b222c;color:#e8ecf1;border:0;
border-radius:8px;padding:10px;font-size:12px;font-family:monospace}
.exbar{display:flex;gap:8px;margin-top:10px}
.exbar button{flex:1;padding:12px;border:0;border-radius:8px;background:#2a3544;color:#e8ecf1;font-size:15px}
#toast{display:none;position:fixed;left:50%;bottom:24px;transform:translateX(-50%);background:#3b82f6;
color:#fff;padding:10px 16px;border-radius:10px;z-index:40;font-size:14px;max-width:90%;text-align:center}
.more{display:block;margin:0 12px 12px;padding:10px;border:0;border-radius:8px;
background:#2a3544;color:#e8ecf1;font-size:15px;width:calc(100% - 24px)}
</style></head><body>
<header><button id="hideBtn" class="tiny" title="Hide header">&#9650;</button><h1>Photos and videos by country (__TOTAL__)</h1>
<input id="q" placeholder="Search country, city or country code...">
<div class="filters">
<button data-f="all" class="on">All (__N_ALL__)</button>
<button data-f="p">Photos (__N_P__)</button>
<button data-f="v">Videos (__N_V__)</button>
<button id="viewBtn" class="vb"></button>
</div>
<div id="manualBar">&#128205; <span id="manualN"></span> places set by hand
<button id="exportBtn">Save list</button></div></header>
<button id="showBtn" class="tiny" title="Show header">&#9660;</button>
<div id="list"></div>
<div id="lb"><div id="lbBody"></div>
<div id="lbPlaceRow"><div id="lbWhere"></div>
<div class="prow"><input id="lbPlace" placeholder="Set place, e.g. NL Amsterdam" autocomplete="off">
<button id="lbSave">Save</button></div>
<label><input type="checkbox" id="lbDay">Also all files from the same day in this group</label>
<div id="lbMsg"></div></div>
<div id="lbBar"><button id="lbClose">&#10005; Close</button>
<a id="lbOpen" href="#" target="_blank">Open in app</a></div></div>
<div id="ex"><p>Saved places. Copy or download this list and put it next to the Python script as
<b>media_places_manual.json</b>, then run the script again to make it permanent.</p>
<textarea id="exText" readonly></textarea>
<div class="exbar"><button id="exCopy">Copy</button><button id="exDl">Download</button>
<button id="exClose">Close</button></div></div>
<div id="toast"></div>
<script>
const DATA = __DATA__;
const embedded = __MANUAL__;
const PAGE_SIZE = 200;
let filter = 'all';
const list = document.getElementById('list');
const box = document.getElementById('q');

function esc(s){return s.replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));}

function loadPreview(v){
  // Android Chrome paints no frame until the video is actually decoded and seeked.
  v.muted=true;
  v.addEventListener('loadedmetadata',()=>{
    try{v.currentTime=Math.min(1,(v.duration||2)/2);}catch(e){}
  },{once:true});
  v.src=v.dataset.src;
  v.removeAttribute('data-src');
  v.preload='auto';
  v.load();
}

function items(g){return g.items.filter(it=>filter==='all'||it[0]===filter);}

function label(g){return labelOf(items(g));}

function labelOf(its){
  const p=its.filter(i=>i[0]==='p').length, v=its.length-p;
  const e=its.filter(i=>i[6]).length;
  return its.length+' ('+p+' photos, '+v+' videos'+(e?', '+e+' estimated':'')+')';
}

function cardHtml(it){
  const kind=it[0], rel=it[1], thumb=it[2], name=it[3], date=it[4], size=it[5], est=it[6];
  let th;
  if(thumb){ th='<img loading="lazy" src="'+thumb+'" alt="">'; }
  else if(kind==='v'){ th='<video class="pv" data-src="'+rel+'" muted playsinline preload="none"></video>'; }
  else { th='<img loading="lazy" src="'+rel+'" alt="">'; }
  let badge = kind==='v' ? '<span class="badge">&#9654; video</span>' : '';
  if(est){ badge += '<span class="badge est">&#8776; estimated</span>'; }
  return '<a class="card" data-k="'+kind+'" data-id="'+esc(it[7]||'')+'" href="'+rel+'" target="_blank"><div class="th">'+th+badge+'</div>'+
    '<span class="name">'+esc(name)+'</span><span class="meta">'+esc(date)+' &middot; '+esc(size)+'</span></a>';
}

function render(d,g){
  const its=items(g);
  const shown=Math.min(g.shown,its.length);
  let html='<div class="grid">'+its.slice(0,shown).map(cardHtml).join('')+'</div>';
  if(shown<its.length){
    html+='<button class="more">Show more ('+(its.length-shown)+' left)</button>';
  }
  d.querySelector('.body').innerHTML=html;
  d.querySelectorAll('video[data-src]').forEach(loadPreview);
  const more=d.querySelector('.more');
  if(more){more.addEventListener('click',()=>{g.shown+=PAGE_SIZE;render(d,g);});}
}

// Group the cities by country. "No GPS data" stays a top-level group of its own.
const NAMES=(()=>{try{return new Intl.DisplayNames(['en'],{type:'region'});}catch(e){return null;}})();
function countryName(cc){
  if(cc==='??')return 'Unknown country';
  try{return (NAMES&&NAMES.of(cc))||cc;}catch(e){return cc;}
}
function nodeItems(n){return n.cities?n.cities.flatMap(items):items(n);}

const TOP=[];

function groupCountries(){
  TOP.length=0;
  const byCc={};
  DATA.forEach(g=>{
    g.shown=PAGE_SIZE;
    if(g.title==='No GPS data'){TOP.push(g);return;}   // leaf: shows its photos directly
    const cc=g.title.slice(-2);
    if(!byCc[cc]){
      byCc[cc]={title:countryName(cc)+' ('+cc+')',cities:[],total:0};
      TOP.push(byCc[cc]);
    }
    byCc[cc].cities.push(g);
    byCc[cc].total+=g.items.length;
  });
  // Biggest country first, "No GPS data" always last.
  TOP.sort((a,b)=>{
    const an=a.cities?0:1, bn=b.cities?0:1;
    if(an!==bn)return an-bn;
    const ta=a.cities?a.total:0, tb=b.cities?b.total:0;
    return tb-ta;
  });
}

function refresh(){
  const q=box.value.toLowerCase();
  TOP.forEach(n=>{
    if(n.cities){
      const countryMatch=!q||n.title.toLowerCase().includes(q);
      let visibleCities=0;
      n.cities.forEach(g=>{
        const ok=items(g).length>0&&(countryMatch||g.title.toLowerCase().includes(q));
        g.el.style.display=ok?'':'none';
        if(ok)visibleCities++;
        g.el.querySelector('summary small').textContent='['+label(g)+']';
        if(g.el.open){g.shown=PAGE_SIZE;render(g.el,g);}
      });
      n.el.style.display=visibleCities>0?'':'none';
      n.el.querySelector('summary small').textContent=
        '['+labelOf(nodeItems(n))+', '+visibleCities+' '+(visibleCities===1?'city':'cities')+']';
      if(q&&visibleCities>0)n.el.open=true;   // searching opens the matching countries
    }else{
      const ok=items(n).length>0&&(!q||n.title.toLowerCase().includes(q));
      n.el.style.display=ok?'':'none';
      n.el.querySelector('summary small').textContent='['+label(n)+']';
      if(n.el.open){n.shown=PAGE_SIZE;render(n.el,n);}
    }
  });
}

function makeDetails(title,cls){
  const d=document.createElement('details');
  if(cls)d.className=cls;
  d.innerHTML='<summary>'+esc(title)+' <small></small></summary><div class="body"></div>';
  return d;
}

// Rebuild the whole list from DATA (used at start and after places are assigned by hand).
// Open countries/cities stay open.
function rebuild(){
  const opened=new Set();
  TOP.forEach(n=>{
    if(n.el&&n.el.open)opened.add('c|'+n.title);
    if(n.cities)n.cities.forEach(g=>{if(g.el&&g.el.open)opened.add('g|'+g.title);});
  });
  groupCountries();
  list.innerHTML='';
  TOP.forEach(n=>{
    if(n.cities){
      const cd=makeDetails(n.title,'country');
      n.el=cd;
      const body=cd.querySelector('.body');
      n.cities.forEach(g=>{
        const d=makeDetails(g.title);
        g.el=d;
        d.addEventListener('toggle',()=>{if(d.open)render(d,g);});
        body.appendChild(d);
      });
      list.appendChild(cd);
    }else{
      const d=makeDetails(n.title,'country');
      n.el=d;
      d.addEventListener('toggle',()=>{if(d.open)render(d,n);});
      list.appendChild(d);
    }
  });
  TOP.forEach(n=>{
    if(opened.has('c|'+n.title))n.el.open=true;
    if(n.cities)n.cities.forEach(g=>{if(opened.has('g|'+g.title))g.el.open=true;});
  });
  refresh();
  updateManualBar();
}

// ---- Manual places: give a file a country + city by hand ------------------
// 'embedded' = places already saved in media_places_manual.json (applied by the script).
// 'local' = places typed in this browser (kept in localStorage if the browser allows it).
let local={};
try{local=JSON.parse(localStorage.getItem('mpgManual')||'{}')||{};}catch(e){local={};}
function saveLocal(){try{localStorage.setItem('mpgManual',JSON.stringify(local));}catch(e){}}
function effective(){return Object.assign({},embedded,local);}

function findItem(id){
  for(const g of DATA){
    const i=g.items.findIndex(it=>it[7]===id);
    if(i>=0)return {g:g,i:i};
  }
  return null;
}
function groupTitleFor(cc,city){
  const want=(city+', '+cc).toLowerCase();
  const ex=DATA.find(g=>g.title.toLowerCase()===want);
  return ex?ex.title:city+', '+cc;
}
function moveItem(id,title){
  const f=findItem(id);
  if(!f||f.g.title===title)return false;
  const it=f.g.items.splice(f.i,1)[0];
  let t=DATA.find(g=>g.title===title);
  if(!t){t={title:title,items:[]};DATA.push(t);}
  t.items.push(it);
  t.items.sort((a,b)=>a[4]<b[4]?-1:(a[4]>b[4]?1:0));
  return true;
}
function dropEmptyGroups(){
  for(let k=DATA.length-1;k>=0;k--){if(!DATA[k].items.length)DATA.splice(k,1);}
}
function parsePlace(s){
  s=s.trim();
  let m=/^([A-Za-z]{2})[ ,]+(.+)$/.exec(s);
  if(m)return [m[1].toUpperCase(),m[2].trim()];
  m=/^(.+?)[ ,]+([A-Za-z]{2})$/.exec(s);
  if(m)return [m[2].toUpperCase(),m[1].trim()];
  return null;
}
function assignPlace(ids,cc,city){
  const title=groupTitleFor(cc,city);
  const canonCity=title.slice(0,-4);
  let moved=0;
  ids.forEach(id=>{
    local[id]=[cc,canonCity];
    if(moveItem(id,title))moved++;
  });
  dropEmptyGroups();
  saveLocal();
  rebuild();
  return {moved:moved,title:title};
}
function exportJson(){
  const m=effective(), o={};
  Object.keys(m).sort().forEach(k=>{o[k]={cc:m[k][0],city:m[k][1]};});
  return JSON.stringify(o,null,1);
}
const manualBar=document.getElementById('manualBar');
function updateManualBar(){
  const n=Object.keys(effective()).length;
  manualBar.style.display=n?'flex':'none';
  document.getElementById('manualN').textContent=n;
}
let toastTimer=null;
function toast(msg){
  const t=document.getElementById('toast');
  t.textContent=msg;
  t.style.display='block';
  clearTimeout(toastTimer);
  toastTimer=setTimeout(()=>{t.style.display='none';},3500);
}

// Apply every saved place once at start (the script already did it for 'embedded').
Object.keys(effective()).forEach(id=>{
  const v=effective()[id];
  moveItem(id,groupTitleFor(v[0],v[1]));
});
dropEmptyGroups();
rebuild();

document.querySelectorAll('.filters button[data-f]').forEach(b=>{
  b.addEventListener('click',()=>{
    document.querySelectorAll('.filters button[data-f]').forEach(x=>x.classList.remove('on'));
    b.classList.add('on');
    filter=b.dataset.f;
    refresh();
  });
});
box.addEventListener('input',refresh);

// In-page viewer: plays videos and shows photos inside this page, so it works
// regardless of which app/browser opened the HTML.
const lb=document.getElementById('lb');
const lbBody=document.getElementById('lbBody');
const lbOpen=document.getElementById('lbOpen');
let curId='';
function openViewer(a){
  const kind=a.dataset.k, href=a.getAttribute('href');
  curId=a.dataset.id||'';
  const cur=findItem(curId);
  document.getElementById('lbWhere').textContent=cur?('Now in: '+cur.g.title):'';
  document.getElementById('lbPlace').value='';
  document.getElementById('lbMsg').textContent='';
  document.getElementById('lbDay').checked=false;
  lbBody.innerHTML = kind==='v'
    ? '<video controls autoplay playsinline src="'+href+'"></video>'
    : '<img src="'+href+'" alt="">';
  const m=lbBody.firstChild;
  m.addEventListener('error',()=>{
    lbBody.insertAdjacentHTML('beforeend',
      '<p>Cannot play it inside this page. Tap "Open in app".</p>');
  });
  lbOpen.href=href;
  lb.style.display='flex';
}
function closeViewer(){
  const v=lbBody.querySelector('video');
  if(v){v.pause();v.removeAttribute('src');v.load();}
  lbBody.innerHTML='';
  lb.style.display='none';
}
list.addEventListener('click',e=>{
  const a=e.target.closest('a.card');
  if(!a)return;
  e.preventDefault();
  openViewer(a);
});
// Manual place editor inside the viewer.
const lbPlace=document.getElementById('lbPlace');
const lbMsg=document.getElementById('lbMsg');
const lbDay=document.getElementById('lbDay');
document.getElementById('lbSave').addEventListener('click',()=>{
  const p=parsePlace(lbPlace.value);
  if(!p){lbMsg.textContent='Type like this: NL Amsterdam';return;}
  const f=findItem(curId);
  if(!f){lbMsg.textContent='File not found.';return;}
  let ids=[curId];
  if(lbDay.checked){
    const day=f.g.items[f.i][4].slice(0,10);
    ids=f.g.items.filter(it=>it[4].slice(0,10)===day).map(it=>it[7]);
  }
  const r=assignPlace(ids,p[0],p[1]);
  closeViewer();
  toast(ids.length+' file(s) saved to '+r.title);
});
lbPlace.addEventListener('keydown',e=>{if(e.key==='Enter'){e.preventDefault();document.getElementById('lbSave').click();}});

// Export panel: copy or download the list of manual places.
const ex=document.getElementById('ex'), exText=document.getElementById('exText');
document.getElementById('exportBtn').addEventListener('click',()=>{
  exText.value=exportJson();
  ex.style.display='flex';
});
document.getElementById('exClose').addEventListener('click',()=>{ex.style.display='none';});
document.getElementById('exCopy').addEventListener('click',()=>{
  exText.select();
  let ok=false;
  try{ok=document.execCommand('copy');}catch(e){}
  if(!ok&&navigator.clipboard){navigator.clipboard.writeText(exText.value).then(()=>toast('Copied'),()=>{});return;}
  toast(ok?'Copied':'Select the text and copy it by hand');
});
document.getElementById('exDl').addEventListener('click',()=>{
  try{
    const blob=new Blob([exText.value],{type:'application/json'});
    const a=document.createElement('a');
    a.href=URL.createObjectURL(blob);
    a.download='media_places_manual.json';
    document.body.appendChild(a);
    a.click();
    a.remove();
    toast('Download started');
  }catch(e){toast('Download failed: use Copy');}
});

// Hide the header (title, search, filters) to give the whole screen to the pictures.
function setHeader(hidden){document.body.classList.toggle('nohead',hidden);}
document.getElementById('hideBtn').addEventListener('click',()=>setHeader(true));
document.getElementById('showBtn').addEventListener('click',()=>setHeader(false));

// View switch: large cards <-> small square thumbnails (choice is remembered).
let compact=false;
try{compact=localStorage.getItem('mpgCompact')==='1';}catch(e){}
const vb=document.getElementById('viewBtn');
function applyView(){
  list.classList.toggle('compact',compact);
  vb.innerHTML=compact?'&#9644; Large':'&#9638; Small';
}
vb.addEventListener('click',()=>{
  compact=!compact;
  try{localStorage.setItem('mpgCompact',compact?'1':'0');}catch(e){}
  applyView();
});
applyView();
document.getElementById('lbClose').addEventListener('click',closeViewer);
refresh();
</script></body></html>
"""


# --------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(description="Group photos and videos by city using embedded GPS.")
    parser.add_argument("folder", nargs="?", default=None,
                        help="folder with photos and videos (default: the folder where this script is located)")
    parser.add_argument("-o", "--output", default=None,
                        help="output HTML file name (default: media_places.html in the same "
                             "folder where this script is located)")
    parser.add_argument("--no-thumbs", action="store_true", help="skip thumbnail creation")
    parser.add_argument("--guess-location", action="store_true",
                        help="estimate the city of files without GPS from the nearest-in-time file with GPS")
    parser.add_argument("--max-gap-minutes", type=int, default=180,
                        help="maximum time distance for --guess-location (default: 180)")
    parser.add_argument("--rebuild", action="store_true",
                        help="ignore the scan cache and re-read every file from scratch")
    args = parser.parse_args()

    # The shell's current folder may no longer exist (moved/deleted folder, ejected card).
    # Some libraries call os.getcwd(), which would crash, so switch to the home folder.
    try:
        os.getcwd()
    except OSError:
        os.chdir(os.path.expanduser("~"))

    script_dir = os.path.dirname(os.path.abspath(__file__))
    folder = os.path.abspath(args.folder) if args.folder else script_dir
    if args.output:
        out_path = os.path.abspath(args.output)
    else:
        out_path = os.path.join(script_dir, "media_places.html")
    out_dir = os.path.dirname(out_path)
    thumbs_dir = os.path.join(out_dir, "media_thumbs")

    use_video_thumbs = not args.no_thumbs and ffmpeg_works()
    use_photo_thumbs = not args.no_thumbs and pillow_available()
    if not args.no_thumbs:
        if not use_video_thumbs:
            print("ffmpeg is missing or broken: video previews will be rendered by the browser.")
        if not use_photo_thumbs:
            print("Pillow is missing: photos will use the full image as preview "
                  "(slow for many photos). Install: pkg install python-pillow")
        if use_video_thumbs or use_photo_thumbs:
            os.makedirs(thumbs_dir, exist_ok=True)

    media = collect_media(folder)
    n_photos = sum(1 for k, _ in media if k == "p")
    print(f"Found {n_photos} photos and {len(media) - n_photos} videos.")
    if not media:
        return

    # Cache: remembers GPS, capture time and city of every file already processed.
    # A file is re-read only if it is new or changed (different size or modified time).
    cache_path = os.path.join(out_dir, "media_places_cache.json")
    cache = {} if args.rebuild else load_cache(cache_path)

    # Step 1: read GPS only from new or changed files.
    located, no_gps = [], []
    reused = 0
    for i, (kind, path) in enumerate(media, 1):
        try:
            st = os.stat(path)
        except OSError:
            continue
        sig = [int(st.st_mtime), st.st_size]
        cached = cache.get(path)
        if cached and cached.get("sig") == sig:
            entry = {"kind": kind, "path": path, "time": cached["time"], "sig": sig}
            gps = cached.get("gps")
            if cached.get("key"):
                entry["key"] = tuple(cached["key"])
            reused += 1
        else:
            gps = get_photo_gps(path) if kind == "p" else get_video_gps(path)
            entry = {"kind": kind, "path": path, "time": get_media_time(path), "sig": sig}
        if gps:
            entry["lat"], entry["lon"] = gps
            located.append(entry)
        else:
            no_gps.append(entry)
        if i % 500 == 0:
            print(f"  scanned {i}/{len(media)}")
    print(f"With GPS: {len(located)}, without GPS: {len(no_gps)} "
          f"(unchanged files skipped: {reused}, new/changed: {len(media) - reused})")

    # Step 2: offline reverse geocoding, only for files that have no city yet.
    # (mode=1 = single process, safe on Termux)
    groups = defaultdict(list)
    to_geocode = [e for e in located if "key" not in e]
    if to_geocode:
        try:
            import reverse_geocoder as rg
        except ImportError:
            sys.exit("reverse_geocoder is not installed.")
        results = rg.search([(e["lat"], e["lon"]) for e in to_geocode], mode=1)
        for entry, res in zip(to_geocode, results):
            entry["key"] = (res.get("cc", "??"), res.get("name", "Unknown"))

    # Save the cache now (before manual places and location guessing change the lists).
    save_cache(cache_path, located + no_gps)

    # Manual places (country + city typed by hand in the HTML) override everything else.
    manual, manual_files = load_manual(out_dir)
    manual_present = {}
    if manual:
        # Reuse the spelling of cities that already exist (Amsterdam == amsterdam).
        canon = {(e["key"][0], e["key"][1].lower()): e["key"] for e in located}
        still = []
        for entry in no_gps:
            place = manual.get(file_id(entry))
            if place:
                entry["key"] = canon.get((place[0], place[1].lower()), place)
                located.append(entry)
            else:
                still.append(entry)
        no_gps = still
        for entry in located:
            place = manual.get(file_id(entry))
            if place:
                entry["key"] = canon.get((place[0], place[1].lower()), place)
                manual_present[file_id(entry)] = [entry["key"][0], entry["key"][1]]
        print(f"Manual places: {len(manual)} saved, {len(manual_present)} used in this folder.")
        if len(manual_files) > 1 or not os.path.exists(os.path.join(out_dir, MANUAL_NAME)):
            save_manual(out_dir, manual)
    for entry in located:
        groups[entry["key"]].append(entry)

    # Optional: estimate the city of GPS-less files from the nearest-in-time located file.
    if args.guess_location and located:
        timeline = sorted((e["time"], e["key"]) for e in located)
        times = [t for t, _ in timeline]
        max_gap = args.max_gap_minutes * 60
        still_unknown = []
        guessed = 0
        for entry in no_gps:
            i = bisect.bisect_left(times, entry["time"])
            candidates = [j for j in (i - 1, i) if 0 <= j < len(times)]
            best = min(candidates, key=lambda j: abs(times[j] - entry["time"]))
            if abs(times[best] - entry["time"]) <= max_gap:
                entry["est"] = True
                groups[timeline[best][1]].append(entry)
                guessed += 1
            else:
                still_unknown.append(entry)
        no_gps = still_unknown
        print(f"Estimated location for {guessed} files, {len(no_gps)} stay in 'No GPS data'.")

    # Step 3: build items (and thumbnails) per group.
    counter = {"done": 0}
    total_items = len(media)

    def build_item(entry):
        kind, path = entry["kind"], entry["path"]
        rel = rel_url(path, out_dir)
        thumb = ""
        use = use_photo_thumbs if kind == "p" else use_video_thumbs
        if use:
            thumb_path = os.path.join(
                thumbs_dir, hashlib.md5(path.encode("utf-8")).hexdigest() + ".jpg")
            ok = (make_photo_thumbnail(path, thumb_path) if kind == "p"
                  else make_video_thumbnail(path, thumb_path))
            if ok:
                thumb = rel_url(thumb_path, out_dir)
        stat = os.stat(path)
        date = datetime.fromtimestamp(entry["time"]).strftime("%Y-%m-%d %H:%M")
        counter["done"] += 1
        if counter["done"] % 100 == 0:
            print(f"  thumbnails/items {counter['done']}/{total_items}")
        return [kind, rel, thumb, os.path.basename(path), date, human_size(stat.st_size),
                bool(entry.get("est")), entry["time"], file_id(entry)]

    data = []
    ordered = sorted(groups.items(), key=lambda kv: (-len(kv[1]), kv[0]))
    for (cc, city), entries in ordered:
        items = sorted((build_item(e) for e in entries), key=lambda it: it[7])
        data.append({"title": f"{city}, {cc}", "items": [it[:7] + [it[8]] for it in items]})
    if no_gps:
        items = sorted((build_item(e) for e in no_gps), key=lambda it: it[7])
        data.append({"title": "No GPS data", "items": [it[:7] + [it[8]] for it in items]})

    n_p = n_photos
    n_v = len(media) - n_photos
    json_data = json.dumps(data, ensure_ascii=False).replace("</", "<\\/")
    page = (PAGE.replace("__DATA__", json_data)
            .replace("__TOTAL__", str(len(media)))
            .replace("__N_ALL__", str(len(media)))
            .replace("__N_P__", str(n_p))
            .replace("__N_V__", str(n_v))
            .replace("__MANUAL__", json.dumps(manual_present, ensure_ascii=False).replace("</", "<\\/")))
    with open(out_path, "w", encoding="utf-8") as f:
        f.write(page)
    print(f"Done: {out_path}")


if __name__ == "__main__":
    main()
