# For a Claude agent: preselecting photos

Not automated yet: nothing runs this by itself. Do it only when the owner asks for a shoot.

You only *suggest*. Suggestions show on the cards, and the owner switches them on with one button or one by one.
Never write `data/choices.json`, never call `/api/choose`, `/api/divide` or `/api/delete`, and never change files in the photo folder.

1. Start the app if it isn't running: `python3 ~/photo-sorter/photo_sorter.py --no-window`
2. List shoots: `GET http://127.0.0.1:8765/api/folders`
3. List one shoot: `GET /api/batch?name=<folder name, URL-encoded>`. Each entry in `items` has `id`, `file`, `dt`
   (corrected time), `kind` (photo, raw, video), and the owner's current choice `f` / `i` / `n`.
4. Look at every photo: `GET /thumb/<id>` (700 px), `GET /big/<id>` (2000 px).
5. Add your picks to `data/suggestions.json`, keeping what is already there for other shoots:

```json
{"2027-01-15 Walk in Odense": {"IMG_0001": {"f": true, "i": false, "note": "Best light of the three."}}}
```

- Key: exact folder name, then file name without its extension.
- `f`: Favorite, a photo to edit in darktable and maybe post on the website or Instagram. Pick the strongest frame of each subject.
- `i`: iCloud, a family or trip memory. One or two of each moment. A photo can be both.
- `note`: optional, one short sentence saying why. Write the file whole and valid; the app reads it each time a shoot is opened.

Near-identical shots: `GET /api/stacks?name=<folder>` returns lists of ids, sharpest first (the first call can take 20 seconds).
Suggest one frame per group; the sharpest is not always the best, so compare faces and moments.
