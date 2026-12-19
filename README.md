<img src="deckpilot.svg" alt="" width="96">

# DeckPilot

Assign apps, scripts and websites to your Elgato Stream Deck buttons on Linux.

![A Stream Deck XL running DeckPilot, with keys for apps and websites](docs/stream-deck.jpg)

- Click a key to set its label, command, icon and colour
- Drag keys to rearrange them
- Spread your keys over as many pages as you like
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

![The DeckPilot settings window, showing the keys as they look on the deck](docs/settings-window.png)

Click a key in the window, then set:

- **Label**: text shown on the key
- **Command**: anything you'd type in a terminal, or Browse to a script, program or `.desktop` file
- **Icon**: optional PNG or JPG
- **Colour**: key background

Save, and the deck updates within a second. **Test** runs the command right away.

To move a key, drag it onto another one. If that key is already in use, the two swap places.

### Pages

Use **Add page** below the keys to add a page, and the selector beside it to switch between pages.

To change page from the deck, click a key and set **When pressed** to **Next page** or **Previous page**. It gets an arrow icon and shows which page you're on, unless you set your own icon or label. The key is added in the same place on every page where that spot is free, and is included on any page you add later. Next on the last page goes back to the first.

To move a key to another page, drag it onto a Next or Previous page key, or onto **◀** or **▶** below the keys, or click it and choose **Move to page**. It keeps its position if that spot is free, otherwise it takes the first free key. If the page is full, the key stays where it is.

### Example commands

| To open | Command |
|---|---|
| An app | `firefox` |
| A Flatpak app | `flatpak run com.orcaslicer.OrcaSlicer` |
| A website | `xdg-open https://www.youtube.com` |
| A script | `~/scripts/backup.sh` |

## Supported decks

DeckPilot adapts to the deck you plug in: Original, MK.2, Mini, XL, Neo, Pedal, +, + XL and Studio. So far it has only been tried on a real Stream Deck XL; the others have been tested with simulated hardware.

- The dials and touchscreen on the +, + XL and Studio don't do anything yet, but their keys work.
- The Neo's two touch buttons go to the previous and next page.
- If you have several decks connected, pick which one to use at the top of the settings window. DeckPilot remembers your choice, and uses another deck while that one is unplugged.
- One deck is used at a time, and they all share the same pages. Keys that don't fit on a smaller deck are kept, but not shown.

**Deck info** in the settings window shows the model, serial number, firmware and other details.

## Config file

Your keys are stored in `~/.config/deckpilot/config.json`. You can edit it by hand, and both the deck and the settings window pick up the changes. Each page is a set of keys, numbered from 0, left to right and then down:

```json
{
  "brightness": 60,
  "pages": [
    {
      "0": {
        "label": "YouTube",
        "command": "xdg-open https://www.youtube.com",
        "icon": "~/Pictures/youtube.png",
        "color": "#f2f2f2",
        "text_color": "black"
      },
      "7": { "action": "next_page" }
    },
    {
      "7": { "action": "previous_page" }
    }
  ]
}
```

`text_color` can only be set here, not in the window.

## Troubleshooting

- `journalctl --user -u deckpilot -f` shows the log, including each key press.
- "No Stream Deck found": replug the deck, and check `lsusb | grep 0fd9` lists it.
- Apps don't open from the keys: run `systemctl --user import-environment DISPLAY WAYLAND_DISPLAY` and then `systemctl --user restart deckpilot`.
- To stop it: `systemctl --user disable --now deckpilot`.

## Support

If DeckPilot is useful to you, you can [buy me a coffee](https://www.buymeacoffee.com/jonesie).

<a href="https://www.buymeacoffee.com/jonesie"><img src="https://img.buymeacoffee.com/button-api/?text=Buy%20me%20a%20coffee&amp;emoji=&amp;slug=jonesie&amp;button_colour=FFDD00&amp;font_colour=000000&amp;font_family=Lato&amp;outline_colour=000000&amp;coffee_colour=ffffff" alt="Buy me a coffee" height="48"></a>

## License

[MIT](LICENSE)
