# Movi-only playback repair

- Movi Player is now the only playback element and the only source receiving stream URLs.
- Movi native controls are enabled and forced visible; the legacy custom play/seek bar is hidden.
- Seeking calls Movi Player’s `seek()` / player-core `seek()` API first, then its own `currentTime` property as a compatibility fallback.
- The separate MP3 companion audio element and its independent playback/synchronization engine were removed.
- External-player launch controls are hidden on the watch page.
- Existing stream proxy/range delivery and Movi Player integration are retained.

This does not guarantee zero buffering: network throughput, source encoding/container, browser codec support, server range responses, and Movi Player’s supported formats still determine playback. A real-device test with representative media URLs is required to measure startup, seeking, and rebuffering.
