---
name: pcb-text
priority: 42
description: "Board-level silkscreen/fab/user text creation, reading, editing and deletion"
tools: [pcb_add_text, pcb_list_text, pcb_update_text, pcb_delete_text]
---
# Board text workflow
- Read first: **pcb_list_text(pcb_path, layer?)** returns every board-level
  `gr_text` item with its `uuid`, text, layer, position/angle, font size,
  thickness, style flags and a conservative `bbox`.  The `layer` filter
  matches the layer name (e.g. `F.SilkS`); `User.Drawings`/`User.Comments`
  and their file tokens `Dwgs.User`/`Cmts.User` are equivalent.
- Add with **pcb_add_text(pcb_path, text, layer, x, y, rotation?, size?,
  thickness?, bold?, italic?, justify?, mirror?, locked?, dry_run?)**.  Try
  `dry_run=true` first when placement matters: it returns the same geometry
  and `bbox` without touching the file (`uuid` and `backup_path` are null).
- Coordinates are mm, +X right, **+Y down**; `rotation` is **CCW-positive on
  screen** (0 = reading left→right, 90 = reading bottom→top).  Any angle is
  accepted and stored in `[0, 360)`.
- Allowed layers: `F.SilkS`, `B.SilkS`, `F.Fab`, `B.Fab`, `User.Drawings`,
  `User.Comments`, `User.1` … `User.9`.  Copper, `Edge.Cuts`, `Margin` and
  courtyard layers are rejected without writing.  `User.Drawings` /
  `User.Comments` are stored as `Dwgs.User` / `Cmts.User` (both spellings
  work in `pcb_list_text`), and a user layer missing from the board's
  layer table is declared automatically so KiCad can load the board.
- Silkscreen minimums come from the project's `.kicad_pro`
  (`board.design_settings.rules.min_text_height` / `min_text_thickness`,
  KiCad defaults 0.8 / 0.08 mm).  Omitted `size`/`thickness` are clamped up
  to those minimums; an explicit value below them is rejected on `F.SilkS`
  and `B.SilkS` only.  Updates validate the *effective* values too: editing
  a silk item whose stored size is below the minimum is refused, and so is
  a stored positive thickness below it (a stored thickness of 0 means
  KiCad's automatic stroke and is exempt).
- `justify` accepts `center`, `left`, `right`, `top`, `bottom` and
  horizontal+vertical pairs (`"left top"`).  `center` is the default and
  emits no `(justify …)` clause.  `mirror` defaults to true on `B.*` layers
  and false elsewhere **on add**; an update preserves the stored flag when
  `mirror` is omitted, so it never flips a field the caller did not ask for.
- Change one or more fields with **pcb_update_text(pcb_path, uuid, …)**.
  Only non-null arguments are considered and only real changes are reported
  in `updated`.  Moving/rotating is just `x`/`y`/`rotation`.  Use
  `dry_run=true` to preview.
- Delete with **pcb_delete_text(pcb_path, uuid)** — exactly one item is
  removed; everything else on the board is untouched.
- `bbox` is a conservative axis-aligned estimate (widest-glyph advance and
  1.61 × height line pitch), not exact stroke-font ink; narrow glyphs
  over-report.
- Add and update write a `.kicad_pcb.bak` backup, re-read the saved file,
  and roll the write back if it did not round-trip; delete writes the
  backup and relies on the atomic save (no read-back).  An update with no
  changed fields writes nothing.  Errors are returned as `{"error": "…"}`
  and never leave a partial write.