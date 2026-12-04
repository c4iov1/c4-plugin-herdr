# Media Viewer

Preview images, GIFs and videos that an agent mentions in its pane without leaving Herdr.

Press the keybinding while focused on an agent pane. The plugin reads the pane's screen
(never long history: that is slow and scrolls the pane) and keeps only the agent's
**last reply**: everything after the last user prompt line (`❯ ...` in Claude Code),
minus the live input box. In it, it finds media paths, resolves
them against the pane's working directory and every git worktree of that repository, and
opens a popup.

- If the reply has media the agent sent (`[image] output/foo/bar.png (1.5MB)` lines), only
  those are listed, and the newest opens first.
- Otherwise every media path cited in the reply (commands, prose) is listed.
- With no prompt on screen (long reply, plain shell), the whole screen is searched.

The popup header shows the scope used and the source pane, tab and agent.

## Rendering

| Media | How |
|---|---|
| PNG / JPG / WebP / BMP / TIFF | Kitty graphics protocol, rendered by Herdr (needs an outer terminal with kitty graphics, e.g. Rio, Ghostty, kitty, WezTerm). Scaled with Pillow; pixel art is upscaled by whole multiples with nearest-neighbour. |
| SVG / HEIC | Rasterized with Quick Look (`qlmanage`, macOS). |
| GIF | Animated with kitty images. Herdr only draws an image id smoothly the first time it is placed, so every frame goes out as a brand-new id on top (rising z) and older ones are freed three frames later. Re-placing or replacing ids flickers or freezes. |
| Video | Poster frame via Quick Look; `space` plays it in the popup with `mpv --vo=tct` when `mpv` is installed. |

Pillow is required for GIFs and scaling; without it only PNG is drawn natively and other
formats go through Quick Look. Optional: `brew install mpv` for video playback.

## Keys (inside the popup)

| Key | Action |
|---|---|
| `←` / `→`, mouse wheel | previous / next media found in the pane |
| `l` / `Tab` | list of every media file found; `↑`/`↓` + `Enter` to open |
| `1`–`9` | jump to item |
| `space` | pause / resume GIF, or play video |
| `c` | copy the file path to the clipboard |
| `Esc`, `q`, mouse click | close |

The popup receives all input, so `Esc` never reaches the agent behind it.

## Setup

```bash
herdr plugin link "$(pwd)/plugins/media-viewer"
```

Then bind the action in `~/.config/herdr/config.toml` and run `herdr server reload-config`:

```toml
[[keys.command]]
key = "ctrl+y"
type = "plugin_action"
command = "c4.media-viewer.view-media"
description = "view media from pane"
```

## Debugging

```bash
python3 viewer.py scan <pane-id>   # list media paths visible in a pane
python3 viewer.py open FILE...     # open files directly in the current terminal
python3 test_viewer.py             # unit tests
herdr plugin log c4.media-viewer
```
