---
name: manu-sprites
description: >-
  Generate, visually QA, slice, and wire Manu desktop-pet sprite sheets inside
  Antigravity CLI using the built-in image-generator (Nano Banana) subagent.
  Use when adding new Manu actions, regenerating or fixing an existing sprite
  sheet, or updating assets/sprites/manifest.json.
---

# Manu Sprite Generation & Integration (Antigravity CLI)

## 1. Choose Reference Anchor & Layout

Pick the matching existing template in `generated_sprite_templates/` as the visual anchor:
- **Seated / stationary actions** (`idle_sit`, `yawn`, `meow`, `groom`, reactions): reference `generated_sprite_templates/sitting_and_idle_new.jpeg`. Slicer settings: `scale_mode="match_idle_height"`, `valign="bottom"`, `halign="head_centroid"`, `directional=False`.
- **Standing / side-profile / motion actions** (`walk`, `run`, `stretch`, `jump`, `fall`, `land`): reference `generated_sprite_templates/walking_new.jpeg`. Slicer settings: `scale_mode="match_walk_height"`, `valign="bottom"`, `halign="centroid"`, `directional=True` (cat faces strictly **RIGHT** in every frame).
- **Default grid:** **16:9 landscape**, **2 rows × 6 columns = 12 frames** (Row 1 = Frames 1–6 left-to-right, Row 2 = Frames 7–12 left-to-right) with generous `#00FF00` gutters between rows and columns so `tools/slice_sprites.py` segments all 12 frames cleanly.

Consult `docs/SPRITE_PROMPTS.md` for existing prompts and character-lock wording before writing a new brief.

**Completion criterion:** Reference sheet path, grid layout, `ClipSpec` parameters, and frame-by-frame choreography are decided.

## 2. Generate via `image-generator` Subagent

Call `invoke_subagent` with `TypeName="image-generator"` (run multiple calls in parallel when generating a batch). Include in the prompt:
1. Exact absolute path of the anchor image(s) in `generated_sprite_templates/`.
2. Character & style lock: cream ragdoll/siamese cat, dark brown face mask, ears, legs, and fluffy tail, white paws, bright blue eyes, black collar with small silver tag, 16-bit pixel-art proportions and crisp dark brown pixel outlines matching the reference.
3. Aspect ratio `16:9` landscape, clean `2 rows × 6 columns` (12 frames) with generous pure `#00FF00` green gutters separating every row and column.
4. Pure flat `#00FF00` background with zero shadows, zero grid lines, zero borders, zero text/labels, and zero floating particles/effects.
5. Explicit 12-frame choreography (Frames 1–6 in Row 1, Frames 7–12 in Row 2).
6. For subtle multi-limb locomotion cycles (e.g., 4-beat feline walk), generate a clean Pillow 2×6 pose-guide image in the artifact scratch dir with exact near/far leg geometry and pass it alongside a single neutral character frame (e.g., `assets/sprites/land/frame_08.png`) rather than referencing an existing broken walk sheet.

**Completion criterion:** `image-generator` replies with the saved file path(s).

## 3. Visual QA on Raw Sheet

Inspect every returned image directly with `read_file`. Check:
- Exactly 12 distinct frames in 2 clean rows × 6 columns, with unbroken `#00FF00` gutters (no overlapping tails/paws or merged rows).
- Solid flat `#00FF00` background with no ground shadows, grid lines, numbers, or borders.
- Character lock matches Manu (cream coat, dark brown points/outline, white paws, blue eyes, black collar + silver tag, consistent body scale and facing).
- Smooth, readable progression from Frame 1 to Frame 12 (and seamless loop back to Frame 1 if `loop=True`).

If any check fails, reply to the **same** subagent via `send_message` describing the exact defects to fix (up to 3 iterations) rather than spawning a blank agent.

**Completion criterion:** Raw sheet passes every visual check above.

## 4. Install, Slice, and Contact-Sheet QA

1. Copy the approved generated sheet into `generated_sprite_templates/<stem>_new.jpeg` (or `.png` if lossless — `slice_sprites.py` accepts `.jpeg`, `.jpg`, `.png`, and `image-generator` outputs `.jpg` natively).
2. Add the clip's `ClipSpec` and fallback entry in `tools/slice_sprites.py`, and document the prompt in `docs/SPRITE_PROMPTS.md`.
3. Run:
   ```bash
   python3 tools/slice_sprites.py
   ```
   Confirm the CLI output reports the exact expected frame count (12) and sensible canvas dimensions.
4. Inspect `assets/previews/contact_sheet.png` with `read_file` to verify:
   - Visual body scale matches adjacent `walk` / `idle_sit` rows.
   - Blue baseline and pink anchor crosshairs sit cleanly without vertical bounce.
   - Zero green fringe against the dark slate QA background.

**Completion criterion:** `assets/sprites/<clip>/frame_01..12.png`, `assets/sprites/manifest.json`, and `assets/previews/<clip>.gif` exist and pass visual inspection on `contact_sheet.png`.

## 5. Wire Into Core, Menus, Docs, and Tests

When introducing a new `PetState` (skip if only upgrading an existing clip):
1. Pure core (`src/manu_buddy/core/` — stdlib only):
   - Add enum value in `models.py`.
   - Add fallback + default clip in `animator.py`.
   - Wire `STATE_TO_CLIP`, `STATE_TARGET_FPS`, `_STATE_POSE_FAMILY`, `tick()` behavior, circadian/floor/perch weights, and `do_trick()` in `state_machine.py`.
   - Add to `TRICK_OPTIONS` in `menu.py` if user-triggerable.
2. Update `docs/ARCHITECTURE.md` and `tests/test_sprites.py` (`EXPECTED_CLIPS`, `EXPECTED_FALLBACKS`) + state-machine/menu tests.
3. Run verification:
   ```bash
   grep -rnE "^\s*(import|from)\s+(gi|cairo|dbus|dbus_next|psutil|PIL)\b" src/manu_buddy/core/ || true
   PYTHONPATH=src python3 -m unittest discover -s tests -v
   ```

**Completion criterion:** Pure-core grep outputs nothing and the entire `unittest` suite passes.
