"""yt-dlp downloader that runs the Deno SABR helper and relays its HTTP requests through yt-dlp."""

import base64
import json
import os
import shutil
import struct
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import IO, Any, cast
from urllib.parse import urlsplit

from yt_dlp.cookies import YoutubeDLCookieJar
from yt_dlp.downloader.common import FileDownloader
from yt_dlp.networking import Request
from yt_dlp.networking.exceptions import HTTPError
from yt_dlp.utils import NO_DEFAULT, DownloadError, determine_protocol


PROTOCOL = 'sabr_googlevideo'

# Location of the Deno helper and its dependency configuration
DENO_DIR = Path(__file__).with_name('deno')

# The helper only needs YouTube, its media servers and Google's BotGuard endpoints
ALLOWED_HOST_SUFFIXES = ('.youtube.com', '.googlevideo.com', '.google.com', '.googleapis.com')

# Frame kinds understood by the Deno helper
FRAME_JOB = 0
FRAME_RESPONSE_HEAD = 1
FRAME_BODY = 2
FRAME_END = 3
FRAME_ERROR = 4

# Response headers that no longer describe the body after yt-dlp has decoded it
DROPPED_RESPONSE_HEADERS = {'content-encoding', 'content-length', 'transfer-encoding'}

# Oldest Deno that runs the helper (older releases lack Node.js APIs used by undici, a dependency of YouTube.js)
MIN_DENO_VERSION = (2, 8, 0)

# Environment variables that Deno itself needs to locate its cache and to download the npm packages on first use
## The helper script cannot read them: it may only read DENO_HELPER_ENV
PASSED_ENV_NAMES = {
    'HOME',
    'USERPROFILE',
    'LOCALAPPDATA',
    'APPDATA',
    'XDG_CACHE_HOME',
    'SYSTEMROOT',
    'TEMP',
    'TMP',
    'TMPDIR',
    'HTTP_PROXY',
    'HTTPS_PROXY',
    'ALL_PROXY',
    'NO_PROXY',
    'SSL_CERT_FILE',
    'SSL_CERT_DIR',
}
PASSED_ENV_PREFIXES = ('DENO_', 'NPM_CONFIG_')

# Environment variables that the npm dependencies of the helper read for optional settings
## The proxy variables that undici would read are left out, because every request goes through yt-dlp
DENO_HELPER_ENV = ('BUF_BIGINT_DISABLE', 'CI', 'JEST_WORKER_ID', 'NO_COLOR', 'UNDICI_NO_WASM_SIMD', 'UNDICI_USE_MILO')


def is_allowed_url(url: str) -> bool:
    """
    Check whether the helper may access a URL.

    Args:
        url (str): URL requested by the helper or reached by following redirects

    Returns:
        bool: Whether the URL is HTTPS on the default port of YouTube, its media servers or Google's endpoints
    """

    parts = urlsplit(url)
    hostname = parts.hostname or ''
    return (
        parts.scheme == 'https'
        and parts.port in (None, 443)
        and parts.username is None
        and (hostname == 'youtube.com' or hostname.endswith(ALLOWED_HOST_SUFFIXES))
    )


class SabrGoogleVideoFD(FileDownloader):
    """
    Download SABR tracks with the Deno helper.

    A video track and an audio track of the same video are fetched in one SABR session.
    Deno runs without network permission and every request goes through `YoutubeDL.urlopen`.
    """

    # yt-dlp assigns these at runtime, but its type stubs do not declare them
    ydl: Any
    write_debug: Any
    report_warning: Any
    _hook_progress: Any

    def real_download(self, filename: str, info_dict: Any) -> bool:
        """
        Download the requested SABR tracks.

        Args:
            filename (str): Output file name chosen by yt-dlp
            info_dict (Any): Info dict of the video, with `requested_formats` when merging

        Returns:
            bool: Whether the download finished
        """

        formats: list[dict[str, Any]] = info_dict.get('requested_formats') or [info_dict]
        if filename == '-':
            raise DownloadError('SABR formats cannot be written to standard output')
        if any(f.get('protocol') != PROTOCOL for f in formats):
            raise DownloadError('All requested formats must use the SABR protocol to share one session')
        video = [f for f in formats if f.get('vcodec') not in (None, 'none')]
        audio = [f for f in formats if f.get('vcodec') in (None, 'none') and f.get('acodec') not in (None, 'none')]
        if len(video) > 1 or len(audio) > 1 or not (video or audio):
            raise DownloadError('Select at most one SABR video track and one SABR audio track')

        runtime = self.ydl._js_runtimes.get('deno')  # pyright: ignore[reportPrivateUsage]
        runtime_info = runtime.info if runtime else None
        if not runtime_info or runtime_info.version_tuple < MIN_DENO_VERSION:
            raise DownloadError(
                f'SABR downloads require Deno {".".join(map(str, MIN_DENO_VERSION))} or later '
                f'(found: {runtime_info.version if runtime_info else "none"}). '
                'Install Deno or point yt-dlp to it with --js-runtimes'
            )

        # --check-formats passes a single format without the video fields, so the video ID is kept in each format
        video_id = formats[0]['_sabr_googlevideo'].get('videoId') or info_dict.get('id')
        if (self.params or {}).get('test'):
            # A test download would start a whole playback session, so report the format as usable without one
            self.to_screen(f'[sabr_googlevideo] Skipping the test download of {formats[0].get("format_id")}')
            return True

        # Name the work directory after the output file like the `.part` files of yt-dlp, so that it is clear
        # which download the directory belongs to
        ## The name is shortened so that the directory name stays within the 255-byte limit of file systems
        output_path = Path(filename).resolve()
        name_prefix = output_path.name.encode()[:120].decode(errors='ignore')
        started = time.time()
        with TemporaryDirectory(prefix=f'{name_prefix}.sabr-', dir=output_path.parent) as work:
            work_path = Path(work)
            outputs: list[tuple[Path, str]] = []
            job: dict[str, Any] = {
                'videoId': video_id,
            }
            # Deno splits permission lists at commas, so a cache directory with a comma in its path is not used
            cache_dir = self._prepare_cache_dir()
            if cache_dir and ',' not in str(cache_dir):
                job['cacheDir'] = str(cache_dir)
            else:
                cache_dir = None
            for kind, selected in (('video', video), ('audio', audio)):
                if not selected:
                    continue
                track = dict(selected[0]['_sabr_googlevideo'])
                track.pop('videoId', None)
                job['maxAttempts'] = track.pop('maxAttempts', 4)
                job[kind] = track
                # The helper runs in the work directory and writes the tracks there by relative path,
                # so that the permissions do not depend on the output file name, which may contain commas
                job[f'{kind}Path'] = kind
                outputs.append((work_path / kind, selected[0].get('filepath') or filename))

            command = [
                # The helper gets neither PATH nor the original working directory, so a bare command name such as
                # `deno` or a relative path is resolved here with the PATH and working directory of yt-dlp
                os.path.abspath(shutil.which(runtime_info.path) or runtime_info.path),
                'run',
                '--quiet',
                '--no-prompt',
                f'--config={DENO_DIR / "deno.json"}',
                f'--allow-write=.{f",{cache_dir}" if cache_dir else ""}',
                *([f'--allow-read={cache_dir}'] if cache_dir else []),
                f'--allow-env={",".join(DENO_HELPER_ENV)}',
                str(DENO_DIR / 'main.ts'),
            ]
            self.write_debug(f'Starting SABR helper for {video_id}: {" ".join(command)}')
            result = self._run_helper(command, job, work_path, filename, info_dict)

            for kind, selected in (('video', video), ('audio', audio)):
                delivered = (result.get('tracks') or {}).get(kind) or {}
                if selected and delivered.get('itag') not in (None, selected[0]['_sabr_googlevideo']['itag']):
                    self.report_warning(
                        f'[sabr_googlevideo] The WEB player does not offer itag {selected[0]["_sabr_googlevideo"]["itag"]}; '
                        f'downloaded the equivalent itag {delivered["itag"]} instead'
                    )

            for path, target in outputs:
                if not path.is_file() or path.stat().st_size == 0:
                    raise DownloadError(f'The SABR helper did not write the {path.name} track')
                path.replace(target)

        # Report the end only after every track is in place, so that hooks can open the files
        self._hook_progress(
            {
                'status': 'finished',
                'downloaded_bytes': sum(
                    (track or {}).get('bytes', 0)
                    for kind, track in (result.get('tracks') or {}).items()
                    if kind in ('video', 'audio')
                ),
                'elapsed': time.time() - started,
                'filename': filename,
            },
            info_dict,
        )
        attempts = result.get('attempts', 1)
        self.write_debug(f'[sabr_googlevideo] Timings: {(result.get("tracks") or {}).get("timings")}')
        self.to_screen(
            f'[sabr_googlevideo] Downloaded {info_dict["id"]} in {attempts} '
            f'{"attempt" if attempts == 1 else "attempts"} ({result.get("rejections", 0)} rejected by YouTube)'
        )
        return True

    def _prepare_cache_dir(self) -> Path | None:
        """
        Create the directory where the helper keeps the parsed YouTube player between downloads.

        YouTube.js needs about 170 MB of memory to parse a new player, so reusing the result keeps
        later downloads light. The directory is placed in yt-dlp's cache and follows `--no-cache-dir`.

        Returns:
            Path | None: Cache directory, or None when yt-dlp's cache is disabled or not writable
        """

        if not self.ydl.cache.enabled:
            return None
        # yt-dlp has no public accessor for its cache root, which it has resolved the same way for years
        # The helper runs in the work directory, so a relative --cache-dir is resolved against yt-dlp's directory here
        cache_dir = Path(getattr(self.ydl.cache, '_get_root_dir')()).resolve() / 'sabr_googlevideo'
        try:
            cache_dir.mkdir(parents=True, exist_ok=True)
        except OSError as error:
            self.report_warning(f'[sabr_googlevideo] Cannot create the cache directory {cache_dir}: {error}')
            return None
        return cache_dir

    def _run_helper(
        self,
        command: list[str],
        job: dict[str, Any],
        work_path: Path,
        filename: str,
        info_dict: dict[str, Any],
    ) -> dict[str, Any]:
        """
        Run the Deno helper and serve its HTTP requests until it reports the result.

        Args:
            command (list[str]): Deno command line
            job (dict[str, Any]): Job description sent to the helper
            work_path (Path): Work directory, used as the current directory of the helper
            filename (str): Output file name used in progress reports
            info_dict (dict[str, Any]): Info dict passed to progress hooks

        Returns:
            dict[str, Any]: Result message of the helper
        """

        write_lock = threading.Lock()
        cancelled: set[int] = set()
        closed = threading.Event()
        # Keep cookies inside each playback so that a retry starts with a fresh visitor
        cookie_jar = [YoutubeDLCookieJar()]
        started = time.time()

        def write_frame(stdin: IO[bytes], request_id: int, kind: int, payload: bytes = b'') -> None:
            # Frames are a 32-bit length, a 32-bit request ID, a kind byte and the payload
            with write_lock:
                if closed.is_set():
                    return
                stdin.write(struct.pack('>IIB', len(payload) + 5, request_id, kind) + payload)
                stdin.flush()

        def relay(stdin: IO[bytes], message: dict[str, Any]) -> None:
            request_id: int = message['id']
            try:
                hostname = urlsplit(message['url']).hostname or ''
                if not is_allowed_url(message['url']):
                    raise DownloadError(f'The SABR helper requested an unexpected host: {hostname}')
                request = Request(
                    message['url'],
                    data=base64.b64decode(message['body'], validate=True) if message.get('body') else None,
                    headers=dict(message['headers']),
                    method=message['method'],
                    extensions={'cookiejar': cookie_jar[0]},
                )
                relay_started = time.time()
                try:
                    response = self.ydl.urlopen(request)
                except HTTPError as error:
                    # Pass HTTP errors to the helper, which interprets the status itself
                    response = error.response
                with response:
                    # yt-dlp follows redirects by itself, so check where the response finally came from
                    if not is_allowed_url(response.url):
                        raise DownloadError(
                            f'A request of the SABR helper was redirected to an unexpected host: '
                            f'{urlsplit(response.url).hostname}'
                        )
                    headers = [
                        [name, value]
                        for name, value in response.headers.items()
                        if name.lower() not in DROPPED_RESPONSE_HEADERS
                    ]
                    write_frame(
                        stdin,
                        request_id,
                        FRAME_RESPONSE_HEAD,
                        json.dumps({'status': response.status, 'headers': headers}).encode(),
                    )
                    received = 0
                    while request_id not in cancelled and not closed.is_set() and (block := response.read(64 * 1024)):
                        received += len(block)
                        write_frame(stdin, request_id, FRAME_BODY, block)
                write_frame(stdin, request_id, FRAME_END)
                self.write_debug(
                    f'[sabr_googlevideo] {message["method"]} {hostname} -> {response.status} '
                    f'({received} bytes in {time.time() - relay_started:.2f}s)'
                )
            except Exception as error:
                if request_id not in cancelled and not closed.is_set():
                    write_frame(stdin, request_id, FRAME_ERROR, json.dumps({'message': str(error)}).encode())

        def forward_stderr(stderr: IO[bytes]) -> None:
            for line in stderr:
                self.write_debug(f'[sabr_googlevideo] {line.decode(errors="replace").rstrip()}')

        result: dict[str, Any] | None = None
        error_message: str | None = None
        with (
            subprocess.Popen(
                command,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                cwd=work_path,
                env={
                    **{
                        name: value
                        for name, value in os.environ.items()
                        if name.upper() in PASSED_ENV_NAMES or name.upper().startswith(PASSED_ENV_PREFIXES)
                    },
                    'NO_COLOR': '1',
                },
            ) as process,
            ThreadPoolExecutor(max_workers=8, thread_name_prefix='sabr-relay') as executor,
        ):
            assert process.stdin and process.stdout and process.stderr
            stdin = process.stdin
            threading.Thread(target=forward_stderr, args=(process.stderr,), daemon=True).start()
            try:
                write_frame(stdin, 0, FRAME_JOB, json.dumps(job).encode())
                for line in process.stdout:
                    message = json.loads(line)
                    match message.get('type'):
                        case 'request':
                            executor.submit(relay, stdin, message)
                        case 'cancel':
                            cancelled.add(message['id'])
                        case 'progress':
                            elapsed = time.time() - started
                            downloaded, total = message['downloaded'], message['total'] or None
                            speed = downloaded / elapsed if elapsed > 0 else None
                            self._hook_progress(
                                {
                                    'status': 'downloading',
                                    'downloaded_bytes': downloaded,
                                    'total_bytes': total,
                                    'elapsed': elapsed,
                                    'speed': speed,
                                    'eta': (total - downloaded) / speed if total and speed else None,
                                    'filename': filename,
                                },
                                info_dict,
                            )
                        case 'rejected':
                            cookie_jar[0] = YoutubeDLCookieJar()
                            self.to_screen(
                                f'[sabr_googlevideo] {message.get("reason", "YouTube rejected the playback")} '
                                f'in attempt {message["attempt"]}; starting a new playback'
                            )
                        case 'done':
                            result = message
                            self.write_debug(f'[sabr_googlevideo] Result: {json.dumps(message)}')
                        case 'error':
                            error_message = message['message']
                        case _:
                            self.write_debug(f'[sabr_googlevideo] {message}')
            except BrokenPipeError:
                pass
            finally:
                # Stop pending relays from writing to a closed pipe
                with write_lock:
                    closed.set()
                if process.poll() is None and result is None:
                    process.kill()
                process.wait()
                executor.shutdown(wait=False, cancel_futures=True)

        if result is None or process.returncode != 0:
            raise DownloadError(f'SABR download failed: {error_message or f"helper exited with {process.returncode}"}')
        return result


def install() -> None:
    """
    Register the SABR downloader with yt-dlp.

    yt-dlp downloads the parts of a merged format separately unless one downloader handles all of them.
    Wrap the downloader selection so that a SABR video and audio pair is fetched in one session.
    """

    getattr(sys.modules['yt_dlp.downloader'], 'PROTOCOL_MAP')[PROTOCOL] = SabrGoogleVideoFD
    youtube_dl_module = sys.modules['yt_dlp.YoutubeDL']
    original = getattr(youtube_dl_module, 'get_suitable_downloader')
    if getattr(original, 'sabr_googlevideo', False):
        return

    def get_suitable_downloader(
        info_dict: dict[str, Any],
        params: dict[str, Any] | None = None,
        default: Any = NO_DEFAULT,
        protocol: str | None = None,
        to_stdout: bool = False,
    ) -> Any:
        protocols = (protocol or determine_protocol(cast(Any, info_dict))).split('+')
        if not to_stdout and set(protocols) == {PROTOCOL}:
            return SabrGoogleVideoFD
        return original(info_dict, params or {}, default, protocol, to_stdout)

    get_suitable_downloader.sabr_googlevideo = True  # pyright: ignore[reportFunctionMemberAccess]
    setattr(youtube_dl_module, 'get_suitable_downloader', get_suitable_downloader)
