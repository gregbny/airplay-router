# AirPlay router

The goal: one AirPlay output for the house, which relays to several AirPlay 2 speakers in sync
with each other **and** with the picture on the device that plays.

This is **step 1**, a measurement. The container shows up as an AirPlay 2 speaker,
"Maison (test)", that plays nothing and measures how far ahead of play time the audio arrives.
A relay can only stay in sync with the source if this lead is longer than what the real speakers
need (about 250 ms by cable, more over Wi-Fi).

The page also sets the latency the speaker announces to the sender, to see whether Macs and
iPhones then send their audio earlier.

## Install on Unraid

1. Get the template:

   ```bash
   wget -O /boot/config/plugins/dockerMan/templates-user/my-airplay-router.xml https://raw.githubusercontent.com/gregbny/airplay-router/main/unraid/airplay-router.xml
   ```

2. **Docker** tab → **Add Container** → template **airplay-router**.
3. Network type **Custom: br0** (your LAN's name may differ), with a **fixed IP address** that is
   free and outside your router's DHCP range → **Apply**.
4. Web page: `http://<that-ip>:8091`.

It needs its own IP address. With `host` networking its mDNS service competes with Unraid's for
the server's address, and the speaker never appears.

## Measure

1. Name the test on the page, e.g. `Mac, YouTube, Safari`.
2. Choose "Maison (test)" as the only AirPlay output and play for a minute, with a few pauses.
3. Deselect the speaker, then go on to the next app.
4. Do the video tests again with an announced latency of 500, 1000 and 2000 ms.

"Usable" lead is the 1st percentile of the packets once the stream has started. Buffered streams
start at once and build up their lead while playing, so each start is measured apart: the lead of
its first packet, and the time until the lead reaches 500 ms. 500 ms or more is good, 300 to 500 ms is tight.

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

Tests: `python3 tests/test_probe.py` (no network). `tests/stream.sh` streams from OwnTone to the
image on a private Docker network; the CI runs it before it publishes the image.

## License

[MIT](LICENSE). The patch applies to Shairport Sync, under its own license.
