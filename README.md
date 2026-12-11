# Subtitle Folder

Choose a folder of English-language videos and Subtitle Folder creates a timed subtitle file (`.srt`) beside each video. Speech recognition runs on your Mac. You can stop a batch, reconnect a drive, and resume while preserving existing subtitles.

The batch engine behind the app logged **111,255 subtitle saves across four real batches**. You can run it from the native macOS app or the command line.

![Animated demo showing Subtitle Folder stopping a batch, resuming it, and displaying generated subtitles](demo/subtitle-folder-demo.gif)

The 31-second preview shows a batch stop after one video, resume on the remaining eight, and display the generated subtitles. [Download the full MP4 with audio](https://github.com/dfelsie/subtitle-folder/raw/refs/heads/main/demo/subtitle-folder-demo.mp4).

## Benchmarks

On an M3 Max, the app’s FluidAudio worker processed about **100 minutes of English audio in 19.30 seconds**. The previous Parakeet MLX setup averaged **58.79 seconds** on the same five recordings, giving the selected configuration **3.05× the throughput**.

| Recognition configuration | Workers | Wall time | Speed vs. MLX baseline |
| --- | ---: | ---: | ---: |
| Parakeet TDT 0.6B v3 via Parakeet MLX | 3 | 58.79 s | 1.00× |
| Parakeet TDT 0.6B v3 via FluidAudio | 1 | 25.84 s | 2.28× |
| Parakeet TDT 0.6B v3 via FluidAudio | 3 | 23.69 s | 2.48× |
| Phonon-2 via FluidAudio | 1 | 21.70 s | 2.71× |
| **Parakeet TDT 0.6B v2 via FluidAudio (used by Subtitle Folder)** | **1** | **19.30 s** | **3.05×** |

<details>
<summary>How the timings were measured</summary>

All configurations used the same pre-extracted 16 kHz mono WAV files. The MLX baseline is the mean of two runs, with 120-second chunks and 15 seconds of overlap. Each FluidAudio configuration ran once. Timings include cached model loading, recognition, and writes to each backend’s native output format. Audio extraction, model downloads, and FluidAudio’s separate SRT formatting step were outside the timed window. The results apply to these model and worker configurations and measure runtime. [Parakeet MLX](https://github.com/senstella/parakeet-mlx) · [FluidAudio](https://github.com/FluidInference/FluidAudio)

</details>

- **94-minute video to SRT in 16.6 seconds** in one end-to-end batch run with the model cached.
- **43% less wall time with byte-identical SRTs** in a separate benchmark on 60 short files. Two workers with one-file-ahead extraction took **4.49 seconds** on average, down from **7.84 seconds** with one worker. Each configuration ran three times with warmed inputs and initialized models.

## Build and run

Requires an Apple silicon Mac with macOS 15 or newer, Swift 6.2 or newer, Python 3.9 or newer, and FFmpeg (including `ffprobe`). A first-time setup needs network access to fetch the Swift dependency and Parakeet model. Media stays local during transcription. The runner reserves 20 GiB of free space by default for local audio staging. The destination volume must support hard links (for example, APFS).

### macOS app

With a code-signing identity in your Keychain, build and open the app. To list available identities, run `security find-identity -v -p codesigning`.

```sh
brew install ffmpeg
SUBTITLE_SIGNING_IDENTITY="Your signing identity" ./scripts/build.sh app
./runner/subtitle-folder --setup-model
open "dist/Subtitle Folder.app"
```

Choose a folder, optionally enter folder names to exclude, and click **Start Subtitling**. The app scans subfolders and saves each `.srt` beside its media file. Click **Stop**, then start the same folder again to resume. The app keeps per-folder state in `~/Library/Application Support/Subtitle Folder/Batches`.

### Command line

The worker build does not require a personal signing identity. Use the same media and state paths when resuming. Press **Ctrl+C** to stop.

```sh
brew install ffmpeg
./scripts/build.sh
./runner/subtitle-folder --setup-model
./runner/subtitle-folder "$HOME/Movies/Example" --state "$HOME/Library/Application Support/Subtitle Folder/Example" --workers 1
```

The state folder holds the manifest, the run log, and completion and failure records. Use `--scan-only` to preview a scan and `--exclude-dir NAME` to skip a folder name at any depth. After the model is cached, Terminal users can set `HF_HUB_OFFLINE=1` to explicitly use offline mode.

## How it works

| Layer | Responsibility |
| --- | --- |
| [SwiftUI app](app/) | Folder selection, exclusions, live progress, and start/stop controls |
| [Python batch runner](runner/subtitle-drive.py) | Recursive scanning, FFmpeg audio extraction, batch state, and SRT publication |
| [Swift recognition worker](worker/) | Keeps the Core ML model loaded between files and streams word timings back to Python over JSON lines |
| [SRT formatter](runner/subtitle_format.py) | Converts word timings to readable cues with ordered, non-overlapping timestamps |

- **Resume after interruption.** Completed files are skipped, and cached SRT results can be published after a restart. Local state is tied to the selected folder and its volume.
- **Preserve existing subtitles.** The runner checks the source before publication and uses an atomic no-overwrite write. Two media files with the same basename in the same folder share one subtitle destination.
- **Overlap extraction and recognition.** Each worker can prepare the next file while the current file is being transcribed.

The project code covers the macOS interface, worker integration, batch orchestration, and subtitle formatting. The speech model is NVIDIA Parakeet TDT 0.6B v2. FluidAudio provides the Swift inference library and the Core ML model conversion. [FluidAudio](https://github.com/FluidInference/FluidAudio) · [Core ML model card](https://huggingface.co/FluidInference/parakeet-tdt-0.6b-v2-coreml)

## Verification

Run the subtitle formatter checks from the repo root.

```sh
python3 -m unittest discover -s tests -v
```

Verified on Apple silicon with a clean model download, a signed app build, and headless stop/resume checks. The demo batch finished all nine clips. A separate rerun preserved a hand-edited SRT byte for byte.

Demo audio is an excerpt from Chapter 1 of Jane Austen’s *Pride and Prejudice*, read by Elizabeth Klett for LibriVox and published as public domain in the United States. [Recording and credits](https://librivox.org/4023)
