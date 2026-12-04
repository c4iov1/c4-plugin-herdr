#!/usr/bin/env python3
"""Herdr media viewer.

`viewer.py launch` runs as a plugin action: it remembers which pane was focused
and opens the `viewer` popup. `viewer.py view` runs inside the popup: it scans
that pane's recent output for image/GIF/video paths and shows them.

Rendering:
  * still images: kitty graphics protocol (rendered by Herdr), scaled with Pillow
  * GIF animation: kitty images too. Herdr only redraws a placement smoothly the
  first time an image id is shown, so every frame is sent as a brand-new image id
  on top (rising z) and old ones are freed a couple of frames later.
  * video: poster frame from Quick Look (macOS); playback with mpv if installed
"""
import base64
import fcntl
import io
import json
import os
import re
import select
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import termios
import time
import tty

HERDR = os.environ.get("HERDR_BIN_PATH", "herdr")
PLUGIN_ID = os.environ.get("HERDR_PLUGIN_ID", "c4.media-viewer")

IMAGE_EXT = {"png", "jpg", "jpeg", "webp", "bmp", "tif", "tiff", "svg", "heic"}
GIF_EXT = {"gif"}
VIDEO_EXT = {"mp4", "mov", "m4v", "webm", "mkv", "avi"}
ALL_EXT = IMAGE_EXT | GIF_EXT | VIDEO_EXT

# A path-ish token ending in a media extension. Quoted/backticked paths may contain spaces.
_EXT = "|".join(sorted(ALL_EXT, key=len, reverse=True))
PATH_RE = re.compile(
    r"""[`'"]([^`'"\n]+?\.(?:%s))[`'"]"""  # quoted
    r"""|((?:file://)?[^\s`'"()<>\[\]{}|,;]+?\.(?:%s))(?=$|[\s`'"()<>\[\]{}|,;:])""" % (_EXT, _EXT),
    re.IGNORECASE,
)


# ---------------------------------------------------------------- logging

LOG_PATH = os.path.join(os.environ.get("HERDR_PLUGIN_STATE_DIR") or tempfile.gettempdir(),
                        "media-viewer.log")


def log(*parts):
    try:
        with open(LOG_PATH, "a") as f:
            f.write(time.strftime("%H:%M:%S ") + " ".join(str(p) for p in parts) + "\n")
    except OSError:
        pass


# ---------------------------------------------------------------- herdr helpers

def herdr(*args):
    try:
        res = subprocess.run([HERDR, *args], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return res.stdout if res.returncode == 0 else None


def herdr_json(*args):
    out = herdr(*args)
    try:
        return json.loads(out) if out else None
    except json.JSONDecodeError:
        return None


def find_key(obj, key):
    """Depth-first search for the first value stored under `key`."""
    if isinstance(obj, dict):
        if obj.get(key):
            return obj[key]
        children = obj.values()
    elif isinstance(obj, list):
        children = obj
    else:
        return None
    for child in children:
        found = find_key(child, key)
        if found:
            return found
    return None


def source_pane_id():
    pid = os.environ.get("MEDIA_VIEWER_SOURCE_PANE") or os.environ.get("HERDR_PANE_ID")
    if pid:
        return pid
    try:
        ctx = json.loads(os.environ.get("HERDR_PLUGIN_CONTEXT_JSON", "") or "{}")
    except json.JSONDecodeError:
        ctx = {}
    pid = find_key(ctx, "pane_id")
    if pid:
        return pid
    panes = find_key(herdr_json("pane", "list"), "panes") or []
    for pane in panes:
        if pane.get("focused"):
            return pane.get("pane_id")
    return None


def pane_info(pane_id):
    return find_key(herdr_json("pane", "get", pane_id), "pane") or {}


def git_worktrees(cwd):
    """Every worktree of the git repository containing cwd (agents often work in one)."""
    try:
        res = subprocess.run(["git", "-C", cwd, "worktree", "list", "--porcelain"],
                             capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        return []
    return [line[len("worktree "):] for line in res.stdout.splitlines()
            if line.startswith("worktree ")]


def pane_cwds(pane):
    """Directories relative paths are resolved against, most likely first."""
    bases = [d for d in (pane.get("foreground_cwd"), pane.get("cwd")) if d]
    for d in list(bases):
        bases += git_worktrees(d)
    return list(dict.fromkeys(bases))


def read_visible(pane_id, pane):
    """Text currently on screen in the pane.

    Uses unwrapped lines so long paths are not split; asking for as many logical
    lines as there are screen rows always covers the whole visible area.
    """
    rows = (pane.get("scroll") or {}).get("viewport_rows") or 60
    return herdr("pane", "read", pane_id, "--source", "recent-unwrapped", "--lines", str(rows)) or ""


# A user prompt in Claude Code's transcript starts at column 0 with "❯ " (or "> ").
PROMPT_RE = re.compile(r"^(?:❯|>) ?\S")
RULE_RE = re.compile(r"^─{10,}")


def last_reply(text):
    """Agent output after the user's last prompt, or None if no prompt is found.

    The live input box at the bottom (rule, "❯ ...", rule) is dropped first so a
    half-typed prompt is not mistaken for the last message.
    """
    lines = text.splitlines()
    for i in range(len(lines) - 1, 0, -1):
        if lines[i].startswith(("❯", ">")) and RULE_RE.match(lines[i - 1]):
            lines = lines[:i - 1]
            break
    for i in range(len(lines) - 1, -1, -1):
        if PROMPT_RE.match(lines[i]):
            return "\n".join(lines[i + 1:])
    return None


def read_last_reply(pane_id, pane):
    """(text, scope): the agent's last reply as far as it is on screen, else the screen.

    Only the screen is read: asking Herdr for long history is slow and scrolls the
    agent pane while it loads.
    """
    screen = read_visible(pane_id, pane)
    reply = last_reply(screen)
    if reply is not None:
        return reply, "última resposta"
    return screen, "tela visível"


# ---------------------------------------------------------------- path discovery

# Claude Code prints attached/shown media as "[image] path (size)".
SHOWN_RE = re.compile(r"\[(?:image|video|gif|media)\]", re.IGNORECASE)


def extract_mentions(text):
    """[(raw path, shown)] in order of appearance; shown = on an "[image] ..." line."""
    out = []
    for line in text.splitlines():
        marker = SHOWN_RE.search(line)
        for m in PATH_RE.finditer(line):
            raw = (m.group(1) or m.group(2)).strip()
            if raw.startswith("file://"):
                raw = raw[len("file://"):]
            out.append((raw.rstrip(".:"), bool(marker and marker.start() < m.start())))
    return out


def extract_paths(text):
    """Media path candidates in order of appearance (raw strings)."""
    return [raw for raw, _ in extract_mentions(text)]


def resolve(raw, cwds):
    raw = os.path.expanduser(raw)
    if os.path.isabs(raw):
        return raw if os.path.isfile(raw) else None
    found = [c for c in (os.path.normpath(os.path.join(base, raw)) for base in cwds)
             if os.path.isfile(c)]
    return max(found, key=os.path.getmtime) if found else None


def find_media(text, cwds):
    """[(path, shown)] for existing files, de-duplicated by last mention.

    Ordered so the viewer (which opens the LAST item) lands on the newest media the
    agent actually showed ("[image] ..."); paths only cited in prose come before them.
    """
    last, shown = {}, {}
    for i, (raw, is_shown) in enumerate(extract_mentions(text)):
        path = resolve(raw, cwds)
        if path:
            last[path] = i
            shown[path] = shown.get(path, False) or is_shown
    return [(p, shown[p]) for p in sorted(last, key=lambda p: (shown[p], last[p]))]


def kind_of(path):
    ext = path.rsplit(".", 1)[-1].lower()
    return "gif" if ext in GIF_EXT else "video" if ext in VIDEO_EXT else "image"


# ---------------------------------------------------------------- terminal

out = sys.stdout


def w(s):
    out.write(s)


def term_size():
    try:
        rows, cols, xpx, ypx = struct.unpack("HHHH", fcntl.ioctl(1, termios.TIOCGWINSZ, b"\0" * 8))
    except OSError:
        cols, rows = shutil.get_terminal_size()
        xpx = ypx = 0
    if xpx and ypx and cols and rows:
        return cols, rows, xpx / cols, ypx / rows
    cw, ch = CELL_PX or (16, 32)  # oversampling is harmless; the terminal scales down
    return cols, rows, cw, ch


CELL_PX = None  # Herdr popups report no pixel size and do not answer CSI 16 t


def kitty(ctrl, payload=b""):
    b64 = base64.standard_b64encode(payload)
    if not b64:
        w(f"\x1b_G{ctrl};\x1b\\")
        return
    first = True
    while b64:
        part, b64 = b64[:4096], b64[4096:]
        c = (ctrl + "," if first else "") + f"m={1 if b64 else 0}"
        w(f"\x1b_G{c};{part.decode()}\x1b\\")
        first = False


def kitty_clear():
    kitty("a=d,d=A,q=2")


def at(row, col):
    w(f"\x1b[{row};{col}H")


# ---------------------------------------------------------------- rendering

_poster_dir = tempfile.mkdtemp(prefix="media-viewer-")


def quicklook_png(path):
    """Rasterize anything Quick Look understands (svg, heic, video poster)."""
    if not shutil.which("qlmanage"):
        return None
    subprocess.run(["qlmanage", "-t", "-s", "1600", "-o", _poster_dir, path],
                   capture_output=True, timeout=20)
    png = os.path.join(_poster_dir, os.path.basename(path) + ".png")
    return png if os.path.isfile(png) else None


_cache = {}
_next_id = [100]


def fresh_id():
    """Image ids are never reused: Herdr flickers or ignores re-placed ids."""
    _next_id[0] += 1
    return _next_id[0]


def fit(im, max_w, max_h):
    """RGBA copy fitted into max_w x max_h; pixel art is upscaled by whole multiples."""
    from PIL import Image
    im = im.convert("RGBA")
    iw, ih = im.size
    s = min(max_w / iw, max_h / ih)
    if s >= 1:
        k = max(1, int(s))
        return im.resize((iw * k, ih * k), Image.NEAREST)
    return im.resize((max(1, int(iw * s)), max(1, int(ih * s))), Image.LANCZOS)


def to_png(im):
    buf = io.BytesIO()
    im.save(buf, "PNG")
    return buf.getvalue(), im.size[0], im.size[1]


def gif_frames(path, max_w, max_h):
    """[(png, w, h)], [seconds] for every GIF frame, or None without Pillow."""
    key = ("gif", path, max_w, max_h)
    if key in _cache:
        return _cache[key]
    try:
        from PIL import Image, ImageSequence
    except ImportError:
        return None
    im = Image.open(path)
    frames, delays = [], []
    for fr in ImageSequence.Iterator(im):
        frames.append(to_png(fit(fr, max_w, max_h)))
        delays.append(max(fr.info.get("duration") or im.info.get("duration") or 100, 20) / 1000)
    _cache[key] = (frames, delays)
    return _cache[key]


def scaled_png(path, max_w, max_h):
    """PNG bytes fitted into max_w x max_h pixels, plus the final pixel size."""
    key = (path, max_w, max_h)
    if key in _cache:
        return _cache[key]
    try:
        from PIL import Image
    except ImportError:
        Image = None
    src = path
    ext = path.rsplit(".", 1)[-1].lower()
    if ext in VIDEO_EXT or ext in {"svg", "heic"} or (Image is None and ext != "png"):
        src = quicklook_png(path)
        if not src:
            return None
    if Image is None:
        data = open(src, "rb").read()
        iw, ih = struct.unpack(">II", data[16:24])
        s = min(max_w / iw, max_h / ih, 1)
        res = (data, int(iw * s), int(ih * s))
    else:
        im = Image.open(src)
        im.seek(0)
        res = to_png(fit(im, max_w, max_h))
    _cache[key] = res
    return res


def place(png, top, rows, cols, cw, ch, z=0):
    """Transmit png as a fresh image centred in the area; returns its id."""
    data, pw, ph = png
    c, r = max(1, round(pw / cw)), max(1, round(ph / ch))
    at(top + (rows - r) // 2, 1 + (cols - c) // 2)
    iid = fresh_id()
    kitty(f"a=T,f=100,i={iid},p=1,c={c},r={r},z={z},C=1,q=2", data)
    return iid


def draw_still(path, top, rows, cols, cw, ch):
    got = scaled_png(path, int(cols * cw), int(rows * ch))
    if not got:
        return False
    place(got, top, rows, cols, cw, ch)
    return True


class GifPlayer:
    """Plays GIF frames as kitty images: fresh id per frame, on top, old ones freed."""
    KEEP = 3  # images left alive underneath the newest one (2 hid every flicker in tests)

    def __init__(self, frames, delays, area):
        self.frames, self.delays, self.area = frames, delays, area
        self.i, self.z, self.live = 0, 0, []
        self.paused = False
        self.next_at = 0.0

    def show(self):
        top, rows, cols, cw, ch = self.area
        self.z += 1
        self.live.append(place(self.frames[self.i], top, rows, cols, cw, ch, z=self.z))
        while len(self.live) > self.KEEP:
            kitty(f"a=d,d=I,i={self.live.pop(0)},q=2")
        out.flush()
        self.next_at = time.time() + self.delays[self.i]

    def tick(self):
        if self.paused or len(self.frames) < 2 or time.time() < self.next_at:
            return
        self.i = (self.i + 1) % len(self.frames)
        self.show()

    def wait_time(self):
        if self.paused or len(self.frames) < 2:
            return 0.5
        return max(0.0, self.next_at - time.time())


# ---------------------------------------------------------------- viewer UI

KEYS_HELP = "←/→ anterior/próximo · l lista · espaço pausa/anima · c copia caminho · esc/q/clique fecha"


class Viewer:
    def __init__(self, items, pane_id, source=""):
        self.items = [p for p, _ in items]
        self.shown = {p for p, sh in items if sh}
        self.source = source
        self.idx = len(items) - 1  # newest mention
        self.pane_id = pane_id
        self.mode = "view"  # or "list"
        self.sel = self.idx
        self.player = None  # GifPlayer for the current GIF
        self.status = ""
        self.dirty = True

    # -- drawing
    def header(self, cols):
        path = self.items[self.idx]
        how = "mostrada pelo agente" if path in self.shown else "citada no texto"
        title = f" [{self.idx + 1}/{len(self.items)}] {os.path.basename(path)} · {how} "
        src = f" {self.source} " if self.source else ""
        at(1, 1)
        w("\x1b[2K\x1b[7m" + (title + src.rjust(max(0, cols - len(title))))[:cols].ljust(cols) + "\x1b[0m")
        at(2, 1)
        w("\x1b[2K\x1b[2m" + path[-cols:] + "\x1b[0m")

    def footer(self, rows, cols):
        at(rows, 1)
        text = self.status or KEYS_HELP
        w("\x1b[2K\x1b[2m" + text[:cols] + "\x1b[0m")

    def stop_anim(self):
        self.player = None

    def render(self):
        self.stop_anim()
        cols, rows, cw, ch = term_size()
        w("\x1b[0m\x1b[2J")
        kitty_clear()
        if self.mode == "list":
            self.render_list(rows, cols)
        else:
            self.render_view(rows, cols, cw, ch)
        out.flush()
        self.dirty = False

    def render_list(self, rows, cols):
        at(1, 1)
        w("\x1b[7m" + f" {len(self.items)} arquivos (* = mostrado pelo agente) — ↑/↓ escolhe · enter abre · l volta ".ljust(cols)[:cols] + "\x1b[0m")
        height = rows - 2
        start = max(0, min(self.sel - height // 2, len(self.items) - height))
        for line, i in enumerate(range(start, min(len(self.items), start + height))):
            at(2 + line, 1)
            mark = "\x1b[7m" if i == self.sel else ""
            tag = "*" if self.items[i] in self.shown else " "
            label = f"{i + 1:>3}.{tag}[{kind_of(self.items[i])}] {self.items[i]}"
            w(mark + label[-cols:].ljust(min(cols, len(label))) + "\x1b[0m")

    def render_view(self, rows, cols, cw, ch):
        path = self.items[self.idx]
        kind = kind_of(path)
        self.header(cols)
        top, area = 3, max(1, rows - 3)
        anim = gif_frames(path, int(cols * cw), int(area * ch)) if kind == "gif" else None
        if anim:
            self.player = GifPlayer(*anim, (top, area, cols, cw, ch))
            self.player.show()
        else:
            if not draw_still(path, top, area, cols, cw, ch):
                at(top + area // 2, 1)
                w(f"não foi possível renderizar {os.path.basename(path)}".center(cols))
            if kind == "video":
                self.status = self.status or (
                    "espaço reproduz (mpv)" if shutil.which("mpv")
                    else "vídeo: só o poster — instale o mpv para reproduzir: brew install mpv")
        self.footer(rows, cols)

    def play_video(self):
        if not shutil.which("mpv"):
            return
        self.stop_anim()
        kitty_clear()
        w("\x1b[2J")
        out.flush()
        restore_tty()
        subprocess.run(["mpv", "--vo=tct", "--really-quiet", "--loop-file=inf",
                        self.items[self.idx]])
        setup_tty()
        self.dirty = True

    # -- input
    def go(self, delta):
        self.idx = (self.idx + delta) % len(self.items)
        self.sel = self.idx
        self.status = ""
        self.dirty = True

    def handle(self, key):
        """Return False to quit."""
        if key in ("esc", "q", "click"):
            if key == "esc" and self.mode == "list":
                self.mode, self.dirty = "view", True
                return True
            return False
        if self.mode == "list":
            if key in ("up", "k", "wheel-up"):
                self.sel = max(0, self.sel - 1)
            elif key in ("down", "j", "wheel-down"):
                self.sel = min(len(self.items) - 1, self.sel + 1)
            elif key in ("enter", "l", "tab"):
                if key == "enter":
                    self.idx = self.sel
                self.mode = "view"
            self.dirty = True
            return True
        if key in ("left", "h", "wheel-up", "up"):
            self.go(-1)
        elif key in ("right", "wheel-down", "down"):
            self.go(1)
        elif key in ("l", "tab"):
            self.mode, self.sel, self.dirty = "list", self.idx, True
        elif key == "space":
            if kind_of(self.items[self.idx]) == "video":
                self.play_video()
            elif self.player:
                self.player.paused = not self.player.paused
                self.player.next_at = time.time()
        elif key == "c":
            path = self.items[self.idx]
            for tool in (["pbcopy"], ["wl-copy"], ["xclip", "-selection", "clipboard"]):
                if shutil.which(tool[0]):
                    subprocess.run(tool, input=path.encode())
                    self.status = f"copiado: {path}"
                    break
            self.dirty = True
        elif key.isdigit() and key != "0" and int(key) <= len(self.items):
            self.idx = self.sel = int(key) - 1
            self.dirty = True
        return True


# ---------------------------------------------------------------- tty plumbing

_saved_attrs = None


def setup_tty():
    global _saved_attrs
    fd = sys.stdin.fileno()
    _saved_attrs = termios.tcgetattr(fd)
    tty.setraw(fd)
    # Raw input, but keep output post-processing so a bare "\n" (e.g. from a child process
    # separator) also returns the carriage; otherwise rows draw as a staircase.
    attrs = termios.tcgetattr(fd)
    attrs[1] |= termios.OPOST | termios.ONLCR
    termios.tcsetattr(fd, termios.TCSANOW, attrs)
    # alt screen, hide cursor, mouse press reporting (SGR)
    w("\x1b[?1049h\x1b[?25l\x1b[?1000h\x1b[?1006h")
    out.flush()


def restore_tty():
    w("\x1b[?1000l\x1b[?1006l\x1b[?25h\x1b[?1049l")
    out.flush()
    if _saved_attrs:
        termios.tcsetattr(sys.stdin.fileno(), termios.TCSADRAIN, _saved_attrs)


SEQS = {"[A": "up", "[B": "down", "[C": "right", "[D": "left", "OA": "up", "OB": "down",
        "OC": "right", "OD": "left"}


def read_keys(timeout):
    """Yield decoded keys available within `timeout` seconds."""
    fd = sys.stdin.fileno()
    r, _, _ = select.select([fd], [], [], timeout)
    if not r:
        return []
    data = os.read(fd, 1024).decode("utf-8", "ignore")
    while data.endswith("\x1b") or re.search(r"\x1b\[[?>=<0-9;:]*$", data):
        more = os.read(fd, 1024) if select.select([fd], [], [], 0.05)[0] else b""
        if not more:
            break
        data += more.decode("utf-8", "ignore")
    log("keys raw", repr(data))
    keys, i = [], 0
    while i < len(data):
        ch = data[i]
        if ch == "\x1b":
            rest = data[i + 1:]
            m = re.match(r"\[<(\d+);\d+;\d+([Mm])", rest)
            if m:
                btn, kind = int(m.group(1)), m.group(2)
                if kind == "M":
                    keys.append({64: "wheel-up", 65: "wheel-down"}.get(btn, "click" if btn < 3 else ""))
                i += 1 + m.end()
                continue
            m = re.match(r"[P_\]].*?(?:\x1b\\|\x07)", rest, re.S)
            if m:  # DCS / APC / OSC reply (e.g. kitty graphics ack): ignore
                i += 1 + m.end()
                continue
            m = re.match(r"\[(\d+)(?:;[\d:]*)?u", rest)
            if m:  # kitty keyboard protocol (CSI code ; mods u)
                code = int(m.group(1))
                keys.append({27: "esc", 13: "enter", 9: "tab", 32: "space"}.get(code, chr(code)))
                i += 1 + m.end()
                continue
            if rest[:2] in SEQS:
                keys.append(SEQS[rest[:2]])
                i += 3
                continue
            m = re.match(r"\[[?>=<]?[0-9;:]*[ -/]*[@-~]", rest)
            if m:  # other CSI sequence (incl. terminal replies): ignore
                i += 1 + m.end()
                continue
            keys.append("esc")
            i += 1
            continue
        keys.append({"\r": "enter", "\n": "enter", " ": "space", "\t": "tab",
                     "\x03": "q"}.get(ch, ch))
        i += 1
    return [k for k in keys if k]


# ---------------------------------------------------------------- entrypoints

def cmd_launch():
    pane = source_pane_id()
    args = ["plugin", "pane", "open", "--plugin", PLUGIN_ID, "--entrypoint", "viewer", "--focus"]
    if pane:
        args += ["--env", f"MEDIA_VIEWER_SOURCE_PANE={pane}"]
    os.execvp(HERDR, [HERDR, *args])


def message_and_wait(msg):
    print(f"\n  {msg}\n\n  (qualquer tecla fecha)")
    fd = sys.stdin.fileno()
    attrs = termios.tcgetattr(fd)
    try:
        tty.setraw(fd)
        select.select([fd], [], [], 15)
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, attrs)


def cmd_view():
    pane = source_pane_id()
    log("view: source pane", pane, "env pane", os.environ.get("MEDIA_VIEWER_SOURCE_PANE"),
        "HERDR_PANE_ID", os.environ.get("HERDR_PANE_ID"))
    log("view: context", os.environ.get("HERDR_PLUGIN_CONTEXT_JSON", "")[:2000])
    if not pane:
        return message_and_wait("Não encontrei o painel de origem.")
    info = pane_info(pane)
    text, scope = read_last_reply(pane, info)
    items = find_media(text, pane_cwds(info))
    if any(shown for _, shown in items):  # what the agent sent; cited paths are noise then
        items = [it for it in items if it[1]]
    log("view: scope", scope, "cwds", pane_cwds(info), "text chars", len(text), "candidates",
        extract_paths(text), "items", items, "size", term_size())
    if not items:
        return message_and_wait(f"Nenhuma imagem, GIF ou vídeo na {scope} do painel {pane}.")
    run_viewer(items, pane, f"{scope} · {source_label(pane, info)}")


def source_label(pane_id, pane):
    """'pane w1A:pT · tab-label · claude' for the popup header."""
    try:
        ctx = json.loads(os.environ.get("HERDR_PLUGIN_CONTEXT_JSON", "") or "{}")
    except json.JSONDecodeError:
        ctx = {}
    same = ctx.get("focused_pane_id") == pane_id
    parts = [f"painel {pane_id}",
             ctx.get("tab_label") if same else None,
             (ctx.get("focused_pane_agent") if same else None) or pane.get("agent")]
    return " · ".join(p for p in parts if p)


def run_viewer(items, pane=None, source=""):
    viewer = Viewer(items, pane, source)
    resized = []
    signal.signal(signal.SIGWINCH, lambda *_: resized.append(1))
    setup_tty()
    try:
        while True:
            if resized:
                resized.clear()
                _cache.clear()
                viewer.dirty = True
            if viewer.dirty:
                viewer.render()
            if viewer.player:
                viewer.player.tick()
            keys = read_keys(min(0.2, viewer.player.wait_time()) if viewer.player else 0.2)
            if any(not viewer.handle(k) for k in keys):
                break
    finally:
        viewer.stop_anim()
        kitty_clear()
        restore_tty()
        shutil.rmtree(_poster_dir, ignore_errors=True)


def cmd_scan(pane):
    """Debug helper: list media paths visible in a pane."""
    info = pane_info(pane)
    text, scope = read_last_reply(pane, info)
    print(f"# {scope}")
    for p, shown in find_media(text, pane_cwds(info)):
        print(("* " if shown else "  ") + p)


if __name__ == "__main__":
    mode = sys.argv[1] if len(sys.argv) > 1 else "view"
    if mode == "launch":
        cmd_launch()
    elif mode == "open":  # viewer.py open FILE... (straight from a shell)
        run_viewer([(os.path.abspath(p), True) for p in sys.argv[2:] if os.path.isfile(p)]
                   or sys.exit("no files"))
    elif mode == "scan":
        cmd_scan(sys.argv[2] if len(sys.argv) > 2 else source_pane_id())
    else:
        cmd_view()
