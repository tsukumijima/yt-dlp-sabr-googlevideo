/**
 * SABR download helper for yt-dlp-sabr-googlevideo.
 *
 * yt-dlp starts this script with Deno and talks to it over stdio:
 * - stdout carries newline-delimited JSON messages (HTTP requests, progress and the result)
 * - stdin carries length-prefixed binary frames (the job description and HTTP responses)
 *
 * Deno runs this script without network permission. Every HTTP request is relayed to yt-dlp,
 * so yt-dlp's proxy, source address and request filtering apply to all traffic.
 *
 * The playback session follows LuanRT's googlevideo downloader example: YouTube.js requests the
 * WEB player response, BgUtils mints PO tokens bound to the video ID, and SabrStream asks for new
 * tokens, reloaded player responses and heartbeats through its callbacks.
 */

import { BotGuardClient } from 'bgutils-js/botguard';
import { buildURL, getHeaders, parseLooseJSON, USER_AGENT } from 'bgutils-js/utils';
import { WebPoMinter } from 'bgutils-js/webpo';
import { SabrStream } from 'googlevideo/sabr-stream';
import { buildSabrFormat, EnabledTrackTypes } from 'googlevideo/utils';
import { JSDOM } from 'jsdom';
import Innertube, { Constants, Platform, YTNodes, type Types } from 'youtubei.js';

import type { WebPoSignalOutput } from 'bgutils-js/shared-types';
import type { SabrFormat } from 'googlevideo/shared-types';


// Frame kinds sent by yt-dlp on stdin
const FRAME_JOB = 0;
const FRAME_RESPONSE_HEAD = 1;
const FRAME_BODY = 2;
const FRAME_END = 3;
const FRAME_ERROR = 4;

// Request key used by the YouTube web player when generating integrity tokens
const REQUEST_KEY = 'O43z0dpjhgX20SCx4KAo';

interface TrackSelection {
    itag: number;
    audioTrackId?: string | null;
    isDrc?: boolean | null;
    lastModified?: string | null;
    // Used to pick an equivalent track when the WEB player response does not offer the itag
    mimeType?: string | null;
    height?: number | null;
    fps?: number | null;
    bitrate?: number | null;
}

interface Job {
    videoId: string;
    video?: TrackSelection;
    audio?: TrackSelection;
    videoPath?: string;
    audioPath?: string;
    maxAttempts: number;
    // Directory in yt-dlp's cache where the parsed player is kept between downloads
    cacheDir?: string;
}

interface PendingResponse {
    resolve: (response: Response) => void;
    reject: (error: Error) => void;
    controller?: ReadableStreamDefaultController<Uint8Array>;
}

class StreamRejectedError extends Error {}

const encoder = new TextEncoder();
const decoder = new TextDecoder();

// Libraries log through console; keep stdout reserved for protocol messages
console.log = console.error;
console.info = console.error;
console.debug = console.error;

function send(message: Record<string, unknown>): void {
    const data = encoder.encode(JSON.stringify(message) + '\n');
    let written = 0;
    while (written < data.length) written += Deno.stdout.writeSync(data.subarray(written));
}

//#region Relay of HTTP requests through yt-dlp

const pending = new Map<number, PendingResponse>();
let nextRequestId = 1;
let resolveJob: (job: Job) => void;
const jobReceived = new Promise<Job>((resolve) => (resolveJob = resolve));

function toBase64(data: Uint8Array): string {
    let binary = '';
    for (let i = 0; i < data.length; i += 0x8000) binary += String.fromCharCode(...data.subarray(i, i + 0x8000));
    return btoa(binary);
}

async function readStdinFrames(): Promise<void> {
    const reader = Deno.stdin.readable.getReader();
    let buffer = new Uint8Array(0);
    for (;;) {
        const { done, value } = await reader.read();
        if (done) break;
        const merged = new Uint8Array(buffer.length + value.length);
        merged.set(buffer);
        merged.set(value, buffer.length);
        buffer = merged;
        let offset = 0;
        while (buffer.length - offset >= 4) {
            const view = new DataView(buffer.buffer, buffer.byteOffset + offset);
            const length = view.getUint32(0);
            if (buffer.length - offset - 4 < length) break;
            const id = view.getUint32(4);
            const kind = view.getUint8(8);
            const payload = buffer.slice(offset + 9, offset + 4 + length);
            offset += 4 + length;
            handleFrame(id, kind, payload);
        }
        buffer = buffer.slice(offset);
    }
    // yt-dlp closed stdin, so no further responses will arrive
    for (const entry of pending.values()) {
        const error = new Error('yt-dlp closed the relay');
        if (entry.controller) {
            entry.controller.error(error);
        } else {
            entry.reject(error);
        }
    }
    pending.clear();
}

function handleFrame(id: number, kind: number, payload: Uint8Array): void {
    if (kind === FRAME_JOB) {
        resolveJob(JSON.parse(decoder.decode(payload)));
        return;
    }
    const entry = pending.get(id);
    // The request may already have been cancelled by the consumer
    if (!entry) return;
    try {
        if (kind === FRAME_RESPONSE_HEAD) {
            const head = JSON.parse(decoder.decode(payload)) as { status: number; headers: [string, string][] };
            // A Response with these statuses must not have a body, so the relayed body frames are ignored
            if ([101, 103, 204, 205, 304].includes(head.status)) {
                entry.resolve(new Response(null, { status: head.status, headers: head.headers }));
                return;
            }
            const body = new ReadableStream<Uint8Array>({
                start(controller) {
                    entry.controller = controller;
                },
                cancel() {
                    pending.delete(id);
                    send({ type: 'cancel', id });
                },
            });
            entry.resolve(new Response(body, { status: head.status, headers: head.headers }));
        } else if (kind === FRAME_BODY) {
            entry.controller?.enqueue(payload);
        } else if (kind === FRAME_END) {
            pending.delete(id);
            entry.controller?.close();
        } else if (kind === FRAME_ERROR) {
            pending.delete(id);
            const error = new Error((JSON.parse(decoder.decode(payload)) as { message: string }).message);
            if (entry.controller) {
                entry.controller.error(error);
            } else {
                entry.reject(error);
            }
        }
    } catch (error) {
        // The consumer stopped reading this response, or the response could not be built from the relayed head
        pending.delete(id);
        if (!entry.controller) entry.reject(error instanceof Error ? error : new Error(String(error)));
    }
}

/** fetch() replacement that asks yt-dlp to perform the request. */
async function relayFetch(input: RequestInfo | URL, init?: RequestInit): Promise<Response> {
    const request = new Request(input, init);
    const body = request.body ? new Uint8Array(await request.arrayBuffer()) : undefined;
    const id = nextRequestId++;
    const response = new Promise<Response>((resolve, reject) => pending.set(id, { resolve, reject }));
    send({
        type: 'request',
        id,
        method: request.method,
        url: request.url,
        headers: [...request.headers.entries()],
        body: body ? toBase64(body) : null,
    });
    const signal = init?.signal ?? (input instanceof Request ? input.signal : undefined);
    signal?.addEventListener('abort', () => {
        const entry = pending.get(id);
        if (!entry) return;
        pending.delete(id);
        send({ type: 'cancel', id });
        const error = new DOMException('The request was aborted', 'AbortError');
        if (entry.controller) {
            entry.controller.error(error);
        } else {
            entry.reject(error);
        }
    }, { once: true });
    return response;
}

//#endregion

//#region PO token minting (BgUtils)

/** Runs BotGuard in a jsdom window and returns a minter for content-bound PO tokens. */
async function createWebPoMinter(): Promise<WebPoMinter> {
    const dom = new JSDOM('<!DOCTYPE html><html lang="en"><head><title></title></head><body></body></html>', {
        url: 'https://www.youtube.com/',
        referrer: 'https://www.youtube.com/',
        userAgent: USER_AGENT,
    });
    const pageHtml = await (await relayFetch('https://www.youtube.com/', {
        headers: { 'accept': '*/*', 'accept-language': 'en-US,en;q=0.7', 'user-agent': USER_AGENT },
    })).text();
    const ytConfig = pageHtml.match(/ytcfg\.set\(({.+?})\);/s)?.[1];
    if (!ytConfig) throw new Error('Could not find ytcfg in the YouTube home page');
    // BotGuard accepts WEB tokens only from a VM that read the yt.config_ of the page serving its challenge
    const yt = { config_: JSON.parse(ytConfig) };
    Object.assign(dom.window, { yt });

    // BotGuard probes the canvas API, which jsdom does not implement
    const noop = () => {};
    (dom.window.HTMLCanvasElement.prototype as unknown as Record<string, unknown>).getContext = (contextId: string) => {
        if (contextId !== '2d') return null;
        return {
            fillRect: noop, clearRect: noop, putImageData: noop, createImageData: () => [], setTransform: noop, drawImage: noop,
            save: noop, fillText: noop, restore: noop, beginPath: noop, moveTo: noop, lineTo: noop, closePath: noop, stroke: noop,
            translate: noop, scale: noop, rotate: noop, arc: noop, fill: noop, measureText: () => ({ width: 0 }), transform: noop,
            rect: noop, clip: noop,
            getImageData: (_x: number, _y: number, w: number, h: number) => ({ data: new Uint8ClampedArray(w * h * 4) }),
        };
    };
    Object.assign(globalThis, {
        yt,
        window: dom.window,
        document: dom.window.document,
        location: dom.window.location,
        origin: dom.window.origin,
    });
    Object.defineProperty(globalThis, 'navigator', { value: dom.window.navigator, configurable: true });

    const attestation = pageHtml.match(/window\.ytAtN\(\s*({[\s\S]*?})\s*\)/)?.[1];
    if (!attestation) throw new Error('Could not find the BotGuard challenge in the YouTube home page');
    const challenge = (parseLooseJSON(attestation) as {
        R?: {
            bgChallenge?: {
                program: string;
                globalName: string;
                interpreterUrl: { privateDoNotAccessOrElseTrustedResourceUrlWrappedValue: string };
            };
        };
    }).R?.bgChallenge;
    if (!challenge) throw new Error('The YouTube home page has no BotGuard challenge');
    const interpreterUrl = new URL(
        challenge.interpreterUrl.privateDoNotAccessOrElseTrustedResourceUrlWrappedValue,
        'https://www.youtube.com/',
    );
    new Function(await (await relayFetch(interpreterUrl.href)).text())();
    const botGuardClient = await BotGuardClient.create({
        program: challenge.program,
        globalName: challenge.globalName,
        globalObject: globalThis,
    });
    const webPoSignalOutput: WebPoSignalOutput = [];
    const botguardResponse = await botGuardClient.snapshot({ webPoSignalOutput });
    const integrityResponse = await relayFetch(buildURL('GenerateIT', true), {
        method: 'POST',
        headers: getHeaders(),
        body: JSON.stringify([REQUEST_KEY, botguardResponse]),
    });
    const [integrityToken, estimatedTtlSecs, mintRefreshThreshold, websafeFallbackToken] =
        (await integrityResponse.json()) as [string, number, number, string];
    if (typeof integrityToken !== 'string') throw new Error('GenerateIT returned no integrity token');
    return await WebPoMinter.create(
        { integrityToken, estimatedTtlSecs, mintRefreshThreshold, websafeFallbackToken },
        webPoSignalOutput,
    );
}

//#endregion

//#region SABR playback session

Platform.shim.eval = (data: Types.BuildScriptResult) => new Function(data.output)();

// Keep the deciphering player in memory between attempts, and in yt-dlp's cache directory between downloads.
// Parsing player.js takes about 170 MB of heap, so a cached player keeps the peak memory of later downloads low.
// UniversalCache is not used because it touches its own directory even when not persistent.
const memory = new Map<string, ArrayBuffer>();
let cacheDir: string | undefined;
// Player IDs are hexadecimal, which also keeps other keys from becoming file paths
const cachePath = (key: string) => (cacheDir && /^[0-9a-f]+$/.test(key) ? `${cacheDir}/player-${key}.bin` : undefined);
const cache = {
    cache_dir: '',
    async get(key: string): Promise<ArrayBuffer | undefined> {
        const path = cachePath(key);
        if (memory.has(key) || !path) return memory.get(key);
        try {
            const data = await Deno.readFile(path);
            return data.buffer.slice(data.byteOffset, data.byteOffset + data.byteLength);
        } catch (error) {
            // A missing or unreadable cache only means that the player is parsed again
            if (!(error instanceof Deno.errors.NotFound)) console.log(`Cannot read the cached player: ${error}`);
            return undefined;
        }
    },
    async set(key: string, value: ArrayBuffer): Promise<void> {
        memory.set(key, value);
        const path = cachePath(key);
        if (!path) return;
        // Write a temporary file and rename it, so that concurrent downloads never read a partial file
        const temporary = `${path}.${crypto.randomUUID()}.tmp`;
        try {
            await Deno.writeFile(temporary, new Uint8Array(value));
            await Deno.rename(temporary, path);
        } catch (error) {
            console.log(`Cannot cache the player: ${error}`);
            await Deno.remove(temporary).catch(() => {});
        }
    },
    remove: (key: string) => Promise.resolve(void memory.delete(key)),
};

async function requestPlayer(innertube: Innertube, videoId: string, reloadPlaybackContext?: unknown): Promise<any> {
    const endpoint = new YTNodes.NavigationEndpoint({ watchEndpoint: { videoId } });
    const playbackContext: Record<string, any> = {
        contentPlaybackContext: { vis: 0, splay: false, signatureTimestamp: innertube.session.player?.signature_timestamp },
    };
    if (reloadPlaybackContext) playbackContext.reloadPlaybackContext = reloadPlaybackContext;
    return await endpoint.call(innertube.actions, {
        playbackContext,
        contentCheckOk: true,
        racyCheckOk: true,
        client: 'WEB',
        parse: true,
    });
}

/** Returns the MIME type without parameters and the codec family, such as `video/mp4` and `avc1`. */
function describeMimeType(mimeType: string | null | undefined): [string, string] {
    const [type = '', parameters = ''] = (mimeType ?? '').split(';', 2);
    const codec = parameters.match(/codecs="?([^".,]+)/)?.[1] ?? '';
    return [type.trim(), codec];
}

function findFormat(formats: SabrFormat[], selection: TrackSelection): SabrFormat {
    const sameTrack = (format: SabrFormat) =>
        (selection.audioTrackId == null || format.audioTrackId === selection.audioTrackId)
    && (selection.isDrc == null || !!format.isDrc === selection.isDrc);
    const candidates = formats.filter((format) => format.itag === selection.itag && sameTrack(format));
    const found = candidates.find((format) => format.lastModified === selection.lastModified) ?? candidates[0];
    if (found) return found;

    // The player response used for listing may come from another client and offer itags that WEB does not.
    // Take the track with the same container, codec family and video size instead, preferring the closest bitrate.
    const [type, codec] = describeMimeType(selection.mimeType);
    const substitute = type && codec
        ? formats
            .filter((format) => {
                const [formatType, formatCodec] = describeMimeType(format.mimeType);
                return formatType === type && formatCodec === codec && sameTrack(format)
          && (selection.height == null || format.height === selection.height)
          && (selection.fps == null || format.fps === selection.fps);
            })
            .sort((a, b) =>
                Math.abs((a.bitrate ?? 0) - (selection.bitrate ?? 0)) - Math.abs((b.bitrate ?? 0) - (selection.bitrate ?? 0))
            )[0]
        : undefined;
    if (substitute) {
        console.log(`itag ${selection.itag} is not offered in the SABR session; using the equivalent itag ${substitute.itag}`);
        return substitute;
    }
    const offered = [...new Set(formats.map((format) => format.itag))].join(', ');
    throw new Error(`itag ${selection.itag} is not offered in the SABR session (offered: ${offered})`);
}

/**
 * Downloads the selected tracks in one SABR session.
 * Throws StreamRejectedError when YouTube rejects the PO token of this playback.
 */
async function runAttempt(job: Job, attempt: number): Promise<Record<string, unknown>> {
    const timings: Record<string, number> = {};
    let mark = performance.now();
    const lap = (name: string) => {
        const now = performance.now();
        timings[name] = Math.round(now - mark) / 1000;
        mark = now;
    };
    // Every playback starts with a new visitor, so the session data holding the visitor ID is never cached
    const innertube = await Innertube.create({
        fetch: relayFetch,
        cache,
        enable_session_cache: false,
        generate_session_locally: false,
    });
    lap('session');
    const minter = await createWebPoMinter();
    lap('botguard');
    const playerResponse = await requestPlayer(innertube, job.videoId);
    lap('player');
    const status = playerResponse.playability_status?.status;
    if (status !== 'OK') {
        const message = `The WEB player response is not playable: ${status} ${playerResponse.playability_status?.reason ?? ''}`;
        // A bot check is tied to the visitor and may pass in a new playback, unlike restrictions of the video itself
        if (status === 'LOGIN_REQUIRED' && /bot/i.test(playerResponse.playability_status?.reason ?? '')) {
            throw new StreamRejectedError(message);
        }
        throw new Error(message);
    }
    const streamingUrl = await innertube.session.player?.decipher(playerResponse.streaming_data?.server_abr_streaming_url);
    const ustreamerConfig = playerResponse.player_config?.media_common_config.media_ustreamer_request_config
        ?.video_playback_ustreamer_config;
    if (!streamingUrl || !ustreamerConfig) throw new Error('The WEB player response has no SABR streaming data');
    const formats: SabrFormat[] = (playerResponse.streaming_data?.adaptive_formats ?? []).map(buildSabrFormat);

    const video = job.video ? findFormat(formats, job.video) : undefined;
    // SABR has no video-only session, so pair a video request with the smallest audio track and discard it
    const audio = job.audio ? findFormat(formats, job.audio) : formats
        .filter((format) => format.mimeType?.startsWith('audio/') && !format.isDrc)
        .sort((a, b) => (a.bitrate ?? 0) - (b.bitrate ?? 0))[0];
    if (!audio) throw new Error('The SABR session offers no audio track');

    const clientName = parseInt(
        Constants.CLIENT_NAME_IDS[innertube.session.context.client.clientName as keyof typeof Constants.CLIENT_NAME_IDS],
    );
    const videoId = job.videoId;
    let reloadFailed = false;
    const stream = new SabrStream({
        videoId,
        formats,
        serverAbrStreamingUrl: streamingUrl,
        videoPlaybackUstreamerConfig: ustreamerConfig,
        clientInfo: { clientName, clientVersion: innertube.session.context.client.clientVersion },
        fetchFunction: relayFetch,
        heartbeatParams: {
            heartbeatToken: playerResponse.heartbeat_params?.heartbeat_token,
            heartbeatServerData: playerResponse.heartbeat_params?.heartbeat_server_data,
            intervalMilliseconds: playerResponse.heartbeat_params?.interval_milliseconds,
        },
        callbacks: {
            onMintPoToken: () => minter.mint(videoId),
            onReloadPlayerResponse: async (reloadPlaybackContext) => {
                // A reload refused by YouTube ends this playback, but a new playback may still succeed
                try {
                    const reloaded = await requestPlayer(innertube, videoId, reloadPlaybackContext);
                    const reloadedUrl = reloaded.streaming_data?.server_abr_streaming_url;
                    const reloadedConfig = reloaded.player_config?.media_common_config.media_ustreamer_request_config
                        ?.video_playback_ustreamer_config;
                    if (!reloadedUrl || !reloadedConfig) {
                        throw new Error(`no SABR streaming data (${reloaded.playability_status?.status ?? 'unknown status'})`);
                    }
                    const deciphered = await innertube.session.player?.decipher(reloadedUrl);
                    if (!deciphered) throw new Error('the streaming URL could not be deciphered');
                    return { videoPlaybackUstreamerConfig: reloadedConfig, serverAbrStreamingUrl: deciphered };
                } catch (error) {
                    reloadFailed = true;
                    throw new StreamRejectedError(`YouTube refused to reload the player response: ${(error as Error).message}`);
                }
            },
            onCheckHeartbeat: async (body) => {
                const heartbeat = await innertube.actions.execute('/player/heartbeat', { ...body, parse: true }) as any;
                const live = heartbeat.playability_status_memo?.getType(YTNodes.LiveStreamability).first();
                return {
                    status: heartbeat.playability_status.status,
                    displayEndscreen: !!live?.display_endscreen,
                    offlineSlatePresent: !!live?.offline_slate,
                    offlineSlateButtonsPresent: !!live?.offline_slate?.action_buttons.length,
                    broadcastId: live?.broadcast_id,
                    pollDelayMs: heartbeat.poll_delay_ms,
                };
            },
        },
    });

    // A rejected PO token is reported within the first response, so give up on this playback right away
    let rejected = false;
    stream.on('streamProtectionStatusUpdate', ({ status }: { status?: number }) => {
        if (status === 3 && !rejected) {
            rejected = true;
            stream.abort();
        }
    });

    const { videoStream, audioStream } = stream.start({
        videoFormat: video,
        audioFormat: audio,
        enabledTrackTypes: video ? EnabledTrackTypes.VIDEO_AND_AUDIO : EnabledTrackTypes.AUDIO_ONLY,
        isPostLiveDvr: !!playerResponse.video_details?.is_post_live_dvr,
    });

    const received = { video: 0, audio: 0 };
    const total = Number(video?.contentLength ?? 0) + (job.audio ? Number(audio.contentLength ?? 0) : 0);
    let lastReport = 0;
    const report = (force = false) => {
        const now = performance.now();
        if (!force && now - lastReport < 500) return;
        lastReport = now;
        send({ type: 'progress', attempt, downloaded: received.video + (job.audio ? received.audio : 0), total });
    };
    const sink = (kind: 'video' | 'audio', path?: string) => {
        const file = path ? Deno.openSync(path, { write: true, create: true, truncate: true }) : undefined;
        return new WritableStream<Uint8Array>({
            write(chunk) {
                received[kind] += chunk.length;
                if (file) {
                    let written = 0;
                    while (written < chunk.length) written += file.writeSync(chunk.subarray(written));
                }
                report();
            },
            close() {
                file?.close();
            },
            abort() {
                file?.close();
            },
        });
    };

    try {
        // Cancelling either stream aborts the whole session, so leave the unused video stream untouched
        await Promise.all([
            ...(video ? [videoStream.pipeTo(sink('video', job.videoPath))] : []),
            audioStream.pipeTo(sink('audio', job.audio ? job.audioPath : undefined)),
        ]);
    } catch (error) {
        if (rejected) throw new StreamRejectedError('YouTube rejected the PO token of this playback');
        if (reloadFailed) throw new StreamRejectedError('YouTube refused to reload the player response');
        // SabrStream wraps errors thrown by callbacks, so check the flag after the stream fails
        throw error;
    }
    if (rejected) throw new StreamRejectedError('YouTube rejected the PO token of this playback');
    report(true);
    lap('stream');

    // Verify that every byte of the selected tracks arrived
    for (const [kind, format] of [['video', video], ['audio', job.audio ? audio : undefined]] as const) {
        const expected = Number(format?.contentLength ?? 0);
        if (format && expected && received[kind] !== expected) {
            throw new Error(`Received ${received[kind]} of ${expected} bytes for the ${kind} track`);
        }
    }
    return {
        video: video && { itag: video.itag, height: video.height, mimeType: video.mimeType, bytes: received.video },
        audio: job.audio && { itag: audio.itag, mimeType: audio.mimeType, bytes: received.audio },
        timings,
    };
}

//#endregion

async function main(): Promise<void> {
    readStdinFrames().catch((error) => send({ type: 'log', level: 'error', message: String(error) }));
    const job = await jobReceived;
    cacheDir = job.cacheDir;
    const rejections: number[] = [];
    for (let attempt = 1; attempt <= job.maxAttempts; attempt++) {
        const started = performance.now();
        try {
            const tracks = await runAttempt(job, attempt);
            send({ type: 'done', attempts: attempt, rejections: rejections.length, tracks });
            return;
        } catch (error) {
            if (!(error instanceof StreamRejectedError)) throw error;
            rejections.push(attempt);
            send({ type: 'rejected', attempt, reason: error.message, seconds: Math.round(performance.now() - started) / 1000 });
        }
    }
    throw new StreamRejectedError(`YouTube rejected all ${job.maxAttempts} playbacks`);
}

main().then(
    () => Deno.exit(0),
    (error) => {
        send({ type: 'error', message: String(error?.message ?? error), rejected: error instanceof StreamRejectedError });
        Deno.exit(1);
    },
);
