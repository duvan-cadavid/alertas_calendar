# PQR 1363 (v1.5.31) - the app returns to the start screen and no minutes are generated

## Root cause (confirmed by reproduction, not by the log alone)
1. FFmpeg could not keep up (gdigrab 1080p30 -> libx264 `-preset fast`): `speed=0.0443x`, 48 min elapsed = 2:07 of video, frame counter frozen.
2. On stop, `_SegmentThread.stop()` ran on the UI thread: it sent `q` and waited up to 30 s (UI frozen = blank window), then `kill()`.
3. A killed regular mp4 has no `moov` atom. `run()` still emitted `done` (because `_stopping` and size > 0), `_ConcatThread` (`-c copy`) failed with "moov atom not found", `_on_rec_error` showed the start screen with a small status line. Transcription/summary/PQR never started.
Reproduced with a local ffmpeg: a killed plain mp4 -> "moov atom not found"; a killed fragmented mp4 -> remuxes fine (partial last fragment only).

## Changes
- `core/recorder.py`
  - `_SegmentThread.stop()` is non-blocking: the `q`/wait/kill sequence runs in `_stop_worker` (daemon thread); timeout raised 30 -> 60 s.
  - Segments are written as fragmented mp4 (`+frag_keyframe+empty_moov+default_base_moof`, `-frag_duration 2s`): always recoverable even if FFmpeg is killed.
  - Lighter capture: 15 fps (was 30) and `-preset veryfast` (was `fast`). Baseline/level 4.0/yuv420p/720p unchanged, so the documented device compatibility is intact.
  - `_ConcatThread`: retry with `-err_detect ignore_err -fflags +discardcorrupt+genpts` if the first remux fails; if it still fails, the raw segments are copied next to the output as `<name>_parteN.mp4` and the message says where.
- `ui/recording_indicator.py`: `set_stopping()` (shows "FINALIZANDO...", disables pause/stop).
- `ui/recorder_window.py`: stop calls `set_stopping()`; `_on_rec_error` raises the window and shows a `QMessageBox` with the reason instead of a silent return.

## Tests
- `python -m py_compile` on the 3 files: OK.
- Real ffmpeg (Linux): kill -9 on a fragmented vs plain mp4, then `-c copy -movflags +faststart`: fragmented OK, plain fails as in the report.
## Pending (cannot be done here)
- QA on Windows with gdigrab/dshow: confirm `frag_keyframe+empty_moov` with AAC + concat of several segments (pause/resume), that the UI stays responsive on stop, and the error dialog. Not verified: that 15 fps/veryfast is enough on the user's PC (speed was 0.044x, a 20x shortfall; the change reduces load but may not suffice on a very weak machine).
