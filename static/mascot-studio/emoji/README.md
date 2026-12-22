# Qubit Discord emoji

Seven looping, transparent 128×128 GIFs in `gifs/`, ready to upload: `qubit_wave`, `qubit_happy`, `qubit_excited`, `qubit_playful`, `qubit_working`, `qubit_sad`, `qubit_fly`. Discord's limit is 256 KiB each ([docs](https://docs.discord.com/developers/resources/emoji)).

## Rebuild

```sh
cd static/mascot-studio
npm ci
sh emoji/make.sh          # all seven
sh emoji/make.sh wave     # just one
```

Needs Chromium (`CHROMIUM=/path` if it is not `/usr/bin/chromium`) and `uv`. `SOFTWARE=1` renders without a GPU, slowly. The last step decodes the finished GIFs, checks them, and fails if one breaks a rule.

- `emotes.js`: the motion, face and length of each loop. Start here to change one.
- `face.js`: the enlarged face, redrawn on the orb every frame.
- `tape.js`: the flight path, tape cells, dust and twinkle in `qubit_fly`.
- `stage.js`: lights, colors and shell layout, using the unmodified `../rig.js`.
- `render.mjs`, `build_gifs.py`, `preview.py`: frames, GIFs, then checks and the preview images.

## How these differ from the studio moods

At 22 px the plain loops do not read, so the emoji use a larger orb and face, smaller plates, wider seams, and lighter graphite that stays visible on the dark theme. There is no halo, floor glow or bloom, because GIF pixels are either opaque or clear.

The loops are 1.2–2.4 seconds and have their own motion. Wave is new: the side plate becomes a hand. Every mouth is a closed line: a smile on all but Working and Sad. Playful adds a tongue and holds the wink longer, and Sad adds a tear. Fly is also new: Qubit trails a Turing-machine tape that crumbles into dust, shoots off to a vanishing point, and pops back in. The GLB and studio are unchanged.
