<img src="deckpilot.svg" alt="" width="96">

# DeckPilot

Assign apps, scripts and websites to your Elgato Stream Deck buttons on Linux.

![A Stream Deck XL running DeckPilot, with keys for apps and websites](docs/stream-deck.jpg)

- Click a key to set its label, command, icon and colour
- Drag keys to rearrange them
- Runs in the background and starts when you log in
- Brings whatever you launch to the front (COSMIC desktop only)

## Install

You need Python 3, systemd and a Stream Deck. From this folder, run:

```sh
./install.sh
```

It installs the system packages it needs with apt, dnf or pacman, and asks for your password to do that and to give your user access to the deck. On other distros, install Python's venv and tkinter modules and hidapi yourself first.

Then unplug and replug the deck and open **DeckPilot** from your app menu (or run `deckpilot config`).

To upgrade, run `./install.sh` again, then `systemctl --user restart deckpilot`.

## Use

Click a key in the window, then set:

- **Label**: text shown on the key
- **Command**: anything you'd type in a terminal, or Browse to a script, program or `.desktop` file
- **Icon**: optional PNG or JPG
- **Colour**: key background

Save, and the deck updates within a second. **Test** runs the command right away.

To move a key, drag it onto another one. If that key is already in use, the two swap places.

Some commands to try:

| To open | Command |
|---|---|
| An app | `firefox` |
| A Flatpak app | `flatpak run com.orcaslicer.OrcaSlicer` |
| A website | `xdg-open https://www.youtube.com` |
| A script | `~/scripts/backup.sh` |

## Config file

Your keys are stored in `~/.config/deckpilot/config.json`. You can edit it by hand, and both the deck and the settings window pick up the changes. Keys are numbered from 0, left to right and then down:

```json
{
  "brightness": 60,
  "buttons": {
    "0": {
      "label": "YouTube",
      "command": "xdg-open https://www.youtube.com",
      "icon": "~/Pictures/youtube.png",
      "color": "#f2f2f2",
      "text_color": "black"
    }
  }
}
```

`text_color` can only be set here, not in the window.

## Troubleshooting

- `journalctl --user -u deckpilot -f` shows the log, including each key press.
- "No Stream Deck found": replug the deck, and check `lsusb | grep 0fd9` lists it.
- Apps don't open from the keys: run `systemctl --user import-environment DISPLAY WAYLAND_DISPLAY` and then `systemctl --user restart deckpilot`.
- To stop it: `systemctl --user disable --now deckpilot`.

## License

[MIT](LICENSE)
