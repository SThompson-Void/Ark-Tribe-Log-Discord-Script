"""ARK Tribe Logger V2.10 - direct monitor capture."""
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
import win32gui
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent
load_dotenv(ROOT / '.env')
TOKEN = os.getenv('DISCORD_TOKEN', '')
CHANNEL_ID = int(os.getenv('CHANNEL_ID', '0'))
PROCESS_NAME = os.getenv('ARK_PROCESS_NAME', 'ShooterGame.exe')
CAPTURE_MONITOR = os.getenv('CAPTURE_MONITOR', 'auto').strip().lower()
WINDOW_TITLE = os.getenv('ARK_WINDOW_TITLE', 'ARK: Survival Evolved')
AUTO_RECONNECT = os.getenv('AUTO_RECONNECT', 'true').lower() == 'true'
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
BOUNDARY = re.compile(r"\b(?:Day|Dav|D ay)\s+[0-9OoIl|]+(?=\s*[,.:;]|\s+[0-9OoIl|])", re.I)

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


def capture(preferred=None):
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
    return None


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
    hwnd,x,y,_ = frame
    if win32gui.GetForegroundWindow() != hwnd:
        return False
    l,t,r,b = rect
    px, py = x+(l+r)//2, y+(t+b)//2
    if win32gui.GetAncestor(win32gui.WindowFromPoint((px, py)), 2) != hwnd:
        return False
    keys.click(px, py)
    return True


def button_enabled(img, rect):
    # PROVISIONAL heuristic: bright label pixels. Needs enabled/disabled samples.
    l,t,r,b = rect
    gray = cv2.cvtColor(img[t:b,l:r], cv2.COLOR_BGR2GRAY)
    return gray.size > 0 and float(np.percentile(gray, 90)) >= 175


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

    async def step(self):
        frame = await asyncio.to_thread(capture, getattr(self, 'monitor_index', None))
        if frame is None:
            self.previous.clear()
            self.previous_events = []
            self.region = None
            log.info('Waiting for ARK tribe log on selected monitor(s)')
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
            if not confirmed:
                return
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
            await asyncio.sleep(SCAN_INTERVAL)


def main():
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
        log.warning('Auto-reconnect disabled in V2.10: no verified game window for input')
    Logger().run(TOKEN)


if __name__ == '__main__':
    main()
