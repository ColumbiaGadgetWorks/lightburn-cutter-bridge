# lightburn-cutter-bridge

Cut vinyl from **LightBurn** on a **Silhouette Cameo 1** (or another vinyl cutter) plugged into a
**Raspberry Pi**.

`cutbridge.py` runs on the Pi and pretends to be a networked GRBL laser. LightBurn sends it a job
as it would to a diode laser; the bridge turns each layer into a cutter pass and writes the job to
the cutter. That's it: one Python file, no web page, nothing to install but Python itself.

It is a much smaller take on `cuthulhu-grbld` (the `grbl-listener` branch of
[ColumbiaGadgetWorks/cuthulhu](https://github.com/ColumbiaGadgetWorks/cuthulhu)), without the rest
of cuthulhu behind it.

> **Not yet tried on a real cutter.** It has been tested against a pretend Silhouette, not a real
> one. Do the [first cut check](#first-cut-check) on scrap before trusting it.

## Supported cutters

| `cutter =` | Cutters | Connection | Force and speed |
|---|---|---|---|
| `silhouette` (default) | Silhouette Cameo 1. The older Silhouettes that speak the same language (Portrait 1, Cameo 2) should work but are untested. The Cameo 3 and later are **not** supported. | USB: shows up as `/dev/usb/lp0` | From LightBurn's layer power and speed |
| `hpgl` | Most other vinyl cutters (GCC, LiYu, USCutter, Vinyl Express, …) set to HP-GL | USB (`/dev/usb/lp0`) or a serial cable (`/dev/ttyUSB0`, `baud`) | Set on the cutter's own panel |

## Install on the Pi

Any Raspberry Pi OS (Lite is fine) with Python 3, which it already has.

```sh
git clone https://github.com/ColumbiaGadgetWorks/lightburn-cutter-bridge
cd lightburn-cutter-bridge
sudo sh install.sh
```

This puts `cutbridge.py` in `/usr/local/bin`, the settings in `/etc/cutbridge.conf` (kept when you
install again), and starts the `cutbridge` service, which starts at every boot.

Plug in the cutter and switch it on; `ls /dev/usb/` should show `lp0`. Watch what it does with
`journalctl -u cutbridge -f`.

To update: `git pull`, then `sudo sh install.sh` again.

For a cutter other than the Cameo 1, edit `/etc/cutbridge.conf` (each setting is explained there),
then `sudo systemctl restart cutbridge`.

## Set up LightBurn

**Devices → Create Manually:**

| Setting | Value |
|---|---|
| Controller | **GRBL** |
| Connection | **Ethernet/TCP**, address = the Pi's IP address, port **23** |
| Width × Height | **295** × the length of the media you load, in mm (Cameo 1). For HPGL: your cutter's size, and set `width_mm`/`height_mm` to match. |
| Origin | **Top-left** |
| Auto-home on startup | off |

Then in **Edit → Device Settings**: **S-value max = 1000**, **Laser mode on**, and **Laser on when
framing off**.

### Layers

Use **Line** mode only (Fill and Image are for a beam: with a blade they shred the vinyl).

- **Power** is blade force: force = power % × 0.33, rounded (Cameo 1: 1–33). 30 % ≈ 10,
  50 % ≈ 17, 100 % = 33. Below 2 % the blade never goes down.
- **Speed** is the cutter speed: one step per 10 mm/s (1–10). 30 mm/s = speed 3; 100 mm/s and
  above = 10.
- Each layer is cut as its own pass, in LightBurn's layer order, and the media is fed out once
  at the end.

## What works and what doesn't

- **Start** cuts the job once LightBurn has sent all of it. If LightBurn disconnects part way
  (laptop asleep, Wi-Fi drop), nothing is cut: send it again.
- **Stop** cancels the job. The cutter may still finish the moves it already has in its memory.
- If the job doesn't fit the bed, there's no media in the Silhouette, or the cutter isn't plugged
  in, nothing is cut: LightBurn shows **Alarm** and the reason in its console. Fix it, click
  **Unlock**, and send again.
- **Framing, jogging, Home, Pause** do nothing (the cutter can't do them on its own). Load the
  media on the cutter itself.
- One LightBurn at a time; a new connection takes over from the old one.

## Security

There is no password. Anyone who can reach port 23 can run the cutter. Keep it on your own
network, and set `allow` in `/etc/cutbridge.conf` to your network, e.g. `allow = "192.168.1.0/24"`.

## First cut check

1. LightBurn connects and shows **Idle**.
2. Draw a 20 mm square near LightBurn's top-left, set the layer to 30 % / 30 mm/s, and cut it on
   scrap. It should land near the top-left of the media, 20 mm across, cutting the vinyl but not
   the backing. Adjust power to taste.
3. For an HPGL cutter, also cut an "F": if it comes out mirrored, set `mirror = true`.

## Testing without a cutter or LightBurn

```sh
python3 cutbridge.py --listen 127.0.0.1:2323 --device /tmp/cut.bin    # cuts "into" a file
python3 send_gcode.py 127.0.0.1:2323 tests/lightburn-sample.gc        # sends like LightBurn
python3 -m unittest discover -s tests                                  # the tests
```

## Licence

GPL-3.0-or-later. The Silhouette commands come from cuthulhu's Cameo 1 notes
(`docs/protocol/silhouette-cameo1.md`), which are ported from
[inkscape-silhouette](https://github.com/fablabnbg/inkscape-silhouette)'s `silhouette/Graphtec.py`
(GPL-2.0-or-later).
