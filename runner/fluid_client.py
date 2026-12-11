"""Persistent local FluidAudio worker using a bounded JSON-lines protocol."""
import json
import os
from pathlib import Path
import select
import subprocess
import time

DEFAULT_BINARY = Path(__file__).resolve().with_name('fluid-subtitle-worker')
DEFAULT_MODELS = Path(os.environ.get(
    'SUBTITLE_MODELS_DIR',
    str(Path.home() / 'Library/Application Support/Subtitle Folder/Models'),
)).expanduser().resolve()


class RecognizerUnavailable(RuntimeError):
    """A setup failure must stop the run, not mark every source as damaged."""


class FluidAudioClient:
    def __init__(self, state, binary=DEFAULT_BINARY, models=DEFAULT_MODELS):
        if not binary.is_file() or not os.access(binary, os.X_OK):
            raise RecognizerUnavailable(f'Missing FluidAudio worker executable: {binary}')
        self.buffer = b''
        self.error_log = (Path(state) / 'fluidaudio.log').open('ab')
        # Inherit the Python worker's process group so cancellation stops both
        # the recognizer and FFmpeg, including when decoding is in flight.
        self.process = subprocess.Popen([str(binary), str(models)], stdin=subprocess.PIPE,
                                        stdout=subprocess.PIPE, stderr=self.error_log)
        try:
            if self.read_reply(timeout=300) != {'ready': True}:
                raise RuntimeError('FluidAudio did not confirm model readiness')
        except Exception as error:
            self.close()
            raise RecognizerUnavailable('Cannot initialize FluidAudio v2; see fluidaudio.log') from error
        except BaseException:
            self.close()
            raise

    def read_reply(self, timeout):
        deadline = time.monotonic() + timeout
        while b'\n' not in self.buffer:
            remaining = deadline-time.monotonic()
            if remaining <= 0 or not select.select([self.process.stdout], [], [], remaining)[0]:
                raise TimeoutError('FluidAudio timed out; see fluidaudio.log')
            chunk = os.read(self.process.stdout.fileno(), 65536)
            if not chunk:
                raise RuntimeError('FluidAudio worker exited; see fluidaudio.log')
            self.buffer += chunk
            if len(self.buffer) > 32*1024**2:
                raise RuntimeError('FluidAudio response exceeded the safety limit')
        line, self.buffer = self.buffer.split(b'\n', 1)
        result = json.loads(line)
        if not isinstance(result, dict):
            raise ValueError('Invalid FluidAudio protocol reply')
        return result

    def transcribe(self, wav):
        try:
            self.process.stdin.write(json.dumps({'wav': str(wav)}).encode('utf-8')+b'\n')
            self.process.stdin.flush()
            reply = self.read_reply(timeout=7200)
            if not reply.get('ok'):
                raise RuntimeError(reply.get('error', 'FluidAudio transcription failed'))
            if not isinstance(reply.get('words'), list) or not isinstance(reply.get('text'), str):
                raise ValueError('Invalid FluidAudio transcript reply')
            if reply['text'].strip() and not reply['words']:
                raise ValueError('Nonempty FluidAudio transcript has no timestamps')
            return reply
        except BaseException:
            self.close()
            raise

    def close(self):
        if self.process.stdin and not self.process.stdin.closed:
            try:
                self.process.stdin.close()
            except OSError:
                pass
        if self.process.poll() is None:
            try:
                self.process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self.process.terminate()
                try:
                    self.process.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    self.process.kill()
                    self.process.wait()
        if self.process.stdout:
            self.process.stdout.close()
        self.error_log.close()
