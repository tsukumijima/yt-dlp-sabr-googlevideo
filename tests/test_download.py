"""End-to-end tests that download real YouTube videos through SABR."""

import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any, cast

import pytest
from yt_dlp import YoutubeDL
from yt_dlp.utils import DownloadError

from yt_dlp_sabr_googlevideo import extract_sabr_formats


# A public 136-second video; SABR stops after about 60 seconds of media unless the PO token is accepted
VIDEO_URL = 'https://www.youtube.com/watch?v=XqZsoesa55w'
VIDEO_DURATION = 136

# Tests that download from YouTube run locally, while CI runs only the tests that make no request to YouTube
requires_youtube = pytest.mark.skipif(
    os.environ.get('CI') == 'true', reason='Real YouTube downloads run only outside CI'
)

# A player response in the shape YouTube returns, used by the tests that make no request to YouTube
PLAYER_RESPONSE: dict[str, Any] = {
    'streamingData': {
        'serverAbrStreamingUrl': 'https://rr1---sn-example.googlevideo.com/videoplayback?sabr=1',
        'adaptiveFormats': [
            {
                'itag': 137,
                'mimeType': 'video/mp4; codecs="avc1.640028"',
                'width': 1920,
                'height': 1080,
                'fps': 30,
                'bitrate': 4000000,
                'quality': 'hd1080',
                'qualityLabel': '1080p',
            },
            {
                'itag': 140,
                'mimeType': 'audio/mp4; codecs="mp4a.40.2"',
                'bitrate': 130000,
                'quality': 'tiny',
                'audioQuality': 'AUDIO_QUALITY_MEDIUM',
                'audioSampleRate': '44100',
                'audioChannels': 2,
            },
        ],
    },
}


def find_deno() -> str:
    """
    Locate the Deno executable used by the tests.

    Returns:
        str: Path given by the DENO environment variable, or the deno found in PATH
    """

    deno = os.environ.get('DENO') or shutil.which('deno') or str(Path.home() / '.deno' / 'bin' / 'deno')
    if not Path(deno).is_file():
        pytest.skip('Deno is not installed')
    return deno


def probe(path: Path) -> dict[str, Any]:
    """
    Read stream information from a downloaded file with ffprobe.

    Args:
        path (Path): Downloaded media file

    Returns:
        dict[str, Any]: ffprobe output with format and stream entries
    """

    output = subprocess.run(
        ['ffprobe', '-v', 'error', '-show_format', '-show_streams', '-of', 'json', str(path)],
        capture_output=True,
        check=True,
        text=True,
    ).stdout
    return json.loads(output)


def make_ydl(output_dir: Path, format_spec: str | None = None, **params: Any) -> YoutubeDL:
    """
    Create a YoutubeDL instance that uses the test Deno and writes into a temporary directory.

    Args:
        output_dir (Path): Directory for downloaded files
        format_spec (str | None): Format selector, or None for the yt-dlp default
        params (Any): Additional YoutubeDL parameters

    Returns:
        YoutubeDL: Configured instance with plugins loaded
    """

    options: dict[str, Any] = {
        'js_runtimes': {'deno': {'path': find_deno()}},
        'outtmpl': str(output_dir / '%(id)s.%(format_id)s.%(ext)s'),
        'format': format_spec,
        'quiet': True,
        'noprogress': True,
        **params,
    }
    # The type stubs of yt-dlp do not cover every parameter used here
    return YoutubeDL(cast(Any, options))


def extract_info(**params: Any) -> dict[str, Any]:
    """
    Extract the test video without downloading it.

    Args:
        params (Any): Additional YoutubeDL parameters

    Returns:
        dict[str, Any]: Info dict of the test video
    """

    with make_ydl(Path('.'), **params) as ydl:
        info = ydl.extract_info(VIDEO_URL, download=False)
    assert info is not None
    return cast(dict[str, Any], info)


@requires_youtube
def test_sabr_formats_are_listed_below_https() -> None:
    """SABR tracks are added as separate formats, and HTTPS stays preferred at the same quality."""

    info = extract_info()
    sabr = [f for f in info['formats'] if f.get('protocol') == 'sabr_googlevideo']
    assert {'137-sabr', '140-sabr'} <= {f['format_id'] for f in sabr}
    assert max(f.get('height') or 0 for f in sabr) == 1080
    # The regular formats of this video include 1080p, so the default selection must not need SABR
    assert all(f['protocol'] != 'sabr_googlevideo' for f in info['requested_formats'])


@requires_youtube
def test_sabr_formats_can_be_disabled() -> None:
    """The sabr=never extractor argument removes the SABR formats."""

    info = extract_info(extractor_args={'youtube': {'sabr': ['never']}})
    assert all(f.get('protocol') != 'sabr_googlevideo' for f in info['formats'])


@requires_youtube
def test_video_and_audio_are_downloaded_in_one_session(tmp_path: Path) -> None:
    """A SABR video and audio pair beyond the first minute is downloaded completely and merged."""

    with make_ydl(tmp_path, '137-sabr+140-sabr') as ydl:
        assert ydl.download([VIDEO_URL]) == 0
    files = [path for path in tmp_path.iterdir() if not path.name.startswith('.')]
    assert len(files) == 1
    result = probe(files[0])
    codecs = {stream['codec_type']: stream for stream in result['streams']}
    assert codecs['video']['codec_name'] == 'h264'
    assert codecs['video']['height'] == 1080
    assert codecs['audio']['codec_name'] == 'aac'
    assert float(result['format']['duration']) == pytest.approx(VIDEO_DURATION, abs=1)


@requires_youtube
@pytest.mark.parametrize(
    ('format_spec', 'codec_type', 'codec_name'),
    [
        ('251-sabr', 'audio', 'opus'),
        ('399-sabr', 'video', 'av1'),
    ],
)
def test_single_track_is_downloaded(tmp_path: Path, format_spec: str, codec_type: str, codec_name: str) -> None:
    """
    An audio-only or video-only SABR format is downloaded on its own.

    Args:
        tmp_path (Path): Temporary output directory
        format_spec (str): SABR format to download
        codec_type (str): Expected stream type
        codec_name (str): Expected codec of the stream
    """

    with make_ydl(tmp_path, format_spec) as ydl:
        assert ydl.download([VIDEO_URL]) == 0
    files = [path for path in tmp_path.iterdir() if not path.name.startswith('.')]
    assert len(files) == 1
    result = probe(files[0])
    assert [(s['codec_type'], s['codec_name']) for s in result['streams']] == [(codec_type, codec_name)]
    assert float(result['format']['duration']) == pytest.approx(VIDEO_DURATION, abs=1)


@requires_youtube
def test_sabr_video_is_merged_with_https_audio(tmp_path: Path) -> None:
    """A SABR video track can be combined with a regular HTTPS audio format."""

    with make_ydl(tmp_path, '398-sabr+140') as ydl:
        assert ydl.download([VIDEO_URL]) == 0
    files = [path for path in tmp_path.iterdir() if not path.name.startswith('.')]
    assert len(files) == 1
    result = probe(files[0])
    assert sorted((s['codec_type'], s['codec_name']) for s in result['streams']) == [('audio', 'aac'), ('video', 'av1')]
    assert float(result['format']['duration']) == pytest.approx(VIDEO_DURATION, abs=1)


@requires_youtube
def test_equivalent_track_is_used_when_itag_is_missing(tmp_path: Path) -> None:
    """When the WEB player response lacks the listed itag, a track of the same codec and size is downloaded."""

    class WarningLogger:
        """Collect the warnings that yt-dlp reports."""

        def __init__(self) -> None:
            self.warnings: list[str] = []

        def debug(self, message: str) -> None:
            pass

        def info(self, message: str) -> None:
            pass

        def warning(self, message: str) -> None:
            self.warnings.append(message)

        def error(self, message: str) -> None:
            pass

    logger = WarningLogger()
    with make_ydl(tmp_path, '137-sabr+140-sabr', logger=logger) as ydl:
        info = cast(dict[str, Any], ydl.extract_info(VIDEO_URL, download=False))
        # Simulate a listing client that offers an itag the WEB player does not know
        video_format = next(f for f in info['formats'] if f['format_id'] == '137-sabr')
        video_format['_sabr_googlevideo']['itag'] = 99999
        ydl.process_ie_result(cast(Any, info), download=True)
    files = [path for path in tmp_path.iterdir() if not path.name.startswith('.')]
    assert len(files) == 1
    result = probe(files[0])
    codecs = {stream['codec_type']: stream for stream in result['streams']}
    assert codecs['video']['codec_name'] == 'h264'
    assert codecs['video']['height'] == 1080
    assert float(result['format']['duration']) == pytest.approx(VIDEO_DURATION, abs=1)
    assert any('itag 99999' in warning and 'itag 137' in warning for warning in logger.warnings)


@requires_youtube
def test_work_directory_is_named_after_the_output_file(tmp_path: Path) -> None:
    """The temporary work directory starts with the output file name and is removed after the download."""

    seen: list[str] = []

    def record_entries(progress: dict[str, Any]) -> None:
        # Record the directory entries while the download is running
        if progress['status'] == 'downloading':
            seen.extend(path.name for path in tmp_path.iterdir() if path.is_dir())

    with make_ydl(tmp_path, '251-sabr', progress_hooks=[record_entries]) as ydl:
        assert ydl.download([VIDEO_URL]) == 0
    assert seen
    assert all(name.startswith('XqZsoesa55w.251-sabr.') and '.sabr-' in name for name in seen)
    assert [path for path in tmp_path.iterdir() if path.is_dir()] == []


@requires_youtube
def test_only_the_parsed_player_is_cached(tmp_path: Path) -> None:
    """The parsed player is kept in yt-dlp's cache directory, while the session data with the visitor ID is not."""

    cache_dir = tmp_path / 'cache'
    output_dir = tmp_path / 'output'
    with make_ydl(output_dir, '251-sabr', cachedir=str(cache_dir)) as ydl:
        assert ydl.download([VIDEO_URL]) == 0
    cached = [path.name for path in (cache_dir / 'sabr_googlevideo').iterdir()]
    assert len(cached) == 1
    assert cached[0].startswith('player-') and cached[0].endswith('.bin')


@pytest.mark.parametrize(
    ('regular_height', 'expected'),
    [
        (360, ['137-sabr', '140-sabr']),
        (1080, ['137', '140']),
    ],
)
def test_default_selection_prefers_sabr_only_when_it_is_better(regular_height: int, expected: list[str]) -> None:
    """
    The default format selection picks SABR tracks only when the regular formats are worse.

    Args:
        regular_height (int): Best height among the regular formats
        expected (list[str]): Format IDs that the default selection should pick
    """

    regular = [
        {
            'format_id': '18',
            'url': 'https://rr1---sn-example.googlevideo.com/videoplayback?itag=18',
            'ext': 'mp4',
            'width': 640,
            'height': 360,
            'fps': 30,
            'vcodec': 'avc1.42001E',
            'acodec': 'mp4a.40.2',
            'quality': 6,
            'protocol': 'https',
            'source_preference': -1,
        }
    ]
    if regular_height == 1080:
        regular += [
            {
                'format_id': '137',
                'url': 'https://rr1---sn-example.googlevideo.com/videoplayback?itag=137',
                'ext': 'mp4',
                'width': 1920,
                'height': 1080,
                'fps': 30,
                'vcodec': 'avc1.640028',
                'acodec': 'none',
                'quality': 9,
                'protocol': 'https',
                'source_preference': -1,
            },
            {
                'format_id': '140',
                'url': 'https://rr1---sn-example.googlevideo.com/videoplayback?itag=140',
                'ext': 'm4a',
                'vcodec': 'none',
                'acodec': 'mp4a.40.2',
                'audio_channels': 2,
                'quality': 3,
                'protocol': 'https',
                'source_preference': -1,
            },
        ]
    info: dict[str, Any] = {
        'id': 'XqZsoesa55w',
        'title': 'Test',
        'extractor': 'youtube',
        'extractor_key': 'Youtube',
        'webpage_url': VIDEO_URL,
        'formats': [*regular, *extract_sabr_formats([PLAYER_RESPONSE], 'not_live')],
        # The YouTube extractor sorts formats by these fields, starting with quality
        '_format_sort_fields': (
            'quality',
            'res',
            'fps',
            'hdr:12',
            'source',
            'vcodec',
            'channels',
            'acodec',
            'lang',
            'proto',
        ),
    }
    # Without FFmpeg, yt-dlp switches its default to formats with both video and audio, so pass the default it uses
    # when it can merge, to keep the result independent of whether FFmpeg is installed
    with YoutubeDL(cast(Any, {'quiet': True, 'format': 'bestvideo*+bestaudio/best'})) as ydl:
        result = cast(dict[str, Any], ydl.process_ie_result(cast(Any, info), download=False))
    assert [f['format_id'] for f in result.get('requested_formats') or [result]] == expected


@requires_youtube
def test_comma_and_long_output_names_are_handled(tmp_path: Path) -> None:
    """An output name with a comma and close to the 255-byte limit is downloaded into place."""

    finished_files: list[bool] = []

    def record_finished(progress: dict[str, Any]) -> None:
        # The file must already be in place when the download is reported as finished
        if progress['status'] == 'finished':
            finished_files.append(Path(progress['filename']).is_file())

    name = 'Yesterday, Today ' + 'x' * 220
    with make_ydl(tmp_path, '251-sabr', progress_hooks=[record_finished]) as ydl:
        ydl.params['outtmpl'] = {'default': str(tmp_path / f'{name}.%(ext)s')}
        assert ydl.download([VIDEO_URL]) == 0
    files = [path for path in tmp_path.iterdir()]
    assert [path.name for path in files] == [f'{name}.webm']
    assert finished_files == [True]
    assert float(probe(files[0])['format']['duration']) == pytest.approx(VIDEO_DURATION, abs=1)


@requires_youtube
def test_check_formats_does_not_start_a_playback() -> None:
    """--check-formats accepts a SABR format without downloading it."""

    info = extract_info(format='251-sabr', check_formats='selected')
    assert info['format_id'] == '251-sabr'


@requires_youtube
def test_deno_given_by_command_name_is_found_in_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Deno is started even when yt-dlp knows it only by the command name found in PATH."""

    monkeypatch.setenv('PATH', f'{Path(find_deno()).parent}{os.pathsep}{os.environ.get("PATH", "")}')
    with make_ydl(tmp_path, '251-sabr', js_runtimes={'deno': {'path': 'deno'}}) as ydl:
        assert ydl.download([VIDEO_URL]) == 0
    assert [path.suffix for path in tmp_path.iterdir()] == ['.webm']


@requires_youtube
def test_relative_cache_directory_is_used(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A relative --cache-dir points the helper to the same cache as yt-dlp."""

    monkeypatch.chdir(tmp_path)
    with make_ydl(tmp_path / 'output', '251-sabr', cachedir='cache') as ydl:
        assert ydl.download([VIDEO_URL]) == 0
    assert [path.name.startswith('player-') for path in (tmp_path / 'cache' / 'sabr_googlevideo').iterdir()] == [True]


def test_plugin_is_loaded_into_yt_dlp() -> None:
    """Installing the package replaces the YouTube extractor with the one that adds SABR formats."""

    with YoutubeDL(cast(Any, {'quiet': True})) as ydl:
        assert type(ydl.get_info_extractor('Youtube')).__name__ == 'SabrGoogleVideoYoutubeIE'


def test_helper_relays_requests_through_yt_dlp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The Deno helper starts, loads its dependencies and receives a failed request back from yt-dlp."""

    def refuse(request: Any) -> Any:
        # Stand in for a network failure so that no request leaves this machine
        raise RuntimeError(f'refused by the test: {request.url}')

    info: dict[str, Any] = {
        'id': 'XqZsoesa55w',
        'title': 'Test',
        'extractor': 'youtube',
        'extractor_key': 'Youtube',
        'webpage_url': VIDEO_URL,
        'formats': extract_sabr_formats([PLAYER_RESPONSE], 'not_live'),
    }
    with make_ydl(tmp_path, '137-sabr+140-sabr') as ydl:
        monkeypatch.setattr(ydl, 'urlopen', refuse)
        with pytest.raises(DownloadError, match=re.escape('refused by the test: https://www.youtube.com/')):
            ydl.process_ie_result(cast(Any, info), download=True)
    # The work directory is removed after the failure
    assert list(tmp_path.iterdir()) == []
