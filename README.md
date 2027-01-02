# Photo sorter

A small app for Ubuntu to get from a full camera card to the photos worth keeping: import them, choose which ones
to edit, which to keep as memories and which to delete, and put the finished ones on a website. It has its own
window and runs only on your laptop.

![A shoot with photos marked as Favorite, iCloud and Delete](docs/shoot.jpg)

## How to use it

### 1. Import from your camera card

Put the card in the laptop and open **Import**. New photos are grouped by day, and ones you already have are skipped.
Tick the days, name the shoot and press **Import**. The app compares every copy with the card and then says whether
the card is safe to format. It never changes the card.

![Import tab with two days of new photos](docs/import.jpg)

### 2. Pick a shoot

**Shoots** lists every folder in your library and how much of it you've sorted. A RAW and its JPEG count as one photo.

![List of shoots](docs/shoots.jpg)

### 3. Sort the photos

| Button | Key | What it means |
| --- | --- | --- |
| **Favorite** | `1` or `F` | Edit this one |
| **iCloud** | `2` or `I` | Keep it as a memory. A photo can be both. |
| **No** | `3` or `N` | Seen, not picked. The photo stays where it is. |
| **Delete** | `4` or `Delete` | Very bad photo. Only marks it until you confirm in Finish. |

Click a photo to see the whole picture large. Click it again for only the photo on the full screen, and once more, or `Esc`, to
go back. The arrows and the keys above work there too. To look closer, press `Z` or scroll on the photo, then drag to move around.
**One by one** goes through everything you haven't sorted.

Every choice is saved right away, so you can close the app or turn off the laptop at any time. **Continue where you
left off** takes you back to the same photo.

Near-identical shots are grouped, with the sharpest on top. Use `Ctrl` with the left and right arrows to stay inside a group, and
press **Compare** to see them two at a time. Press the left or right arrow to keep the better one. The next shot takes the other's
place until one is left, and then you choose Favorite or iCloud for it and the rest become No. Nothing is saved before that last
step. `↑` keeps both, `↓` keeps neither and `Backspace` goes back a step. Zooming goes to the same spot in both photos.

![Two similar shots side by side](docs/compare.jpg)

The photo's ISO, shutter speed, aperture, focal length and lens are shown beside it, when the camera saved them.

![One photo with its settings](docs/sort.jpg)

### 4. Finish

- **Divide into folders** copies your picks into new folders inside the shoot. The originals stay where they are.
  - `Favorites`: RAW and JPEG together
  - `iCloud/JPEG`, `iCloud/RAW` and `iCloud/Videos`: upload the `JPEG` folder to iCloud Photos yourself
  - If the shoot is already divided, it says so. When your picks changed, **Update divided photos** copies the new ones and
    moves the copies you no longer picked to the Trash, except ones you edited.
- **Move to the Trash** removes the photos marked Delete: RAW, JPEG and any copies in that shoot.
- **Dates** corrects a camera whose clock was wrong: set when its first photo was really taken and the rest move along. The new
  date goes on the iCloud copies, not the originals.

Divide and Move to the Trash show a progress bar. You can close Finish and keep sorting while they run.

![The Finish window](docs/finish.jpg)

### 5. Edit

**Edit**, next to Finish, shows your favorites with a tick on each. Untick the ones you don't want and open the rest in
darktable. The app makes a folder in `Edited` with the shoot's name and sets darktable to export there. Photos you already exported
are marked *Already in Edited* and start unticked. If darktable was already open, it keeps the export folder it had.

![Choosing which favorites to edit](docs/edit.jpg)

**To edit** in the menu lists the favorites from every shoot that have no finished version in `Edited` yet. Tick and open them
shoot by shoot, so the exports land in the right folder.

![Favorites still to edit, from every shoot](docs/toedit.jpg)

### 6. Choose finished photos for your website

**Edited** shows your finished photos and which ones are already online. Photos in `Edited/Instagram`, or with names ending in
`_insta`, are shown separately. Choose what to add or remove and press **Update website**. **Prepare** changes the site on
your laptop so you can look first, and **Publish online** makes it live.

![Edited tab](docs/edited.jpg)

### 7. Arrange your website

**Website** shows the site as it is on your laptop. Drag photos, or use the arrows, to change their order inside a month, and
write captions under them. **Preview** shows the finished page, also as on a phone. Nothing changes online until you press
**Publish online**, and **Undo my changes** goes back to what is online.

![Website tab](docs/website.jpg)

Under **Collections** you can group photos into sets of your own. Name one, press **Make collection** and drag photos in from the
strip at the bottom. A photo can be in several. Once a collection has photos, visitors see the collections first, with a switch
to the months. Without collections the website shows only the months.

![Making collections](docs/collections.jpg)

![The website with the switch between Collections and Months](docs/site.jpg)

## Install on Ubuntu 22.04

```bash
sudo apt install python3-numpy python3-pil python3-gi gir1.2-webkit2-4.0 libimage-exiftool-perl ffmpeg
git clone https://github.com/albertovic/photo-sorter.git ~/photo-sorter
sed "s#/home/YOU#$HOME#" ~/photo-sorter/photo-sorter.desktop > ~/.local/share/applications/photo-sorter.desktop
```

Then open **Photo sorter** from your apps. Newer Ubuntu versions come with WebKit 4.1 instead of 4.0, so the number in
`window()` in `photo_sorter.py` needs changing there. For **Open in darktable**, install darktable or put its AppImage
in `~/AppImages`.

## Settings

The app looks in `~/Photography`. To change that, copy `config.example.json` to `data/config.json` and edit it. All of
it is optional, and the file is never uploaded.

| Setting | What it is |
| --- | --- |
| `root` | The folder with your `Photos`, `Edited`, `Favorites` and `website` folders |
| `address` | Your website's address, shown after publishing |
| `cloud` | The service that syncs your photos, such as OneDrive. Only used in messages. |
| `sync_log` | Log of an hourly sync script that stops if over 3% of files vanish. Delete then stays under that limit. |
| `sync_command` | That sync script. A big Delete then goes in parts, with a sync in between, instead of stopping at the limit. |

## Where things are

| What | Where |
| --- | --- |
| Shoots | `ROOT/Photos/<date> <name>` |
| Finished photos | `ROOT/Edited` |
| Photos on the website | `ROOT/Favorites/<year>/<month>` |
| Website | `ROOT/website`, a git repository with a `build.py` that builds the pages from `Favorites`. For the Website tab, `build.py --list --collections` prints the months, photos and collections as JSON, and the app writes `order.txt`, `captions.txt` and `collections.txt` |
| Your choices, settings and logs | `data/` in the app's folder, never uploaded |
| Previews | `~/.cache/photo-sorter` |

`ROOT` is `~/Photography` or the `root` from your settings. To test on other folders, set `PS_LIBRARY`, `PS_EDITED`, `PS_FAVORITES` and `PS_SITE`. See the top of `photo_sorter.py`.

## The code

- `photo_sorter.py`: the server, the window and everything that touches files
- `index.html`: the whole interface
- `AGENT.md`: how a Claude agent can suggest picks, which show up on the photos. Nothing runs that by itself.

## Photo credits

The photos in the screenshots are stock photos from [Unsplash](https://unsplash.com), through
[Lorem Picsum](https://picsum.photos).
