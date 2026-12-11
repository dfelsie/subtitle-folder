# Subtitle Folder

Subtitle Folder is a native macOS app and command-line tool that turns a folder of English-language videos into timestamped `.srt` files. It runs speech recognition locally on Apple silicon. Stop a batch and pick it up later, or rerun it over a folder that already contains subtitles.

[![Play the Subtitle Folder demo](demo/preview.png)](demo/subtitle-folder-demo.mp4)

[Watch the demo](demo/subtitle-folder-demo.mp4). It follows a real terminal run that stops partway through nine sample videos, resumes with the same state, and plays one of the generated subtitles over the original sample.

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
- **Preserve existing subtitles.** The runner checks the source before publication and uses an atomic no-overwrite write. Two media files with the same basename share one subtitle destination.
- **Overlap extraction and recognition.** Each worker can prepare the next file while the current file is being transcribed.

The project code covers the macOS interface, worker integration, batch orchestration, and subtitle formatting. The speech model is NVIDIA Parakeet TDT 0.6B v2. FluidAudio provides the Swift inference library and the Core ML model conversion. [FluidAudio](https://github.com/FluidInference/FluidAudio) · [Core ML model card](https://huggingface.co/FluidInference/parakeet-tdt-0.6b-v2-coreml)

## Verification

Run the subtitle formatter checks from the repo root.

```sh
python3 -m unittest discover -s tests -v
```

Verified on Apple silicon with a clean model download, a signed app build, and headless stop/resume checks. The demo batch finished all nine clips. A separate rerun preserved a hand-edited SRT byte for byte.

Demo audio is an excerpt from Chapter 1 of Jane Austen’s *Pride and Prejudice*, read by Elizabeth Klett for LibriVox and published as public domain in the United States. [Recording and credits](https://librivox.org/4023)
