#!/usr/bin/env python3
"""Generate English SRT subtitles for a folder of media on macOS.

English recognition runs on Apple's Neural Engine with two persistent model
processes and one-file-ahead extraction per worker by default. Saved batch
state and adjacent SRTs are reused.
"""
import argparse
import concurrent.futures as futures
import fcntl
import hashlib
import json
import multiprocessing
import os
from pathlib import Path
import plistlib
import re
import signal
import shutil
import subprocess
import sys
import threading
import time
import uuid
import wave

sys.path.insert(0, str(Path(__file__).resolve().parent))
from fluid_client import FluidAudioClient, RecognizerUnavailable
from subtitle_format import format_srt

EXTENSIONS = {'.mp4', '.mkv', '.mov', '.m4v', '.avi', '.webm', '.mpg',
              '.mpeg', '.mts', '.m2ts', '.ts', '.wmv', '.flv', '.3gp', '.mp3', '.m4a'}
WORKER = None
AUDIO_EXTRACTION_VERSION = 4


class LocalStorageLow(OSError):
    """Stop the batch before local staging consumes the reserved disk space."""


class NoAudioStreamError(ValueError):
    """A stable, successfully probed source has no audio track to transcribe."""


def initialize_worker(config):
    global WORKER
    # Isolate each worker and its FFmpeg children for clean cancellation.
    os.setsid()
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    WORKER = Runner.__new__(Runner)
    WORKER.state = Path(config['state'])
    WORKER.uuid = config['uuid']
    WORKER.subroot = Path(config['subroot'])
    WORKER.model = None
    WORKER.min_free_gb = config['min_free_gb']
    WORKER.retry_failed = config['retry_failed']
    WORKER.ensure_runtime()


def process_video(index, total, relative):
    return WORKER.process_one(index, total, relative)


def process_pipeline(jobs):
    """One persistent recognizer with its own bounded extraction pipeline."""
    failures = []
    try:
        WORKER.run_pipeline(jobs, failures)
        return failures
    finally:
        WORKER.cancel_preparation()
        WORKER.close_model()


def stop_pool(pool):
    # Python <3.14 has no public terminate_workers method. Each process owns a
    # session, so terminating the group also stops an in-flight FFmpeg decode.
    for process in list((getattr(pool, '_processes', None) or {}).values()):
        if process.is_alive():
            try:
                os.killpg(process.pid, signal.SIGTERM)
            except ProcessLookupError:
                process.terminate()
    pool.shutdown(wait=True, cancel_futures=True)


def atomic_write(path, data):
    part = path.with_name(path.name + '.part')
    with part.open('wb') as out:
        out.write(data)
        out.flush()
        os.fsync(out.fileno())
    os.replace(part, path)


def disk_info(target):
    try:
        p = subprocess.run(['/usr/sbin/diskutil', 'info', '-plist', str(target)],
                           capture_output=True, timeout=15, check=True)
        return plistlib.loads(p.stdout)
    except (subprocess.SubprocessError, ValueError, plistlib.InvalidFileException):
        return {}


class Runner:
    def __init__(self, args):
        self.args = args
        self.state = args.state.expanduser().resolve()
        self.state.mkdir(parents=True, exist_ok=True)
        self.lock = (self.state / 'run.lock').open('a')
        try:
            fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit('Another batch runner is already using this state folder.')
        self.model = None
        self.min_free_gb = args.min_free_gb
        self.retry_failed = args.retry_failed
        self.ensure_runtime()
        self.identity_path = self.state / 'volume.json'
        root = str(args.root.expanduser().resolve())
        if self.identity_path.exists():
            saved = json.loads(self.identity_path.read_text())
            if saved['requested_root'] != root:
                raise SystemExit('This state folder belongs to another root. Use --state with a new folder.')
            self.uuid, self.subroot = saved['uuid'], Path(saved['subroot'])
        else:
            if not Path(root).is_dir():
                raise SystemExit('Connect the drive before the first run.')
            mount = Path(root)
            while not os.path.ismount(mount):
                mount = mount.parent
            info = disk_info(mount)
            if not info.get('VolumeUUID') or not info.get('MountPoint'):
                raise SystemExit('Connect the drive before the first run.')
            self.uuid = info['VolumeUUID']
            self.subroot = Path(root).relative_to(info['MountPoint'])
            atomic_write(self.identity_path, json.dumps(dict(
                requested_root=root, uuid=self.uuid, subroot=str(self.subroot)
            )).encode())

    def log(self, message):
        line = time.strftime('%Y-%m-%d %H:%M:%S ') + f'[{os.getpid()}] ' + message
        print(line, flush=True)
        with (self.state / 'batch.log').open('a') as out:
            out.write(line + '\n')

    def ensure_runtime(self):
        # Initialize before starting the prefetch thread; also supports callers
        # constructing lightweight Runner instances for recovery tests.
        if not hasattr(self, '_volume_lock'):
            self._volume_lock = threading.RLock()
            self._volume_cache = None
            self._volume_files = 0
            self._stop_preparation = threading.Event()
            self._staging_lock = threading.Lock()
            self._staging_processes = set()

    def invalidate_volume_cache(self):
        self.ensure_runtime()
        with self._volume_lock:
            self._volume_cache = None

    def begin_volume_file(self):
        self.ensure_runtime()
        with self._volume_lock:
            self._volume_files += 1

    def mounted_root(self, force=False):
        self.ensure_runtime()
        with self._volume_lock:
            cached = self._volume_cache
            if not force and cached and self._volume_files < 5 and time.monotonic()-cached[2] < 10:
                root, device, _ = cached
                try:
                    if root.stat().st_dev == device:
                        return root
                except OSError:
                    pass
            self._volume_cache = None
            info = disk_info(self.uuid)
            if info.get('VolumeUUID') != self.uuid or not info.get('MountPoint'):
                return None
            root = Path(info['MountPoint']) / self.subroot
            try:
                if not root.is_dir():
                    return None
                device = root.stat().st_dev
            except OSError:
                return None
            self._volume_cache = (root, device, time.monotonic())
            self._volume_files = 0
            return root

    def wait_root(self, force=False):
        self.ensure_runtime()
        announced = False
        while True:
            if self._stop_preparation.is_set():
                raise futures.CancelledError('Audio preparation stopped')
            root = self.mounted_root(force=force or announced)
            if root is not None:
                if announced:
                    self.log('Drive reconnected; resuming.')
                return root
            if not announced:
                self.log('Waiting for the original drive to reconnect / mount…')
                announced = True
            self._stop_preparation.wait(10)

    def excluded_trees(self):
        paths = set()
        lists = getattr(self.args, 'exclude_list', [])
        for filename in lists:
            for line in Path(filename).expanduser().read_text().splitlines():
                line = line.strip()
                if not line or line.startswith('#'):
                    continue
                # Quoted JSON names can retain meaningful trailing spaces.
                value = json.loads(line) if line.startswith('"') else line
                path = Path(value)
                if path.is_absolute() or '..' in path.parts or path == Path('.'):
                    raise ValueError(f'Invalid relative folder in {filename}: {line}')
                paths.add(path.as_posix().casefold())
        return paths

    def scan(self):
        excluded = {name.casefold() for name in self.args.exclude_dir}
        excluded_trees = self.excluded_trees()
        while True:
            root = self.wait_root()
            found = []
            existing_srts = set()
            try:
                def fail(error):
                    raise error
                for directory, dirs, names in os.walk(root, onerror=fail, followlinks=False):
                    dirs[:] = sorted(d for d in dirs if not d.startswith('.')
                                     and d.casefold() not in excluded
                                     and (Path(directory)/d).relative_to(root).as_posix().casefold() not in excluded_trees)
                    names_folded = {name.casefold() for name in names}
                    for name in sorted(names):
                        path = Path(directory) / name
                        if (not name.startswith('.') and not name.lower().endswith('.d.ts')
                                and path.suffix.lower() in EXTENSIONS
                                and not path.is_symlink()):
                            relative = str(path.relative_to(root))
                            found.append(relative)
                            if path.with_suffix('.srt').name.casefold() in names_folded:
                                existing_srts.add(relative)
                if self.mounted_root(force=True) != root:
                    raise OSError('Drive disconnected during scan')
                atomic_write(self.state / 'manifest.json', json.dumps(found).encode())
                self.scan_existing_srts = existing_srts
                return found
            except PermissionError:
                raise  # Changing folder permissions requires user action.
            except OSError as error:
                self.invalidate_volume_cache()
                self.log(f'Scan interrupted: {error}; retrying in 10 seconds.')
                time.sleep(10)

    @staticmethod
    def fingerprint(path):
        stat = path.stat()
        return [stat.st_size, stat.st_mtime_ns]

    def media_key(self, relative, expected):
        return hashlib.sha256(json.dumps([self.uuid, relative, expected]).encode()).hexdigest()

    @staticmethod
    def retry_extraction_failure(marker):
        """Reconsider old duration/FFmpeg failures after a policy update."""
        try:
            failure = json.loads(marker.read_text())
            error = failure.get('error', '')
            return (failure.get('audio_extraction_version', 1) < AUDIO_EXTRACTION_VERSION
                    and ('Audio duration mismatch' in error
                         or ('CalledProcessError' in error and "'ffmpeg'" in error)))
        except (OSError, ValueError, TypeError):
            return False

    def import_previous_failures(self, root):
        """Migrate old terminal failures, without applying them to newer files."""
        log_path = self.state / 'batch.log'
        if not log_path.exists():
            return
        pattern = re.compile(r'^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d) \[\d+\] Attempt 3/3 failed for (.*?): (\w+Error):')
        prior = {}
        with log_path.open(errors='replace') as log:
            for line in log:
                match = pattern.match(line)
                if match:
                    timestamp, relative, error_type = match.groups()
                    prior[relative] = (timestamp, error_type)
                elif '] SAVED: ' in line:
                    prior.pop(line.split('] SAVED: ', 1)[1].rstrip('\n'), None)
        imported = 0
        for relative, (timestamp, error_type) in prior.items():
            path = Path(relative)
            if path.is_absolute() or '..' in path.parts:
                continue
            try:
                expected = self.fingerprint(root / path)
                failure_time = time.mktime(time.strptime(timestamp, '%Y-%m-%d %H:%M:%S'))
                if expected[1] / 1e9 > failure_time:
                    continue  # The file was modified since the historical failure.
                marker = self.state / (self.media_key(relative, expected) + '.failed.json')
                if not marker.exists():
                    atomic_write(marker, json.dumps(dict(file=relative, fingerprint=expected,
                                                        error=error_type, imported_from_log=True)).encode())
                    imported += 1
            except (OSError, ValueError):
                continue
        if imported:
            self.log(f'Remembered {imported} previous failures from the existing log.')

    def require_local_space(self, extra_bytes=0):
        reserve = getattr(self, 'min_free_gb', 20) * 1024**3
        free = shutil.disk_usage(self.state).free
        if free < reserve + extra_bytes:
            raise LocalStorageLow(
                f'Mac disk space is low: {free / 1024**3:.1f} GiB free; '
                f'reserving {reserve / 1024**3:.1f} GiB plus staging space. '
                'Free disk space, then rerun to resume.')

    def close_model(self):
        if self.model is not None:
            self.model.close()
            self.model = None

    def staging_command(self, command, timeout, stdout=None, stderr=None):
        """Track FFmpeg/ffprobe so Ctrl+C can cancel an in-flight prefetch."""
        self.ensure_runtime()
        with self._staging_lock:
            if self._stop_preparation.is_set():
                raise futures.CancelledError('Audio preparation stopped')
            process = subprocess.Popen(command, stdout=stdout, stderr=stderr)
            self._staging_processes.add(process)
        try:
            try:
                output, errors = process.communicate(timeout=timeout)
            except BaseException:
                process.kill()
                process.communicate()
                raise
            result = subprocess.CompletedProcess(command, process.returncode, output, errors)
            result.check_returncode()
            return result
        finally:
            with self._staging_lock:
                self._staging_processes.discard(process)

    def cancel_preparation(self):
        self.ensure_runtime()
        with self._staging_lock:
            self._stop_preparation.set()
            processes = list(self._staging_processes)
        for process in processes:
            try:
                process.terminate()
            except ProcessLookupError:
                pass
        for process in processes:
            try:
                process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()

    def stage(self, source, wav, expected):
        """Decode to the internal disk; do not run recognition on removable media."""
        probe = self.staging_command(['ffprobe', '-v', 'error', '-select_streams', 'a:0',
                                '-show_entries', 'stream=duration:format=duration', '-of', 'json', str(source)],
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=120)
        metadata = json.loads(probe.stdout)
        streams = metadata.get('streams', [])
        if not streams:
            # Do not classify a disappearing/replaced source as permanently
            # lacking audio. A successful probe alone is insufficient here.
            if self.mounted_root(force=True) is None or self.fingerprint(source) != expected:
                raise OSError('Source disconnected or changed while probing audio')
            raise NoAudioStreamError('No audio stream')
        raw_duration = streams[0].get('duration')
        duration = float(raw_duration) if raw_duration not in (None, 'N/A') else None
        estimate = raw_duration or metadata.get('format', {}).get('duration')
        expected_wav_bytes = int(float(estimate) * 32000) if estimate not in (None, 'N/A') else 0
        self.require_local_space(expected_wav_bytes)
        salvage_exit_code = None
        def decode(timestamp_sync=False, salvage=False):
            nonlocal salvage_exit_code
            command = ['ffmpeg', '-nostdin', '-hide_banner', '-loglevel', 'error']
            if not salvage:
                command += ['-xerror']
            command += ['-y', '-vn', '-sn', '-dn', '-i', str(source), '-map', '0:a:0', '-vn',
                       '-ac', '1', '-ar', '16000']
            if timestamp_sync:
                # Fill/trim to the source timeline, without stretching speech.
                command += ['-af', 'aresample=async=1:first_pts=0']
            if salvage and duration is not None and duration > 0:
                # Do not let broken timestamps generate hours of artificial
                # silence beyond the source's declared audio timeline.
                command += ['-t', str(duration + max(2, duration * .001))]
            command += ['-c:a', 'pcm_s16le', str(wav)]
            with (self.state / 'ffmpeg.log').open('a') as log:
                try:
                    self.staging_command(command, stdout=log, stderr=log, timeout=7200)
                    if salvage:
                        salvage_exit_code = 0
                except subprocess.CalledProcessError as error:
                    if not salvage or error.returncode <= 0:
                        raise
                    # FFmpeg may finalize usable PCM while returning 69 for
                    # excessive decode errors. Validate that WAV below.
                    salvage_exit_code = error.returncode
            with wave.open(str(wav), 'rb') as audio:
                if (audio.getnchannels(), audio.getsampwidth(), audio.getframerate()) != (1, 2, 16000):
                    raise ValueError('Decoded audio is not 16 kHz mono PCM')
                seconds = audio.getnframes() / audio.getframerate()
                if audio.getnframes():
                    audio.setpos(audio.getnframes()-1)
                    if len(audio.readframes(1)) != 2:
                        raise ValueError('Decoded audio is truncated')
            if seconds <= 0:
                raise ValueError('Decoded audio is empty')
            return seconds

        def mismatch(seconds):
            return duration is not None and abs(seconds-duration) > max(2, duration*.001)

        duration_warning = None
        salvage_warning = None
        try:
            actual = decode()
            if mismatch(actual):
                if self.mounted_root(force=True) is None or self.fingerprint(source) != expected:
                    raise OSError('Source disconnected or changed before timestamp-preserving retry')
                self.log(f'Audio duration mismatch ({actual:.1f}s vs {duration:.1f}s); '
                         f'retrying with timestamp-preserving extraction: {source}')
                wav.unlink(missing_ok=True)
                self.require_local_space(expected_wav_bytes)
                original_seconds = actual
                actual = decode(timestamp_sync=True)
                if mismatch(actual):
                    synced_seconds = actual
                    extraction = 'timestamp-sync'
                    if abs(original_seconds-duration) <= abs(actual-duration):
                        # Bad timestamps can add minutes of artificial silence.
                        # Restore the normal decode when it was the closer result.
                        wav.unlink(missing_ok=True)
                        self.require_local_space(expected_wav_bytes)
                        actual = decode()
                        extraction = 'normal'
                    duration_warning = dict(
                        expected_seconds=duration, original_seconds=original_seconds,
                        timestamp_sync_seconds=synced_seconds, used_seconds=actual,
                        extraction=extraction,
                        warning='Duration mismatch accepted; subtitle timing or coverage may be incomplete.')
                else:
                    self.log(f'TIMESTAMP-SYNC duration validated ({actual:.3f}s vs {duration:.3f}s): {source}')
        except subprocess.CalledProcessError as error:
            self.ensure_runtime()
            if self._stop_preparation.is_set():
                raise futures.CancelledError('Audio preparation stopped')
            if error.returncode <= 0:
                raise
            if self.mounted_root(force=True) is None or self.fingerprint(source) != expected:
                raise OSError('Source disconnected or changed before audio salvage')
            self.log(f'SALVAGE audio after FFmpeg decode failure: {source}')
            wav.unlink(missing_ok=True)
            self.require_local_space(expected_wav_bytes)
            actual = decode(timestamp_sync=True, salvage=True)
            duration_warning = None
            salvage_warning = dict(
                expected_seconds=duration, used_seconds=actual,
                strict_exit_code=error.returncode, salvage_exit_code=salvage_exit_code,
                warning='Recovered audio after decode errors; subtitle timing or coverage may be incomplete.')
        root = self.mounted_root(force=duration_warning is not None or salvage_warning is not None)
        if root is None or self.fingerprint(source) != expected:
            raise OSError('Source disconnected or changed while decoding')
        self.require_local_space()
        if salvage_warning is not None:
            relative = str(source.relative_to(root))
            key = self.media_key(relative, expected)
            atomic_write(self.state / (key + '.salvage-warning.json'), json.dumps(dict(
                file=relative, fingerprint=expected,
                audio_extraction_version=AUDIO_EXTRACTION_VERSION,
                **salvage_warning)).encode())
            self.log(f'SALVAGED audio ({actual:.1f}s; FFmpeg exit {salvage_exit_code}); '
                     f'timing/coverage may be incomplete: {relative}')
        if duration_warning is not None:
            relative = str(source.relative_to(root))
            key = self.media_key(relative, expected)
            atomic_write(self.state / (key + '.duration-warning.json'), json.dumps(dict(
                file=relative, fingerprint=expected,
                audio_extraction_version=AUDIO_EXTRACTION_VERSION,
                **duration_warning)).encode())
            self.log(f'DURATION-WARNING: accepting decoded audio ({actual:.1f}s vs {duration:.1f}s; '
                     f'{duration_warning["extraction"]}); timing/coverage may be incomplete: {relative}')

    def ensure_audio(self, relative, expected, wav, ready):
        if ready.exists() and wav.exists():
            return
        self.require_local_space()
        root = self.wait_root()
        source = root / relative
        if self.fingerprint(source) != expected:
            raise ValueError('Source changed before audio preparation')
        self.log(f'EXTRACT audio: {relative}')
        started = time.monotonic()
        try:
            self.stage(source, wav, expected)
        except BaseException:
            self.invalidate_volume_cache()
            raise
        if self._stop_preparation.is_set():
            raise futures.CancelledError('Audio preparation stopped')
        atomic_write(ready, b'complete')
        self.log(f'EXTRACTED in {time.monotonic()-started:.1f}s: {relative}')

    def prepare_audio(self, relative):
        """Stage at most the next job; do not recognize, publish or mark it done."""
        started = time.monotonic()
        self.begin_volume_file()
        root = self.wait_root()
        source = root / relative
        if source.with_suffix('.srt').exists():
            return None
        expected = self.fingerprint(source)
        if expected[0] == 0:
            return None
        key = self.media_key(relative, expected)
        if ((self.state/(key+'.srt')).exists() or (self.state/(key+'.done')).exists()
                or ((self.state/(key+'.failed.json')).exists() and not getattr(self, 'retry_failed', False)
                    and not self.retry_extraction_failure(self.state/(key+'.failed.json')))):
            return None
        wav, ready = self.state/(key+'.wav'), self.state/(key+'.audio-ready')
        try:
            self.ensure_audio(relative, expected, wav, ready)
        except NoAudioStreamError as error:
            # Transfer the verified probe result to the foreground job instead
            # of probing the same video-only file again after prefetch fails.
            return dict(paths=(wav, ready), started=started,
                        error=error, fingerprint=expected)
        return dict(paths=(wav, ready), started=started)

    def publish(self, relative, payload, expected):
        while True:
            root = self.wait_root()
            source = root / relative
            target = source.with_suffix('.srt')
            temporary = None
            try:
                if self.fingerprint(source) != expected:
                    raise ValueError('Source file changed; cached subtitles were not published')
                if target.exists():
                    self.log(f'KEEP existing subtitle: {target}')
                    return
                # A unique same-volume file keeps independent batches from
                # staging over each other before the no-overwrite link.
                staging_path = target.with_name(f'.subtitle-{uuid.uuid4().hex}.part')
                with staging_path.open('xb') as out:
                    temporary = staging_path
                    out.write(payload)
                    out.flush()
                    os.fsync(out.fileno())
                # Reuse the bounded UUID cache; cached reads still verify the
                # filesystem device. Errors invalidate it and force a lookup.
                if self.mounted_root() != root:
                    raise OSError('Drive disconnected before subtitle commit')
                try:
                    os.link(temporary, target)
                except FileExistsError:
                    self.log(f'KEEP subtitle created by another application: {target}')
                return
            except OSError as error:
                self.invalidate_volume_cache()
                if self.mounted_root(force=True) is not None:
                    # Disk full / permissions / unsupported filesystem: leave
                    # the local result intact and stop instead of looping forever.
                    raise OSError(f'Cannot save SRT; local copy retained at {self.state}: {error}')
                self.log('Subtitle save interrupted; local result retained.')
            finally:
                if temporary is not None:
                    try:
                        temporary.unlink(missing_ok=True)
                    except OSError:
                        pass  # A disconnected volume may retain an unpublished partial.

    def process_one(self, index, total, relative, prepared=False, prepared_started=None,
                    preparation_error=None, preparation_fingerprint=None):
        """Own one video's staging, result, and publication in one worker."""
        job_started = prepared_started if prepared_started is not None else time.monotonic()
        if not prepared:
            self.begin_volume_file()
        try:
            root = self.wait_root()
            source = root / relative
            if source.with_suffix('.srt').exists():
                self.log(f'[{index}/{total}] SKIP existing SRT: {relative}')
                return 'skipped'
            try:
                expected = self.fingerprint(source)
            except OSError as error:
                self.invalidate_volume_cache()
                current_root = self.mounted_root(force=True)
                if current_root is None or current_root != root:
                    root = self.wait_root()
                    source = root / relative
                    expected = self.fingerprint(source)
                else:
                    self.log(f'Missing/unreadable file: {relative}: {error}')
                    return 'failed'
            if expected[0] == 0:
                self.log(f'[{index}/{total}] SKIP zero-byte file: {relative}')
                return 'skipped'
            key = self.media_key(relative, expected)
            result_path = self.state / (key + '.srt')
            done = self.state / (key + '.done')
            failed_marker = self.state / (key + '.failed.json')
            if (failed_marker.exists() and not result_path.exists() and not getattr(self, 'retry_failed', False)
                    and not self.retry_extraction_failure(failed_marker)):
                return 'known-failed'
            if done.exists() and not result_path.exists():
                self.log(f'SKIP previously completed transcript: {relative}')
                return 'skipped'
            wav = self.state / (key + '.wav')
            ready = self.state / (key + '.audio-ready')
            self.log(f'[{index}/{total}] {relative}')
            success = False
            permanent_failure = False
            last_error = ''
            for attempt in range(1, 4):
                try:
                    if not result_path.exists():
                        if attempt == 1 and preparation_error is not None and preparation_fingerprint == expected:
                            raise preparation_error
                        self.ensure_audio(relative, expected, wav, ready)
                        if self.model is None:
                            self.log(f'Loading FluidAudio v2 once for this worker (Neural Engine)… {relative}')
                            self.model = FluidAudioClient(self.state)
                        self.log(f'RECOGNIZE speech: {relative}')
                        start = time.monotonic()
                        try:
                            result = self.model.transcribe(wav)
                            recognition_seconds = time.monotonic() - start
                            payload = format_srt(result['words']).encode('utf-8')
                            del result
                        except Exception:
                            # Only inference/protocol/output-validation failures
                            # require a fresh recognizer on the next attempt.
                            self.close_model()
                            raise
                        atomic_write(result_path, payload)
                        self.log(f'RECOGNIZED in {recognition_seconds:.1f}s: {relative}')
                    payload = result_path.read_bytes()
                    if payload.strip():
                        self.log(f'SAVE subtitle: {relative}')
                        self.publish(relative, payload, expected)
                        self.log(f'SAVED: {relative}')
                    else:
                        self.log(f'No speech detected; recorded locally without creating an empty SRT: {relative}')
                    atomic_write(done, b'complete')
                    failed_marker.unlink(missing_ok=True)
                    result_path.unlink()
                    success = True
                    break
                except Exception as error:
                    self.invalidate_volume_cache()
                    last_error = f'{type(error).__name__}: {error}'
                    if isinstance(error, LocalStorageLow):
                        raise
                    if isinstance(error, RecognizerUnavailable):
                        raise  # A broken installation is not an input-file failure.
                    if isinstance(error, futures.CancelledError):
                        raise
                    if isinstance(error, OSError) and result_path.exists():
                        raise  # A save problem requires attention; never discard pending SRT.
                    mounted = self.mounted_root(force=True)
                    if isinstance(error, NoAudioStreamError) and mounted is not None:
                        try:
                            unchanged = self.fingerprint(mounted / relative) == expected
                        except OSError:
                            unchanged = False
                        if unchanged:
                            permanent_failure = True
                            self.log(f'PERMANENT input failure for {relative}: {last_error}; no retry needed.')
                            break
                    self.log(f'Attempt {attempt}/3 failed for {relative}: {last_error}')
                    if mounted is None:
                        self.wait_root()
                    if attempt < 3:
                        time.sleep(5)
            wav.unlink(missing_ok=True)
            ready.unlink(missing_ok=True)
            if not success:
                # Persist immediately, so Ctrl+C or a restart doesn't lose it.
                atomic_write(failed_marker, json.dumps(dict(
                    file=relative, fingerprint=expected, error=last_error,
                    audio_extraction_version=AUDIO_EXTRACTION_VERSION,
                    permanent=permanent_failure, attempts=attempt,
                    failed_at=time.strftime('%Y-%m-%d %H:%M:%S'))).encode())
            outcome = 'DONE' if success else 'FAILED'
            self.log(f'{outcome} total={time.monotonic() - job_started:.1f}s: {relative}')
            return 'saved' if success else 'failed'
        except OSError:
            raise

    def run(self):
        self.ensure_runtime()
        self._stop_preparation.clear()
        workers = self.args.workers
        self.log(f'Scanning volume with {workers} worker(s); FluidAudio Parakeet v2 on Neural Engine.')
        excluded = {name.casefold() for name in self.args.exclude_dir}
        self.log(f'Excluded directory names: {", ".join(sorted(excluded)) or "none"}')
        if getattr(self.args, 'exclude_list', []):
            self.log(f'Folder exclusion lists: {", ".join(map(str, self.args.exclude_list))}')
        files = self.scan()
        self.log(f'Found {len(files)} media files. Existing SRT files will be preserved.')
        if self.args.scan_only:
            return
        root = self.wait_root()
        self.import_previous_failures(root)
        # Claim each subtitle destination only once: two videos with the same
        # stem cannot race over an adjacent SRT or its temporary sibling.
        jobs = []
        destinations = set()
        skipped_srts = skipped_done = skipped_empty = 0
        known_failed = []
        for index, relative in enumerate(files, 1):
            destination = str(Path(relative).with_suffix('.srt')).casefold()
            if destination in destinations:
                self.log(f'SKIP duplicate subtitle destination: {relative}')
                continue
            destinations.add(destination)
            existing = getattr(self, 'scan_existing_srts', None)
            if (relative in existing if existing is not None else (root / relative).with_suffix('.srt').exists()):
                skipped_srts += 1
                continue
            try:
                expected = self.fingerprint(root / relative)
                if expected[0] == 0:
                    skipped_empty += 1
                    destinations.discard(destination)
                    continue
                key = self.media_key(relative, expected)
                pending_result = (self.state / (key + '.srt')).exists()
                if not pending_result and (self.state / (key + '.done')).exists():
                    skipped_done += 1
                    continue
                if (not pending_result and not getattr(self, 'retry_failed', False)
                        and (self.state / (key + '.failed.json')).exists()
                        and not self.retry_extraction_failure(self.state / (key + '.failed.json'))):
                    known_failed.append(relative)
                    continue
            except OSError:
                pass  # Let a worker handle disconnection / missing-file recovery.
            jobs.append(relative)
        jobs = [(i, len(jobs), relative) for i, relative in enumerate(jobs, 1)]
        self.log(f'Preflight: skipped {skipped_srts} existing SRTs, {skipped_done} completed files, '
                 f'{len(known_failed)} unchanged failures, {skipped_empty} zero-byte files; {len(jobs)} files queued.')
        if jobs:
            self.require_local_space()
        failures = list(known_failed)
        if workers == 1:
            if jobs and getattr(self.args, 'prefetch', True):
                self.run_pipeline(jobs, failures)
            else:
                for job in jobs:
                    if self.process_one(*job) in {'failed', 'known-failed'}:
                        failures.append(job[2])
        else:
            config = dict(state=str(self.state), uuid=self.uuid, subroot=str(self.subroot),
                          min_free_gb=getattr(self, 'min_free_gb', 20),
                          retry_failed=getattr(self, 'retry_failed', False))
            pool = futures.ProcessPoolExecutor(
                max_workers=workers, mp_context=multiprocessing.get_context('spawn'),
                initializer=initialize_worker, initargs=(config,))
            pending = {}
            iterator = iter(jobs)
            try:
                prefetch = getattr(self.args, 'prefetch', True)
                if prefetch:
                    # Each lane owns disjoint jobs, one recognizer and at most
                    # two staged WAVs. Submit only N long-lived pool tasks.
                    for lane in range(min(workers, len(jobs))):
                        pending[pool.submit(process_pipeline, jobs[lane::workers])] = None
                else:
                    for _ in range(workers):
                        job = next(iterator, None)
                        if job is not None:
                            pending[pool.submit(process_video, *job)] = job[2]
                while pending:
                    finished, _ = futures.wait(pending, return_when=futures.FIRST_COMPLETED)
                    for future in finished:
                        relative = pending.pop(future)
                        if prefetch:
                            failures.extend(future.result())
                        else:
                            if future.result() in {'failed', 'known-failed'}:
                                failures.append(relative)
                            job = next(iterator, None)
                            if job is not None:
                                pending[pool.submit(process_video, *job)] = job[2]
                pool.shutdown(wait=True)
            except BaseException:
                stop_pool(pool)
                raise
        atomic_write(self.state / 'failed-files.json', json.dumps(failures, indent=2).encode())
        self.log(f'Finished. {len(failures)} unresolved failed files. Use --retry-failed to retry unchanged failures.')

    def run_pipeline(self, jobs, failures):
        self.log('Preparing one file ahead; UUID cache: five files / ten seconds, including SRT publication; device checks on cached reads.')
        executor = futures.ThreadPoolExecutor(max_workers=1, thread_name_prefix='audio-prefetch')
        pending = executor.submit(self.prepare_audio, jobs[0][2])
        try:
            for index, job in enumerate(jobs):
                prepared_audio = None
                try:
                    prepared_audio = pending.result()
                except (LocalStorageLow, futures.CancelledError):
                    raise
                except Exception as error:
                    self.invalidate_volume_cache()
                    self.log(f'Preparation failed; normal retries will handle {job[2]}: {type(error).__name__}: {error}')
                pending = (executor.submit(self.prepare_audio, jobs[index+1][2])
                           if index+1 < len(jobs) else None)
                outcome = self.process_one(*job, prepared=True,
                                           prepared_started=prepared_audio['started'] if prepared_audio else None,
                                           preparation_error=prepared_audio.get('error') if prepared_audio else None,
                                           preparation_fingerprint=prepared_audio.get('fingerprint') if prepared_audio else None)
                if outcome in {'failed', 'known-failed'}:
                    failures.append(job[2])
                if prepared_audio:
                    # Includes an SRT created by another app or a source changed
                    # between preparation and recognition; do not leak its WAV.
                    for path in prepared_audio['paths']:
                        path.unlink(missing_ok=True)
        finally:
            self.cancel_preparation()
            if pending is not None:
                pending.cancel()
            executor.shutdown(wait=True, cancel_futures=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('root', type=Path, help='Folder containing media to subtitle')
    parser.add_argument('--state', type=Path, required=True,
                        help='Local state directory for this media folder')
    parser.add_argument('--scan-only', action='store_true', help='Inventory only; no transcription or SRT writes')
    parser.add_argument('--workers', type=int, choices=range(1, 5), default=2,
                        help='Concurrent FluidAudio processes: 1–4 (default: 2, extraction ahead per worker)')
    parser.add_argument('--exclude-dir', action='append', default=[],
                        help='Skip folders with this name at any depth, ignoring case; repeat to add names')
    parser.add_argument('--exclude-list', type=Path, action='append', default=[],
                        help='File of excluded folder paths relative to the scan root; repeatable')
    parser.add_argument('--min-free-gb', type=float, default=20,
                        help='Reserve this much free local disk space before staging (GiB; default: 20)')
    parser.add_argument('--retry-failed', action='store_true',
                        help='Retry previously failed files even if size and modification time are unchanged')
    parser.add_argument('--no-prefetch', dest='prefetch', action='store_false',
                        help='Disable one-file-ahead extraction (default: enabled in every worker)')
    args = parser.parse_args()
    if args.min_free_gb < 0:
        parser.error('--min-free-gb must be nonnegative')
    try:
        # GUI launchers can inherit SIGINT ignored. The parent must handle it
        # so it can stop its worker groups and release the state lock.
        signal.signal(signal.SIGINT, signal.default_int_handler)
        runner = Runner(args)
        try:
            runner.run()
        finally:
            runner.cancel_preparation()
            runner.close_model()
    except KeyboardInterrupt:
        print('\nStopped. Rerun the same command to resume.', flush=True)
        return 130
    except Exception as error:
        print(f'\nStopped: {error}\nLocal state is retained; rerun to resume.', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
