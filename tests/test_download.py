"""End-to-end tests that download real YouTube videos through SABR."""

import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any, cast

import pytest
from yt_dlp import YoutubeDL


# A public 136-second video; SABR stops after about 60 seconds of media unless the PO token is accepted
VIDEO_URL = 'https://www.youtube.com/watch?v=XqZsoesa55w'
VIDEO_DURATION = 136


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


def test_sabr_formats_are_listed_below_https() -> None:
    """SABR tracks are added as separate formats, and HTTPS stays preferred at the same quality."""

    info = extract_info()
    sabr = [f for f in info['formats'] if f.get('protocol') == 'sabr_googlevideo']
    assert {'137-sabr', '140-sabr'} <= {f['format_id'] for f in sabr}
    assert max(f.get('height') or 0 for f in sabr) == 1080
    # The regular formats of this video include 1080p, so the default selection must not need SABR
    assert all(f['protocol'] != 'sabr_googlevideo' for f in info['requested_formats'])


def test_sabr_formats_can_be_disabled() -> None:
    """The sabr=never extractor argument removes the SABR formats."""

    info = extract_info(extractor_args={'youtube': {'sabr': ['never']}})
    assert all(f.get('protocol') != 'sabr_googlevideo' for f in info['formats'])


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


def test_sabr_video_is_merged_with_https_audio(tmp_path: Path) -> None:
    """A SABR video track can be combined with a regular HTTPS audio format."""

    with make_ydl(tmp_path, '398-sabr+140') as ydl:
        assert ydl.download([VIDEO_URL]) == 0
    files = [path for path in tmp_path.iterdir() if not path.name.startswith('.')]
    assert len(files) == 1
    result = probe(files[0])
    assert sorted((s['codec_type'], s['codec_name']) for s in result['streams']) == [('audio', 'aac'), ('video', 'av1')]
    assert float(result['format']['duration']) == pytest.approx(VIDEO_DURATION, abs=1)
