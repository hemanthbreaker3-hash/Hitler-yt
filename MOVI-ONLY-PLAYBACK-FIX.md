# Custom controls powered by Movi Player

- Movi Player (`<movi-player id="moviPlayer">`) remains the sole playback engine receiving stream URLs.
- Custom player controls (`.v175-custom-bar`, popovers, seek bar, audio/subtitle pickers, speed, boost studio, aspect ratio, PiP, and fullscreen) are restored and set as the default (`v175-mode-custom`).
- Every custom control drives Movi Player's native API (`play()`, `pause()`, `seek()` / `player.seek()`, `setVolume()` / `setMuted()`, `getAudioTracks()` / `selectAudioTrack()`, `setPlaybackRate()`, `setFitMode()`, `togglePiP()`, `toggleFullscreen()`).
- Movi Player's built-in native controls bar is hidden in custom mode (no overlapping double control bar), including inside its shadow DOM.
