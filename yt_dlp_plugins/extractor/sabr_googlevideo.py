"""yt-dlp plugin that adds YouTube SABR formats downloaded with LuanRT's googlevideo on Deno."""

from collections.abc import Iterator
from typing import Any, cast

from yt_dlp.extractor.youtube import YoutubeIE

from yt_dlp_sabr_googlevideo import extract_sabr_formats, install


install()


class SabrGoogleVideoYoutubeIE(YoutubeIE, plugin_name='sabr_googlevideo'):
    """
    Add SABR formats to YouTube videos.

    Extractor arguments (`--extractor-args "youtube:..."`):
        sabr=never: Do not add SABR formats
        sabr_attempts=N: Start up to N playbacks when YouTube rejects the PO token (default: 4)
    """

    def _extract_formats_and_subtitles(
        self,
        video_id: str,
        player_responses: list[dict[str, Any]],
        player_url: str | None,
        live_status: str | None,
        duration: float | None,
    ) -> Iterator[Any]:
        """
        Yield the regular formats, the SABR formats and finally the subtitles.

        Args:
            video_id (str): YouTube video ID
            player_responses (list[dict[str, Any]]): Player responses fetched by the YouTube extractor
            player_url (str | None): URL of the player JavaScript
            live_status (str | None): Live status of the video
            duration (float | None): Duration of the video in seconds

        Yields:
            Any: Each format entry, then the subtitles dict
        """

        *formats, subtitles = super()._extract_formats_and_subtitles(
            video_id, player_responses, player_url, live_status, duration
        )
        yield from formats
        # The type stubs of yt-dlp do not describe the default argument of _configuration_arg
        configuration_arg = cast(Any, self)._configuration_arg
        if 'never' not in configuration_arg('sabr', []):
            max_attempts = int(configuration_arg('sabr_attempts', ['4'])[0])
            for sabr_format in extract_sabr_formats(player_responses, live_status):
                sabr_format['_sabr_googlevideo']['maxAttempts'] = max_attempts
                # --check-formats passes the format alone to the downloader, without the video ID of the info dict
                sabr_format['_sabr_googlevideo']['videoId'] = video_id
                yield sabr_format
        yield subtitles
