---
name: image-watermark
description: "Add a text or logo watermark, such as an X (Twitter) @handle or a signature, to images at a preset position without lowering image quality. Use when the user asks to watermark, sign, or brand photos or screenshots (加水印、打水印、给图片打上账号或签名), including batches and reusable watermark styles. The bundled Python script keeps size, format and metadata, writes PNG and WebP losslessly, re-encodes JPEG with its original quantization tables, and reports how much changed outside the watermark. Not for blurring or pixelating regions."
license: Apache-2.0
metadata:
  author: scarletkc
  source: https://github.com/scarletkc/agents
  summary: "Stamp a text or logo watermark at a preset position without degrading the image, and report how much changed outside it."
---

# Image Watermark

[scripts/watermark.py](scripts/watermark.py) stamps text, a logo, or both
onto images and reports the result as JSON. It needs Python 3.10+ and
Pillow 11+: `uv run` installs Pillow from the script header, or install it
with `python -m pip install Pillow`. Resolve the script relative to this
installed skill, not the project being worked on.

## Run

```sh
uv run <script> photo.jpg --text "@ScarletKc"
uv run <script> shots/ --text "@ScarletKc" --style glass --out-dir out --preview-dir previews
```

Inputs are files or folders. Each output is written as
`<name>-watermarked.<ext>` next to its input or in `--out-dir`; an existing
file is never replaced without `--force`, and two inputs in one run never
share an output, so the second one fails. Every image gets one JSON line
with the output path, the watermark box in pixels and in percent of the
displayed image, the font and text color used, the encoding, and
`outside_watermark`, which says whether untouched pixels stayed identical or
gives their measured PSNR. The command exits 1 if any image failed, after
finishing the others. `--help` lists every option.

## Place it

Look at the image before choosing. Prefer a preset `--position`:
`top-left`, `top`, `top-right`, `left`, `center`, `right`, `bottom-left`,
`bottom`, or `bottom-right` (the default), whichever keeps the subject,
faces, and existing text clear. `auto` picks the calmest corner by edge
density, which suits batches but knows nothing about content. Reach for
`--at X,Y` (for example `50%,88%`, which centers the watermark there) only
when no preset fits.

Then check the result: pass `--preview-dir`, open the 1:1 crop it writes,
and look at the whole output at the reduced size a timeline shows. Adjust
`--size`, `--position`, or `--style` and rerun with `--force`.

## Style

- `shadow` (default): text with a soft shadow; quiet, and readable almost
  everywhere.
- `glass`: a frosted plate that blurs what is behind it; the most polished
  on busy photos.
- `pill`: a solid rounded plate; readable on anything, and `--background
  "#E0245ECC"` recolors it.
- `outline` and `plain`: stroked text, or translucent text alone.

`--color auto` (the default) picks white or near-black from the background,
and plates choose their tint the same way. Transparent areas count as dark,
so pass a dark `--color` when a transparent image will sit on a light page.
Size and margin scale with the
image's shorter side (`--size 3.2%` and `--margin 3%` by default), so one
setting fits a batch of mixed sizes. `--logo` adds a PNG before the text:
`--logo-shape circle` suits avatars, and `--logo-color auto` recolors a
one-color mark to match the text. Write a line break in `--text` as `\n`.

Save a look the user wants to reuse as JSON and pass it with `--config`.
Keys are the long option names, relative paths are resolved from the file,
and flags on the command line win:

```json
{"text": "@ScarletKc", "style": "glass", "position": "bottom-right", "size": "3.4%"}
```

## Quality

The image keeps its size, orientation, color mode, and metadata (ICC
profile, EXIF, XMP, DPI, PNG text). A photo rotated through EXIF is placed by
how it displays, while its pixels stay in stored order.

- PNG, WebP, and BMP are written losslessly, and every pixel outside the
  watermark stays identical; the script verifies this before it writes the
  output. Palette images are expanded to RGB or RGBA, a PNG's transparent
  color becomes an alpha channel, and lossy WebP is saved as lossless WebP,
  so those files can grow.
- JPEG cannot be edited without re-encoding. The script reuses the original
  quantization tables, chroma subsampling, and progressive setting, and
  keeps 4:2:0 chroma planes as stored, so untouched areas change very
  little; `outside_watermark` gives the measured PSNR for each file. 4:2:2
  files change more. When untouched pixels must stay bit-identical, write
  `--format png` or `--format webp` instead, at the cost of a larger file.
- Inputs that cannot be written back faithfully are refused with the
  reason: animated images, 16-bit PNG, unusual JPEG subsampling, CMYK to
  PNG or WebP, and WebP output over 16,383 pixels on a side. A
  multi-picture JPEG (MPO) keeps only its primary image,
  and the report names what was dropped, such as an HDR gain map.

## Fonts

Latin, Greek, and Cyrillic text uses the bundled Inter (semibold unless
`--weight` says otherwise), so it renders the same on every machine. Inter
ships under the SIL Open Font License, in
[assets/Inter-OFL.txt](assets/Inter-OFL.txt). Text that Inter cannot cover,
such as Chinese or Japanese, is set entirely in an installed font that
covers all of it (Noto Sans SC, Microsoft YaHei, PingFang, Noto Sans CJK,
and similar), and the report names the font. A missing glyph is an error,
never a box: on a Linux server without CJK fonts, install some (for example
`fonts-noto-cjk`) or pass `--font`.
