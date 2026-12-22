# Movi Player and streaming pipeline update

## Changes
- Kept Movi Player as the built-in playback engine; no alternate playback engine was introduced.
- Reduced speculative read-ahead for small media range requests from six chunks to two (downloads retain a four-chunk look-ahead).
- Reduced the in-memory hot chunk cache ceiling from 512 MiB-class 1 MiB entries to 128 entries, limiting memory pressure on smaller hosts.
- Reduced the normal streaming prefetch window to a bounded two chunks per available helper, with a minimum of four and the existing hard cap.
- Shortened the multi-helper hedge threshold for playback ranges to 1.2 seconds so a slow helper can be raced sooner; download hedging remains more conservative.
- Reduced the Movi internal max-buffer request to 32 on mobile and 64 on desktop where the Movi API exposes `setMaxBufferSize`.

## Important limits
These changes reduce speculative network work and bound memory/concurrency; they cannot guarantee zero buffering. Playback still depends on the source codec/container, whether the media is browser-decodable, the source's bitrate and file layout (including fast-start metadata), Telegram/API throughput, helper availability, hosting bandwidth, and the viewer's connection. No live media URLs or real devices were available in this run, so startup latency and playback smoothness have not been measured. No unsupported claim is made that every file format will play in every browser.
