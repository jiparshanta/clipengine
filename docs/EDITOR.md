# Video editor

A CapCut-style editor inside the local ClipEngine app for finishing a clip by hand after the pipeline has cut it.
Everything runs on your computer: the browser shows a live preview, ffmpeg renders the exact result. No model calls,
no uploads, nothing paid.

## Open it

```bash
bin/clipengine-ui            # http://127.0.0.1:8765
```

Open a run, then press **Video editor** on any clip of its review page (older review pages get the button the next
time you open them). The address is `/editor?run=<run folder>&clip=<clip name>`; the clip picker in the top bar
switches clips of the same run.

The first open of a clip makes a small preview copy of the source (540 px high, around the clip plus 20 s either side,
`CLIPENGINE_EDITOR_HANDLE`), so it takes a few seconds once.

## What it does

The feature set follows what short-form editors (CapCut, Submagic, Opus Clip, VEED, Descript) put in front of
clippers, in the order that matters for paid clips: captions first, then cutting, then polish.

| Area | What you can do |
|---|---|
| Timeline | trim by dragging piece edges, split at the playhead (`S`), delete, duplicate, reorder by dragging, add other clips of the run, zoomable ruler, scrubbing |
| Preview | live in the browser on a canvas with the render's own geometry: auto layouts (speaker tracking, split, facecam), pan / zoom, punch-ins, transitions, overlay videos and speed ramps play as they will export; **Render preview** makes an exact half-size render with ffmpeg |
| Captions | 14 presets (pipeline looks plus beast, neon, boxed, comic, bebas, marker, minimal), 19 bundled free fonts with a visual picker, size, ALL CAPS, text / spoken-word / outline / box colours, outline width, shadow, dimmed unspoken words, spoken-word animation (pop, highlight box, glow, thick outline, colour), word-by-word reveal, words per line (1 word to long lines), seconds per line, top / middle / bottom plus distance from the edge |
| Emoji | an emoji pops in over the caption line when its word is spoken: auto emoji for ~150 key words, or pick / remove one per word; size and above / below. Drawn as pictures (from a colour emoji font when the computer has one, else the bundled set in `fonts/emoji/`), because libass cannot draw colour emoji |
| Words | edit any caption word, hide words, nudge a word's start or end by 0.05 s, snap them to the playhead, shift all captions, find and replace. Words keep their source time, so trims and reorders carry them along |
| Text | hook title (styles, size, position, how long it shows, exact PNG preview) and any number of text overlays: font, size, colour, outline, box, shadow, rotation, caps, animation (fade, pop, slide, typewriter), drag to place on the video |
| Pictures | upload PNG / JPG / WEBP stickers or logos, place by dragging, size, opacity, fade, own start / end |
| Motion | keyframes on any text or picture: position, scale, rotation and opacity glide between them; presets slide in, zoom in, float up, spin in |
| Overlay video | picture-in-picture from another clip of the run or an uploaded MP4 / MOV / WEBM (up to 60 MB): size, place, border, its own sound, or fill the whole frame as B-roll |
| Green screen | on any overlay video or picture: remove a background colour (green, blue, any colour, or "use the corner colour"), strength, soft edge, optional colour-spill removal on the edges. Live in the preview, `chromakey` (+ `despill`) in the render |
| Framing | per piece: auto (the pipeline's speaker tracking / split / facecam layout), fill with pan and zoom, or fit the whole frame on a blurred or solid background; mirror |
| Camera keyframes | per piece: set pan and zoom at one moment and another later, and the crop glides between them (slow push in, pull out, pans, snap zoom presets). Keys sit on source time, so trims and splits keep them on the same moment; ◆ marks on the video track |
| Speed | 0.25x to 4x per piece, pitch kept (atempo); speed ramps through start / middle / end speeds (slow-mo middle, speed up, slow down, montage, rush the end) |
| Transitions | 23 ffmpeg xfade transitions (fade, fade through black / white, dissolve, wipes, slides, circle, zoom, pixelize...) with length; "use on every cut" |
| Look | 9 filters (warm, cool, vivid, punchy, cinematic, vintage, faded, black and white, noir), brightness, contrast, saturation, vignette, sharpen, zoom punch-ins on key words, fade in / out |
| Audio | volume and mute per piece, master volume, -14 LUFS loudness, fades, background music with volume, start point, fades and ducking under speech; voice effects (deep, higher, chipmunk, robot, radio, phone, megaphone, echo, big hall), background noise removal and a voice clarity chain, all audible live in the preview once you press play |
| Canvas | 9:16, 1:1, 4:5, 16:9 |
| Safety net | undo / redo (`Ctrl+Z`, `Ctrl+Shift+Z`) for every change, autosave, reset to the current version or the original render |

**Export** renders at full quality and saves the result as the clip's next version (`clips/clip_01.v3.mp4`), the
same version list the chat edits and voice takes use, so the review page shows it, undo there still works, and
earlier versions stay. A recorded voice take and the series card are carried into the export. A chat edit made on an
editor version ("cut the first 2 seconds", "pill captions") changes the editor project and re-renders it, so nothing
done in the editor is lost.

Keys: Space play, ← / → one frame (Shift: one second), S split, Delete remove, D duplicate, T add text, Ctrl+S save.

## How it works

- `clipengine/editor.py` holds the model. A project (`out/<run>/edits/<clip>.json`) lists pieces of source video
  (`in` / `out` in source seconds, speed, volume, framing, transition), caption words with their source times and the
  full caption style, text and picture overlays, hook, look, audio and canvas.
- `timeline()` places the pieces on the output (speed and transition overlaps included); `caption_words()` maps every
  word onto it, and inside a transition each side keeps its captions to the middle of the overlap, so two caption
  lines never show at once.
- `build()` turns a project into one ffmpeg command: one seeked input per piece, the pipeline's own layout filters for
  auto framing, xfade / acrossfade or concat between pieces, colour filters, punch-ins, picture overlays, the hook PNG
  from `hooks.py`, captions from `subtitles.generate_ass` and the text overlays as a second ASS file, music with a
  sidechain compressor, loudnorm.
- `clean()` validates everything the browser sends: sources and file paths always come from the server's copy,
  fonts must be in `fonts/`, assets must be files uploaded into the run's `edits/assets/`, numbers are clamped.
- `editor_api.py` serves the routes, runs renders in a background thread with progress and cancel.
- `fontlib.py` reads font names from the files, so dropping another OFL font into `fonts/` adds it to the picker.
- Camera keyframes render with ffmpeg's `perspective` filter, re-evaluated every frame (`eval=frame`), which maps the
  moving crop window onto the frame before a plain scale; it never upscales the whole source, so a 4x zoom costs the
  same as none. `frame_key_at()` is the shared maths (Python, the preview and the ffmpeg expressions agree).
- Live voice effects: the preview routes the main video's sound through Web Audio. Pitch (deep / higher / chipmunk),
  robot and noise removal run in `webui_static/editor-fx.js`, an AudioWorklet (two-tap delay pitch shifter, zero-phase
  FFT resynthesis at the export's 512 / 128 framing, a noise-floor gate); radio, phone, megaphone, echo, hall and
  clarity are filters, compressors and delays with the export's settings. Overlay videos and music skip the chain, as
  in the render. It is close to the export, not identical: Render preview stays exact.

## Tested

Dec 19, 2026, in a cloud sandbox (Ubuntu, ffmpeg 6.1, headless Chromium): a 47 s two-person demo podcast with real
synthetic speech was cut into three clips, every feature above was driven through the page with no browser errors, and
three edited versions were exported and checked frame by frame. `clipengine/tests/test_editor.py` covers the model,
validation, timing maths, every filter in the graph, real renders, export, chat edits after export and the HTTP routes.

Dec 21, 2026: camera keyframes, green screen and live voice effects were driven the same way on a 24 s two-person
demo (synthetic speech), exported and checked frame by frame against the preview; the live audio was recorded from the
page's own audio graph for each effect. Tests cover the model, the graph, pixel checks on a real render (keyed colour
gone, subject kept, camera at the keyed framing) and the worklet maths in Node (pitch lands on the right note, robot
buzzes at 375 Hz, the gate leaves speech alone).

## Not yet

- Keyframes in Fit framing and in Auto split / facecam layouts (keys switch a piece to Fill); curved easing between
  keys; curved speed ramps beyond start / middle / end; reverse; freeze frame.
- Background removal without a coloured screen (would need a segmentation model).
- The live preview's pitch effects cannot keep formants as the export's rubberband does, and noise removal there is a
  gentle gate rather than afftdn; Safari without AudioWorklet plays only the filter effects live.
- Devanagari conjuncts can render unjoined in captions on builds of libass without HarfBuzz shaping.
