# AirPlay router

The goal: one AirPlay output for the house, which relays to several AirPlay 2 speakers in sync
with each other **and** with the picture on the device that plays.

It is made of two containers from the same image, on the same server, each with its own IP address:

- **airplay-router**: a virtual AirPlay 2 speaker, "Maison". It also measures how far ahead of
  play time the audio arrives. Without a sender it plays nothing and only measures.
- **airplay-router-sender**: plays that audio on the real speakers.

Everything is set on **one page**, the router's: `http://<router-ip>:8091`. It passes the speakers' settings on to the sender. The
sender's own page has the same speakers, in case the router doesn't answer.

Spotify Connect and Caldera (for Plex) can play through it too, see [Other sources](#other-sources-spotify-and-caldera).

The relay is a first version. It works on any stream whose audio arrives more than 1.5 s before its
play time, which was the case of the iPhone and Mac streams measured so far. Known limits:

- a start loses the first 2 to 6 seconds of the audio (a speaker that isn't a HomePod starts last), while the speakers connect and measure the
  sender's clock: a WiiM that starts sooner may be late until the end, which is heard as an echo;
- a pause is heard about 1.2 s late, 2 s for a realtime stream (music on an iPhone): it tells its pause only
  once it is heard, on a real AirPlay speaker too. "Guess the pause from the silence", in the settings and
  off by default, hears the iPhone's short fade-out as it arrives instead. "Instant pause", a setting of each speaker, makes it immediate, see below;
- a pause keeps the speakers in use for up to 30 minutes, also when an iPhone connects again after 8 minutes, as it does: they get silence, or stay stopped with "Instant pause". They are
  free about 20 seconds after the source has disconnected;
- the sound comes back about 2 s after play, as long as the source sends it in advance. "Keep the sound during a
  pause", in the settings and off by default, makes the speakers keep what they had: they start with it, about 0.5 s
  after play. A trial, for AirPlay, and only if all the chosen speakers have "Instant pause". See `probe/keep.py`;
- titles, artwork and the speakers' own play/pause/next buttons are relayed, but not yet tested with a
  real phone or speaker;
- stereo, 44.1 kHz, 16 bits.

## Install on Unraid

1. Get the templates:

   ```bash
   wget -P /boot/config/plugins/dockerMan/templates https://raw.githubusercontent.com/gregbny/airplay-router/main/unraid/airplay-router.xml https://raw.githubusercontent.com/gregbny/airplay-router/main/unraid/airplay-router-sender.xml
   ```

   Not in `templates-user`, where Unraid keeps your own settings: an update would use the first file
   with the container's name, these ones, and lose your IP address. If you have them there, remove them:

   ```bash
   cd /boot/config/plugins/dockerMan/templates-user && for n in airplay-router airplay-router-sender; do [ -f my-$n.xml ] && rm -f $n.xml; done
   ```

2. **Docker** tab → **Add Container** → template **airplay-router-sender**. Network type
   **Custom: br0** (your LAN's name may differ), with a **fixed IP address** that is free and outside
   your router's DHCP range → **Apply**.
3. The same with the template **airplay-router**, with another IP address. In **Sender address**, put
   the sender's IP address.
   If you installed it before the relay existed, edit it and add a variable instead: key `SENDER`,
   value the sender's IP address.
4. Open the router's page, `http://<router-ip>:8091`, and tick the speakers. They stay chosen: one that failed or was off is
   connected again when it is found, when the container starts, and each time a source connects.
5. **Settings**, on the same page, has the name and the icon shown in the AirPlay menus. The icon goes with the kind of device we
   say we are: a phone or a Mac may then treat us a little differently, so go back to *Speaker* if something is wrong.

They need their own IP addresses: both use the ports of the AirPlay clock (UDP 319 and 320), and with
`host` networking their mDNS service competes with Unraid's, so the speaker never appears.

Speakers follow the volume of the device that plays. Untick that for a speaker that something else
drives, such as a WiiM with [wiim-volsync](https://github.com/gregbny/wiim-volsync): it then gets the
volume once, when the stream starts.

So that nothing starts too loud: after an hour without a sound, whatever plays starts at 20 % at most, and speakers that were
turned down meanwhile (known through [wiim-volsync](https://github.com/gregbny/wiim-volsync)) stay so. A video's volume isn't
passed on to the music. After four hours, a speaker's own buttons don't start the last music again: its app still does.

The delay of a speaker (positive = later) lines it up with the others. It may
have decimals. The first delay of a speaker, and a change of more than 25 ms, silence it for about 3 seconds
while it connects again; smaller changes are heard at once. A WiiM's own multiroom delay, which
wiim-volsync sets, may add to it.

The channel of a speaker is stereo by default. For two HomePods in a stereo pair, tick both. If they
don't sound like left and right, set one to "Left only" and the other to "Right only": each then gets only
its side. HomePod minis were [reported](https://github.com/NotEnxvinity/homepod-mini-linux) to sometimes
play both channels each.

"Instant pause" is a setting of each speaker, off by default and experimental. The speaker then gets
AirPlay's buffered audio instead of the realtime kind, and can be told to drop what it has in advance.
If it refuses, the sender goes back to realtime by itself after about 10 seconds and its page says so.
Tested with Shairport Sync only so far.

### Levels, channels, equalizer and profiles

Each speaker's channel can also be swapped (left and right), mono, or "ambience": the difference between
left and right, so without what is in the middle, usually the voices. A speaker in front in mono and others
in ambience give a simple surround.

**Levels and equalizer** is off by default, and the sound then goes through untouched. Once on, each speaker
has a level (0 dB and below) and five bands, and five more bands apply to all. The changes are heard at once.
They add no delay. Boosted bands lower the whole sound by as much, on every speaker, so that it never clips
and the balance stays.

A **profile** keeps the chosen speakers with all their settings, delays included.

## Other sources: Spotify and Caldera

For music only: these streams are not in sync with a picture. The last source that starts is heard, and the
others are asked to pause. Volume, pause, titles and buttons go through the same way as AirPlay's.

**Spotify**: a third container, optional, with its own IP address (template `airplay-router-spotify`). It runs
[Soloist](https://developer.spotify.com/documentation/soloist), Spotify's own player without a screen, which it
downloads from Spotify at its first start: it is not in the image. In **Router address**, put the IP address of
airplay-router. Then, on the phone of the person who has the Premium account:

1. Open the container's page, `http://<its IP address>:8091`. It leads to Spotify's site, where that person creates
   a key, and to the field where to paste it.
2. In the Spotify app, on the same network, choose the speaker. The page says when it is ready.

The key and the session stay in the container's data folder: whoever can read it can use them. Spotify's builds stop
working after 90 days, so the container gets a new one by itself after 30, when no music plays. Not tested yet
with a real account.

**[Caldera Music](https://caldera.homes)**, a player for the music of a Plex server: another container, optional,
with its own IP address (template `airplay-router-caldera`). It downloads Caldera from its author at its first
start, it is not in the image. In **Router address**, put the IP address of airplay-router. Then open the
container's log: scan the QR code, or type the code on <https://plex.tv/link>. The player appears in the Plex
apps that can choose one, such as Plexamp or Caldera on a phone.

Its volume is the speakers' volume: the slider of the app moves them, and shows where they are when AirPlay or Spotify
moved them. Caldera itself always plays at 100%, so nothing is lost in the sound. Both containers must be up to date. A
volume changed on a speaker itself isn't followed.

## Films in 5.1: a trial

AirPlay brings films in stereo, but Plex has the file, with its 5.1. The router recognises which moment of which track
it receives, and can play the file's own 5.1 in its place, in step with the picture. The stereo stays the fallback: a
moment that isn't recognised is played as it came. How it works: [docs/surround.md](docs/surround.md).

1. In the receiver's settings, fill in **Plex address** and **Plex token**
   ([how to find it](https://support.plex.tv/articles/204059436-finding-an-authentication-token-x-plex-token/)).
2. On the page, tick **Recognise the film**, and watch a film of your Plex library through the router, with an
   app that tells Plex what it plays. The page says how much of it was recognised. This alone changes nothing you hear.
3. In each speaker's settings, choose its part in a **5.1 film**: *in front* (the front and the
   voices, without the bass, for small speakers near the screen), *at the back* (the surrounds, a little of the front,
   and the bass of all the channels, for large speakers), *the voices only* or *everything but the voices*. Then set the
   level of each of the four parts, from off to +6 dB: voices, front left and right, surrounds, bass. Up to four speakers
   can have a part, the others play the stereo. The page tells when no chosen speaker plays one of the parts.
4. Tick **Play the film's 5.1 instead of the stereo**. **Evening** lowers the bass and holds back the loud scenes.

**Make a 5.1 out of the stereo** does it for all the rest, music included, with or without Plex: what is the same on both
sides goes to the voices, what is on both sides without being alike goes behind. It is a guess, as an amplifier makes, and
the parts always add up to the stereo. Its **strength** says how much of the stereo each speaker keeps: the lower, the more
large speakers go on filling the room, voices included.

**What each speaker plays** shows it live: a bar for each channel of the 5.1, then for each speaker how loud its voices, front,
surrounds and bass are, at the moment they are heard. It also says whether it is the film's own 5.1, a guess or the stereo.

Save a **profile** with these parts and the delays of your film seat. Both containers must have the same version. The
report has the details, without the title. The router reads the original file from Plex while you watch, as a second
viewer would. The recognition is a separate program with a low priority: if it fails, the stereo goes on.

## Titles for other apps

The receiver gives what plays, for [wiim-volsync](https://github.com/gregbny/wiim-volsync) for example:
`GET /api/now` (source, state, title, artist, album, position, artwork) and `POST /api/control`
with `{"action": "play"}`, `pause`, `play_pause`, `next` or `previous`.

## Calibrate the delays with a microphone

A computer's microphone can tell how late each speaker is on the others, and which one is louder.

1. Tick 2 to 4 speakers, and stop the music.
2. On the Mac that has the microphone, put where you listen (sound takes 2.9 ms per metre), in the Terminal:

   ```bash
   curl -fsS http://<sender-ip>:8091/microphone.py | python3 - <sender-ip>:8091
   ```

   It opens the calibration page through `localhost`: a browser doesn't give the microphone to a plain
   http page of another machine. The microphone is only listened to in the page, nothing is recorded or sent.
3. Choose the speaker that the others must follow, then **Play the test sounds and listen**. The speakers
   connect, then play five short sweeps each, in turn, for 8 seconds (15 for four speakers).
4. The page shows the delays and proposes the settings. Nothing changes until you accept.
5. **Set these levels** brings the louder speakers down to the quietest one, in the sound itself (it turns on
   Levels and equalizer). The speakers' volumes stay as they are: what drives them, such as wiim-volsync,
   works on top of this balance. A speaker that doesn't follow our volume is left out.

A speaker may settle a little differently each time: **Find out what makes the delay move** measures 12 times,
without touching anything, after a pause, after a new connection and a little later. It proposes the middle delay. The results also go to the sender's report.
**Compare how they sound** adds 40 seconds of slow sweeps and proposes, for each speaker, the equalizer that brings
it closer to the reference: never more than +4 dB, and no more bass than it has. The microphone needs no
calibration, its own colour is the same for all. Repeat it with the microphone moved by 50 cm: the page averages.
The first arrival counts, even if a wall sends back a louder one later. The page says so when it can't hear a
speaker, or when the direct sound is too faint to be sure: move the microphone.
The level is only a comparison between speakers at the volume of the test, from 500 Hz to 6 kHz: the room, the
place of the microphone and the HomePod's own processing count. The test sets the speakers' volume, which
the next stream sets again. If a WiiM's own delay changes, with wiim-volsync's presets for example, measure again.

### The phase of a subwoofer

On the same computer, the calibration page leads to **Set a subwoofer**. One speaker plays the same slow sweep, from 22 to
260 Hz, with each position of the subwoofer's phase switch, that you turn in between. The page tells with which one the
subwoofer and the other speakers add up best, or that two are as good. The microphone's own errors are the same each time, so it
needs no calibration. For another volume or cutoff it only draws the curves: a microphone that isn't calibrated can't tell the
right amount of bass. Tested in simulated rooms only.

## Measure

1. Under **Tools and reports**, **AirPlay measurements**, name the test, e.g. `Mac, YouTube, Safari`.
2. Choose "Maison" as the only AirPlay output and play for a minute, with a few pauses.
3. Deselect the speaker, then go on to the next app.
4. Do the video tests again with an announced latency of 500, 1000 and 2000 ms.

"Usable" lead is the 1st percentile of the packets once the stream has started. Buffered streams
start at once and build up their lead while playing, so each start is measured apart: the lead of
its first packet, and the time until the lead reaches 500 ms. 500 ms or more is good, 300 to 500 ms is tight.

To listen to something odd, open `http://<router-ip>:8091/heard.wav` right after it: the last minute of sound given to the
speakers, whatever the source. It is only kept in memory.

The report also shows what went wrong: audio dated too far ahead to be played (`early`), holes of
more than a second in the stream (`gaps`) and connections lost while playing (`cut`). Its log has
the sender's requests and our answers (paths and sizes only), the anchors and the changes of clock.
The last part lists the TCP headers of the control connections, without their content: it tells a
request that never arrived from one that was not answered.

## How it works

[Shairport Sync](https://github.com/mikebrady/shairport-sync) 5.9 and
[nqptp](https://github.com/mikebrady/nqptp) receive the stream. A small patch
([patches/](patches/)) sends each packet's lead time to `probe/app.py` over a Unix socket, and
announces the chosen latency in the three places AirPlay has for it: `audioLatencies` in `/info`,
`arrivalToRenderLatencyMs` in the stream SETUP answer, and `Audio-Latency` in the RECORD answer.
Encryption keys are never logged.

For the relay, Shairport Sync gives each block of audio with the time it must be heard
(`blockaudio`). `probe/relay.py` sends them, 1.5 s early, to the other container, where a patched
[OwnTone](https://github.com/owntone/owntone-server) 29.4 plays them. The patch lets a pipe carry
those times, which OwnTone then uses instead of its own clock: the delay of the relay cancels out. It
also adds buffered audio (stream type 103), which OwnTone doesn't send. Such a speaker is told only
once when to play, so `probe/relay.py` adds or removes single frames to follow the source's clock.

For the calibration, the patch replaces the silence sent to each speaker with that speaker's own sweeps
(`probe/calibration.py`), at the same times and on the same connection: nothing reconnects in between.
`probe/calibration.mjs` finds them in the microphone's sound with a matched filter.

For the other sources, `probe/inputs.py` reads their audio at the pace of the music, gives it play times, and
chooses which source is relayed. Caldera plays on an ALSA device that is a
pipe (`caldera/asound.conf`), and `caldera/run.py` sends it to the receiver's port 8093. Soloist plays through
PulseAudio into a pipe too. `spotify/run.py` sends it to port 8094, with what Soloist's local WebSocket says; the orders
go back the same way, so that this WebSocket, which has no password, is never open to the network.

Tests: `test_*.py` with Python (`test_film.py`, `test_upmix.py`, `test_surround.py` and `test_resume.py` need numpy), `test_calibration.mjs` with node, all in `tests/` (no network).
`tests/films.sh` plays a made-up film and compares what three speakers play with what its mix must be. `tests/keep.sh` checks the pauses that keep the sound.
`tests/inputs.sh` plays the other sources, with stand-ins for Spotify, and for the Plex server of a real Caldera. `tests/stream.sh`
streams from OwnTone to the image on a private Docker network, and compares the play times of a
speaker behind the relay with those of a speaker that gets the same stream directly: the CI refuses
to publish the image if they differ by 5 ms or more.

## License

[MIT](LICENSE). The patches apply to Shairport Sync and OwnTone, under their own licenses (OwnTone: GPL 2 or later).
