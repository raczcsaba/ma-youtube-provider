# YouTube (videos) – a custom Music Assistant provider

An unofficial music provider for [Music Assistant](https://music-assistant.io) that searches **all of YouTube**,
not just the YouTube Music catalog, and streams the audio straight into MA.

It's for songs that only exist as plain YouTube uploads: fan edits, covers, live recordings, remixes, old
uploads, things never released on streaming services.

- **Native MA search:** results appear in MA's normal search, in their own "YouTube (videos)" section.
- **Paste a link:** pasting a YouTube URL (`watch`, `youtu.be`, `shorts`, `music.youtube.com`) into the MA search
  returns exactly that video.
- **Fast start:** audio is streamed, not downloaded. Stream URLs for the top 3 results are resolved in the background,
  so in testing a click started audio in about 1–2 s. Other results took about 5 s.
- **Artist view:** the channel's uploads, or a search for the artist name parsed from the video title.
- **No account needed:** uses the PO-token server that MA's YouTube Music provider already uses. An optional cookie
  is available for age-restricted videos.

Tested with Music Assistant **2.9.13** (Home Assistant OS add-on).

> **Disclaimer.** This project is not affiliated with, endorsed by, or supported by Music Assistant, YouTube or
> Google. It contains no YouTube code or content. Playback relies on [yt-dlp](https://github.com/yt-dlp/yt-dlp)
> and [bgutil-ytdlp-pot-provider](https://github.com/Brainicism/bgutil-ytdlp-pot-provider), which are installed at
> runtime. Using it may conflict with YouTube's Terms of Service. You are responsible for how you use it. Please
> don't report problems with it to the Music Assistant team.

## Requirements
- Music Assistant 2.9.x.
- The **"YT Music PO Token Generator"** app/add-on (same as the official YouTube Music provider; in HA: Settings →
  Apps → Music Assistant repository). It is expected at `http://127.0.0.1:4416`. You can change this in the
  provider's advanced settings.
- Shell access to the host running the MA container (on HAOS: the Advanced SSH & Web Terminal add-on with
  protection mode off, or the hypervisor if HAOS runs in a VM).

## Install
MA has no official way to load third-party providers. The provider must be copied into MA's package folder, and
that copy disappears whenever the container is recreated. The source is therefore kept in MA's persistent `/data`
folder, and a small script copies it back when needed.

1. **Copy the provider into MA's persistent data folder:**
   ```sh
   C=app_d5369777_music_assistant          # older HAOS versions: addon_d5369777_music_assistant
   docker exec $C mkdir -p /data/custom_providers
   docker cp youtube $C:/data/custom_providers/
   ```
2. **Install the re-injector and run it once.** It copies the provider into place and restarts MA:
   ```sh
   cp ma-youtube-inject.sh /usr/local/bin/ && chmod +x /usr/local/bin/ma-youtube-inject.sh
   /usr/local/bin/ma-youtube-inject.sh                    # direct docker access
   PVE_VMID=100 /usr/local/bin/ma-youtube-inject.sh       # or: Proxmox host, HAOS in VM 100
   ```
3. **Run it from cron** so it survives MA updates. It does nothing while everything is in place:
   ```
   */2 * * * * root PVE_VMID=100 /usr/local/bin/ma-youtube-inject.sh
   ```
   Results are logged to syslog with the tag `ma-youtube-inject`.
4. In MA go to **Settings → Music sources → Add → "YouTube (videos)"** and save. There's nothing to fill in.

**Update:** replace `/data/custom_providers/youtube` and run the script. It notices the change, copies the new
version and restarts MA.

**Uninstall:** remove the provider in MA's settings, delete the cron line and `/data/custom_providers/youtube`, and
restart the MA add-on.

## How it works
| Step | What happens |
|---|---|
| Search | `yt-dlp` flat search (`ytsearchN:`). About 1 s, no per-video requests. |
| Prefetch | Stream URLs for the top 3 results are resolved 1 s after the last search. Search-as-you-type only prefetches the newest query. |
| Play | Uses the cached stream URL if it's still valid, otherwise resolves one (about 1.5–4.5 s). This fork uses yt-dlp’s `bestaudio` selector and reports the selected codec, bitrate, sample rate and channel count when available. |
| Titles | Splits `Artist - Title (Official Video)` into artist and title, removes common junk tags, and falls back to the channel name. |

`yt-dlp[default]` and `bgutil-ytdlp-pot-provider` are installed into MA's environment when the provider starts. A
recreated container therefore always gets the newest yt-dlp. If YouTube breaks playback, restarting the MA add-on
usually fixes it.

The provider caches up to 128 stream URLs and 1,024 entries each for track metadata and
artist names. Signed URLs are refreshed on demand ten minutes before expiry. Concurrent
requests for the same video share the extraction.

Set `MA_YOUTUBE_DIAGNOSTICS=1` in the server environment to enable `YTDIAG` messages
at INFO level. They report extraction times and cache hits without logging signed URLs
or search text. Diagnostics are off by default.

## Known limitations
- Audio only (MA has no video playback).
- Unofficial and unsupported: a future MA version may change internal APIs and break it.
- Restarting MA from the HA UI or updating MA briefly removes the provider until the cron job puts it back
  (up to about 2 minutes plus an MA restart).
- Live streams and upcoming premieres are skipped.

## License
[Apache-2.0](LICENSE), the same license as Music Assistant. See [NOTICE](NOTICE) for attributions.
