#!/usr/bin/env python3
"""DeckPilot - assign scripts and apps to Elgato Stream Deck buttons on Linux.

    deckpilot.py run      # background service: drives the deck, runs commands
    deckpilot.py config   # GUI to assign a label, command, icon and colour to each key

Config lives in ~/.config/deckpilot/config.json. The service reloads it
automatically whenever it changes, so edits in the GUI show up straight away.
"""
import ctypes
import json
import os
import re
import shlex
import socket
import struct
import subprocess
import sys
import threading
import time
from pathlib import Path

CONFIG_DIR = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "deckpilot"
CONFIG_FILE = CONFIG_DIR / "config.json"
DEVICE_FILE = CONFIG_DIR / "device.json"  # written by the service to tell the GUI about the deck

DEFAULT_CONFIG = {"brightness": 60, "pages": [{}]}
PAGE_ACTIONS = {"next_page": 1, "previous_page": -1}  # button "action" -> pages to move by
FONT_CANDIDATES = [
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/dejavu-sans-fonts/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/TTF/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
]


# ---------------------------------------------------------------- config ---
def load_config():
    try:
        with open(CONFIG_FILE) as f:
            cfg = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        cfg = {}
    out = {**DEFAULT_CONFIG, **cfg}
    # Configs from before there were pages have a single "buttons" mapping.
    buttons = out.pop("buttons", None) or {}
    pages = cfg.get("pages") or [buttons]
    out["pages"] = [dict(p) for p in pages]
    return out


def save_config(cfg):
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    tmp = CONFIG_FILE.with_suffix(".tmp")
    with open(tmp, "w") as f:
        json.dump(cfg, f, indent=2)
    os.replace(tmp, CONFIG_FILE)


# -------------------------------------------------------- window raising ---
class CosmicWindows:
    """Minimal Wayland client that lists and raises windows on the COSMIC desktop.

    Wayland does not let a program raise another program's window, so this uses
    COSMIC's own toplevel protocols. Message numbers are positions in the protocol
    XML (github.com/pop-os/cosmic-protocols). Raises OSError where unsupported.
    """
    DISPLAY, REGISTRY = 1, 2
    NEEDED = {"ext_foreign_toplevel_list_v1": 1, "zcosmic_toplevel_info_v1": 2,
              "zcosmic_toplevel_manager_v1": 1, "wl_seat": 1}
    ACTIVATE, UNMAXIMIZE = 2, 4  # zcosmic_toplevel_manager_v1; note that 1 is "close"
    STATE_ACTIVATED = 2

    def __init__(self):
        self.windows = {}  # handle id -> {"app_id", "title", "active", "cosmic"}
        self.cosmic = {}   # cosmic handle id -> handle id
        self.bound, self.globals, self.synced = {}, {}, set()
        self.next_id, self.buf = 3, b""
        path = os.path.join(os.environ.get("XDG_RUNTIME_DIR", ""), os.environ.get("WAYLAND_DISPLAY", "wayland-0"))
        self.sock = socket.socket(socket.AF_UNIX)
        try:
            self.sock.settimeout(1)
            self.sock.connect(path)
            self._send(self.DISPLAY, 1, struct.pack("=I", self.REGISTRY))
            self._roundtrip()
            # The window list goes last, so the others exist when windows are announced.
            for name in sorted(self.NEEDED, key=lambda n: n.startswith("ext_")):
                if name not in self.globals:
                    raise OSError(f"compositor has no {name}")
                number, version = self.globals[name]
                if version < self.NEEDED[name]:
                    raise OSError(f"compositor's {name} is too old")
                self.bound[name] = self._new_id()
                self._send(self.REGISTRY, 0, struct.pack("=I", number) + self._string(name)
                           + struct.pack("=II", self.NEEDED[name], self.bound[name]))
            self._roundtrip()  # windows
            self._roundtrip()  # their states
        except BaseException:
            self.sock.close()
            raise

    def close(self):
        self.sock.close()

    def _new_id(self):
        self.next_id += 1
        return self.next_id - 1

    @staticmethod
    def _string(text):
        raw = text.encode() + b"\0"
        return struct.pack("=I", len(raw)) + raw + b"\0" * (-len(raw) % 4)

    def _send(self, obj, opcode, body=b""):
        self.sock.sendall(struct.pack("=II", obj, (len(body) + 8) << 16 | opcode) + body)

    def _roundtrip(self):
        callback = self._new_id()
        self._send(self.DISPLAY, 0, struct.pack("=I", callback))
        deadline = time.monotonic() + 1
        while callback not in self.synced:
            if time.monotonic() > deadline:
                raise OSError("compositor did not answer")
            self.poll(0.2)

    def poll(self, timeout):
        """Handle whatever arrives within timeout seconds."""
        self.sock.settimeout(timeout)
        try:
            data = self.sock.recv(65536)
        except socket.timeout:
            return
        finally:
            self.sock.settimeout(1)
        if not data:
            raise OSError("compositor closed the connection")
        self.buf += data
        while len(self.buf) >= 8:
            obj, head = struct.unpack("=II", self.buf[:8])
            size = head >> 16
            if len(self.buf) < size:
                break
            body, self.buf = self.buf[8:size], self.buf[size:]
            self._event(obj, head & 0xffff, body)

    def _event(self, obj, opcode, body):
        def text(start=0):
            n = struct.unpack_from("=I", body, start)[0]
            return body[start + 4:start + 3 + n].decode(errors="replace")

        if obj == self.DISPLAY:
            if opcode == 0:
                raise OSError("Wayland protocol error: " + text(8))
        elif obj == self.REGISTRY:
            if opcode == 0:
                self.globals[text(4)] = (struct.unpack_from("=I", body)[0], struct.unpack("=I", body[-4:])[0])
        elif obj == self.bound.get("ext_foreign_toplevel_list_v1"):
            if opcode == 0:  # new window
                handle, cosmic = struct.unpack("=I", body)[0], self._new_id()
                self.windows[handle] = {"app_id": "", "title": "", "active": False, "cosmic": cosmic}
                self.cosmic[cosmic] = handle
                self._send(self.bound["zcosmic_toplevel_info_v1"], 1, struct.pack("=II", cosmic, handle))
        elif obj in self.windows:
            if opcode == 0:  # closed
                self.windows.pop(obj)
            elif opcode == 2:
                self.windows[obj]["title"] = text()
            elif opcode == 3:
                self.windows[obj]["app_id"] = text()
        elif obj in self.cosmic:
            if opcode == 8 and self.cosmic[obj] in self.windows:
                states = struct.unpack(f"={len(body) // 4 - 1}I", body[4:])
                self.windows[self.cosmic[obj]]["active"] = self.STATE_ACTIVATED in states
        elif obj not in self.bound.values():
            self.synced.add(obj)

    def activate(self, handle):
        self._send(self.bound["zcosmic_toplevel_manager_v1"], self.ACTIVATE,
                   struct.pack("=II", self.windows[handle]["cosmic"], self.bound["wl_seat"]))
        self._roundtrip()

    def unmaximize(self, handle):
        self._send(self.bound["zcosmic_toplevel_manager_v1"], self.UNMAXIMIZE,
                   struct.pack("=I", self.windows[handle]["cosmic"]))
        self._roundtrip()


def desktop_entry_ids(name):
    """Names a .desktop file's windows may go by. Takes a path or a bare file name."""
    ids = {Path(name).stem}
    home = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local/share")
    dirs = [home] + (os.environ.get("XDG_DATA_DIRS") or "/usr/local/share:/usr/share").split(":")
    for path in [Path(name)] if os.path.isabs(name) else [Path(d) / "applications" / name for d in dirs]:
        try:
            content = path.read_text(errors="replace")
        except OSError:
            continue
        ids.update(re.findall(r"^StartupWMClass=(.+)$", content, re.M))
        exe = re.search(r'^Exec="?([^"\s]+)', content, re.M)
        if exe and Path(exe[1]).name not in ("flatpak", "env", "sh", "bash"):
            ids.add(Path(exe[1]).name)
        break
    return ids


def window_ids(command):
    """Guess the app IDs of the windows a command will open."""
    try:
        words = shlex.split(command)
    except ValueError:
        return set()
    if not words:
        return set()
    program, args = Path(words[0]).name, words[1:]
    if program.endswith(".desktop"):
        ids = desktop_entry_ids(os.path.expanduser(words[0]))
    elif program == "gtk-launch" and args:
        ids = desktop_entry_ids(args[0].removesuffix(".desktop") + ".desktop")
    elif program == "xdg-open" and args and re.match(r"https?:", args[0]):
        browser = subprocess.run(["xdg-settings", "get", "default-web-browser"], capture_output=True,
                                 text=True, timeout=5).stdout.strip()
        ids = desktop_entry_ids(browser) if browser else set()
    elif program == "flatpak" and "run" in args:
        app = next((a for a in args[args.index("run") + 1:] if not a.startswith("-")), None)
        ids = desktop_entry_ids(app + ".desktop") if app else set()
    else:
        ids = {program.removesuffix(".AppImage")}
    return {i.strip().lower() for i in ids if i.strip()}


def raise_launched(windows, command, wait=20, settle=1.5):
    """Bring the app just launched by command to the front.

    A new window wins. An app that is already running may instead reuse a window (a
    browser opening a tab), so one whose title changes, or failing that any of the
    app's windows once things settle, is raised.
    """
    try:
        before = {h: w["title"] for h, w in windows.windows.items()}
        start, raised = time.monotonic(), False
        ids = window_ids(command)
        is_url = re.match(r"xdg-open\s+['\"]?https?:", command)

        def matches(w):
            app = w["app_id"].lower()
            return app in ids or any(app.endswith((f"-{i}", f".{i}")) for i in ids)

        while ids and time.monotonic() - start < wait:
            mine = {h: w for h, w in windows.windows.items() if matches(w)}
            target = next((h for h in mine if h not in before), None)
            if target is not None:
                windows.activate(target)
                return
            if not raised and mine:
                target = next((h for h, w in mine.items() if w["title"] != before[h]), None)
                # A page opening in the browser's only window leaves nothing to wait for.
                delay = 0.3 if is_url and len(mine) == 1 else settle
                if target is None and time.monotonic() - start > delay:
                    target = next((h for h, w in mine.items() if w["active"]), next(iter(mine)))
                if target is not None:
                    windows.activate(target)
                    raised = True
            windows.poll(0.2)
    except (OSError, subprocess.SubprocessError) as e:
        print(f"  could not raise window: {e}", flush=True)
    finally:
        windows.close()


def run_command(command):
    """Launch a command detached from us, so long-running apps keep going."""
    if not command or not command.strip():
        return
    cmd = command.strip()
    expanded = os.path.expanduser(cmd)
    # A bare path to a file: make it runnable, or open it with the default app.
    if os.path.isfile(expanded) and " " not in cmd:
        if os.access(expanded, os.X_OK):
            cmd = shlex.quote(expanded)
        elif expanded.endswith(".desktop"):
            cmd = "gtk-launch " + shlex.quote(Path(expanded).stem)
        else:
            cmd = "xdg-open " + shlex.quote(expanded)
    try:
        windows = CosmicWindows()  # connect first, to tell new windows from existing ones
    except OSError:
        windows = None  # not COSMIC: leave it to the desktop
    subprocess.Popen(
        cmd, shell=True, start_new_session=True, cwd=str(Path.home()),
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    if windows:
        threading.Thread(target=raise_launched, args=(windows, command.strip()), daemon=True).start()


# ----------------------------------------------------------- key drawing ---
def load_font(size):
    from PIL import ImageFont
    for path in FONT_CANDIDATES:
        if os.path.exists(path):
            return ImageFont.truetype(path, size)
    return ImageFont.load_default()


def draw_arrow(step):
    """A round arrow icon pointing right (next page) or left (previous page)."""
    from PIL import Image, ImageDraw
    img = Image.new("RGBA", (288, 288), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    draw.ellipse([4, 4, 283, 283], fill="#f59e0b")
    draw.line([(78, 144), (200, 144)], fill="white", width=30)
    draw.line([(146, 82), (208, 144), (146, 206)], fill="white", width=30, joint="curve")
    for x, y in [(78, 144), (146, 82), (146, 206)]:
        draw.ellipse([x - 15, y - 15, x + 14, y + 14], fill="white")
    return img if step > 0 else img.transpose(Image.Transpose.FLIP_LEFT_RIGHT)


def wrap_label(text, draw, font, width):
    words, lines, cur = text.split(), [], ""
    for word in words:
        trial = (cur + " " + word).strip()
        if draw.textlength(trial, font=font) <= width or not cur:
            cur = trial
        else:
            lines.append(cur)
            cur = word
    if cur:
        lines.append(cur)
    return lines[:4]


def draw_key(btn, size, page=0, pages=1, pressed=False):
    """Picture of a key, used for both the deck and the settings window."""
    from PIL import Image, ImageColor, ImageDraw

    def color(value, default):
        try:
            return ImageColor.getrgb(value)[:3]
        except (AttributeError, TypeError, ValueError):
            return ImageColor.getrgb(default)

    w, h = size
    img = Image.new("RGB", (w, h), color(btn.get("color"), "black"))
    draw = ImageDraw.Draw(img)
    label = btn.get("label", "")
    step = PAGE_ACTIONS.get(btn.get("action"))
    if step and not label and pages > 1:
        label = f"{page + 1} / {pages}"
    path = os.path.expanduser(btn.get("icon") or "")
    has_icon, art, margin = bool(path), None, 4
    if path and os.path.exists(path):
        try:
            art = Image.open(path).convert("RGBA")
        except Exception:
            pass  # not an image: show the label alone
    elif step:
        has_icon, art, margin = True, draw_arrow(step), 6
    if art:
        space = (w - 2 * margin, h - 2 * margin - (18 if label else 0))
        art.thumbnail(space, Image.Resampling.LANCZOS)
        img.paste(art, (margin + (space[0] - art.width) // 2, margin + (space[1] - art.height) // 2), art)
    if label:
        font = load_font(12 if has_icon else 14)
        lines = label.split("\\n") if "\\n" in label else wrap_label(label, draw, font, w - 6)
        line_h = font.size + 2 if hasattr(font, "size") else 12
        y = h - line_h * len(lines) - 3 if has_icon else (h - line_h * len(lines)) / 2
        for line in lines:
            draw.text(((w - draw.textlength(line, font=font)) / 2, y), line, font=font,
                      fill=color(btn.get("text_color"), "white"))
            y += line_h
    if pressed:
        draw.rectangle([0, 0, w - 1, h - 1], outline="white", width=4)
    return img


# --------------------------------------------------------------- service ---
def describe(deck):
    """Details of an open deck, for device.json."""
    def ask(question):
        try:
            return question()
        except Exception:
            return ""  # not every model answers everything

    rows, cols = deck.key_layout()
    info = {"type": deck.deck_type(), "rows": rows, "cols": cols, "keys": deck.key_count(),
            "serial": ask(deck.get_serial_number), "firmware": ask(deck.get_firmware_version),
            "usb_id": ask(lambda: f"{deck.vendor_id():04x}:{deck.product_id():04x}"),
            "touch_keys": deck.touch_key_count(), "dials": deck.dial_count(), "touchscreen": deck.is_touch(),
            "service_pid": os.getpid()}
    if deck.is_visual():
        info["key_pixels"] = list(deck.key_image_format()["size"])
    return info


def run_service():
    from StreamDeck.DeviceManager import DeviceManager
    from StreamDeck.ImageHelpers import PILHelper

    def render(deck, btn, pressed=False):
        size = deck.key_image_format()["size"]
        img = draw_key(btn, size, state["page"], len(state["cfg"]["pages"]), pressed)
        return PILHelper.to_native_key_format(deck, img)

    state = {"cfg": load_config(), "mtime": 0, "page": 0}
    images = {}  # (page, key) -> image, so changing page is quick; emptied when the config changes

    def button(key):
        return state["cfg"]["pages"][state["page"]].get(str(key), {})

    def paint_all(deck):
        with deck:
            deck.set_brightness(int(state["cfg"].get("brightness", 60)))
            for k in range(deck.key_count()):
                slot = (state["page"], k)
                if slot not in images:
                    images[slot] = render(deck, button(k))
                deck.set_key_image(k, images[slot])

    def on_key(deck, key, down):
        if key >= deck.key_count():  # the Neo's two touch buttons, which have no image
            btn, step = {}, -1 if key == deck.key_count() else 1
        else:
            btn = button(key)
            step = PAGE_ACTIONS.get(btn.get("action"))
        if step:
            if down:
                with deck:
                    state["page"] = (state["page"] + step) % len(state["cfg"]["pages"])
                    if deck.is_visual():
                        paint_all(deck)
                print(f"key {key}: page {state['page'] + 1}", flush=True)
            return
        if deck.is_visual():
            with deck:
                deck.set_key_image(key, render(deck, btn, pressed=down))
        if down:
            print(f"key {key}: {btn.get('command', '(unassigned)')}", flush=True)
            try:
                run_command(btn.get("command"))
            except Exception as e:
                print(f"  failed: {e}", flush=True)

    manager = DeviceManager()
    known = {}  # USB path -> details of each connected deck

    def find_decks():
        """Connected decks, as {USB path: deck}. Looks inside each new one once, for its serial number."""
        found = {}
        for deck in manager.enumerate():
            path = deck.id()
            if path not in known:
                try:
                    deck.device.open()  # not deck.open(), which would also start listening for keys
                    try:
                        details = describe(deck)
                        known[path] = {**details, "id": details["serial"] or f"USB {path}"}
                    finally:
                        deck.device.close()
                except Exception as e:
                    print(f"Could not open a deck: {e}", flush=True)
                    continue
            found[path] = deck
        for path in known.keys() - found.keys():
            del known[path]
        return found

    def preferred(found):
        """USB path of the deck chosen in the settings window, if it is connected."""
        wanted = state["cfg"].get("deck")
        return next((path for path in found if wanted and known[path]["id"] == wanted), None)

    def report(info, connected):
        decks = sorted(({"type": d["type"], "id": d["id"]} for d in known.values()), key=lambda d: d["id"])
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        tmp = DEVICE_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps({**info, "connected": connected, "decks": decks}, indent=2))
        os.replace(tmp, DEVICE_FILE)

    print("DeckPilot service starting", flush=True)
    while True:
        found = find_decks()
        if not found:
            print("No Stream Deck found - retrying in 5s (check USB and udev rule)", flush=True)
            time.sleep(5)
            continue
        path = preferred(found) or next(iter(found))
        deck, info, switching = found[path], known[path], False
        try:
            deck.open()
            deck.reset()
            report(info, True)
            print(f"Connected: {info['type']} ({info['rows']}x{info['cols']}) serial {info['serial']}", flush=True)
            images.clear()  # a different model may have different key sizes
            if deck.is_visual():
                paint_all(deck)
            deck.set_key_callback(on_key)
            ticks = 0
            while deck.connected():
                try:
                    m = CONFIG_FILE.stat().st_mtime
                except FileNotFoundError:
                    m = 0
                changed = m != state["mtime"]
                if changed:
                    state["mtime"] = m
                    with deck:  # key presses arrive on another thread
                        state["cfg"] = load_config()
                        state["page"] = min(state["page"], len(state["cfg"]["pages"]) - 1)
                        images.clear()
                        if deck.is_visual():
                            paint_all(deck)
                    print("Config loaded", flush=True)
                ticks += 1
                if changed or ticks % 3 == 0:
                    before = set(known)
                    found = find_decks()
                    if set(known) != before and path in known:
                        report(info, True)
                    if preferred(found) not in (None, path):
                        print("Switching deck", flush=True)
                        switching = True
                        deck.reset()  # don't leave keys showing that no longer work
                        break
                time.sleep(1)
            if not switching:
                print("Deck disconnected", flush=True)
        except Exception as e:
            print(f"Device error: {e}", flush=True)
        finally:
            try:
                deck.close()
            except Exception:
                pass
            if not switching:
                known.pop(path, None)  # something else may be plugged in there next
                report(info, False)
        if not switching:
            time.sleep(2)


# ------------------------------------------------------------------- GUI ---
BACK, PANEL, FIELD, LINE = "#111827", "#1f2937", "#0b1220", "#374151"
TEXT, MUTED, ACCENT = "#e5e7eb", "#9ca3af", "#f59e0b"


def apply_theme(root):
    from tkinter import ttk
    root.config(bg=BACK)
    for pattern, value in {
        "*Toplevel.background": BACK, "*Menu.background": PANEL, "*Menu.foreground": TEXT,
        "*Menu.activeBackground": ACCENT, "*Menu.activeForeground": BACK, "*Menu.relief": "flat",
        "*TCombobox*Listbox.background": PANEL, "*TCombobox*Listbox.foreground": TEXT,
        "*TCombobox*Listbox.selectBackground": ACCENT, "*TCombobox*Listbox.selectForeground": BACK,
    }.items():
        root.option_add(pattern, value)
    style = ttk.Style(root)
    style.theme_use("clam")
    style.configure(".", background=BACK, foreground=TEXT, fieldbackground=FIELD, bordercolor=LINE, lightcolor=PANEL,
                    darkcolor=PANEL, troughcolor=FIELD, insertcolor=TEXT, arrowcolor=TEXT, focuscolor=ACCENT,
                    selectbackground=ACCENT, selectforeground=BACK)
    style.map(".", foreground=[("disabled", "#4b5563")])
    for name in ("TButton", "TMenubutton"):
        style.configure(name, background=PANEL, padding=(12, 6), relief="flat")
        style.map(name, background=[("disabled", BACK), ("pressed", ACCENT), ("active", LINE)],
                  foreground=[("disabled", "#4b5563"), ("pressed", BACK)])
    style.configure("Offer.TButton", background="#45341a", foreground="#fbbf24")
    style.configure("Accent.TButton", background=ACCENT, foreground=BACK)
    style.map("Accent.TButton", background=[("pressed", "#d97706"), ("active", "#fbbf24")])
    for name in ("TEntry", "TCombobox"):
        style.configure(name, padding=5)
        style.map(name, fieldbackground=[("disabled", BACK), ("readonly", PANEL)], foreground=[("disabled", "#4b5563")],
                  selectbackground=[("readonly", PANEL)], selectforeground=[("readonly", TEXT)],
                  bordercolor=[("focus", ACCENT)])
    style.configure("Horizontal.TScale", background=ACCENT, troughcolor=FIELD)
    style.map("Horizontal.TScale", background=[("active", "#fbbf24")])
    style.configure("Muted.TLabel", foreground=MUTED)


class X11Window:
    """The few window manager requests that Tk has no calls for."""

    def __init__(self, root):
        self.x = ctypes.CDLL("libX11.so.6")
        self.x.XOpenDisplay.restype = ctypes.c_void_p
        self.x.XInternAtom.restype = self.x.XDefaultRootWindow.restype = ctypes.c_ulong
        self.display = ctypes.c_void_p(self.x.XOpenDisplay(None))
        if not self.display:
            raise OSError("no X display")
        # Window managers see the wrapper Tk puts around root. Ask X for it, as
        # wm_frame() is wrong until the window has been shown.
        top, parent, children, count = ctypes.c_ulong(), ctypes.c_ulong(), ctypes.c_void_p(), ctypes.c_uint()
        self.x.XQueryTree(self.display, ctypes.c_ulong(root.winfo_id()), ctypes.byref(top), ctypes.byref(parent),
                          ctypes.byref(children), ctypes.byref(count))
        if parent.value in (0, top.value):
            raise OSError("window has no wrapper")
        self.window = parent.value

    def _atom(self, name):
        return ctypes.c_ulong(self.x.XInternAtom(self.display, name, 0))

    def remove_title_bar(self):
        hints = (ctypes.c_long * 5)(2, 0, 0, 0, 0)  # only "decorations" is set, to none
        atom = self._atom(b"_MOTIF_WM_HINTS")
        self.x.XChangeProperty(self.display, ctypes.c_ulong(self.window), atom, atom, 32, 0, hints, 5)
        self.x.XSync(self.display, 0)

    def start_move(self, x, y):
        """Let the window manager drag the window until the mouse button is released."""
        class ClientMessage(ctypes.Structure):
            _fields_ = [("type", ctypes.c_int), ("serial", ctypes.c_ulong), ("send_event", ctypes.c_int),
                        ("display", ctypes.c_void_p), ("window", ctypes.c_ulong), ("message_type", ctypes.c_ulong),
                        ("format", ctypes.c_int), ("data", ctypes.c_long * 5), ("pad", ctypes.c_long * 24)]

        event = ClientMessage(type=33, window=self.window, message_type=self._atom(b"_NET_WM_MOVERESIZE").value,
                              format=32, data=(x, y, 8, 1, 1))  # 8: move, button 1, from an application
        root = ctypes.c_ulong(self.x.XDefaultRootWindow(self.display))
        self.x.XSendEvent(self.display, root, 0, ctypes.c_long(0x180000), ctypes.byref(event))
        self.x.XSync(self.display, 0)


def run_gui():
    """Show the settings window. Returns True if it should be shown again, for a different deck."""
    import tkinter as tk
    from tkinter import colorchooser, filedialog, messagebox, ttk
    from PIL import Image, ImageDraw, ImageTk

    cfg = load_config()
    try:
        dev = json.loads(DEVICE_FILE.read_text())
        rows, cols, title = dev["rows"], dev["cols"], dev["type"]
    except Exception:
        dev, rows, cols, title = {}, 3, 5, "No deck detected yet - start the service"
    decks = dev.get("decks") or []
    key_size = tuple(dev.get("key_pixels") or (96, 96))

    root = tk.Tk(className="Deckpilot")  # matches StartupWMClass in the .desktop file
    root.title("DeckPilot")
    root.resizable(False, False)
    apply_theme(root)

    def stay_fixed(event):
        """COSMIC shows a maximise button even on fixed-size windows, and obeys it, so undo that."""
        if event.widget is not root or not root.attributes("-zoomed"):
            return
        try:
            windows = CosmicWindows()
        except OSError:
            return
        try:
            for handle, w in windows.windows.items():
                if w["app_id"] == root.winfo_class():
                    windows.unmaximize(handle)
        except OSError:
            pass
        finally:
            windows.close()

    root.bind("<Configure>", stay_fixed)
    header = tk.Frame(root, bg=PANEL)
    header.grid(row=0, column=0, columnspan=cols, sticky="ew")
    tk.Frame(root, bg=ACCENT, height=2).grid(row=1, column=0, columnspan=cols, sticky="ew", pady=(0, 10))
    parts = [header]
    try:
        icon = Image.open(Path(__file__).with_name("deckpilot.png"))
        pictures = [ImageTk.PhotoImage(icon), ImageTk.PhotoImage(icon.resize((28, 28), Image.Resampling.LANCZOS))]
        root.iconphoto(True, pictures[0])
        parts.append(tk.Label(header, image=pictures[1], bg=PANEL))
    except OSError:
        pass  # icon not installed
    parts.append(tk.Label(header, text="DeckPilot", font=("TkDefaultFont", 12, "bold"), bg=PANEL, fg=TEXT))
    if len(decks) < 2:
        parts.append(tk.Label(header, text=title, bg=PANEL, fg=MUTED))
    for part in parts[1:]:
        part.pack(side="left", padx=(10, 0), pady=8)
    if len(decks) > 1:
        deck_select = ttk.Combobox(header, state="readonly", width=32,
                                   values=[f"{d['type']} ({d['id']})" for d in decks])
        ids = [d["id"] for d in decks]
        if dev.get("id") in ids:
            deck_select.current(ids.index(dev["id"]))
        deck_select.pack(side="left", padx=(12, 48), pady=6)

        def choose_deck(_):
            sync()
            cfg["deck"] = ids[deck_select.current()]
            save_config(cfg)  # the service switches, and then watch() notices

        deck_select.bind("<<ComboboxSelected>>", choose_deck)
    if "COSMIC" in os.environ.get("XDG_CURRENT_DESKTOP", "").upper():
        # COSMIC's title bar always has a maximise button, so use the header as one instead.
        try:
            root.withdraw()  # COSMIC only looks at this when the window first appears
            root.update()
            x11 = X11Window(root)
            x11.remove_title_bar()
        except OSError:
            pass
        else:
            for part in parts:
                part.bind("<ButtonPress-1>", lambda e: x11.start_move(e.x_root, e.y_root))
            tk.Button(header, text="✕", command=root.destroy, relief="flat", bd=0, highlightthickness=0, padx=14,
                      bg=PANEL, fg=TEXT, activebackground="#ef4444", activeforeground="white"
                      ).place(relx=1, rely=0, relheight=1, anchor="ne")
    tiles = {}
    view = {"page": 0, "landed": None}  # landed: (page, key) just moved from another page
    ARROWS = {"next_page": "→", "previous_page": "←"}

    def buttons():
        """The keys on the page being shown."""
        return cfg["pages"][view["page"]]

    images = {}  # what a tile shows -> its picture

    def tile_image(b, look="", scale=1):
        """A key as it looks on the deck. look is "", "hover", "offer" or "target"."""
        icon = os.path.expanduser(b.get("icon") or "")
        stamp = os.path.getmtime(icon) if os.path.exists(icon) else None
        n, count = view["page"], len(cfg["pages"])
        slot = (json.dumps(b, sort_keys=True), stamp, n, count, look, scale)
        if slot not in images:
            if len(images) > 600:
                images.clear()
            (w, h), x = key_size, 3  # x: draw the edges larger, then shrink, to smooth them
            img = draw_key(b or {"color": "#172033"}, key_size, n, count)
            if not (b.get("label") or b.get("icon") or b.get("action")):
                mark = ImageDraw.Draw(img)  # nothing to see on the deck, so say if it's free or just unlabelled
                if b.get("command"):
                    mark.ellipse([w / 2 - 4, h / 2 - 4, w / 2 + 4, h / 2 + 4], fill=MUTED)
                else:
                    plus = TEXT if look == "hover" else "#475569"
                    mark.line([w / 2 - 8, h / 2, w / 2 + 8, h / 2], fill=plus, width=2)
                    mark.line([w / 2, h / 2 - 8, w / 2, h / 2 + 8], fill=plus, width=2)
            if look == "target":
                img = Image.blend(img, Image.new("RGB", img.size, ACCENT), 0.25)
            shape = [x, x, w * x - x - 1, h * x - x - 1]
            mask = Image.new("L", (w * x, h * x), 0)
            ImageDraw.Draw(mask).rounded_rectangle(shape, 14 * x, fill=255)
            edge = Image.new("RGBA", mask.size, (0, 0, 0, 0))
            outline, width = {"hover": (MUTED, 2), "offer": (ACCENT, 2), "target": (ACCENT, 5)}.get(look, (LINE, 1))
            ImageDraw.Draw(edge).rounded_rectangle(shape, 14 * x, outline=outline, width=width * x)
            mask, edge = (i.resize((w, h), Image.Resampling.LANCZOS) for i in (mask, edge))
            img = Image.composite(img, Image.new("RGB", (w, h), BACK), mask)
            img.paste(edge, (0, 0), edge)
            if scale != 1:
                img = img.resize((round(w * scale), round(h * scale)), Image.Resampling.LANCZOS)
            images[slot] = ImageTk.PhotoImage(img)
        return images[slot]

    def refresh(k, look=""):
        b = buttons().get(str(k), {})
        if not look and view["landed"] == (view["page"], k):
            look = "target"
        picture = tile_image(b, look)
        tiles[k].picture = picture  # Tk needs a reference kept
        tiles[k].config(image=picture,
                        text=b.get("label") or ARROWS.get(b.get("action")) or ("•" if b.get("command") else "+"))

    seen = {"mtime": None}

    def sync():
        """Pick up changes made to the config outside this window."""
        try:
            mtime = CONFIG_FILE.stat().st_mtime_ns
            if mtime == seen["mtime"]:
                return
            json.loads(CONFIG_FILE.read_text())
        except (OSError, ValueError):
            return  # missing or half-edited: keep what we have
        seen["mtime"] = mtime
        old_brightness = cfg.get("brightness")
        latest = load_config()
        cfg.clear()
        cfg.update(latest)
        show_page(view["page"])
        if cfg.get("brightness") != old_brightness:
            bright.set(int(cfg.get("brightness", 60)))

    def show_page(n):
        count = len(cfg["pages"])
        view["page"] = max(0, min(n, count - 1))
        page_select["values"] = [f"Page {i + 1} of {count}" for i in range(count)]
        page_select.current(view["page"])
        for button, usable in [(page_prev, view["page"] > 0), (page_next, view["page"] < count - 1),
                               (page_delete, count > 1)]:
            button.state(["!disabled" if usable else "disabled"])
        for k in tiles:
            refresh(k)

    def append_page():
        # Page keys come along, so there is always a way off the new page.
        cfg["pages"].append({k: dict(b) for k, b in buttons().items() if b.get("action") in PAGE_ACTIONS})

    def add_page():
        sync()
        append_page()
        save_config(cfg)
        show_page(len(cfg["pages"]) - 1)

    def delete_page():
        sync()
        n = view["page"]
        used = [b for b in buttons().values() if b.get("action") not in PAGE_ACTIONS]
        if len(cfg["pages"]) < 2 or used and not messagebox.askyesno(
                "Delete page", f"Delete page {n + 1} and the {len(used)} key(s) on it?", parent=root):
            return
        del cfg["pages"][n]
        save_config(cfg)
        show_page(n)

    def move_to_page(k, n):
        """Move a key to page n, or to a new page if n is one past the last.

        It keeps its position if that is free there, otherwise it takes the first
        free key. Nothing is overwritten: if the page is full the key stays put.
        """
        sync()
        if str(k) not in buttons() or n == view["page"] or n > len(cfg["pages"]):
            return
        if n == len(cfg["pages"]):
            append_page()
        target = cfg["pages"][n]
        spot = next((i for i in [k, *range(rows * cols)] if str(i) not in target), None)
        if spot is None:
            messagebox.showinfo("Page full", f"Page {n + 1} has no free keys, so nothing was moved.", parent=root)
            return
        target[str(spot)] = buttons().pop(str(k))
        save_config(cfg)
        view["landed"] = landed = (n, spot)  # outline it for a moment
        show_page(n)

        def settle():
            if view["landed"] == landed:
                view["landed"] = None
                refresh(spot)

        root.after(1500, settle)

    def show_info():
        try:
            dev = json.loads(DEVICE_FILE.read_text())
        except (OSError, ValueError):
            messagebox.showinfo("Deck info", "No Stream Deck has been connected yet.", parent=root)
            return
        try:
            running = b"deckpilot" in Path(f"/proc/{int(dev['service_pid'])}/cmdline").read_bytes()
        except (OSError, KeyError, ValueError):
            running = False
        status = ("Connected" if dev.get("connected") else "Not connected") if running else "DeckPilot service not running"
        pixels = dev.get("key_pixels")
        details = [
            ("Model", dev.get("type")),
            ("Status", status),
            ("Keys", f"{dev.get('keys')} ({dev.get('rows')} rows of {dev.get('cols')})"),
            ("Key images", f"{pixels[0]} × {pixels[1]} pixels" if pixels else "None"),
            ("Touch buttons", dev.get("touch_keys")),
            ("Dials", f"{dev['dials']} (not supported yet)" if dev.get("dials") else None),
            ("Touchscreen", "Yes (not supported yet)" if dev.get("touchscreen") else None),
            ("Serial number", dev.get("serial")),
            ("Firmware", dev.get("firmware")),
            ("USB ID", dev.get("usb_id")),
        ]
        details = [(name, str(value)) for name, value in details if value]
        win = tk.Toplevel(root)
        win.title("Deck info")
        win.transient(root)
        for i, (name, value) in enumerate(details):
            ttk.Label(win, text=name, style="Muted.TLabel").grid(row=i, column=0, sticky="w", padx=(16, 12), pady=3)
            ttk.Label(win, text=value).grid(row=i, column=1, sticky="w", padx=(0, 16), pady=3)

        def copy():
            root.clipboard_clear()
            root.clipboard_append("\n".join(f"{name}: {value}" for name, value in details))

        bar = ttk.Frame(win)
        bar.grid(row=len(details), column=0, columnspan=2, pady=12)
        ttk.Button(bar, text="Copy", command=copy).pack(side="left", padx=4)
        ttk.Button(bar, text="Close", command=win.destroy).pack(side="left", padx=4)
        win.bind("<Escape>", lambda _e: win.destroy())

    reload = {"wanted": False}

    def deck_changed():
        """Whether the service now reports a different deck, or different choices."""
        try:
            now = json.loads(DEVICE_FILE.read_text())
        except (OSError, ValueError):
            return False
        return now.get("connected", True) and any(
            now.get(key) != dev.get(key) for key in ("type", "id", "rows", "cols", "key_pixels", "decks"))

    def watch():
        if drag["from"] is None:  # don't move keys around under the pointer
            sync()
            if not any(isinstance(w, tk.Toplevel) for w in root.winfo_children()) and deck_changed():
                reload["wanted"] = True
                root.destroy()
                return
        root.after(1000, watch)

    # Drag a key onto another to move it there; if that key is in use, they swap.
    # Drag it onto a page button, or a next/previous page key, to move it to that page.
    # "to" is a key number or page button.
    drag = {"from": None, "to": None, "active": False, "offers": []}

    def highlight(k, on):
        if k in (page_prev, page_next):
            k.state(["pressed" if on else "!pressed"])
            return
        refresh(k, "target" if on else "offer" if k in drag["offers"] else "")

    def offer_pages(src):
        """Light up everything that would take the dragged key to another page."""
        if len(cfg["pages"]) < 2 or buttons()[str(src)].get("action") in PAGE_ACTIONS:
            return
        drag["offers"] = [k for k in tiles if buttons().get(str(k), {}).get("action") in PAGE_ACTIONS]
        drag["offers"] += [button for button in (page_prev, page_next) if button.instate(["!disabled"])]
        for item in drag["offers"]:
            if item in (page_prev, page_next):
                item.config(style="Offer.TButton")
            else:
                refresh(item, "offer")

    def withdraw_offers():
        offers, drag["offers"] = drag["offers"], []
        for item in offers:
            if item in (page_prev, page_next):
                item.config(style="TButton")
            else:
                refresh(item)

    def hover(k, on):
        if drag["from"] is None:
            refresh(k, "hover" if on else "")

    ghost = tk.Label(root, bd=0, bg=BACK)  # the key being dragged, following the pointer

    def drag_start(k, event):
        drag.update({"from": k, "to": None, "active": False, "grip": (event.x, event.y)})

    def under_pointer(event):
        """The key number or page button at the pointer, looking through the dragged key."""
        for item, widget in [*tiles.items(), (page_prev, page_prev), (page_next, page_next)]:
            x, y = event.x_root - widget.winfo_rootx(), event.y_root - widget.winfo_rooty()
            if 0 <= x < widget.winfo_width() and 0 <= y < widget.winfo_height():
                return item
        return None

    def drag_motion(event):
        src = drag["from"]
        if src is None or str(src) not in buttons():
            return
        target = under_pointer(event)
        if target in (page_prev, page_next) and (
                target.instate(["disabled"]) or buttons()[str(src)].get("action") in PAGE_ACTIONS):
            target = None
        if target != src and not drag["active"]:
            drag["active"] = True
            tiles[src].config(cursor="fleur")
            # Pick the whole key up: it follows the pointer and leaves an empty space behind.
            ghost.config(image=tile_image(buttons()[str(src)], "hover"))
            tiles[src].config(image=tile_image({}))
            offer_pages(src)
            ghost.lift()
        if drag["active"]:
            ghost.place(x=event.x_root - root.winfo_rootx() - drag["grip"][0],
                        y=event.y_root - root.winfo_rooty() - drag["grip"][1])
        if target == src:
            target = None
        if target != drag["to"]:
            if drag["to"] is not None:
                highlight(drag["to"], False)
            if target is not None:
                highlight(target, True)
            drag["to"] = target

    def drag_end(_event):
        src, dst = drag["from"], drag["to"]
        drag.update({"from": None, "to": None})
        if not drag["active"]:
            return
        tiles[src].config(cursor="")
        ghost.place_forget()
        withdraw_offers()
        refresh(src)
        # Tk may still fire the tile's click after this, so edit() ignores it until idle.
        root.after_idle(lambda: drag.update({"active": False}))
        if dst is None:
            return
        highlight(dst, False)
        if dst in (page_prev, page_next):
            move_to_page(src, view["page"] + (1 if dst is page_next else -1))
            return
        dragged = buttons().get(str(src), {})
        step = PAGE_ACTIONS.get(buttons().get(str(dst), {}).get("action"))
        if step and dragged.get("action") not in PAGE_ACTIONS and len(cfg["pages"]) > 1:
            move_to_page(src, (view["page"] + step) % len(cfg["pages"]))  # wraps around, as on the deck
            return
        sync()
        keys = buttons()
        if keys.get(str(src)) != dragged:
            return  # the key was changed elsewhere mid-drag
        moved, displaced = keys.pop(str(src)), keys.pop(str(dst), None)
        keys[str(dst)] = moved
        if displaced:
            keys[str(src)] = displaced
        save_config(cfg)
        refresh(src)
        refresh(dst)

    def edit(k):
        if drag["active"]:
            return
        b = dict(buttons().get(str(k), {}))
        win = tk.Toplevel(root)
        win.title(f"Key {k + 1}")
        win.transient(root)
        win.grab_set()
        fields = {}
        actions = {"Run a command": None, "Next page": "next_page", "Previous page": "previous_page"}
        action = tk.StringVar(value=next((n for n, a in actions.items() if a == b.get("action")), "Run a command"))
        ttk.Label(win, text="When pressed").grid(row=0, column=0, sticky="w", padx=8, pady=4)
        chooser = ttk.Combobox(win, textvariable=action, values=list(actions), state="readonly")
        chooser.grid(row=0, column=1, sticky="w", padx=4, pady=4)
        for i, (name, key) in enumerate([("Label", "label"), ("Command / script / app", "command"),
                                          ("Icon (PNG/JPG)", "icon"), ("Background colour", "color")], 1):
            ttk.Label(win, text=name).grid(row=i, column=0, sticky="w", padx=8, pady=4)
            var = tk.StringVar(value=b.get(key, "#000000" if key == "color" else ""))
            entry = ttk.Entry(win, textvariable=var, width=48)
            entry.grid(row=i, column=1, padx=4, pady=4)
            fields[key] = var
            if key == "command":
                command_entry = entry

        def browse_cmd():
            p = filedialog.askopenfilename(parent=win, title="Choose a script, program or .desktop file",
                                           initialdir="/usr/share/applications")
            if p:
                fields["command"].set(shlex.quote(p) if " " in p else p)
                if not fields["label"].get():
                    fields["label"].set(Path(p).stem[:12])

        def browse_icon():
            p = filedialog.askopenfilename(parent=win, filetypes=[("Images", "*.png *.jpg *.jpeg *.gif *.bmp"), ("All", "*")])
            if p:
                fields["icon"].set(p)

        def pick_color():
            c = colorchooser.askcolor(fields["color"].get(), parent=win)[1]
            if c:
                fields["color"].set(c)

        command_browse = ttk.Button(win, text="Browse…", command=browse_cmd)
        command_browse.grid(row=2, column=2, padx=4)
        ttk.Button(win, text="Browse…", command=browse_icon).grid(row=3, column=2, padx=4)
        ttk.Button(win, text="Pick…", command=pick_color).grid(row=4, column=2, padx=4)
        ttk.Label(win, style="Muted.TLabel", text="e.g.  firefox   ·   ~/scripts/backup.sh   ·   "
                  "xdotool key ctrl+alt+t   ·   /usr/share/applications/code.desktop").grid(
            row=5, column=0, columnspan=4, padx=8, pady=(4, 0), sticky="w")

        def entered():
            data = {k2: v.get().strip() for k2, v in fields.items() if v.get().strip()}
            if data.get("color") == "#000000" and len(data) == 1:
                data = {}
            if actions[action.get()]:
                data.pop("command", None)
                data["action"] = actions[action.get()]
            return data

        preview = ttk.Label(win)
        preview.grid(row=0, column=3, rowspan=5, padx=(16, 20), pady=(16, 8))

        def show_preview(*_):
            data = entered()
            if data and "text_color" in b:
                data["text_color"] = b["text_color"]
            preview.picture = tile_image(data, scale=1.5)
            preview.config(image=preview.picture)

        for var in (action, *fields.values()):
            var.trace_add("write", show_preview)
        show_preview()

        def save():
            data, chosen = entered(), actions[action.get()]
            sync()
            if data:
                # Keep properties the dialog has no field for, such as text_color.
                extra = {k2: v for k2, v in buttons().get(str(k), {}).items() if k2 not in fields and k2 != "action"}
                buttons()[str(k)] = {**extra, **data}
                if chosen and chosen != b.get("action"):
                    # Offer the new page key on the other pages too, wherever that key is free.
                    for page in cfg["pages"]:
                        page.setdefault(str(k), dict(buttons()[str(k)]))
            else:
                buttons().pop(str(k), None)
            save_config(cfg)
            refresh(k)
            win.destroy()

        def save_and_move(n):
            save()
            move_to_page(k, n)

        def clear():
            sync()
            buttons().pop(str(k), None)
            save_config(cfg)
            refresh(k)
            win.destroy()

        bar = ttk.Frame(win)
        bar.grid(row=6, column=0, columnspan=4, pady=12)
        test = ttk.Button(bar, text="Test", command=lambda: run_command(fields["command"].get()))
        test.pack(side="left", padx=4)

        move = ttk.Menubutton(bar, text="Move to page")
        move["menu"] = menu = tk.Menu(move, tearoff=False)
        for n in range(len(cfg["pages"]) + 1):
            if n != view["page"]:
                menu.add_command(label=f"Page {n + 1}" if n < len(cfg["pages"]) else "New page",
                                 command=lambda n=n: save_and_move(n))
        move.pack(side="left", padx=4)

        def action_changed(_=None):
            move.state(["disabled" if actions[action.get()] else "!disabled"])  # these are on every page
            for widget in (command_entry, command_browse, test):
                widget.state(["disabled" if actions[action.get()] else "!disabled"])

        chooser.bind("<<ComboboxSelected>>", action_changed)
        action_changed()
        ttk.Button(bar, text="Clear", command=clear).pack(side="left", padx=4)
        ttk.Button(bar, text="Cancel", command=win.destroy).pack(side="left", padx=4)
        ttk.Button(bar, text="Save", command=save, style="Accent.TButton").pack(side="left", padx=4)

    for k in range(rows * cols):
        r, c = divmod(k, cols)
        t = tk.Button(root, relief="flat", bd=0, highlightthickness=0, bg=BACK, activebackground=BACK,
                      command=lambda k=k: edit(k))
        t.bind("<Enter>", lambda _e, k=k: hover(k, True))
        t.bind("<Leave>", lambda _e, k=k: hover(k, False))
        t.bind("<ButtonPress-1>", lambda e, k=k: drag_start(k, e))
        t.bind("<B1-Motion>", drag_motion)
        t.bind("<ButtonRelease-1>", drag_end)
        t.grid(row=r + 2, column=c, padx=(12 if c == 0 else 4, 12 if c == cols - 1 else 4), pady=4)
        tiles[k] = t

    pf = ttk.Frame(root)
    pf.grid(row=rows + 2, column=0, columnspan=cols, padx=12, pady=(12, 0))
    page_prev = ttk.Button(pf, text="◀", width=3, command=lambda: show_page(view["page"] - 1))
    page_next = ttk.Button(pf, text="▶", width=3, command=lambda: show_page(view["page"] + 1))
    page_delete = ttk.Button(pf, text="Delete page", command=delete_page)
    page_prev.pack(side="left")
    page_select = ttk.Combobox(pf, state="readonly", width=13, justify="center")
    page_select.bind("<<ComboboxSelected>>", lambda _e: show_page(page_select.current()))
    page_select.pack(side="left", padx=8)
    page_next.pack(side="left")
    ttk.Button(pf, text="Add page", command=add_page).pack(side="left", padx=(16, 4))
    page_delete.pack(side="left")
    show_page(0)

    bf = ttk.Frame(root)
    bf.grid(row=rows + 3, column=0, columnspan=cols, padx=12, pady=12)
    ttk.Label(bf, text="Brightness", style="Muted.TLabel").pack(side="left")
    bright = tk.IntVar(value=int(cfg.get("brightness", 60)))
    percent = ttk.Label(bf, width=5)
    bright.trace_add("write", lambda *_: percent.config(text=f"{bright.get()}%"))
    bright.set(bright.get())

    def set_bright(_=None):
        value = bright.get()
        sync()
        bright.set(value)
        cfg["brightness"] = value
        save_config(cfg)

    s = ttk.Scale(bf, from_=0, to=100, variable=bright, length=200, command=lambda v: bright.set(int(float(v))))
    s.pack(side="left", padx=8)
    percent.pack(side="left")
    s.bind("<ButtonRelease-1>", set_bright)
    ttk.Button(bf, text="Deck info", command=show_info).pack(side="left", padx=(8, 0))
    watch()
    root.deiconify()
    root.mainloop()
    return reload["wanted"]


if __name__ == "__main__":
    mode = sys.argv[1] if len(sys.argv) > 1 else "config"
    if mode == "run":
        run_service()
    elif mode == "config":
        while run_gui():
            pass
    else:
        print(__doc__)
        sys.exit(1)
