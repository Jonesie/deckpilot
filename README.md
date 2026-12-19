# DeckPilot

Assign scripts or apps to your Elgato Stream Deck buttons on Linux.

## Install

```sh
cd deckpilot
./install.sh
```

Then unplug and replug the deck and open **DeckPilot** from your app menu (or run `deckpilot config`).

## Use

Click a key in the window, then set:

- **Label**: text shown on the key
- **Command**: anything you'd type in a terminal (`firefox`, `~/scripts/backup.sh`, `xdotool key ctrl+c`), or Browse to a script, program or `.desktop` file
- **Icon**: optional PNG or JPG
- **Colour**: key background

Save, and the deck updates within a second. **Test** runs the command right away.

On the COSMIC desktop, whatever a key opens is brought to the front.

To move a key, drag it onto another one. If that key is already in use, the two swap places.

## Troubleshooting

- `journalctl --user -u deckpilot -f` shows the log, including each key press.
- "No Stream Deck found": replug the deck, and check `lsusb | grep 0fd9` lists it.
- Apps don't open from the keys: run `systemctl --user import-environment DISPLAY WAYLAND_DISPLAY` and then `systemctl --user restart deckpilot`.
- To stop it: `systemctl --user disable --now deckpilot`.
