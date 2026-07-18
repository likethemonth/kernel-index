# kernel-index

`kernel-index` turns calibrated desktop-app knowledge into deterministic JSON and
guarded Kernel CLI workflows. The first application index is WhatsApp Desktop.

The WhatsApp controller keeps its window centered on display 2 at 1280×800 while
leaving the user's foreground application focused. It uses accessibility data for
chat rows and controls, and limits OCR to the message pane where accessibility is
incomplete.

## Build the index

Python 3.11+ and `kernel-cli` are required.

```sh
python3 -m kernel_index build
```

This validates every `apps/*.json` source and writes the deterministic aggregate
to `dist/kernel-index.json`, including the SHA-256 of each source index.

To add another application, create an `apps/<id>.json` that follows
`schema/app-index.schema.json`. Regions and anchors are relative to the indexed
window size, so workflows remain independent of the window's screen origin.

## WhatsApp workflows

All live commands calibrate WhatsApp to display 2 without activating it. Change
`window.display`, `width`, or `height` in `apps/whatsapp.json` if the workstation
layout changes.

```sh
# Confirm placement and dimensions.
./bin/kernel-index whatsapp calibrate

# Fetch visible inbox rows through AX, without OCR.
./bin/kernel-index whatsapp inbox --unread

# Select an exact chat and OCR only its message pane.
./bin/kernel-index whatsapp read --chat "Chat name" --pages 3

# Read exact, long-range history from an already verified text export.
./bin/kernel-index whatsapp history --chat "Chat name" --limit 50

# Exercise the guarded export path but do not create an export.
./bin/kernel-index whatsapp probe-export --chat "Chat name"

# Export without media, validate, hash, deduplicate, and ingest.
./bin/kernel-index whatsapp export --chat "Chat name"

# Header-guarded dry run; nothing is entered or sent.
./bin/kernel-index whatsapp reply --chat "Chat name" --text "Reply text"

# Sending is deliberately a separate, explicit operation.
./bin/kernel-index whatsapp reply --chat "Chat name" --text "Reply text" --send
```

The default export root is `~/whatsapp-llm-wiki/raw`. Existing exports are skipped
unless `--force` is supplied. A new archive is accepted only when it contains
`_chat.txt`, its filename matches the selected chat, and its content hash is not
already present. Suspect or duplicate archives go to `raw/quarantine`; accepted
exports get a manifest row.

## Focus and safety model

- Window placement uses background WindowServer operations.
- Chat-list and profile paging use native AX actions. Message paging uses a
  calibrated position-scoped scroll event, which preserves the foreground app.
- Controls prefer accessibility actions; the one Catalyst panel-close fallback
  uses a background SkyLight click scoped to WhatsApp's window ID.
- Every read, export, and reply verifies the exact active chat header.
- `reply` is non-mutating unless `--send` is present.
- The controller never launches WhatsApp unless `--allow-focus` is explicitly
  supplied.

## Performance

Run the live comparison with:

```sh
./bin/kernel-index whatsapp benchmark --runs 5
```

On the calibrated 1280×800 window, representative medians were about 0.26 s for
AX elements, 0.43 s for message-pane OCR, and 0.97 s for fused targets. The hot path
therefore uses AX for inbox/header/control discovery and targeted OCR only for
message pixels. Full-window OCR and fused target scans are reserved for discovery.

## Test

```sh
python3 -m unittest discover -s tests -v
python3 -m compileall -q kernel_index tests
python3 -m kernel_index build
git diff --check
```
