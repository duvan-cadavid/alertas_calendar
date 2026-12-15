# PQR 1720 — Remote participant's audio is very quiet (v1.5.32)

## Root cause (confirmed from the log)
Every log shows `dshow result — mics: 1, sys: 0` and `sys_audio=None`. Only the
microphone was recorded. The bundled FFmpeg "essentials" build has no WASAPI
input and the PC has no "Stereo Mix", so the remote voice only reached the
recording as speaker echo through the microphone.

## Options evaluated
| Option | Verdict |
|---|---|
| `pyaudiowpatch` (WASAPI loopback) | **Chosen.** Pure PortAudio binding, ~100 KB wheel, no numpy, works on any Windows output device, no driver install. |
| `virtual-audio-capturer` (screen-capture-recorder) | Rejected: needs a driver install with admin rights in the installer; extra failure surface. |
| FFmpeg full/gpl build with WASAPI | Rejected: the CI downloads gyan "essentials" (also no WASAPI); full build is ~3x larger and the Windows `-f wasapi` input of FFmpeg does not support loopback reliably. |

## Design
- New `core/system_audio.py`: `SystemAudioCapture` writes a parallel PCM WAV of
  the default output device (loopback). WASAPI loopback emits nothing during
  silence, so gaps are padded with zeros to keep the WAV aligned with
  wall-clock time. `mix_into_segment` mixes the WAV into the segment's audio
  with `amix` (normalize=0 + alimiter) and `-c:v copy`, replacing the segment.
- `core/recorder.py` (minimal): each segment starts a capture on Windows when
  no dshow system device was selected; `_SegmentThread` got an optional
  `post_process(ok)` hook that stops the capture and mixes. Pause/resume works
  per segment as before; the `volume@mic` mute filter is untouched (the mic is
  already muted inside the segment before mixing; system audio is not muted).
- Defensive: if `pyaudiowpatch`/the device fails or the mix fails, the original
  mic-only segment is kept and a `notice` signal shows a warning in the UI
  (`ui/recorder_window.py`, one line). Linux (pulse) is unchanged.
- If the user has a dshow loopback device selected (`sys_audio`), the old dshow
  path is used as before.
- Packaging: `requirements.txt` adds `PyAudioWPatch; sys_platform == 'win32'`
  (CI `pip install -r requirements.txt` picks it up; no workflow change) and
  `build/alertas.spec` adds hidden imports. Installer size impact: ~0.1-0.3 MB.

## Tested here (Linux)
- `py_compile` of changed files.
- `mix_into_segment` with real ffmpeg on synthetic mp4 + wav: video copied,
  AAC stereo output, 3.0 s; failure path (missing wav) keeps the original.
- Zero-padding logic with a fake backend: 1 s silence + chunk + 0.5 s = 1.5 s.
- `start()` without the package returns False with an error (fallback path).

## Pending: verify on Windows (not possible here)
- Real WASAPI loopback with `pyaudiowpatch` on headset/speakers, different
  sample rates, device changes mid-recording.
- A/V sync: capture starts just before FFmpeg launches, so system audio may
  lead by a few hundred ms (gdigrab start-up); measure and add an offset if needed.
- PyInstaller bundling of `pyaudiowpatch` (hidden import added, unverified).
- Long meetings: WAV size ~11 MB/min (48 kHz stereo 16-bit), temp only.
