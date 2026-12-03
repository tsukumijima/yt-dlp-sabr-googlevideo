"""Build yt-dlp format entries for the SABR tracks offered in YouTube player responses."""

from typing import Any

from yt_dlp.utils import mimetype2ext, parse_codecs

from yt_dlp_sabr_googlevideo.downloader import PROTOCOL


def extract_sabr_formats(player_responses: list[dict[str, Any]], live_status: str | None) -> list[dict[str, Any]]:
    """
    List the video and audio tracks that the SABR streaming endpoint offers.

    The tracks are taken from player responses that yt-dlp has already fetched, so no extra request is made.
    The downloader starts its own WEB playback session later and selects the same tracks by itag.

    Args:
        player_responses (list[dict[str, Any]]): Player responses fetched by the YouTube extractor
        live_status (str | None): Live status of the video as determined by the YouTube extractor

    Returns:
        list[dict[str, Any]]: yt-dlp format entries using the SABR protocol (empty for live streams)
    """

    # SABR live playback has no fixed end, so leave live streams to the regular formats
    if live_status not in (None, 'not_live', 'was_live', 'post_live'):
        return []

    tracks: dict[tuple[int, str | None, bool], dict[str, Any]] = {}
    streaming_url: str | None = None
    for player_response in player_responses:
        streaming_data = player_response.get('streamingData')
        if not isinstance(streaming_data, dict):
            continue
        url = streaming_data.get('serverAbrStreamingUrl')
        if not isinstance(url, str):
            continue
        streaming_url = streaming_url or url
        for track in streaming_data.get('adaptiveFormats') or []:
            if not isinstance(track, dict):
                continue
            itag = track.get('itag')
            # Protected, caption and OTF tracks cannot be downloaded through SABR
            if (
                not isinstance(itag, int)
                or track.get('drmFamilies')
                or track.get('captionTrack')
                or track.get('type') == 'FORMAT_STREAM_TYPE_OTF'
            ):
                continue
            audio_track_id = (track.get('audioTrack') or {}).get('id')
            key = (itag, audio_track_id if isinstance(audio_track_id, str) else None, bool(track.get('isDrc')))
            tracks.setdefault(key, track)
    if not streaming_url:
        return []

    # Rank the quality labels like the YouTube extractor does, because it sorts formats by quality before resolution
    quality_order = [
        'tiny',
        'audio_quality_ultralow',
        'audio_quality_low',
        'audio_quality_medium',
        'audio_quality_high',
        'small',
        'medium',
        'large',
        'hd720',
        'hd1080',
        'hd1440',
        'hd2160',
        'hd2880',
        'highres',
    ]

    # Distinguish audio tracks by language only when the video has dubbed or descriptive tracks
    audio_track_ids = {key[1] for key in tracks if key[1]}
    formats: list[dict[str, Any]] = []
    for (itag, audio_track_id, is_drc), track in tracks.items():
        mime_type, _, codecs = str(track.get('mimeType', '')).partition(';')
        audio_track = track.get('audioTrack') or {}
        display_name = str(audio_track.get('displayName') or '').lower()
        language = audio_track_id.split('.')[0] if audio_track_id else None
        if 'descriptive' in display_name:
            language, language_preference = f'{language}-desc' if language else 'desc', -10
        elif 'original' in display_name:
            language_preference = 10
        elif audio_track.get('audioIsDefault'):
            language_preference = 5
        else:
            language_preference = -1
        quality_id = (
            str(track.get('audioQuality') or '').lower()
            if track.get('quality') in (None, '', 'tiny')
            else str(track.get('quality'))
        )
        codec_info: dict[str, Any] = parse_codecs(codecs.strip().removeprefix('codecs=').strip('"')) or {}
        is_video = codec_info.get('vcodec') not in (None, 'none')
        id_parts = [str(itag), language if len(audio_track_ids) > 1 else None, 'drc' if is_drc else None, 'sabr']
        quality = track.get('qualityLabel') if is_video else str(track.get('audioQuality', '')).lower()
        # Start with the track name like yt-dlp does, so that selectors such as `format_note*=original` also match
        track_name = ' '.join(
            part
            for part in (audio_track.get('displayName'), '(default)' if audio_track.get('audioIsDefault') else None)
            if part
        )
        note_parts = [
            track_name or None,
            str(quality).removeprefix('audio_quality_') if quality else None,
            'DRC' if is_drc else None,
            'SABR',
        ]
        content_length = str(track.get('contentLength', ''))
        sample_rate = str(track.get('audioSampleRate', ''))
        bitrate = track.get('averageBitrate') or track.get('bitrate')
        formats.append(
            {
                'format_id': '-'.join(part for part in id_parts if part),
                'format_note': ', '.join(part for part in note_parts if part),
                'url': streaming_url,
                'protocol': PROTOCOL,
                'ext': mimetype2ext(mime_type),
                'width': track.get('width'),
                'height': track.get('height'),
                'fps': track.get('fps'),
                'tbr': bitrate / 1000 if isinstance(bitrate, int | float) and bitrate else None,
                'filesize': int(content_length) if content_length.isdigit() else None,
                'asr': int(sample_rate) if sample_rate.isdigit() else None,
                'audio_channels': track.get('audioChannels'),
                'language': language,
                'language_preference': language_preference,
                'dynamic_range': 'HDR' if 'HDR' in str(track.get('qualityLabel', '')) else None,
                'quality': (quality_order.index(quality_id) if quality_id in quality_order else -1) - is_drc / 2,
                # Prefer regular HTTPS formats of the same quality, which do not need a SABR session
                # The YouTube extractor gives regular formats -1 (and -5 to the possibly damaged format 22)
                'source_preference': -2,
                **codec_info,
                '_sabr_googlevideo': {
                    'itag': itag,
                    'audioTrackId': audio_track_id,
                    'isDrc': is_drc,
                    'lastModified': track.get('lastModified'),
                    # Used to pick an equivalent track when the WEB player response does not offer this itag
                    'mimeType': track.get('mimeType'),
                    'height': track.get('height'),
                    'fps': track.get('fps'),
                    'bitrate': track.get('bitrate'),
                },
            }
        )
    return formats
