# 5.1 films through a stereo AirPlay stream

Off by default. Two options on the receiver's page: recognise the film, then play its 5.1. Each speaker's part is chosen on the
speakers' page.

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

## The programs

`probe/ear.py` hands each chunk to `probe/listener.py`, a separate program with a low priority. It asks Plex, follows the
film and counts. In the report, for each film:

- `heard`, `matched`, `in_time`: seconds with sound, recognised, and recognised early enough to be replaced
- `first`: seconds of sound before it was found. `found`, `lost`: how many times. `slips`: small corrections
- `error`: share of the energy that differs from the film. `gain`: volume of the stereo against the film
- `levels`: dB of front left and right, centre, bass, surrounds left and right, in the 5.1 that is played
- `plex_off`: how far Plex was from the truth, in seconds. `reading`: seconds to read the file around a place
- `best`: at the last search, how much the best place looked like the sound (0 to 1), and the share that differed
- `replaced`: seconds of 5.1 made for the speakers

A stereo track is left out when the same language has a 5.1 one. When the track found is in stereo, nothing is replaced: the sound
is played as it came, or as the 5.1 made out of it.

## Who plays what (`probe/stage.py`)

A speaker that has a part in the films plays its own mix of four parts, each at its level: the voices (centre), the front
left and right, the surrounds, all above 100 Hz, and the bass of all the channels with the bass channel. Two starting points:

| Part | In front | At the back |
|---|---|---|
| Front left and right | full | -10 dB |
| Voices | full | -10 dB |
| Surrounds | no | full |
| Bass | no | full |

The ear gives the place of what comes first, so the voices stay near the picture: a speaker that plays the voices or the front
more than 3 dB below another one plays them 10 ms later. So do the surrounds, always. The bass is in step with the front.
What goes above the voices is held back, but for the front of a speaker that has the voices too:
from 3 dB on, by half, 6 dB at most. In the evening, from 0 dB on, by three quarters, 12 dB at most, and the bass is
6 dB lower. The level of the voices is measured in the centre channel. The film appears in 1.5 s, and leaves in 50 ms when what is received differs.

## Without the film (`probe/upmix.py`)

A 5.1 made out of the stereo, 46 ms later: for each frequency, over 80 ms, the part that both sides share goes to the
centre, the part they don't share though it is on both sides goes to the surrounds, 80 % of it, and so does what is opposite on the two
sides, as Dolby Surround hides it. What is on one side stays there. The rest is as for a film, which takes over when it is recognised.

The levels of each chunk go to the page (`/api/levels`, `probe/meters.mjs`) with their play time: the energy of the channels, and
of each part after its level and what is held back. Before the equalizer and the volume. Too late to be replaced: shown as stereo.

## In step with the stereo (`probe/ring.py`)

The stereo takes the same way as always. The film's mixes, four at most, follow it, a few ms later, with the same play times.
The sender's container puts them in a memory shared with OwnTone, exactly where the stereo of the same moment went, frames added or left out
for the clock's drift included. OwnTone (`film_apply()` in the patch) reads its speaker's part there when it makes each
packet, about 1 s before it is heard. It looks 20 ms ahead: if the film stops there, it goes back to the stereo without a click.
Channel, level, equalizer and delay of the speaker come after, as for the stereo.

`tests/films.sh` plays a made-up film to three speakers: stereo, front, and one with its own levels. All are within two frames of each other, and
play the wanted mix.

Not known: real rooms, and whether the server always answers within the 150 ms or so that remain. On the speakers' page's report, `film`
gives the seconds played, those that came too late, and the lead of the last ones.
