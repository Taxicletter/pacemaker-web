# pacemaker-web

Put music on a **Tonium Pacemaker** from Linux, without the old Windows Editor.
A small program runs on your own computer and you use it in your web browser:
drag tracks onto the page, and they go to the Pacemaker with a measured BPM and
a beatgrid, so that beatmatching works.

> **Made with AI.** The code and this documentation were written by Claude
> (Anthropic). I directed the work and tested it on my own Pacemaker. The
> original version dates from October-November 2026 (exact model not recorded).
> This English version was prepared in December 2026 with Claude Opus 5.5.

> **No support, no warranty.** I share this as it is and do not provide support.
> Use it at your own risk: it writes to the database on your Pacemaker. Make a
> full copy of the device first (see [Before you start](#before-you-start)).

## What it can do

- Add mp3, flac and m4a files by drag and drop
- Measure the BPM and make a beatgrid; ÷2 and ×2 correct half or double tempo
- Create and delete cases, and add tracks to or remove them from cases
- Search and filter the tracks on the device
- Recognise duplicates (same artist and title): they are not copied again, but
  are added to the selected case
- Delete tracks from the device
- Back up the Pacemaker's database before every change

It never changes your own music files. It cannot install firmware or repair or
initialise a Pacemaker: the device must already work and contain a `music.db`.

## What has been tested

| System | Installation and simulated device | Real Pacemaker |
|---|---|---|
| Fedora 45 | yes | yes (original version) |
| Ubuntu 24.04 and 26.04 | yes | **no** |
| Debian 13 | yes | **no** |
| Other Linux distributions | no | no |
| macOS, Windows | not supported | not supported |

- "Simulated device" means a container with a folder that looks like a
  Pacemaker. USB, mounting and "Safely disconnect" were not tested there.
- The real-device tests were done with the original Dutch version. This version
  has translated texts, also looks for the device where Ubuntu and Debian mount
  it, and cleans up better after a failed copy.
- Only firmware 13606814 was tested, on a Pacemaker whose hard disk had been
  replaced by an SD card.
- mp3 and flac were tested thoroughly. For m4a, beatmatching on the device was
  not tested.

**Do you use Ubuntu, Debian or Mint?** Extensive testing with a real Pacemaker
is very welcome. Please share your results in an
[issue](https://github.com/Taxicletter/pacemaker-web/issues): your distribution
and version, your firmware, and what did or did not work. Others can then
benefit, even though I do not provide support.

## What you need

- A working Tonium Pacemaker and its USB cable
- A 64-bit Linux desktop with Python 3.10 or newer
- `ffmpeg` (including `ffprobe`) and `udisks2`
- About 1.5 GB of free disk space and an internet connection for installing
- No graphics card: the analysis runs on the processor

The installer downloads the other parts into this folder: Flask, Mutagen, NumPy,
PyTorch and [Beat This!](https://github.com/CPJKU/beat_this).

## Installing

1. Install the system packages.

   Fedora:
   ```bash
   sudo dnf install python3 ffmpeg-free udisks2 util-linux
   ```
   (Skip `ffmpeg-free` if you already have the full `ffmpeg`.)

   Debian, Ubuntu, Mint:
   ```bash
   sudo apt install python3 python3-venv ffmpeg udisks2
   ```

2. Download this project (**Code → Download ZIP**) and unpack it, or run:
   ```bash
   git clone https://github.com/Taxicletter/pacemaker-web.git
   ```

3. Run the installer in that folder:
   ```bash
   cd pacemaker-web        # "pacemaker-web-main" if you downloaded the ZIP
   ./install.sh
   ```

If you move the folder or upgrade your Linux distribution later, the program may
stop working: see [If something goes wrong](#if-something-goes-wrong).

## Before you start

Make a full copy of the Pacemaker once, including the hidden `.Pacemaker`
folder. The automatic backups contain **only the database, not the music**.

1. Connect the USB cable and press the power button on the back once. The
   Pacemaker then appears as a USB disk.
2. Open it in your file manager, so that it is mounted.
3. Copy everything. Adjust the first path if needed: usually
   `/run/media/$USER/Pacemaker` on Fedora and `/media/$USER/Pacemaker` on
   Debian, Ubuntu and Mint.
   ```bash
   cp -r /run/media/$USER/Pacemaker ~/pacemaker-full-copy
   ```

## Using it

1. Connect and mount the Pacemaker as described above.
2. Start the program and open <http://localhost:5000> in your browser:
   ```bash
   ./start.sh
   ```
3. Optional: create a case and click it (●). New tracks then go into it.
4. Drop tracks on the page. Analysis usually takes 10-15 seconds per track, and
   longer on a slow computer. The first track also downloads the beat detection
   model (about 80 MB).
5. Check the BPM. An orange "(tag …)" means that the BPM tag in your file differs
   from the measurement. Click ÷2 or ×2 if the tempo is half or double.
6. Click **Put on the Pacemaker** and wait until it says "done".
7. Click **Safely disconnect**, then unplug the cable.
8. Stop the program with Ctrl+C in the terminal.

Start with one or two tracks and check them on the device before adding more.

**Deleting is permanent.** "Delete from device" removes the track from the
database and deletes the audio file. Tracks that are part of a mix are refused.

Tracks you dropped but did not import yet are lost when you restart the program.

## If something goes wrong

**Pacemaker not found**: check that it is mounted in your file manager and
contains a hidden folder `.Pacemaker`.

**"No module named 'numpy'" (or another module), or it no longer starts after a
Linux upgrade or after moving the folder**: the Python environment in `.venv`
belongs to one Python version and one location. Rebuild it, in the program's
folder:
```bash
rm -rf .venv
./install.sh
```
This does not touch your music, your backups or the Pacemaker.

**Check without changing anything on the device**:
```bash
./start.sh --check
```
Look at `integrity` (should be `ok`) and `problems` (should be empty).

**The browser cannot read a file, or only one track arrives**: browsers installed
as Flatpak or Snap may not have access to your music folder. For a Flatpak, give
it read access and restart the browser:
```bash
flatpak override --user --filesystem=/path/to/music:ro org.mozilla.firefox
```

**Restoring a backup**: the backups are in `~/.local/share/pacemaker-web/backups/`,
with date and time in the name. Stop the program, mount the Pacemaker and copy
the right one back (adjust both paths):
```bash
cp ~/.local/share/pacemaker-web/backups/Music_DATE_TIME.DB /run/media/$USER/Pacemaker/.Pacemaker/music.db
sync
```
This restores only the database. Music you deleted does not come back, and music
you added after the backup stays on the disk without being listed. Run
`./start.sh --check` afterwards.

## Privacy

The page is only reachable from your own computer and your music is not uploaded
anywhere. Internet is used only to install the parts and to download the model.

## Removing it

Delete this folder. Backups are in `~/.local/share/pacemaker-web/` and the model
is in `~/.cache/torch/hub/checkpoints/`.

## How it works

- `pacemaker_web.py`: the web page, and reading and writing the device database
- `beatgrid.py`: BPM measurement and the Pacemaker's `.str` beatgrid files

The program follows what Pacemaker Editor 2.0.2.14170 writes. The database is
edited as a copy on your computer, checked, written back and compared byte for
byte. The comments in the code describe the `.str` format.

## Licence and credits

[MIT licence](LICENSE): everyone may use, change and share this.

- Beat detection: [Beat This!](https://github.com/CPJKU/beat_this) by Francesco
  Foscarin, Jan Schlüter and Gerhard Widmer (MIT)
- For macOS, see the separate project
  [orllewin/pacemaker](https://github.com/orllewin/pacemaker)

This project is not affiliated with Tonium. No Tonium software or firmware is
included.
