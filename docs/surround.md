# 5.1 films through a stereo AirPlay stream

The first step, listening only, is in the `dev` image. Nothing replaces any sound yet.

AirPlay from a Mac carries stereo. But the film is on the server, with its 5.1. The router recognises
which moment of the film the stereo comes from, and plays the file's own 5.1 at the same instant.
**The stereo stays the clock and the fallback**: picture, pause, seek and lip sync are AirPlay's, as before.

## How it works (`probe/surround.py`)

1. **Which film.** Plex says what is playing, about where, and gives the original file. Only the minutes
   around that place are read: the file also has the picture, going through all of it would take too long.
2. **Where.** The last seconds received are searched there at a low rate, then placed to the sample at the
   full rate. A place is refused if another one explains the sound nearly as well.
3. **How the stereo was made.** The player's downmix and volume are measured, so that the 5.1 comes out
   as loud as the stereo it replaces.
4. **Check, then replace.** Every 100 ms chunk is compared before it is replaced. One that differs (jump,
   notification sound, another film) is played as it came. Passages are 50 ms fades.
5. **Follow.** Small slips are corrected on the way. After a pause, one second is enough.

## Measured (`lab/`, a made-up 30-minute film, no real player)

- 42 random places without any hint: all found, always the right one, in 3 s. 1 started in a silence: found when the sound came back.
- French and English told apart. AAC, night mode, limiter, very low volume, 50 ppm of drift: found.
- A jump without warning: 5.1 of the old place during one 50 ms fade, then stereo, then 5.1 again after 3 s.
- Sound that is not in the film: never replaced. Speed changed by 0.1 %: not recognised, stays in stereo.
- No click at the passages. 0.5 ms of computing for 100 ms of sound, 0.7 s to search 2 hours (Mac).

Not known: real films, real players (their decoder, their downmix, Atmos tracks), the server's speed.

## Listening only (done)

`probe/ear.py` hands each chunk to `probe/listener.py`, a separate program with a low priority. It asks Plex,
follows the film and counts. In the report, for each film:

- `heard`, `matched`, `in_time`: seconds with sound, recognised, and recognised early enough to be replaced
- `first`: seconds of sound before it was found. `found`, `lost`: how many times. `slips`: small corrections
- `error`: share of the energy that differs from the film. `gain`: volume of the stereo against the film
- `levels`: dB of front left and right, centre, bass, surrounds left and right, in the 5.1 that would be played
- `plex_off`: how far Plex was from the truth, in seconds. `reading`: seconds to read the file around a place

## Replacing the sound (to do, if real films are recognised)

- The follower moves between the chunks and the TCP connection, with the search still apart: the stereo goes
  on meanwhile.
- The frames grow from 2 to 8 channels: the stereo first, then the 5.1, zeros when there is none, plus the
  share of each. In step by construction. A speaker that uses only the first two behaves as before.
- OwnTone's `sound_apply()` gets a matrix from 8 channels to 2 for each speaker, instead of 2 to 2:
  front, centre and bass on the WiiM, surrounds on the HomePods, with an adjustable amount of the
  front in them (they are nearly silent during dialogues otherwise).
