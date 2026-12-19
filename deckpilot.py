#!/usr/bin/env python3
"""DeckPilot - assign scripts and apps to Elgato Stream Deck buttons on Linux.

    deckpilot.py run      # background service: drives the deck, runs commands
    deckpilot.py config   # GUI to assign a label, command, icon and colour to each key

Config lives in ~/.config/deckpilot/config.json. The service reloads it
automatically whenever it changes, so edits in the GUI show up straight away.
"""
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
DEVICE_FILE = CONFIG_DIR / "device.json"  # written by the service so the GUI knows the layout

DEFAULT_CONFIG = {"brightness": 60, "buttons": {}}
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
    out = dict(DEFAULT_CONFIG, buttons={})
    out.update(cfg)
    out.setdefault("buttons", {})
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
    ACTIVATE = 2  # zcosmic_toplevel_manager_v1.activate; note that 1 is "close"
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


# --------------------------------------------------------------- service ---
def run_service():
    from PIL import Image, ImageDraw, ImageFont
    from StreamDeck.DeviceManager import DeviceManager
    from StreamDeck.ImageHelpers import PILHelper

    def font(size):
        for path in FONT_CANDIDATES:
            if os.path.exists(path):
                return ImageFont.truetype(path, size)
        return ImageFont.load_default()

    def render(deck, btn, pressed=False):
        bg = btn.get("color") or "#000000"
        icon = btn.get("icon")
        label = btn.get("label", "")
        if icon and os.path.exists(os.path.expanduser(icon)):
            try:
                src = Image.open(os.path.expanduser(icon)).convert("RGBA")
                bottom = 18 if label else 0
                img = PILHelper.create_scaled_key_image(deck, src, margins=[4, 4, 4 + bottom, 4], background=bg)
            except Exception:
                img = PILHelper.create_key_image(deck, background=bg)
        else:
            img = PILHelper.create_key_image(deck, background=bg)
        draw = ImageDraw.Draw(img)
        w, h = img.size
        if label:
            has_icon = bool(icon)
            f = font(12 if has_icon else 14)
            lines = label.split("\\n") if "\\n" in label else wrap(label, draw, f, w - 6)
            line_h = f.size + 2 if hasattr(f, "size") else 12
            y = h - line_h * len(lines) - 3 if has_icon else (h - line_h * len(lines)) / 2
            for line in lines:
                tw = draw.textlength(line, font=f)
                draw.text(((w - tw) / 2, y), line, font=f, fill=btn.get("text_color", "white"))
                y += line_h
        if pressed:
            draw.rectangle([0, 0, w - 1, h - 1], outline="white", width=4)
        return PILHelper.to_native_key_format(deck, img)

    def wrap(text, draw, f, width):
        words, lines, cur = text.split(), [], ""
        for word in words:
            trial = (cur + " " + word).strip()
            if draw.textlength(trial, font=f) <= width or not cur:
                cur = trial
            else:
                lines.append(cur)
                cur = word
        if cur:
            lines.append(cur)
        return lines[:4]

    state = {"cfg": load_config(), "mtime": 0}

    def paint_all(deck):
        with deck:
            deck.set_brightness(int(state["cfg"].get("brightness", 60)))
            for k in range(deck.key_count()):
                deck.set_key_image(k, render(deck, state["cfg"]["buttons"].get(str(k), {})))

    def on_key(deck, key, down):
        btn = state["cfg"]["buttons"].get(str(key), {})
        if not deck.is_visual():
            if down:
                run_command(btn.get("command"))
            return
        with deck:
            deck.set_key_image(key, render(deck, btn, pressed=down))
        if down:
            print(f"key {key}: {btn.get('command', '(unassigned)')}", flush=True)
            try:
                run_command(btn.get("command"))
            except Exception as e:
                print(f"  failed: {e}", flush=True)

    print("DeckPilot service starting", flush=True)
    while True:
        decks = [d for d in DeviceManager().enumerate()]
        if not decks:
            print("No Stream Deck found - retrying in 5s (check USB and udev rule)", flush=True)
            time.sleep(5)
            continue
        deck = decks[0]
        try:
            deck.open()
            deck.reset()
            rows, cols = deck.key_layout()
            info = {"type": deck.deck_type(), "rows": rows, "cols": cols, "keys": deck.key_count(),
                    "serial": deck.get_serial_number()}
            CONFIG_DIR.mkdir(parents=True, exist_ok=True)
            DEVICE_FILE.write_text(json.dumps(info, indent=2))
            print(f"Connected: {info['type']} ({rows}x{cols}) serial {info['serial']}", flush=True)
            if deck.is_visual():
                paint_all(deck)
            deck.set_key_callback(on_key)
            while deck.connected():
                try:
                    m = CONFIG_FILE.stat().st_mtime
                except FileNotFoundError:
                    m = 0
                if m != state["mtime"]:
                    state["mtime"] = m
                    state["cfg"] = load_config()
                    if deck.is_visual():
                        paint_all(deck)
                    print("Config loaded", flush=True)
                time.sleep(1)
            print("Deck disconnected", flush=True)
        except Exception as e:
            print(f"Device error: {e}", flush=True)
        finally:
            try:
                deck.close()
            except Exception:
                pass
        time.sleep(2)


# ------------------------------------------------------------------- GUI ---
def run_gui():
    import tkinter as tk
    from tkinter import colorchooser, filedialog, messagebox, ttk

    cfg = load_config()
    try:
        dev = json.loads(DEVICE_FILE.read_text())
        rows, cols, title = dev["rows"], dev["cols"], dev["type"]
    except Exception:
        rows, cols, title = 3, 5, "Stream Deck (not detected yet - start the service)"

    root = tk.Tk(className="Deckpilot")  # matches StartupWMClass in the .desktop file
    root.title("DeckPilot")
    try:
        root.iconphoto(True, tk.PhotoImage(file=Path(__file__).with_name("deckpilot.png")))
    except tk.TclError:
        pass  # icon not installed
    ttk.Label(root, text=title, font=("TkDefaultFont", 11, "bold")).grid(row=0, column=0, columnspan=cols, pady=(10, 4))
    tiles = {}

    def refresh(k):
        b = cfg["buttons"].get(str(k), {})
        tiles[k].config(text=b.get("label") or ("•" if b.get("command") else "+"),
                        bg=b.get("color") or "#222222", fg=b.get("text_color", "white"),
                        activebackground=b.get("color") or "#333333")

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
        for k in tiles:
            refresh(k)
        if cfg.get("brightness") != old_brightness:
            bright.set(int(cfg.get("brightness", 60)))

    def watch():
        if drag["from"] is None:  # don't move keys around under the pointer
            sync()
        root.after(1000, watch)

    # Drag a key onto another to move it there; if that key is in use, they swap.
    drag = {"from": None, "to": None, "active": False}

    def highlight(k, on):
        color = "#ffb000" if on else root.cget("bg")
        tiles[k].config(highlightbackground=color, highlightcolor=color if on else "black")

    def drag_start(k):
        drag.update({"from": k, "to": None, "active": False})

    def drag_motion(event):
        src = drag["from"]
        if src is None or str(src) not in cfg["buttons"]:
            return
        over = root.winfo_containing(event.x_root, event.y_root)
        target = next((k for k, t in tiles.items() if t is over), None)
        if target != src and not drag["active"]:
            drag["active"] = True
            tiles[src].config(cursor="fleur")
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
        # Tk may still fire the tile's click after this, so edit() ignores it until idle.
        root.after_idle(lambda: drag.update({"active": False}))
        if dst is None:
            return
        highlight(dst, False)
        dragged = cfg["buttons"].get(str(src))
        sync()
        buttons = cfg["buttons"]
        if buttons.get(str(src)) != dragged:
            return  # the key was changed elsewhere mid-drag
        moved, displaced = buttons.pop(str(src)), buttons.pop(str(dst), None)
        buttons[str(dst)] = moved
        if displaced:
            buttons[str(src)] = displaced
        save_config(cfg)
        refresh(src)
        refresh(dst)

    def edit(k):
        if drag["active"]:
            return
        b = dict(cfg["buttons"].get(str(k), {}))
        win = tk.Toplevel(root)
        win.title(f"Key {k + 1}")
        win.transient(root)
        win.grab_set()
        fields = {}
        for i, (name, key) in enumerate([("Label", "label"), ("Command / script / app", "command"),
                                          ("Icon (PNG/JPG)", "icon"), ("Background colour", "color")]):
            ttk.Label(win, text=name).grid(row=i, column=0, sticky="w", padx=8, pady=4)
            var = tk.StringVar(value=b.get(key, "#000000" if key == "color" else ""))
            ttk.Entry(win, textvariable=var, width=48).grid(row=i, column=1, padx=4, pady=4)
            fields[key] = var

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

        ttk.Button(win, text="Browse…", command=browse_cmd).grid(row=1, column=2, padx=4)
        ttk.Button(win, text="Browse…", command=browse_icon).grid(row=2, column=2, padx=4)
        ttk.Button(win, text="Pick…", command=pick_color).grid(row=3, column=2, padx=4)
        ttk.Label(win, foreground="grey", text="e.g.  firefox   ·   ~/scripts/backup.sh   ·   "
                  "xdotool key ctrl+alt+t   ·   /usr/share/applications/code.desktop").grid(
            row=4, column=0, columnspan=3, padx=8, sticky="w")

        def save():
            data = {k2: v.get().strip() for k2, v in fields.items() if v.get().strip()}
            if data.get("color") == "#000000" and len(data) == 1:
                data = {}
            sync()
            if data:
                # Keep properties the dialog has no field for, such as text_color.
                extra = {k2: v for k2, v in cfg["buttons"].get(str(k), {}).items() if k2 not in fields}
                cfg["buttons"][str(k)] = {**extra, **data}
            else:
                cfg["buttons"].pop(str(k), None)
            save_config(cfg)
            refresh(k)
            win.destroy()

        def clear():
            sync()
            cfg["buttons"].pop(str(k), None)
            save_config(cfg)
            refresh(k)
            win.destroy()

        bar = ttk.Frame(win)
        bar.grid(row=5, column=0, columnspan=3, pady=10)
        ttk.Button(bar, text="Test", command=lambda: run_command(fields["command"].get())).pack(side="left", padx=4)
        ttk.Button(bar, text="Clear", command=clear).pack(side="left", padx=4)
        ttk.Button(bar, text="Cancel", command=win.destroy).pack(side="left", padx=4)
        ttk.Button(bar, text="Save", command=save).pack(side="left", padx=4)

    for k in range(rows * cols):
        r, c = divmod(k, cols)
        t = tk.Button(root, width=9, height=4, wraplength=80, relief="flat", font=("TkDefaultFont", 9, "bold"),
                      highlightthickness=2, highlightbackground=root.cget("bg"),
                      command=lambda k=k: edit(k))
        t.bind("<ButtonPress-1>", lambda _e, k=k: drag_start(k))
        t.bind("<B1-Motion>", drag_motion)
        t.bind("<ButtonRelease-1>", drag_end)
        t.grid(row=r + 1, column=c, padx=4, pady=4)
        tiles[k] = t
        refresh(k)

    bf = ttk.Frame(root)
    bf.grid(row=rows + 1, column=0, columnspan=cols, pady=10)
    ttk.Label(bf, text="Brightness").pack(side="left")
    bright = tk.IntVar(value=int(cfg.get("brightness", 60)))

    def set_bright(_=None):
        value = bright.get()
        sync()
        bright.set(value)
        cfg["brightness"] = value
        save_config(cfg)

    s = ttk.Scale(bf, from_=0, to=100, variable=bright, length=200, command=lambda v: bright.set(int(float(v))))
    s.pack(side="left", padx=8)
    s.bind("<ButtonRelease-1>", set_bright)
    watch()
    root.mainloop()


if __name__ == "__main__":
    mode = sys.argv[1] if len(sys.argv) > 1 else "config"
    if mode == "run":
        run_service()
    elif mode == "config":
        run_gui()
    else:
        print(__doc__)
        sys.exit(1)
