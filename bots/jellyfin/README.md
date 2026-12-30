# jellyfin

A slim-m bot that watches a Jellyfin server and posts to a channel when
something new is added (a movie, a batch of episodes, an album), answers
`!jellyfin search <query>` / `!jellyfin recent [days]` / `!jellyfin help`,
and can join a voice channel to run a watch party with `!watch <title>`.

```bash
pip install -r requirements.txt
SLIMM_URL=https://your.space \
SLIMM_BOT_TOKEN=slimbot_... \
SLIMM_CHANNELS=<channel-uuid> \
JELLYFIN_URL=https://your.jellyfin \
JELLYFIN_API_KEY=... \
python3 bot.py
```

Built on the `slimbots` `Bot` framework - see `../../docs/framework.md`.
`Bot` owns `SLIMM_URL`, `SLIMM_BOT_TOKEN`, `SLIMM_CHANNELS` and `SLIMM_DB_PATH` (where this bot's own tables live); every `JELLYFIN_*` variable is read through `bot.setting()`.
A missing `JELLYFIN_URL` or `JELLYFIN_API_KEY` is reported in the same start-up error as a missing `SLIMM_URL`.
The Jellyfin side is the library's `JsonService` (`slimbots.jellyfin`), so a redirect never leaves the Jellyfin host.
A plaintext `http` address is taken for this machine and for a Jellyfin container beside the bot (`http://jellyfin:8096`); `JELLYFIN_ALLOW_HTTP=1` allows one in your own network, and a public host always needs https.
It is called at most once per `JELLYFIN_POLL_SECONDS` and cooldown-guarded from a command.

The bot always holds a websocket connection.
`SLIMM_BOT_AVATAR` and `SLIMM_BOT_BANNER` may each name a picture file for the bot's card (without one, the picture is the `icon.png` beside `bot.py`, and there is no banner; see [`docs/framework.md`](../../docs/framework.md#picture-and-banner); they need a slimbots release after 0.28.1).
`SLIMM_CHANNELS` is both where new-item posts land by default and where `!jellyfin` is answered.
A deployment that only wants the new-item posts can simply not grant the bot `SEND_MESSAGES` anywhere commands would be answered.

`SLIMM_CHANNELS` should name exactly one channel here - `bot.channel` is
that channel. It needs `SEND_MESSAGES` and `ATTACH_FILES` there; see "What
your bot may do" in `docs/bots/building-bots.md` for granting a bot a
channel overwrite.

The bot also reads every voice channel's chat, so `!watch` works typed into the call you are in; it still needs `VIEW_CHANNEL` and `SEND_MESSAGES` in that voice channel.
To keep it apart from other bots in a shared channel, set `SLIMM_PREFIX` (for example `jf!`) or address it as `@<its username> watch ...`.

`JELLYFIN_API_KEY` comes from Jellyfin's own Dashboard -> API Keys, as a
Jellyfin server administrator. It is a credential exactly like a slim-m bot
token: keep it in the environment, never in source, and this bot never logs
it or puts it in a URL or on a command line. It goes in an `Authorization: MediaBrowser
Token="..."` header - confirmed against a real Jellyfin 12.0.0 server that
this is the only one of four commonly documented forms that works there:
`X-Emby-Token`, `X-MediaBrowser-Token` and an `api_key` query parameter all
answered `401` on this version, the `Authorization` header alone answered
`200`. Whether an older Jellyfin version accepts a different header is not
tested here - there was only the one live server to test against.

## Commands

- `!jellyfin search <query>` - hits Jellyfin's own search directly, so it
  can answer for something added before this bot ever ran, not just what
  it happened to post. It searches as the asker's jellyfin account (their link, else the shared account), only inside
  `JELLYFIN_LIBRARY_IDS`, and drops `JELLYFIN_EXCLUDE_GENRES`, as the announcements do. `!watch <title>` searches the same way.
- `!jellyfin recent [days]` (default 7, max 30) - reuses the same
  `DateCreated` paging the poll loop uses, against a wall-clock cutoff
  instead of the stored cursor.
- `!jellyfin link` - links you to your jellyfin account with a Quick Connect code, sent to you privately.
  Enter it in jellyfin (your profile, then Quick Connect); the bot then tells you which jellyfin user approved it, and
  `!jellyfin link confirm` links you to that user. `!jellyfin link cancel` drops a code you no longer want.
  Resume position, "continue watching" (`!watch` with no title) and the season and episode lists then use your account, and
  progress from a stream you started is written to it. Everyone else keeps using the shared account, or, with
  `JELLYFIN_USER_ID` unset, has to link before `!watch`.
- `!jellyfin unlink` - removes the link. `!jellyfin account` - shows which account you are on, privately.
- `!jellyfin help` (or any unrecognised `!jellyfin ...`) - the list.

The link lives in the bot's own sqlite (`user_links`); `init_db` adds the `verified` column and a unique index on
`jellyfin_user_id` to an older database in place, keeping the oldest claim if one jellyfin user was claimed twice.
One jellyfin user can be linked to one member at a time.

Quick Connect has to be on in the jellyfin dashboard. The bot asks for the code under a device named
"slim-m link for <member>", so whoever approves it can see who asked. The identity comes from jellyfin's own answer, never
from anything the member typed, and the member confirms it before it counts. Jellyfin hands back an access token with that
answer; the bot logs that session out straight away (or deletes the device with the admin key if logout fails) and stores
no token, since it already reads and writes progress with the admin key. So the gain is proof of identity at link time,
not a safer credential store.

A link made by typing a username, before Quick Connect, keeps working for resume and progress but is not verified:
`!jellyfin account` says so, and `accounts.verified_link` - what direct play will check - ignores it.
A member who proves that jellyfin user with Quick Connect takes it over from another member's name-only link.
Progress goes to the account of whoever started the stream, not to everyone watching it.

Both real commands share one `cooldown=` on the command itself, and their
input is bounded (`require_len`/`require_int`) before it ever reaches a
Jellyfin request.

## Watch party

`!watch <title>` can be typed in any text channel this bot listens on - it
searches Jellyfin the same way `!jellyfin search` does, finds *the
invoker's own* voice channel with `bot.voice.find_member()` (`slimbots`;
see `docs/framework.md`), and joins that one through `bot.voice.join()`
to stream the result in as a screen share. The bot needs `CONNECT` and
`SPEAK` in the invoker's channel, the same grants a human sharing their
screen needs, and says which one is missing if either is absent. It streams
only for someone who may speak in that call themselves (`SPEAK` there, which
needs slim-m with the channel-scoped member permissions read). Several
matches post up to five buttons, and a series leads to season buttons and then
episode buttons (ten to a page, with Back, Previous and Next page). Only the
person who typed `!watch` can choose; anyone else gets a private reply saying so.
The chooser closes itself after five minutes. One watch party runs per voice channel, so the one bot can
stream a different title in each call it is in (a second `!watch` in a call
that already has one is refused, since two shares from one participant would
read as a single share). The control commands
(`!pause`/`!resume`/`!seek`/`!np`/`!subs`/`!audio`/`!quality`/`!stop`) work from any
channel this bot listens on and act on the call the person who typed them
is in. Someone in no call reaches the party if only one they can see is running, and is
asked to join the call they mean if several are. A party in a private call is never
named or shown to someone who cannot see that call.

Their answers ("paused.", "subtitles off.", a refusal) go only to the person
who typed the command, so a run of commands leaves nothing for the room to
scroll past; the room sees the change on the panel and in the call. Once a
control command works the bot also deletes it, which needs `MANAGE_MESSAGES`
in that channel and is skipped without it. A refused command stays, so its
author can see what they typed. `!watch`'s own errors are private too, but
the `!watch` line stays, since the panel and the chooser reply to it. A
private answer the server will not deliver (past its 15-minute window) is
posted publicly instead, so an error is never lost.

- `!watch <title>` - find the invoker's voice channel, join it, and start
  playing; confirms with "streaming **title** into #channel-name". If
  jellyfin already has a saved position for it (past 30 seconds, not in the
  last minute) the bot asks first with Resume and Start over buttons. With no title, `!watch` offers the account's most
  recent unfinished item the same way (`/UserItems/Resume`).
- The now-playing panel: `!watch` answers with one message that carries buttons and edits itself as the stream changes - The status is one short line, and stopping edits it to "ended" rather than posting another.
  Pause/Play, -30s, +30s, Stop, then a second row of 480p, 720p, 1080p (the current one is greyed), Subtitles (highlighted when on)
  and, for an episode, Next episode. Every button is disabled once the stream ends. Anyone who is in the call can press them;
  someone outside it gets a private "join #call to use these controls" and nothing changes. The text commands still work and
  redraw the panel too. The panel shows the position only while paused (a stopped clock in a message would be wrong within a second); `!np` has the live one.
- Call dock: while the bot is in the call the dock shows Play or pause, Back 30s, Forward 30s and Stop (`@bot.call_control`, slimbots 0.7.0), a Captions choice (Off, the `JELLYFIN_SUBTITLE_LANGUAGE` language, Audio language, Next track, drawn with a `captions` glyph that needs slim-m and slimbots releases that list it), an Audio choice (Original language, the same language, Next track) and a Quality gear that opens Low 480p / Medium 720p / High 1080p (call control options, which need a slimbots release with `options=` and a slim-m server with migration 0100; an older server shows the gear as a plain button that asks you to pick from the list). They run the same code as the panel's buttons, for the party in the call the member used them in. The Play or pause control is one registration for every call, so it reads Play/Pause while two parties disagree about which it should be.
- Player: the watch session also carries what this title offers (`player_state.py`), so an app that knows it shows a seek bar and lists the film's own caption and audio tracks with the current one marked, instead of the fixed choices above.
  A track is named by language, then whatever sets it apart (`English (SDH)`, `Chinese (Simplified)`), and a choice with nothing to choose is left out.
  The seek bar reaches the bot as the `jf-seek` control with the place in milliseconds. A server that refuses the player gets the session without it.
- Watch position: while a party runs the bot states it to the server (`PUT /channels/{id}/watch-session`) on start, pause, resume, seek and a new title, and ticks it every 5 seconds, paused or not, so a member who joins mid-film sees where the room is. A seek sets `seeked`, stopping ends the session, and the bot needs `slim-m>=0.9.4` and a server that has the watch-session routes (0.77.0). A conflict (another bot holds the call) is logged and the party carries on unsynced. The panel is unaffected. Call controls reach the bot whatever `SLIMM_CHANNELS` says.
- When an episode ends and there is a next one, the bot stays in the call and the panel says
  "finished - next up: ..." with only Next episode and Stop enabled; it leaves after
  `JELLYFIN_NEXT_WAIT_SECONDS` if nobody presses. A movie or a finale ends the party as before.
  An ended episode is never restarted, whatever its stream does next; `!seek` back into it goes on with it, paused, and drops the wait.
  A seek back made while the bot is still looking up the next episode wins: the title plays on from there, and neither the message nor the next episode comes.
- `!pause` / `!resume` - stops or resumes reading the decoded stream;
  ffmpeg blocks on its own full pipe buffer while paused, so it costs almost no
  CPU and resumes exactly where it left off.
- A title ends when `ffmpeg` exits cleanly with the picture or the sound within 15 seconds of its runtime, since sound can go on after the last picture.
  It also ends when two restarts in a row exit cleanly with nothing past the last picture, which is a listed runtime that is too long.
  Any other end of the stream (a cut connection, a crash, Jellyfin going silent) starts the transcode again from the last picture shown, with the same audio and captions; a paused party stays paused.
  There are up to five restarts, after 0, 2, 5, 10 and 15 seconds, which covers Jellyfin itself restarting, and a minute of steady playback makes all five available again.
  When they run out with captions on, one last launch goes without them, since Jellyfin can start to refuse captions that worked, for example after a library scan moved the tracks.
  If that gives no picture either, or there were no captions, the party stops with "the stream dropped", reports the position it reached, and leaves the title unwatched; `!watch` resumes it.
  Silence after the first picture counts once `ffmpeg` has had nothing to read for 15 seconds, so whatever was read ahead plays first.
  The room's position holds still from the drop until the restart.
  A seek, a quality change or another track picked before the picture is back starts at once and then uses the restarts that are left, so it neither ends the party nor costs the captions while any are left.
  New captions picked in that time are given up only once the restarts have run out.
  A transcode that dies before its first frame is launched again from the same position up to twice first, since Jellyfin refusing one is what a burst of seeks does.
  Once the title has played, the restarts follow for any captions it has played with, or none, since then Jellyfin is more likely away than refusing them. Another audio track changes nothing about that.
  New captions are given up after those two launches instead, and the restarts are used without them. Once the title plays without captions that were given up, every caption track counts as new again.
  A title with no audio stream keeps playing its video in silence.
- A transcode has 20 seconds to give its first picture, counted from when Jellyfin is asked for it, not counting time paused or the reading out of a caption track beforehand.
  One that does not is stopped at Jellyfin before anything else is asked, then tried once more with 75 seconds, so a start that is healthy and only slow still plays; the loading screen says it is taking longer than usual.
  Text captions are read out again before that second try, in case Jellyfin has dropped what it read.
  If it gives none either and the captions never gave a picture, a last try goes without them with 20 seconds.
  After that the party stops, the channel and the panel say that jellyfin could not play the title, and the position is kept.
  An encoder stuck on a file it cannot decode looks like this, so the room is told after about 95 seconds, or 115 with captions never shown.
  A caption or audio change made while the film is playing that gets no picture in either try is undone and said so, while the old picture plays on.
- Skips: Back and Forward presses fold into one seek to where they add up, which goes out once none has come for 0.4 seconds, so a burst costs one transcode instead of one per press.
- Only one stream request is unanswered at a time: a newer one waits its turn and only the newest is ever sent. A request given up for giving no picture stops counting once Jellyfin has been told to end it.
  A replaced request that Jellyfin has not answered is stopped as soon as it is, since there is nothing to stop before that and a dropped connection does not cancel it.
- A replaced transcode is ended at Jellyfin at once (`DELETE /Videos/ActiveEncodings`, which needs the device and play session the stream was asked for with).
  Left alone, Jellyfin keeps encoding for another 10 seconds after the last read, so ten seeks had up to ten 4K transcodes sharing one GPU and each new one started slower.
- The transcode is read up to 48 MB ahead (`transcode_feed.ReadAhead`, about 12 seconds at 30 Mbps), so a hiccup is not seen and a pause loads ahead.
- What `ffmpeg` has decoded is read ahead too (`read_ahead.py`): 2 seconds of sound and 1 second of pictures, so `ffmpeg` standing still for a moment on a busy host is neither heard nor seen.
  Pictures are kept raw, which is about 75 MB per 1080p party at 24 fps and 95 MB at 30; sound is under 0.4 MB.
  Only the transcode being played reads ahead, and a seek, a new quality or a new track drops what was read, so none of them waits for it.
- A feed that is cut, or silent for 15 seconds, is replaced at once while the 48 MB read of it still plays: a new transcode starts 2.5 seconds ahead of the room and takes over when the room gets there, as a track change does.
  It uses up one of the five restarts.
  One that was only silent, as while a sleeping disk wakes, and goes on before the change over is kept, and uses up none.
  If too little was read to cover the change over, or the new one gives no picture, the old one runs out and restarts as above.
  A paused party gets its new transcode once it plays again.
- While paused the picture is sent again twice a second, so someone who joins then sees it, and a seek made while paused shows the new place.
- `!seek <h:mm:ss>` - restarts the transcode at a new position (`mm:ss`
  and a bare second count also work).
- `!np` - an embed with title, position, duration, and subtitle state.
- `!stop` - ends the stream and leaves the call.
- Progress: while a stream plays the bot writes its position back to
  jellyfin every 30 seconds and on `!stop` (`POST /UserItems/{id}/UserData`
  with `PlaybackPositionTicks` and `LastPlayedDate`), and marks the item
  played and clears the position when it finishes, so jellyfin's own
  Continue Watching stays correct. It does not use the `/Sessions/Playing`
  endpoints, which need a user token rather than the API key.
- `!subs <lang|next|off>` - picks a subtitle track and restarts the transcode with `SubtitleMethod=Encode`
  burning it in, or clears it with `off`; `next` steps through the file's tracks and then off.
  A language is matched as a language, so `ja`, `jpn` and `Japanese` are one, and `es`, `pt` and `sv` find tracks tagged `spa`, `por` and `swe`
  (either ISO 639-2 form works); a whole word of a track's title, such as `sdh`, still names it.
  Among tracks in one language the dialogue track wins over forced, signs-and-songs, karaoke and commentary tracks, then one without hearing-impaired cues, then the file's own default.
- Captions follow the party: the language picked (or off) is kept for the next episode and matched again against that episode's own tracks,
  and a title whose audio is in another language than `JELLYFIN_SUBTITLE_LANGUAGE` starts with that language's dialogue track burned in until someone turns it off.
  A title whose only track in the language is signs or forced stays without captions rather than showing a track that is not the dialogue.
- `!audio [language|next]` - alone, lists the audio tracks and which one plays; with a language or `next` it restarts the transcode on that track (`AudioStreamIndex`).
- Changing captions or audio does not stop the picture (`track_switch.py`): the new transcode starts 2.5 seconds ahead while the old one plays on, and takes over when the room gets there.
  A choice that is not ready yet changes nothing on screen until it is.
- Jellyfin reads an embedded text track out of the whole film before it can burn it in (85 seconds for an 11.8 GB file), and answers no stream request for it until then.
  So the bot first asks for the track through the subtitle endpoint (`caption_prep.py`), which fills the same cache, and asks for no burned-in stream before that answers.
  At the start of a title the call shows a loading screen (`loading_screen.py`) with the title, and the film begins with captions from its proper place; "captions off" or a ready track ends the wait at once.
  Mid-film the picture plays on, the player and panel say the track is loading, and it comes on where the film is.
  A dropped connection or a 502, 503, 504 or 524 is asked again every 5 seconds.
  After 10 minutes, or if Jellyfin refuses, the title goes on without the track, the reason is logged and the player and panel say so.
  When everyone on the call plays the title themselves the wait ends, since there is no shared picture to hold back.
  External caption files and picture tracks (PGS, VobSub) need no such reading and are not waited for.
- Any other wait for a first frame shows the same screen with "Loading": after 1 second, or after 4 when a film frame is on screen, and never over a paused still.
  It needs Pillow 10.1 or later; without it, or if drawing fails, the party runs the same with no picture during the wait.
  It draws with the fonts installed on the host; a title in a script none of them has is left off the screen (on Debian, `fonts-noto-cjk` covers Chinese, Japanese and Korean).
- A stream with burned-in subtitles is asked for with `CopyTimestamps=true`.
  Without it Jellyfin 12 stamps the sound from zero and the picture from the seek position for a text track, so captions turned on 41 minutes in froze the picture on one frame.
- When Jellyfin refuses to start a stream with a subtitle track, the title goes on without subtitles and the bot says so in the channel once there is a picture.
  One known cause: a file mixing text and picture (PGS) subtitles, in a library whose "Allow embedded subtitles" is not "Allow all".
  Jellyfin 12.4 then skips the hidden tracks when it counts, tries to save a picture track as text, and no subtitle in that file works.
  Setting it to "Allow all" and rescanning the library should avoid that; it has not been tried here.
- Each member's last audio and subtitle language (and `!subs off`) is remembered by their slim-m user id in `jellyfin_watch.db` (`user_track_prefs`) and applied when they next start a stream. A language the new title lacks is ignored, so the media default plays.
  The track picked carries to the next episode by language. Hearing a dub in the preferred language drops captions the bot turned on by itself, and the original brings them back.
  `Original language` in the dock means the first track in the file that is not commentary, since Jellyfin does not say which language a title was made in.
- `!quality [low|medium|high]` - alone, reports the current quality.
  With a preset (480p at 1.5 Mbps, 720p at 5 Mbps, 1080p at 12 Mbps) it
  restarts the transcode and republishes the share at that size from the
  current position. A stream starts at whatever the `JELLYFIN_STREAM_*`
  settings below say, reported as `default`. `high` warns about the
  encode cost measured under "Stream quality".

The text commands `!pause`/`!resume`/`!seek`/`!stop`/`!subs`/`!audio <track>`/`!quality <preset>` are refused unless the caller
either started the stream or holds `MANAGE_CHANNELS`. `!watch` itself
refuses with "join a voice channel first, then run `!watch` again" if the
invoker is not in any call this bot can see - never "join this channel's
voice call", since the channel `!watch` was typed in may not have one.

The stream stops itself when the movie ends, or when the voice channel
empties - checked on `on_voice_activity` when the LiveKit webhook (decision
0032) is configured, and on a 20-second roster poll regardless, so this
works even on a deployment that has not wired up the webhook.

Video is Jellyfin's own server-side transcode
(`/Videos/{id}/stream?VideoCodec=h264&AudioCodec=aac...`), fetched by the bot itself and fed to a
local `ffmpeg` on its stdin (`transcode_feed.py`), so the API key is a header of the bot's own request and never in ffmpeg's command line, where any user on the host could read it with `ps`.
The feed does not follow redirects, stops reading from Jellyfin while the party is paused, and closes ffmpeg's input when the request fails or goes silent, which restarts it, or retries the start, the same way a failed ffmpeg does.
`ffmpeg` is a system binary - not pip-installed, and not in the
hash-locked CI requirements, since the suite only spawns a real one when it finds it on `PATH` - and decodes the stream into
raw I420 frames letterboxed to `JELLYFIN_STREAM_WIDTH`x`JELLYFIN_STREAM_HEIGHT`
and PCM audio (one ffmpeg, video on stdout and audio on a second pipe), published through `bot.voice`'s `SOURCE_SCREENSHARE`/
`SOURCE_SCREENSHARE_AUDIO` tracks - see `stream_session.py` for the party and `pipeline.py` for one running transcode.
Picture and sound start together: each pump holds its first chunk until
the other has one (`pump_sync.StartLine`), since Jellyfin takes a second
or more to start a transcode and a picture paced from launch raced
through that second and stayed ahead of the sound. The audio queue is
kept at 300 ms (a cushion against a slow ffmpeg read; the picture follows the sound that has played, so it costs no sync) and cleared on every restart.
A pause clears it too and keeps the cleared sound to play again on resume, so no sound trails the frozen picture and resume needs no catch-up.
A queue that runs dry is counted and summed on stderr at most every 30 s, and whatever is still unreported is printed when the stream stops; a dropped stream's end line carries the total.
After that the picture follows the sound (`pump_sync.MediaClock`).
A frame goes out once the sound has played up to it, so a stall, an underrun or a pause holds the picture instead of leaving it ahead of sound that fell behind.
A frame the sound has already passed is sent at once, never skipped, so a decoder that cannot keep up shows slow video rather than a frozen one.
The picture runs on the wall clock while the sound has not started, after it ends, and for good once a frame has waited half a second for sound that did not move, since sound that only comes once the picture moves would freeze both.
That last case is a title whose audio trails its video by most of a second in the transcode, and it plays as it did before the picture followed the sound.
The position shown on the panel and reported to Jellyfin is the picture's.

Those raw frames are then re-encoded a second time by LiveKit's own
WebRTC publish, which used to get no explicit bitrate/framerate ceiling
at all - only the SDK's own default for an unset `VideoEncoding`/
`AudioEncoding`, well below what Jellyfin had already been asked to
transcode at. `JELLYFIN_STREAM_WEBRTC_MAX_BITRATE` and
`JELLYFIN_STREAM_AUDIO_MAX_BITRATE` close that gap; see
`../../docs/framework.md`'s voice section and `bot.voice`'s own
`publish_screen_share` for what they set. Resolution and frame rate are
left at their existing defaults on purpose - CPU cost, not bitrate, is
what actually limits going past 720p; see below.

| Variable | Default | What it does |
| --- | --- | --- |
| `JELLYFIN_DIRECT_URL` | unset | Where a viewer's own device reaches jellyfin. Set it to offer direct play: the party then lets viewers play the title themselves, and stops encoding once everyone on the call has. Unset means the shared stream only. |
| `JELLYFIN_USER_ID` | unset (no shared account) | The shared jellyfin account `!watch` and search read and write for a member who has not run `!jellyfin link`; unset, such a member has to link first. The bot refuses to start when it names a jellyfin administrator, a disabled user or no user at all. Unlinked members get exactly this account's library access. |
| `JELLYFIN_SUBTITLE_LANGUAGE` | `en` | The language members read captions in, as a code or a name (`en`, `eng`, `English`). A title whose audio is in another language starts with this language's dialogue track burned in. `off` never turns captions on by itself. |
| `JELLYFIN_AUTOPLAY_NEXT` | off | When an episode ends, start the next one on its own instead of waiting for Next episode. |
| `JELLYFIN_NEXT_WAIT_SECONDS` | `180` | How long the bot stays in the call after an episode ends, offering Next episode, before it leaves. |
| `JELLYFIN_STREAM_WIDTH` | `1280` | The published video width; Jellyfin's own aspect ratio is letterboxed into this. |
| `JELLYFIN_STREAM_HEIGHT` | `720` | The published video height. |
| `JELLYFIN_STREAM_FPS` | `30` | The highest published frame rate. A title plays at its own rate, or the largest whole fraction of it under this (a 23.976 fps film at 23.976, 50 fps at 25), so no frame is shown twice. |
| `JELLYFIN_STREAM_MAX_BITRATE` | `8000000` | The `VideoBitrate` Jellyfin is asked to transcode at, in bits/second. |
| `JELLYFIN_STREAM_WEBRTC_MAX_BITRATE` | `JELLYFIN_STREAM_MAX_BITRATE` | The ceiling on LiveKit's own re-encode of the decoded frames, in bits/second. Defaults to whatever `JELLYFIN_STREAM_MAX_BITRATE` resolves to, so raising one without the other no longer throws away the extra quality. |
| `JELLYFIN_STREAM_VIDEO_CODEC` | unset (VP8) | `h264` publishes H.264 instead of VP8. Only worth it with a hardware encoder: livekit's software H.264 costs more than VP8. Every viewer must decode H.264 (Chrome, Safari, the desktop and mobile apps do; Firefox needs its OpenH264 plugin). |
| `JELLYFIN_STREAM_VIDEO_ENCODER` | unset (livekit picks) | `nvenc`, `vaapi`, `hardware` or `software`. `nvenc` needs the GPU passed into the bot's container (`runtime: nvidia`, `NVIDIA_DRIVER_CAPABILITIES=video,compute,utility`). |
| `JELLYFIN_STREAM_AUDIO_MAX_BITRATE` | `128000` | The ceiling on LiveKit's Opus re-encode of the decoded PCM audio, in bits/second. The unset default is speech-call-tuned and noticeably worse for movie audio. |

## Other settings

| Variable | Default | What it does |
| --- | --- | --- |
| `JELLYFIN_ITEM_TYPES` | `Movie,Episode` | Comma-separated Jellyfin item types to watch. `Audio` is deliberately not in the default - see Batching. |
| `JELLYFIN_LIBRARY_IDS` | unset (whole server) | Comma-separated library (`parentId`) UUIDs to scope announcements, `!jellyfin search` and `!watch <title>` to. |
| `JELLYFIN_POLL_SECONDS` | `300` | How often to check Jellyfin for anything new; at least 15. |
| `JELLYFIN_BATCH_THRESHOLD` | `3` | More than this many ungrouped items of the same type in one poll collapse into one summary message. |
| `JELLYFIN_LIBRARY_ROUTES` | unset | `libraryId:channelId,...` - send one library's posts to its own channel instead of `bot.channel`. A library not listed still falls back to `bot.channel`. A post slim-m refuses outright (a channel the bot cannot post in, or one that is gone) is logged and skipped, so later posts still go out; a server or network failure is retried next poll. |
| `JELLYFIN_EXCLUDE_GENRES` | unset | Comma-separated, case-insensitive. An item carrying any of these genres is dropped before it is ever grouped into a post - still recorded in `posted_items` and still advances the cursor, so it is never re-considered on a later poll. |
| `JELLYFIN_DEDUPE_DAYS` | `7` | A movie or episode is not announced again within this many days of its last announcement, even under a new item id. Episodes match on series, season and episode number. Movies match on tmdb or imdb id, else name and year. `0` turns it off. |
| `JELLYFIN_REANNOUNCE_REPLACED` | off | Set to `true` to announce a replaced file as new again, the old behaviour. |
| `SLIMM_DB_PATH` | `jellyfin_watch.db` | Where the Jellyfin cursor and dedupe table live. |

## Cold start

The first run posts nothing. It looks up whatever is currently the newest
item in the watched library or libraries, silently records everything that
shares that exact instant as already-seen, and starts watching forward from
there - replaying years of an existing library into a channel the moment
this bot is first pointed at it is exactly the spam problem it exists to
solve, not a feature to preserve.

## Batching

A Jellyfin library scan can add forty episodes, or a whole album, in one
pass. The rule:

- **Episodes group by series.** One new episode posts as that one episode;
  more than one posts as a single message naming the season(s) and episode
  count, with the series' own poster - never a season-specific one.
- **Audio tracks group by album** the same way, which is also why `Audio`
  sits outside `JELLYFIN_ITEM_TYPES`'s default.
- **Everything else posts one message per item** - each with its own
  poster - until more than `JELLYFIN_BATCH_THRESHOLD` land in a single
  poll, at which point they collapse into one summary line with no
  attachment.

## The cursor is `DateCreated`, found by paging, not by filtering

`DateLastSaved` is not a real field - requesting it in `fields` returns
nothing - and `sortBy=DateLastSaved` does not sort by anything date-related.
`minDateLastSaved` is honoured as a filter, but bumps on any metadata
resave, not just on add - tested live against a 16,506-item Jellyfin 12
library, a window meant to mean "added in the last 3 days" returned 1,754
items, of which only 219 actually had a `DateCreated` in that window.
`minDateCreated` is silently ignored entirely.

So this bot pages backward from the newest item
(`sortBy=DateCreated&sortOrder=Descending`, stepping `startIndex` by
`PAGE_SIZE`) until an item's own `DateCreated` falls below the cursor,
capped by `MAX_ITEMS_PER_POLL`. The boundary is inclusive, because ties
happen (a bulk import can give several items the exact same `DateCreated`);
`posted_items` and a cursor that only ever moves forward close that gap -
a crash between sending a batch and recording it just repeats that one
fetch, rebuilds the identical group, and sends under the same deterministic
message id.

The cursor also never moves past the oldest item that has not been sent yet.
Posts go out in grouped order, not date order, so without that a failed older
post would be left behind a newer one that had already landed and never retried.

## Output

A post with a poster is the poster as a slim-m attachment plus a small
`Embed` (title and description, no image - an embed's image is a URL the
server fetches itself, not an already-uploaded attachment), with an empty
body so the title shows once. A post without a poster is plain text only.
See `../../docs/framework.md`'s embeds section for the fallback an older
server gets instead.

A message carries exactly one poster. Checked against the live channel on 2026-09-29: every recent post has one
`poster.jpg` attachment and an embed with no image, and the web client draws the image once. The two sizes that once read as
a double upload are one file in two units - the api reports bytes (481585) and the client shows KiB under the image (470.3 KB).

When Sonarr replaces a file, Jellyfin makes a new item with a new id and a new `DateCreated`, so the dedupe by item id alone
treats it as new. `posted_media` records each announced episode (series, season, episode) and movie (provider ids, else name
and year) with a timestamp, and a replacement inside `JELLYFIN_DEDUPE_DAYS` is recorded as seen and not posted.
The table is created with `CREATE TABLE IF NOT EXISTS`, so an existing database picks it up on the next start.
A series that arrives episode by episode over an hour also gets one grouped post per poll.

## What was and was not verified in this port

The auth header, `DateCreated`-vs-`DateLastSaved`, and paging findings above
came from testing an earlier version of this bot live against a real
16,506-item Jellyfin 12 server - that testing is not repeated here, and
this port did not have a working Jellyfin credential available to redo it
against. This port's own testing is `test_bot.py`: grouping, cursor
advance, genre exclusion, library routing, and the command layer (search,
recent, cooldown, bot-ignore) against `FakeAsyncClient` with Jellyfin's own
functions monkeypatched, not a live server. The polling/grouping/auth logic
itself is unchanged from the version that was tested live; only its
integration onto `Bot` (config, the async command loop, the embed) is new
and only test-covered.

## What was verified for the watch party

Run for real against `slim-m`'s `scripts/e2e.sh` stack (real LiveKit, real
server, two real headless-Chrome web clients) and a real local Jellyfin
12.1.0 server with a two-track (H.264 + AAC) test file:

- `!watch`, `!pause`, `!resume`, `!seek`, `!np`, `!subs off`, and `!stop`
  all worked end to end against the real REST API and were checked at the
  LiveKit SFU (`ListParticipants`), not just by trusting the bot's own
  replies: the bot's identity showed `ACTIVE` with unmuted `SCREEN_SHARE`
  and `SCREEN_SHARE_AUDIO` tracks for the whole session.
- Both web clients rendered the actual decoded video on their call stage
  under "Jellyfin's screen" (screenshotted), and the SFU-level track
  state confirms the paired audio track was live and unmuted throughout.
- Auto-stop fired correctly both ways: naturally at end of video, and via
  `!stop` with the starter/`MANAGE_CHANNELS` gate (a third member without
  either was refused with the expected reply).
- A live Jellyfin 12.1.0 server's progressive `stream` endpoint silently
  drops the audio track when `Container=ts` is requested even though the
  source has an audio stream (`mp4`/`mkv` do not have this problem) -
  `build_stream_url` uses `mkv` because of this; see its own comment.
- One client (of two already in the call) did not pick up the bot's very
  first join - it saw the bot on a second `!watch` a few minutes later
  with no code change. This reads as a LiveKit-room-event timing edge
  case (a client's own participant-connected callback, not anything this
  bot controls) rather than a bug in `stream_session.py`/`watch_cog.py`,
  but it was not root-caused - see the PR description.
- CPU on the box this ran on (see the PR description for the exact
  hardware): `JELLYFIN_STREAM_WIDTH`/`HEIGHT` at the 1280x720 default drew
  roughly 20% of one core in the bot process (LiveKit's own encode) plus
  11% in the decoding `ffmpeg`; at 1920x1080 that was roughly 87% plus 25%
  - the LiveKit-side software encode, not the Jellyfin transcode or the
  decoding `ffmpeg`, is what 1080p actually costs.
- Not exercised live in that run: `!subs <lang>` actually burning in a subtitle track (the test
  file carried no subtitle stream), and a deployment where the invoker is
  in a *different* voice channel than the one named (refused by code
  inspection and the unit tests, not by a live attempt).

## Stream quality: what changed and what is only reasoned

`JELLYFIN_STREAM_WEBRTC_MAX_BITRATE`/`JELLYFIN_STREAM_AUDIO_MAX_BITRATE`
were added by reading `slimbots.voice`'s `publish_screen_share` and the
`livekit` client library's own docstrings and protobuf field comments,
not by measuring a stream before and after: nothing here re-ran the live
e2e stack above with a bandwidth or quality probe attached.

- Confirmed by source reading, not measurement: `TrackPublishOptions`
  never got a `video_encoding`/`audio_encoding` before this change, so
  LiveKit's own encoder picked whatever an unset ceiling means for a
  `SOURCE_SCREENSHARE` track - not the same 8 Mbps already spent getting
  the source out of Jellyfin. Matching the WebRTC ceiling to
  `JELLYFIN_STREAM_MAX_BITRATE` by default stops that gap from being the
  bottleneck for the same reason a low-bitrate transcode would be one:
  a later encoder cannot invent detail an earlier one already threw away,
  and until now it did not even get the chance to keep what was there.
- Resolution and frame rate are unchanged on purpose. The CPU numbers a
  few lines above are this repo's own prior measurement, not a new one -
  LiveKit's software encode alone went from ~20% of a core at 720p to
  ~87% at 1080p on that hardware. Raising the ceiling costs nothing
  extra there; raising the resolution risked exactly the kind of
  stutter this change is trying to avoid, on hardware nobody re-profiled
  for this PR.
- `degradation_preference` is `MAINTAIN_FRAMERATE_AND_RESOLUTION`, which turns off WebRTC's CPU-overuse adaptation of the frame rate and size.
  It used to be `MAINTAIN_RESOLUTION`, and that limited the rate to what the encoder had measured coming in. During a pause that is the 2 Hz still, so after a pause of a minute or more on a busy machine the picture came back at about 2 fps and recovered slowly (2 of 4 runs at 2 fps with 70 s pauses and five busy loops beside the bot, against none of 4 with this setting).
  Short of bandwidth, the encoder can still drop frames to hold its bitrate; it no longer also lowers the rate because the CPU looks busy.
- Simulcast is off as of the slimbots release that added `publish_screen_share(simulcast=)`.
  Before it, this section said simulcast "stays off", but nothing set it, and livekit's default is on: every `!watch` published two VP8 layers.
  The second layer of a screen share is encoded at about 3 fps (960x540 under a 1080p share, 640x360 under 720p), and a client with adaptive stream is sent the smallest layer that covers its tile.
  So a viewer whose tile was at most about 600 physical pixels tall saw a 3 fps slideshow at 1080p, where the same tile got the full 30 fps layer at 720p.

## 1080p cost, measured (2026-10-06)

Measured on the prod host (Ryzen 5 7600, 12 threads), livekit 1.1.20, with this bot's exact ffmpeg and publish settings replayed in a throwaway container, a second participant subscribing, and per-thread CPU read from `/proc`.
Percentages are of one core.

| Setup | Bot process (encode) | Decoding ffmpeg | Delivered fps |
| --- | --- | --- | --- |
| 1280x720, simulcast on (old default) | 39% | 15% | 30 |
| 1920x1080, simulcast on (old `high`) | 184% | 26% | 30 |
| 1920x1080, simulcast off | 92% | 24% | 30 |
| 1920x1072, simulcast off (new `high`) | 66% | 25% | 30 |
| 1920x1080, simulcast on, 6 of 12 threads busy elsewhere | 382% | 25% | 7 to 10 |
| 1920x1072, simulcast off, 6 of 12 threads busy elsewhere | 130% | 27% | 29 |
| 1280x720, simulcast on, 6 of 12 threads busy elsewhere | 70% | 18% | 30 |

- The jump at 1080p is libwebrtc's own VP8 thread heuristic: at 1920x1080 or more on a machine with more than 8 cores it encodes with 8 threads, below that with 3.
  libvpx's threads spin while they wait on each other, so 8 of them cost more than the encode itself, and on a busy host they starve each other: the encoder drops to 7-10 fps and reports `LIMITATION_CPU`.
  That is the 1080p lag, and why 720p never showed it.
- `Quality.frame_size` therefore publishes a 1080p-class preset 8 rows short (1920x1072), which keeps libwebrtc on 3 threads.
  A 1.85:1 film is 1920x1040 out of Jellyfin, so it is only letterboxed by a few rows less.
- Jellyfin itself already transcodes on the GPU (`h264_nvenc` from a CUDA decode), so its share is a short burst while it runs ahead of playback, not a steady cost.
- Publishing through NVENC instead (`video_codec=H264`, encoder backend NVENC, the GPU passed into the container) measured 15% in the bot process at 1080p, idle or loaded, but needs a compose change and every client to decode H.264.

## 1080p picture quality, measured (2026-12-19)

Twelve seconds of an uncompressed 1080p25 camera clip (`pedestrian_area`) went through Jellyfin's own encode (`h264_nvenc -preset p1`), this bot's publish and a local LiveKit server, and what a second participant received was scored against the original with VMAF.
100 is identical, and a difference of a few points is about where people start to see one.
It ran on an RTX 5080, so an older card will land a little lower.

| Path | Mean | Worst 5% of frames | Bot CPU (one core) |
| --- | --- | --- | --- |
| Jellyfin alone at 8 Mbps | 99.1 | 97.3 | - |
| Jellyfin alone at 12 Mbps | 99.7 | 98.5 | - |
| Jellyfin alone at 20 Mbps | 99.9 | 99.4 | - |
| Old `high`: 8 Mbps in, VP8 8 Mbps out, 1920x1072 | 96.4 | 94.5 | 85% |
| NVENC, 8 Mbps in, 12 Mbps out | 98.4 | 96.4 | 26% |
| NVENC, 30 Mbps in, 8 Mbps out | 98.7 | 96.4 | 28% |
| NVENC, 30 Mbps in, 12 Mbps out (new `high`) | 99.4 | 97.5 | 24% |
| NVENC, 30 Mbps in, 16 Mbps out | 99.6 | 98.0 | 25% |

- The picture is encoded twice, so whatever the first encode throws away is gone. Asking Jellyfin for 30 Mbps costs only traffic between it and the bot.
- 12 Mbps is sent once per viewer by the LiveKit host, so five viewers need about 60 Mbps of upload.
- Without a working GPU the same settings fall back to software H.264 (OpenH264), which dropped a fifth of the frames and scored 89.6. Check the encoder after any change to the container, and go back to VP8 on a host with no GPU.
- To run it this way: `JELLYFIN_STREAM_VIDEO_CODEC=h264`, `JELLYFIN_STREAM_VIDEO_ENCODER=nvenc`, and the GPU in the container (see the settings table). To start at 1080p: `JELLYFIN_STREAM_WIDTH=1920`, `JELLYFIN_STREAM_HEIGHT=1080`, `JELLYFIN_STREAM_MAX_BITRATE=30000000`, `JELLYFIN_STREAM_WEBRTC_MAX_BITRATE=12000000`.

### The same on a GTX 1660 with real films

Twelve seconds each of three 1080p Blu-ray rips (a bright scene, a grainy one and a dark handheld one) went through the live Jellyfin, the bot's own decode and publish, and a throwaway LiveKit server, scored against the original file.

| Path | Bright | Grainy | Dark |
| --- | --- | --- | --- |
| Jellyfin's 1080p transcode at 30 Mbps, not sent on | 97.1 | 99.2 | 99.7 |
| What a viewer gets at 12 Mbps (the setting) | 95.3 | 97.9 | 97.9 |
| What a viewer gets at 16 Mbps | 95.5 | 98.1 | 98.2 |
| What a viewer gets at 20 Mbps | 95.7 | 98.2 | 98.3 |

- Past 12 Mbps the score barely moves, while each viewer costs more upload. What is lost is mostly fine film grain.
- One frame of 288 went missing in each run, and the bot process used under a fifth of a core.
- Jellyfin is told never to copy the video (`AllowVideoStreamCopy=false`). A film under the asked bitrate was sent as it is, which starts at the keyframe before the seek while the sound starts on it: 0.25, 3.3 and 5.3 seconds apart on these three films.

## What this deliberately does not do

- **Push instead of poll.** Jellyfin has no first-class webhook in core -
  that exists only as a separately-installed plugin, which would mean
  giving Jellyfin a URL back into wherever this bot runs.
- **A cursor per library.** All watched libraries share one cursor;
  `posted_items` is the real backstop regardless.
- **Recovering from a dead Jellyfin API key.** Treated the same as slim-m's
  own `401`: this exits rather than polling a revoked key forever.
- **Season-specific posters**, or any image past a series', movie's, or
  album's own primary one.
- **Retrying a failed poster separately from its message.** A poster that
  fails to fetch or upload just means that message posts without an
  attachment.
- **Announcing a very large backlog.** `MAX_ITEMS_PER_POLL` caps how far
  back a poll pages (500 items a library), so after a bigger import or a very
  long outage the oldest of those items are never announced.
- **Losing posts while it may not write.** A post the channel refuses (403
  or 404) is tried again each cycle until the bot may post there. Only a post
  slim-m will never take is skipped.
- **Keeping a deleted account's data.** Its Jellyfin link and track choices
  are removed.
- **Two streams in the same call.** One participant publishing two screen
  shares reads as one share to the client, so `!watch` refuses a second
  stream in a call that already has one.
- **Changing the frame rate mid-stream.** `!quality` changes the size and
  bitrate; `JELLYFIN_STREAM_FPS` is read once at bot startup.
