"""ARK Tribe Logger V2.12.8 - Microsoft Store ARK, calibrated guarded reconnect."""
import argparse
import json
import ctypes
import csv
import asyncio
import hashlib
import logging
import os
import random
import subprocess
import re
import time
import unicodedata
from collections import Counter, defaultdict
from difflib import SequenceMatcher
from dataclasses import dataclass
from pathlib import Path

import cv2
import discord
import mss
import numpy as np
import pydirectinput as keys
import pytesseract
import win32api
import win32gui
import win32process
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent
load_dotenv(ROOT / '.env')
TOKEN = os.getenv('DISCORD_TOKEN', '')
CHANNEL_ID = int(os.getenv('CHANNEL_ID', '0'))
PROCESS_NAME = os.getenv('ARK_PROCESS_NAME', 'ShooterGame.exe')
CAPTURE_MONITOR = os.getenv('CAPTURE_MONITOR', 'auto').strip().lower()
WINDOW_TITLE = os.getenv('ARK_WINDOW_TITLE', 'ARK: Survival Evolved')
AUTO_RECONNECT = os.getenv('AUTO_RECONNECT', 'false').lower() == 'true'
OPEN_TRIBE_LOG_KEY = os.getenv('OPEN_TRIBE_LOG_KEY', 'l')
SCAN_INTERVAL = float(os.getenv('SCAN_INTERVAL', '3'))
RECONNECT_INTERVAL = float(os.getenv('RECONNECT_INTERVAL', '30'))
LOADING_TIMEOUT = float(os.getenv('LOADING_TIMEOUT', '300'))
OCR_CONFIRMATIONS = max(1, int(os.getenv('OCR_CONFIRMATIONS', '2')))
DEBUG = os.getenv('DEBUG_MODE', 'true').lower() == 'true'
pytesseract.pytesseract.tesseract_cmd = os.getenv('TESSERACT_PATH', r'C:\Program Files\Tesseract-OCR\tesseract.exe')
# Dynamic region discovery; no fixed screen coordinates.
REGION_RECHECK_INTERVAL = 30
REGION_FAILURE_LIMIT = 3
# Conservative initial policy: only explicitly hostile destruction/kill alerts.
ALERT_COOLDOWN = 60
HISTORY_LIMIT = 2000
# Optional fixed cutoff, e.g. 185 or 185,10:15:31.
MIN_LOG_TIME = os.getenv("MIN_LOG_TIME", "").strip()

# Reconnect is opt-in. Dry run logs proposed actions without sending input.
RECONNECT_DRY_RUN = os.getenv('RECONNECT_DRY_RUN', 'true').lower() == 'true'
RECONNECT_STATUS = os.getenv('RECONNECT_STATUS_NOTIFICATIONS', 'true').lower() == 'true'
SESSION_FILTER = os.getenv('ARK_SESSION_FILTER', 'Player Dedicated Arks').strip().lower()
HUD_MARKERS = tuple(x.strip().lower() for x in os.getenv('ARK_HUD_MARKERS', 'Server Players,Player FPS').split(',') if x.strip())
SERVER_SEARCH_WAIT = max(0, float(os.getenv('SERVER_SEARCH_WAIT', '15')))
RECONNECT_SCAN_INTERVAL = max(.05, float(os.getenv('RECONNECT_SCAN_INTERVAL', '.25')))
RECONNECT_ACTION_DELAY = max(.1, float(os.getenv('RECONNECT_ACTION_DELAY', '.5')))
RECONNECT_VERIFY_RETRIES = 2
TRIBE_LOG_KEY_HOLD = max(.1, float(os.getenv('TRIBE_LOG_KEY_HOLD', '.3')))
TRIBE_LOG_KEY_RETRY = max(2, float(os.getenv('TRIBE_LOG_KEY_RETRY', '5')))

def configured_floor():
    if not MIN_LOG_TIME:
        return None
    day, sep, stamp = MIN_LOG_TIME.partition(",")
    stamp = stamp.strip() if sep else "00:00:00"
    if not day.strip().isdigit() or not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d:[0-5]\d", stamp):
        raise ValueError("MIN_LOG_TIME must be a day or day,HH:MM:SS")
    return int(day), stamp

def event_key(event):
    return event.day, event.stamp

def before_floor(event, floor):
    return floor is not None and event_key(event) < floor
logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
log = logging.getLogger('ark')
# Recognize damaged headers as boundaries even if their time is invalid.
NUM = r"[0-9OoIl|]"
PATTERN = re.compile(r"\b(?:Day|Dav|D ay)\s+([0-9OoIl|]+)\s*[,.:;]?\s*(" + NUM + r"{1,2})\s*[:.;]\s*(" + NUM + r"{2})\s*[:.;]\s*(" + NUM + r"{2})\s*[:;,-]?", re.I)
BOUNDARY = re.compile(r"\b(?:Day|Dav|D ay)\s*[=:(]?\s*[0-9OoIl|]+(?=\s*[,.:;%]|\s+[0-9OoIl|])", re.I)

def number(value):
    return int(value.translate(str.maketrans("OoIilL|", "0011111")))

FOOTER = re.compile(r'Event ID: ([0-9a-f]{64})$')

# Conservative vocabulary: never fuzzy-correct arbitrary player names.
ARK_VOCABULARY = (
    "Turret", "Destroyed", "Structure", "Tribe", "Killed", "Was", "By",
    "Your", "Lvl", "Foundation", "Wall", "Tek", "Metal", "Wood", "Thatch",
    "Stone", "Bag", "Auto-Decay", "Sleeping", "Triangle", "Pillar", "The",
    "Corrupted", "Stegosaurus", "Dilophosaur", "Giganotosaurus", "Wyvern",
    "Desmodus", "Floor", "Demolished", "Starved", "Froze", "TribeMember",
)
OCR_FIXES = {"commumpted": "Corrupted", "comupted": "Corrupted",
             "comumpted": "Corrupted", "yaur": "Your",
             "destroved": "destroyed", "destrovad": "destroyed",
             "matal": "Metal"}
DUPLICATE_SIMILARITY = 0.85


def similarity(a, b):
    return SequenceMatcher(None, a, b, autojunk=False).ratio()


# Only repair known species aliases in species-shaped contexts.
SPECIES_ALIASES = {
    "giaganotosaurus": "Giganotosaurus", "giaanotosaurus": "Giganotosaurus",
    "glaanotosaurush": "Giganotosaurus", "giqanotosaurus": "Giganotosaurus",
    "polson wyvern": "Poison Wyvern", "polson wvvern": "Poison Wyvern",
    "poison wvvern": "Poison Wyvern", "tek strvder": "Tek Stryder",
}


def structured_cleanup(body):
    # Repair level markers only after the conventional name/level separator.
    body = re.sub(r"(\s-\s*)Lv[lIi!1]\s*[\W_]*([0-9]+)",
                  lambda m: m[1] + "Lvl " + m[2], body, flags=re.I)
    # Remove OCR debris immediately before a recognizable destruction action.
    body = re.sub(r"(?<=\d)\s+[\W_]*(?:destroved|destrovad|destroyed)\s+(?:vour|your)\b",
                  " destroyed your", body, flags=re.I)
    # Known parenthesized species: do not fuzzy-match arbitrary names.
    species = ("Giganotosaurus", "Desmodus", "Poison Wyvern", "Tek Stryder",
               "Stegosaurus", "Dilophosaur", "Wyvern")
    aliases = {**{v.casefold(): v for v in species}, **SPECIES_ALIASES}
    names = "|".join(re.escape(v) for v in sorted(aliases, key=len, reverse=True))
    body = re.sub(r"[({\[]\s*(" + names + r")\s*[)}\]:]",
                  lambda m: "(" + aliases[m[1].casefold()] + ")", body, flags=re.I)
    # Tribe suffix: preserve the name exactly, repair only delimiters.
    if re.match(r"Your Tribe killed\b", body, re.I):
        body = re.sub(r"\s+[|_\\]+\s*(?=[({\[]Tribe of )", " ", body, flags=re.I)
        body = re.sub(r"[({\[]\s*(Tribe of [^(){}\[\]\n]+?)[)}\]](?:[!lI])?(?:\s+[^\w\s]+)*\s*$",
                      lambda m: "(" + m[1].strip() + ")!", body, flags=re.I)
    # Freeze events end at a recognized species; remove only trailing debris.
    if re.search(r"\bfroze\b", body, re.I):
        body = re.sub(r"(\((?:" + "|".join(map(re.escape, species)) + r")\))[\W_]*$", r"\1", body, flags=re.I)
    return body


def correct_content(body):
    body = body.translate(str.maketrans({"‘":"'", "’":"'", "“":'"', "”":'"'}))
    body = structured_cleanup(body)
    # Remove standalone punctuation noise, not punctuation inside names.
    body = re.sub(r"(?<!\S)[~=_+&™»<>.]+(?!\S)", "", body)
    body = re.sub(r"^\b(?:yaur|your)\b(?=\s+Tribe)", "Your", body, flags=re.I)
    body = re.sub(r"^\b(?:commumpted|comupted|comumpted)\b", "Corrupted", body, flags=re.I)
    body = re.sub(r"\b(?:destroved|destrovad|destroyed)\s+(?:vour|your)\b", "destroyed your", body, flags=re.I)
    body = re.sub(r"\bwas\s+(?:rilled|killed)\b", "was killed", body, flags=re.I)
    body = re.sub(r"\bauto-decay\s+destroved[l!]?", "auto-decay destroyed!", body, flags=re.I)
    body = re.sub(r"\bLv[lIi]\s+([0-9Oo]+)\b", lambda m: "Lvl " + m[1].replace("O","0").replace("o","0"), body, flags=re.I)
    def structure(m):
        words = m[1].split()
        fixed = []
        for word in words:
            low = word.casefold()
            aliases = {"matal":"Metal", "ficor":"Floor", "fioor":"Floor"}
            if low in aliases: fixed.append(aliases[low]); continue
            score, candidate = max((similarity(low,v.casefold()),v) for v in ARK_VOCABULARY)
            fixed.append(candidate if len(word)>=5 and score>=.84 else word)
        return "destroyed your '" + " ".join(fixed) + "'!"
    body = re.sub(r"destroyed your\s+['\"]([^'\"!]+)['\"][l!]?[^\n]*$", structure, body, flags=re.I)
    body = re.sub(r"(?<=\()Giqanotosaurus(?=[)}])", "Giganotosaurus", body, flags=re.I)
    body = re.sub(r"(?<=\()Tek Strvder(?=[)}])", "Tek Stryder", body, flags=re.I)
    body = re.sub(r"(was killed!|auto-decay destroyed!).*$", r"\1", body, flags=re.I)
    # Strip isolated OCR punctuation, preserving punctuation inside names.
    body = re.sub(r"(?<!\S)[;:*\\~=_+&™»<>]+(?!\S)", "", body)
    body = re.sub(r"\s+[^\w\s]+(?=\s+destroyed your\b)", "", body, flags=re.I)
    body = re.sub(r"(?<=!)\s+[^\w\s]+$", "", body)
    return ' '.join(structured_cleanup(body).split())


def comparable(body):
    return ' '.join(re.findall(r"\w+", unicodedata.normalize('NFKC', correct_content(body)).casefold()))


@dataclass(frozen=True)
class Event:
    day: int
    stamp: str
    content: str

    @property
    def digest(self):
        normalized = ' '.join(unicodedata.normalize('NFKC', self.content).casefold().split())
        return hashlib.sha256(f'{self.day}|{self.stamp}|{normalized}'.encode()).hexdigest()

    @property
    def message(self):
        return f'Day {self.day}, {self.stamp}: {self.content}'


def parse_events(text, *, history=False):
    boundaries = list(BOUNDARY.finditer(text))
    events = []
    for i, boundary in enumerate(boundaries):
        end = boundaries[i+1].start() if i+1 < len(boundaries) else len(text)
        chunk = text[boundary.start():end]
        m = PATTERN.match(chunk)
        if not m:
            continue  # Never append an unreadable header to the previous event.
        day, h, minute, sec = map(number, m.groups())
        if h > 23 or minute > 59 or sec > 59:
            continue
        body = correct_content(' '.join(chunk[m.end():].split()))
        if body and (history or i < len(boundaries)-1 or body.endswith(('!', '.', ')'))):
            events.append(Event(day, f'{h:02}:{minute:02}:{sec:02}', body))
    return events


def severity(event):
    text = event.content.casefold()
    if any(x in text for x in ('auto-decay', 'auto decay', 'demolished', 'starved')):
        return 'Info', 0x5865F2, False
    if ('destroyed' in text or 'killed' in text) and (' by ' in text or 'enemy' in text):
        return 'Critical', 0xED4245, True
    if 'destroyed' in text or 'killed' in text:
        return 'High', 0xFEE75C, False
    return 'Info', 0x5865F2, False


# Discord ANSI supports a limited palette, not arbitrary RGB colors.
ANSI_ESCAPE = re.compile(r"\x1b\[[0-9;]*m")
ANSI_MESSAGE = re.compile(r"(?:^|\n)```ansi\n(.*?)\n```(?:\nEvent ID: ([0-9a-f]{64}))?\s*$", re.S)


def event_color(event):
    text = event.content.casefold()
    if re.match(r"your tribe killed\b", text):
        return 35  # magenta
    if any(word in text for word in ("destroyed", "killed", "died", "starved", "demolished", "auto-decay")):
        return 31  # red
    return 37  # white / light gray


def ansi_message(event, ping=False):
    # Prevent OCR text from closing the code fence or injecting control codes.
    body = ''.join(c for c in event.content if c.isprintable()).replace('`', 'ʼ')
    header = f"Day {event.day}, {event.stamp}:"
    return (('@everyone\n' if ping else '') + '```ansi\n'
            + f'\x1b[0;37m{header} \x1b[0;{event_color(event)}m{body}\x1b[0m'
            + '\n```')


def capture(preferred=None, reconnect=False):
    # Process presence is diagnostic; a visible tribe log is the capture gate.
    result = subprocess.run(['tasklist', '/FI', f'IMAGENAME eq {PROCESS_NAME}', '/FO', 'CSV', '/NH'], capture_output=True, text=True, timeout=10, creationflags=0x08000000)
    if result.returncode != 0:
        log.warning('Process check failed: %s', result.stderr)
    elif PROCESS_NAME.casefold() not in result.stdout.casefold():
        log.info('Waiting for %s', PROCESS_NAME)
        return None
    factory = getattr(mss, 'MSS', None) or mss.mss
    with factory() as sct:
        monitors = sct.monitors
        if CAPTURE_MONITOR == 'auto':
            indices = list(range(1, len(monitors)))
            if preferred in indices:
                indices.remove(preferred)
                indices.insert(0, preferred)
        else:
            indices = [int(CAPTURE_MONITOR)]
        visual = None
        for index in indices:
            if not 1 <= index < len(monitors):
                raise ValueError(f'Invalid CAPTURE_MONITOR: {index}')
            monitor = monitors[index]
            img = cv2.cvtColor(np.asarray(sct.grab(monitor)), cv2.COLOR_BGRA2BGR)
            if DEBUG:
                folder = ROOT / 'debug'; folder.mkdir(exist_ok=True)
                cv2.imwrite(str(folder / f'monitor_{index}.png'), img)
            anchors = anchor_pass(img)
            region = detect_region(img, anchors)
            if region is None:
                lines = ocr_ui(img)
                region = detect_region(img, lines)
                anchors += lines
            log.info('Monitor %d: %dx%d, region=%s', index, img.shape[1], img.shape[0], region)
            if DEBUG:
                (ROOT/'debug'/f'anchors_{index}.txt').write_text(repr(anchors), encoding='utf-8')
            if region is not None:
                return index, img, region, anchors
            if reconnect and coordinates and index == coordinates['monitor']:
                visual = (index, img, None, anchors)
    return visual if reconnect else None


def ocr_ui(img):
    gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
    data = pytesseract.image_to_data(gray, config='--psm 11', output_type=pytesseract.Output.DICT, timeout=15)
    lines = {}
    for i, word in enumerate(data['text']):
        if word.strip() and float(data['conf'][i]) >= 35:
            k = tuple(data[f][i] for f in ('block_num','par_num','line_num'))
            lines.setdefault(k, []).append((word, data['left'][i], data['top'][i], data['width'][i], data['height'][i]))
    return list(lines.values())


def locate(lines, phrase):
    target = phrase.casefold().split()
    for line in lines:
        words = [re.sub(r'[^\w]', '', w[0].casefold()) for w in line]
        for i in range(len(words)-len(target)+1):
            if words[i:i+len(target)] == target:
                group = line[i:i+len(target)]
                l = min(w[1] for w in group); t = min(w[2] for w in group)
                r = max(w[1]+w[3] for w in group); b = max(w[2]+w[4] for w in group)
                return (l,t,r,b)
    return None


def anchor_pass(img):
    # Cyan UI labels stand out from the transparent game background.
    hsv = cv2.cvtColor(img, cv2.COLOR_BGR2HSV)
    mask = cv2.inRange(hsv, (78, 65, 100), (110, 255, 255))
    scaled = cv2.resize(255-mask, None, fx=2, fy=2, interpolation=cv2.INTER_CUBIC)
    data = pytesseract.image_to_data(scaled, config='--psm 11',
        output_type=pytesseract.Output.DICT, timeout=20)
    lines = {}
    for i, word in enumerate(data['text']):
        if word.strip() and float(data['conf'][i]) >= 20:
            k = tuple(data[f][i] for f in ('block_num','par_num','line_num'))
            lines.setdefault(k, []).append((word, *(round(data[f][i]/2) for f in
                ('left','top','width','height'))))
    return list(lines.values())


def detect_region(img, lines):
    # Header and footer define position and scale; governance helps constrain width.
    header = locate(lines, 'tribe log') or locate(lines, 'tribe logs')
    footer = locate(lines, 'reverse log order')
    if not header or not footer:
        return None
    l,t,r,b = header
    fl,ft,fr,fb = footer
    unit = max(4, b-t)
    center = (fl+fr)/2
    if ft-b < 3*unit or center <= l:
        return None
    # Footer is centered in the log panel. Estimate symmetric edges, then
    # refine using cyan vertical borders when present.
    left = max(0, round(l-unit*.25))
    right = min(img.shape[1], round(2*center-left))
    top = round(b+unit*.55)
    bottom = ft-max(1, round((fb-ft)*.35))
    if right-left < 4*unit or bottom <= top:
        return None
    hsv = cv2.cvtColor(img, cv2.COLOR_BGR2HSV)
    mask = cv2.inRange(hsv, (78,45,70), (110,255,255))
    band = mask[top:bottom]
    scores = np.count_nonzero(band, axis=0)
    def refine(x):
        lo,hi = max(0,x-unit), min(img.shape[1],x+unit+1)
        if hi <= lo: return x
        best = lo+int(np.argmax(scores[lo:hi]))
        return best if scores[best] > .35*len(band) else x
    left,right = refine(left),refine(right)
    return (left,top,right,bottom) if right-left >= 4*unit else None


def read_logs(img, region):
    l,t,r,b = region
    crop = img[t:b,l:r]
    hsv = cv2.cvtColor(crop, cv2.COLOR_BGR2HSV)
    red = cv2.inRange(hsv,(0,85,90),(12,255,255)) | cv2.inRange(hsv,(165,85,90),(179,255,255))
    purple = cv2.inRange(hsv,(125,65,90),(169,255,255))
    white = cv2.inRange(hsv,(0,0,145),(179,85,255))
    combined = 255-(red | purple | white)
    bright = np.max(crop, axis=2).astype(np.uint8)
    gray = cv2.resize(bright,None,fx=3,fy=3,interpolation=cv2.INTER_CUBIC)
    gray = cv2.createCLAHE(clipLimit=2.0,tileGridSize=(8,8)).apply(gray)
    adaptive = cv2.adaptiveThreshold(gray,255,cv2.ADAPTIVE_THRESH_GAUSSIAN_C,cv2.THRESH_BINARY_INV,31,-7)
    strict = 255-(cv2.inRange(hsv,(0,130,125),(12,255,255)) | cv2.inRange(hsv,(165,130,125),(179,255,255)) | cv2.inRange(hsv,(125,120,125),(169,255,255)) | cv2.inRange(hsv,(0,0,180),(179,55,255)))
    candidates = [cv2.resize(strict,None,fx=3,fy=3,interpolation=cv2.INTER_CUBIC), cv2.resize(combined,None,fx=3,fy=3,interpolation=cv2.INTER_CUBIC),255-adaptive,255-gray]
    best = ('', candidates[0], -1)
    candidates.append(cv2.resize(255-bright, None, fx=4, fy=4, interpolation=cv2.INTER_CUBIC))
    for processed in candidates:
        data = pytesseract.image_to_data(processed, config='--psm 6', output_type=pytesseract.Output.DICT, timeout=20)
        lines = {}
        confidences = []
        for i, word in enumerate(data['text']):
            if word.strip():
                k = tuple(data[f][i] for f in ('block_num','par_num','line_num'))
                lines.setdefault(k, []).append(word)
                confidences.append(max(0, float(data['conf'][i])))
        text = '\n'.join(' '.join(words) for words in lines.values())
        score = len(parse_events(text)) + 2*(sum(confidences)/max(1,len(confidences)))/100 - 0.3*len(re.findall(r"[™»~&]", text))
        if score > best[2]: best = (text,processed,score)
    if DEBUG:
        folder = ROOT/'debug'; folder.mkdir(exist_ok=True)
        cv2.imwrite(str(folder/'log_crop.png'),crop)
        cv2.imwrite(str(folder/'log_processed.png'),best[1])
        marked = img.copy(); cv2.rectangle(marked,(l,t),(r,b),(0,255,0),2)
        cv2.imwrite(str(folder/'detected_region.png'),marked)
    return best[0]


def click(frame, rect):
    hwnd,x,y,img = frame
    l,t,r,b = rect
    px, py = x+(l+r)//2, y+(t+b)//2
    if not (x <= px < x+img.shape[1] and y <= py < y+img.shape[0]):
        log.warning('Input guard: target outside calibrated monitor')
        return False
    def target_ok():
        if win32gui.GetForegroundWindow() != hwnd:
            return False
        left,top,right,bottom = win32gui.GetWindowRect(hwnd)
        if not (left <= px < right and top <= py < bottom):
            return False
        hit = win32gui.WindowFromPoint((px, py))
        return bool(hit and (hit == hwnd or win32gui.GetAncestor(hit, 2) == hwnd))
    if not target_ok():
        log.warning('Input guard: target (%s,%s) not in foreground ARK window', px, py)
        return False
    # Win32 cursor positioning uses desktop coordinates, including secondary monitors.
    try:
        win32api.SetCursorPos((px, py))
    except Exception as exc:
        log.warning("Reconnect cursor positioning failed at (%s,%s): %s", px, py, exc)
        return False
    time.sleep(.15)
    if win32gui.GetCursorPos() != (px, py) or not target_ok():
        log.warning('Input guard: cursor moved or foreground changed before click')
        return False
    log.info('Reconnect input: sending mouse click at (%s,%s)', px, py)
    keys.mouseDown()
    try:
        time.sleep(.10)
    finally:
        keys.mouseUp()
    return True


def button_enabled(img, rect):
    # PROVISIONAL heuristic: bright label pixels. Needs enabled/disabled samples.
    l,t,r,b = rect
    gray = cv2.cvtColor(img[t:b,l:r], cv2.COLOR_BGR2GRAY)
    return gray.size > 0 and float(np.percentile(gray, 90)) >= 175


def foreground_game_frame(preferred=None):
    # Input ownership is independent of visual recognition.
    hwnd = win32gui.GetForegroundWindow()
    if not hwnd:
        log.info('Input guard: no foreground HWND')
        return None
    _, pid = win32process.GetWindowThreadProcessId(hwnd)
    title = win32gui.GetWindowText(hwnd)
    if title.strip().casefold() != WINDOW_TITLE.strip().casefold():
        log.info('Input guard: foreground title mismatch: PID=%s title=%r expected=%r', pid, title, WINDOW_TITLE)
        return None
    def task_rows(filter_value):
        result = subprocess.run(['tasklist', '/FI', filter_value, '/FO', 'CSV', '/NH'],
            capture_output=True, text=True, timeout=10, creationflags=0x08000000)
        if result.returncode != 0:
            log.warning('Input guard: tasklist failed for %s', filter_value)
            return []
        return [(row[0].casefold(), int(row[1])) for row in csv.reader(result.stdout.splitlines())
                if len(row) >= 2 and row[1].isdigit()]
    owners = task_rows(f'PID eq {pid}')
    if not any(p == pid and name in ('applicationframehost.exe', PROCESS_NAME.casefold()) for name,p in owners):
        log.info('Input guard: unsupported foreground owner: PID=%s processes=%s', pid, owners)
        return None
    games = task_rows(f'IMAGENAME eq {PROCESS_NAME}')
    if not any(name == PROCESS_NAME.casefold() for name,p in games):
        log.info('Input guard: required game process %s not found', PROCESS_NAME)
        return None
    log.info('Input guard: ARK title and process verified; foreground PID=%s owner=%s', pid, owners)
    left, top, right, bottom = win32gui.GetWindowRect(hwnd)
    factory = getattr(mss, 'MSS', None) or mss.mss
    with factory() as sct:
        for index, mon in enumerate(sct.monitors[1:], 1):
            if preferred is not None and index != preferred:
                continue
            if CAPTURE_MONITOR != 'auto' and index != int(CAPTURE_MONITOR):
                continue
            x,y,w,h = (mon[k] for k in ('left','top','width','height'))
            if max(abs(left-x), abs(top-y), abs(right-x-w), abs(bottom-y-h)) > 16:
                log.info('Input guard: ARK rect=%s monitor=%s', (left,top,right,bottom), (x,y,x+w,y+h))
                continue
            img = cv2.cvtColor(np.asarray(sct.grab(mon)), cv2.COLOR_BGRA2BGR)
            if win32gui.GetForegroundWindow() == hwnd:
                return hwnd,x,y,img
    return None


def reconnect_visual_frame(preferred=None):
    factory = getattr(mss, 'MSS', None) or mss.mss
    with factory() as sct:
        indices = [coordinates['monitor']] if coordinates else (list(range(1, len(sct.monitors))) if CAPTURE_MONITOR == 'auto' else [int(CAPTURE_MONITOR)])
        if any(i >= len(sct.monitors) for i in indices):
            log.warning('Calibrated monitor unavailable')
            return None
        if preferred in indices:
            indices.remove(preferred)
            indices.insert(0, preferred)
        for index in indices:
            img = cv2.cvtColor(np.asarray(sct.grab(sct.monitors[index])), cv2.COLOR_BGRA2BGR)
            lines = anchor_pass(img) + ocr_ui(img)
            state = reconnect_state(lines, img)
            if state != 'unknown' or len(indices) == 1:
                return index, img, lines, state
    return None


def reconnect_state(lines, img=None):
    has = lambda phrase: locate(lines, phrase) is not None
    if has('network failure message'):
        return 'failure'
    if has('session list') and has('session filter'):
        return 'browser'
    if has('join ark') and has('options'):
        return 'menu'
    if has('tribe log') and has('reverse log order'):
        return 'logs'
    if len(HUD_MARKERS) >= 2 and all(has(x) for x in HUD_MARKERS):
        return 'game'
    if img is not None and len(HUD_MARKERS) >= 2:
        h,w = img.shape[:2]
        gray = cv2.cvtColor(img[:max(1,int(h*.12)), :max(1,int(w*.16))], cv2.COLOR_BGR2GRAY)
        gray = cv2.resize(gray,None,fx=3,fy=3,interpolation=cv2.INTER_CUBIC)
        clean = lambda text: re.sub(r'[^a-z0-9]', '', text.lower())
        for view in (gray, 255-cv2.threshold(gray,175,255,cv2.THRESH_BINARY)[1]):
            text = pytesseract.image_to_string(view,config='--psm 6',timeout=5)
            if DEBUG:
                folder = ROOT/'debug'; folder.mkdir(exist_ok=True)
                (folder/'reconnect_hud.txt').write_text(text,encoding='utf-8')
            if all(clean(marker) in clean(text) for marker in HUD_MARKERS):
                return 'game'
    return 'unknown'


def browser_label(img, bounds, phrase):
    # Targeted OCR of the small footer controls, using proportional regions.
    h,w = img.shape[:2]
    l,t,r,b = (round(v*d) for v,d in zip(bounds,(w,h,w,h)))
    crop = img[t:b,l:r]
    gray = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY)
    hsv = cv2.cvtColor(crop, cv2.COLOR_BGR2HSV)
    mask = cv2.inRange(hsv,(78,35,75),(110,255,255))
    for view in (gray,255-mask):
        view = cv2.resize(view,None,fx=3,fy=3,interpolation=cv2.INTER_CUBIC)
        text = pytesseract.image_to_string(view,config='--psm 7',timeout=10)
        clean = lambda x: re.sub(r'[^a-z0-9]','',x.lower())
        if clean(phrase) in clean(text):
            return l,t,r,b
    return None


CALIBRATION = ROOT / 'reconnect_coordinates.json'
POINT_NAMES = ('accept', 'join_ark', 'session_filter', 'filter_option', 'join_last_session')
coordinates = None


def load_coordinates():
    data = json.loads(CALIBRATION.read_text(encoding='utf-8'))
    w, h = data['resolution']
    if not all(type(v) is int and v > 0 for v in (w,h,data['monitor'])):
        raise ValueError('Invalid monitor or resolution')
    if data['session_filter'] != SESSION_FILTER:
        raise ValueError('Session filter changed; run --setup again')
    for name in POINT_NAMES:
        x,y = data['points'][name]
        if not (type(x) is int and type(y) is int and 0 <= x < w and 0 <= y < h):
            raise ValueError(f'Invalid point: {name}')
    return data


def setup_coordinates():
    setup_key = os.getenv('RECONNECT_SETUP_KEY', 'F1').strip().upper()
    if not re.fullmatch(r'F(?:[1-9]|1[0-9]|2[0-4])', setup_key):
        raise SystemExit('RECONNECT_SETUP_KEY must be F1 through F24')
    setup_vk = 0x70 + int(setup_key[1:]) - 1
    factory = getattr(mss, 'MSS', None) or mss.mss
    with factory() as sct:
        for i, mon in enumerate(sct.monitors[1:], 1):
            print(f"Monitor {i}: {mon}")
        index = int(input('ARK monitor number: ') if CAPTURE_MONITOR == 'auto' else CAPTURE_MONITOR)
        if not 1 <= index < len(sct.monitors):
            raise ValueError('Invalid monitor')
        mon = sct.monitors[index]
        points = {}
        print(f'Setup sends no inputs. Navigate manually. Hover over each target and press {setup_key}; then click manually to advance. Esc cancels.')
        prompts = ('Accept on network failure', 'Join ARK actual clickable area', 'Session filter dropdown', f'Expanded dropdown option: {SESSION_FILTER}', 'Join Last Played Session')
        user32 = ctypes.windll.user32
        for name, prompt in zip(POINT_NAMES, prompts):
            print(f'Hover over {prompt}, then press {setup_key}.', flush=True)
            while True:
                if user32.GetAsyncKeyState(0x1B) & 0x8000:
                    raise KeyboardInterrupt
                if not user32.GetAsyncKeyState(setup_vk) & 0x8000:
                    break
                time.sleep(.05)
            while True:
                if user32.GetAsyncKeyState(0x1B) & 0x8000:
                    raise KeyboardInterrupt
                if user32.GetAsyncKeyState(setup_vk) & 0x8000:
                    x,y = win32gui.GetCursorPos()
                    x,y = x-mon['left'],y-mon['top']
                    if 0 <= x < mon['width'] and 0 <= y < mon['height']:
                        points[name] = [x,y]
                        print(f'Saved {name}: {x}, {y}', flush=True)
                        break
                    print(f'Cursor outside selected monitor; release {setup_key} and retry.', flush=True)
                    while user32.GetAsyncKeyState(setup_vk) & 0x8000:
                        time.sleep(.05)
                time.sleep(.05)
        data = dict(monitor=index, resolution=[mon['width'],mon['height']], session_filter=SESSION_FILTER, points=points)
        tmp = CALIBRATION.with_suffix('.tmp')
        tmp.write_text(json.dumps(data, indent=2), encoding='utf-8')
        tmp.replace(CALIBRATION)
        print(f'Calibration saved to {CALIBRATION}')


def reconnect_action(state, lines, img, browser_age, index):
    if state == 'game':
        return 'key', OPEN_TRIBE_LOG_KEY
    h,w = img.shape[:2]
    if not coordinates or coordinates['monitor'] != index or coordinates['resolution'] != [w,h]:
        log.warning('Reconnect paused: monitor/resolution differs from calibration; run --setup')
        return None
    def point(name, kind='click'):
        x,y = coordinates['points'][name]
        return kind, (x,y,x,y)
    if state == 'failure':
        return point('accept')
    if state == 'menu':
        return point('join_ark')
    if state == 'browser':
        choices = ('player dedicated arks','unofficial pc sessions','non dedicated arks','favorites')
        selected = next((p for p in choices if browser_label(img,(.162,.865,.279,.892),p)),None)
        rows = [(p,locate(lines,p)) for p in choices]
        expanded = [(p,box) for p,box in rows if box and box[0]<w*.31 and box[1]>h*.892]
        if expanded:
            if any(p == SESSION_FILTER for p,box in expanded):
                return point('filter_option')
            log.info('Reconnect browser: dropdown detected but target not verified')
            return None
        log.info('Reconnect browser: selected=%s target=%s age=%.1fs',selected,SESSION_FILTER,browser_age)
        if selected is None:
            return None
        if selected != SESSION_FILTER:
            return point('session_filter')
        if browser_age < SERVER_SEARCH_WAIT:
            return None
        # Require the join label to appear; use calibration only for clicking.
        x,y = coordinates['points']['join_last_session']
        bounds = (max(0,x/w-.15), max(0,y/h-.035), min(1,x/w+.15), min(1,y/h+.035))
        if not (locate(lines, 'join last played session') or browser_label(img,bounds,'join last played session')):
            log.info('Reconnect browser: waiting for Join Last Played Session label')
            return None
        return point('join_last_session', 'join')
    if state == 'game':
        return 'key', OPEN_TRIBE_LOG_KEY
    return None


class ReconnectController:
    def __init__(self):
        self.state = None
        self.count = 0
        self.since = time.monotonic()
        self.next_action = 0
        self.loading_until = 0
        self.active = False
        self.last_plan = None
        self.confirmed_outage = False
        self.visual_monitor = None
        self.next_key = 0

    def reset(self):
        self.__init__()

    def tick(self, preferred=None, captured=None):
        if captured is not None:
            index,img,_,lines = captured
            state = reconnect_state(lines, img)
            visual = (index,img,lines,state)
        else:
            visual = reconnect_visual_frame(preferred)
        if visual is None:
            if self.state != 'game':
                self.count = 0
            else:
                log.info('Reconnect game: HUD temporarily unreadable; waiting for fresh recognition')
            if self.active and self.state != 'game':
                log.info('Reconnect: screen unknown; last recognized=%s; waiting for HUD or menu', self.state)
            # Unknown OCR is not a confirmed screen transition.
            return
        index, img, lines, state = visual
        now = time.monotonic()
        if state == 'unknown':
            if self.state in ('failure','menu','browser') and not self.loading_until:
                log.info('Reconnect: waiting for known menu transition')
                return
            if now < self.next_key:
                return
            self.next_key = now + TRIBE_LOG_KEY_RETRY
            log.info('Tribe log missing: attempting guarded key %s without HUD recognition', OPEN_TRIBE_LOG_KEY)
            if RECONNECT_DRY_RUN:
                log.info('Reconnect DRY RUN: key %s', OPEN_TRIBE_LOG_KEY)
                return
            frame = foreground_game_frame(index)
            if frame is None:
                return
            fresh = anchor_pass(frame[3]) + ocr_ui(frame[3])
            observed = reconnect_state(fresh)
            if observed not in ('unknown','game') or detect_region(frame[3], fresh) is not None or locate(fresh, 'tribe log') is not None:
                log.info('Tribe log key suppressed: fresh screen=%s', observed)
                return
            if win32gui.GetForegroundWindow() != frame[0]:
                return
            try:
                keys.keyDown(OPEN_TRIBE_LOG_KEY)
                try:
                    time.sleep(TRIBE_LOG_KEY_HOLD)
                finally:
                    keys.keyUp(OPEN_TRIBE_LOG_KEY)
                log.info('Tribe log key sent; checking for logs before retry')
            except Exception:
                log.exception('Tribe log fallback key failed')
            return
        if state != self.state or index != self.visual_monitor:
            self.visual_monitor = index
            self.state, self.count, self.since = state, 1, now
            self.last_plan = None
            self.next_action = 0
            log.info('Reconnect state: %s', state)
        else:
            self.count += 1
        if state == 'logs':
            log.info('Reconnect: tribe log visible; suppressing keyboard input')
            return
        if state in ('failure','menu','browser','game'):
            self.active = True
        if self.active and self.count >= 2 and state in ('failure', 'menu', 'browser'):
            self.confirmed_outage = True
        if not self.active or self.count < 2 or now < self.next_action:
            if state == 'game':
                log.info('Reconnect game: active=%s confirmations=%d cooldown=%.1fs', self.active, self.count, max(0, self.next_action-now))
            return
        if state == 'game' and now < self.next_key:
            log.info('Reconnect game: waiting %.1fs before retrying tribe log key', self.next_key-now)
            return
        if self.loading_until and now < self.loading_until and state not in ('failure','game'):
            return
        action = reconnect_action(state, lines, img, now-self.since, index)
        if action is None:
            if state == 'game':
                log.warning('Reconnect game: no keyboard action planned')
            return
        kind, value = action
        if state == 'game':
            log.info('Reconnect game: tribe log closed; planned key=%s', value)
        if RECONNECT_DRY_RUN:
            if action != self.last_plan:
                log.info('Reconnect DRY RUN: %s %s', kind, value)
                self.last_plan = action
            return
        frame = foreground_game_frame(index)
        if frame is None:
            log.info('Reconnect input paused: ARK ownership not verified; detected state=%s', state)
            return
        # Recheck the current screen after ownership verification.
        for attempt in range(RECONNECT_VERIFY_RETRIES + 1):
            fresh_lines = anchor_pass(frame[3])
            fresh_state = reconnect_state(fresh_lines)
            if fresh_state == 'unknown' or state == 'browser':
                fresh_lines += ocr_ui(frame[3])
                fresh_state = reconnect_state(fresh_lines, frame[3])
            if fresh_state != 'unknown' or attempt == RECONNECT_VERIFY_RETRIES:
                break
            log.info('Reconnect verification: OCR unknown; retrying immediately (%d/%d)', attempt+1, RECONNECT_VERIFY_RETRIES)
            time.sleep(.05)
            frame = foreground_game_frame(index)
            if frame is None:
                return
        if fresh_state != state:
            log.info("Reconnect input paused: screen changed during verification (expected=%s, observed=%s)", state, fresh_state)
            return
        fresh_action = reconnect_action(state, fresh_lines, frame[3], now-self.since, index)
        if fresh_action is None or fresh_action != action:
            log.info("Reconnect input paused: action changed during verification")
            return
        kind, value = fresh_action
        if win32gui.GetForegroundWindow() != frame[0]:
            log.info('Input guard: foreground changed before input')
            return
        if kind == 'key':
            log.info('Reconnect input: sending key %s (hold %.2fs)', value, TRIBE_LOG_KEY_HOLD)
            self.next_key = time.monotonic() + TRIBE_LOG_KEY_RETRY
            success = False
            try:
                down = keys.keyDown(value)
                try:
                    time.sleep(TRIBE_LOG_KEY_HOLD)
                finally:
                    up = keys.keyUp(value)
                success = down is not False and up is not False
            except Exception:
                log.exception('Reconnect keyboard input failed')
            if success:
                log.info('Reconnect key sent; waiting for tribe log recognition before retry')
        else:
            success = click(frame, value)
        if success:
            log.info('Reconnect action: %s %s', kind, value)
            self.next_action = time.monotonic() + (RECONNECT_INTERVAL if kind == 'join' else TRIBE_LOG_KEY_RETRY if kind == 'key' else RECONNECT_ACTION_DELAY)
            if kind == 'join':
                self.loading_until = now + LOADING_TIMEOUT
            elif state == 'failure':
                self.loading_until = 0
            elif state == 'browser':
                self.since = now
            self.count = 0
        else:
            log.warning('Reconnect input not sent; retrying after %.2f seconds', RECONNECT_ACTION_DELAY)
            self.next_action = time.monotonic() + RECONNECT_ACTION_DELAY


class Logger(discord.Client):
    def __init__(self):
        super().__init__(intents=discord.Intents.default(), allowed_mentions=discord.AllowedMentions.none())
        self.seen = set()
        self.floor = configured_floor()
        self.history_min = None
        self.high_water = None
        self.event_index = defaultdict(set)
        self.previous_events = []
        self.previous = Counter()
        self.last_alert = 0
        self.last_refresh = 0
        self.loading_until = 0
        self.last_action = 0
        self.last_debug = 0
        self.channel = None
        self.synced = False
        self.send_lock = asyncio.Lock()
        self.region = None
        self.region_shape = None
        self.region_checked = 0
        self.region_failures = 0
        self.reconnect = ReconnectController()
        self.status_message = None
        self.status_text = None
        self.status_update_at = 0

    async def setup_hook(self):
        self.worker = asyncio.create_task(self.monitor())

    def ingest(self, message):
        if message.channel.id != CHANNEL_ID or self.user is None or message.author.id != self.user.id:
            return
        # Read both V2.7 ANSI messages and legacy V2.4–V2.6 embeds.
        records = []
        match = ANSI_MESSAGE.search(message.content or "")
        if match:
            records.append((match[2], ANSI_ESCAPE.sub("", match[1])))
        for embed in message.embeds:
            match = FOOTER.fullmatch(embed.footer.text or "")
            if match:
                records.append((match[1], embed.description or ""))
        for digest, description in records:
            if digest:
                self.seen.add(digest)
            for event in parse_events(description, history=True):
                key = event_key(event)
                self.history_min = key if self.history_min is None else min(self.history_min, key)
                self.high_water = key if self.high_water is None else max(self.high_water, key)
                self.seen.add(event.digest)
                self.event_index[(event.day, event.stamp)].add(comparable(event.content))
            if message.mention_everyone:
                self.last_alert = max(self.last_alert, message.created_at.timestamp())

    async def on_message(self, message):
        self.ingest(message)

    async def on_disconnect(self):
        self.synced = False

    async def on_ready(self):
        log.info('Connected as %s', self.user)
        self.synced = False

    async def sync(self, limit):
        async for message in self.channel.history(limit=limit):
            self.ingest(message)

    def is_duplicate(self, event):
        if event.digest in self.seen:
            return True
        body = comparable(event.content)
        return any(similarity(body, old) >= DUPLICATE_SIMILARITY
                   for old in self.event_index.get((event.day, event.stamp), ()))

    async def deliver(self, event, *, historical=False):
        async with self.send_lock:
            digest = event.digest
            if before_floor(event, self.floor) or self.is_duplicate(event):
                return
            await asyncio.sleep(random.uniform(0.5, 3))
            if not self.is_ready() or not self.synced:
                return
            await self.sync(100)
            if before_floor(event, self.floor) or self.is_duplicate(event):
                return
            label, color, alert = severity(event)
            ping = (alert and not historical
                    and (self.high_water is None or event_key(event) >= self.high_water)
                    and time.time()-self.last_alert >= ALERT_COOLDOWN)
            content = ansi_message(event, ping)
            if len(content.encode('utf-16-le')) // 2 > 2000:
                log.warning('Skipping oversized ANSI event: %s', digest)
                return
            msg = await self.channel.send(content=content, nonce=digest[:25],
                allowed_mentions=discord.AllowedMentions(everyone=ping, users=False, roles=False, replied_user=False))
            self.ingest(msg)
            self.seen.add(digest)
            self.event_index[(event.day, event.stamp)].add(comparable(event.content))
            log.info('Delivered %s', event.message)

    async def reconnect_status(self, *, recovered=False):
        # Dry runs must not announce a real outage. One message per local incident.
        if not RECONNECT_STATUS or RECONNECT_DRY_RUN or not AUTO_RECONNECT:
            return
        if recovered:
            if self.status_message is None:
                return
            text = "🟢 Logging resumed: Server reconnected and tribe logs verified."
        else:
            if not self.reconnect.confirmed_outage and self.status_message is None:
                return
            stages = {
                'failure': 'Trying to reconnect to server.',
                'menu': 'Navigating to server browser.',
                'browser': 'Waiting for server / attempting to rejoin.',
                'game': 'Reopening tribe logs.',
                'unknown': 'Waiting for game to load or a recognized screen.',
            }
            text = "🟠 Logging interrupted: " + stages.get(self.reconnect.state, stages['unknown'])
        if text == self.status_text:
            return
        now = time.monotonic()
        if not recovered and now - self.status_update_at < 10:
            return
        try:
            if self.status_message is None:
                self.status_message = await self.channel.send(text, allowed_mentions=discord.AllowedMentions.none())
            else:
                await self.status_message.edit(content=text, allowed_mentions=discord.AllowedMentions.none())
            self.status_text = text
            self.status_update_at = now
            if recovered:
                self.status_message = None
                self.status_text = None
                self.status_update_at = 0
        except discord.NotFound:
            # Deleted status message: allow a replacement on the next outage scan.
            self.status_message = None
            self.status_text = None
        except discord.HTTPException:
            log.exception('Reconnect status update failed; monitoring continues')

    async def step(self):
        frame = await asyncio.to_thread(capture, getattr(self, 'monitor_index', None), AUTO_RECONNECT)
        if frame is None or frame[2] is None:
            self.previous.clear()
            self.previous_events = []
            self.region = None
            log.info('Waiting for ARK tribe log on selected monitor(s)')
            if AUTO_RECONNECT:
                await asyncio.to_thread(self.reconnect.tick, getattr(self, 'monitor_index', None), frame)
                await self.reconnect_status()
            return
        index, img, self.region, anchors = frame
        if getattr(self, 'monitor_index', None) != index:
            self.previous.clear()
            self.previous_events = []
        self.monitor_index = index
        if DEBUG:
            folder = ROOT/'debug'; folder.mkdir(exist_ok=True)
            cv2.imwrite(str(folder/'latest.png'), img)
            (folder/'anchors.txt').write_text(repr(anchors)+'\nRegion: '+repr(self.region), encoding='utf-8')
        if self.region is not None:
            self.loading_until = 0
            text = await asyncio.to_thread(read_logs, img, self.region)
            if DEBUG:
                (ROOT/'debug'/'logs.txt').write_text(text, encoding='utf-8') if (ROOT/'debug').exists() else None
            events = {e.digest:e for e in parse_events(text)}
            self.region_failures = 0 if events else self.region_failures+1
            if DEBUG:
                (ROOT/'debug'/'parsed_events.txt').write_text('\n'.join(e.message for e in events.values()),encoding='utf-8')
            current = Counter()
            for d, event in events.items():
                counts = [count for old, count in self.previous_events
                          if (old.day, old.stamp) == (event.day, event.stamp)
                          and similarity(comparable(old.content), comparable(event.content)) >= DUPLICATE_SIMILARITY]
                current[d] = 1 + max(counts, default=0)
            self.previous_events = [(event, current[d]) for d, event in events.items()]
            self.previous = current
            log.info("OCR: %d chars, %d parsed events, %d confirmed, %d already sent", len(text), len(events), sum(v >= OCR_CONFIRMATIONS for v in current.values()), sum(self.is_duplicate(e) for e in events.values()))
            confirmed = [e for e in events.values() if current[e.digest] >= OCR_CONFIRMATIONS]
            if self.high_water is not None:
                max_day = self.high_water[0] + 100
                suspect = [e for e in confirmed if e.day > max_day]
                for e in suspect:
                    log.warning('Quarantined suspicious day jump: %s', e.message)
                confirmed = [e for e in confirmed if e.day <= max_day]
            if not confirmed:
                return
            self.reconnect.reset()
            await self.reconnect_status(recovered=True)
            # Freeze the floor once; scrolling must never lower it.
            if self.floor is None:
                self.floor = min(map(event_key, confirmed))
                log.info('Initial log cutoff: Day %d, %s', *self.floor)
            historical = self.high_water is None
            batch_water = self.high_water
            skipped = sum(before_floor(e, self.floor) for e in confirmed)
            if skipped:
                log.info('Skipped %d events older than cutoff Day %d, %s', skipped, *self.floor)
            for event in sorted(confirmed, key=event_key):
                if not before_floor(event, self.floor):
                    await self.deliver(event, historical=historical or (batch_water is not None and event_key(event) < batch_water))
            return
    async def monitor(self):
        await self.wait_until_ready()
        while not self.is_closed():
            try:
                await self.wait_until_ready()
                if not self.synced:
                    self.channel = await self.fetch_channel(CHANNEL_ID)
                    await self.sync(HISTORY_LIMIT)
                    if self.floor is None and self.history_min is not None:
                        self.floor = self.history_min
                    if self.floor is not None:
                        log.info('Log cutoff: Day %d, %s', *self.floor)
                    self.synced = True
                    log.info('Loaded %d event hashes', len(self.seen))
                await self.step()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception('Monitoring error; retrying')
                await asyncio.sleep(5)
            await asyncio.sleep(RECONNECT_SCAN_INTERVAL if AUTO_RECONNECT and self.region is None else SCAN_INTERVAL)


def main():
    global coordinates
    parser = argparse.ArgumentParser()
    parser.add_argument('-setup', '--setup', action='store_true', help='Record reconnect click coordinates')
    args = parser.parse_args()
    try:
        ctypes.windll.user32.SetProcessDPIAware()
    except Exception:
        pass
    if args.setup:
        try:
            setup_coordinates()
        except KeyboardInterrupt:
            print('Setup cancelled; existing calibration unchanged.')
        return
    if AUTO_RECONNECT:
        try:
            coordinates = load_coordinates()
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise SystemExit(f'Reconnect calibration unavailable: {exc}. Run --setup first.')
    if not TOKEN or not CHANNEL_ID:
        raise SystemExit('Set DISCORD_TOKEN and CHANNEL_ID in .env')
    if not Path(pytesseract.pytesseract.tesseract_cmd).is_file():
        raise SystemExit('Tesseract executable not found; check TESSERACT_PATH')
    # Keep Windows coordinates consistent on scaled displays where supported.
    try:
        import ctypes
        ctypes.windll.user32.SetProcessDPIAware()
    except Exception:
        pass
    if AUTO_RECONNECT:
        if SESSION_FILTER not in ('player dedicated arks', 'unofficial pc sessions'):
            raise SystemExit('Invalid ARK_SESSION_FILTER')
        log.info('Microsoft Store ARK reconnect; dry run=%s; filter=%s; title=%r', RECONNECT_DRY_RUN, SESSION_FILTER, WINDOW_TITLE)
        log.info('Calibration loaded: monitor=%s resolution=%s points=%s', coordinates['monitor'], coordinates['resolution'], coordinates['points'])
    Logger().run(TOKEN)


if __name__ == '__main__':
    main()
