"""Runs in Plexamp's container: its audio engine (BASS, whose interface is public) plays a tone, and this reads
the pipe in place of the router. It needs no Plex account, unlike Plexamp itself."""
import ctypes
import glob
import math
import os
import struct
import threading
import time
import wave

SECONDS = 4
with wave.open("/tmp/tone.wav", "wb") as f:
    f.setparams((2, 2, 44100, 0, "NONE", ""))
    f.writeframes(b"".join(struct.pack("<hh", *[int(8000 * math.sin(i * 0.06))] * 2) for i in range(44100 * 30)))

heard, pipe = [], os.open("/run/plexamp/audio", os.O_RDWR)


def read():  # at the pace of the music, as the router
    start, count = time.monotonic(), 0
    while True:
        data = os.read(pipe, 4096)
        heard.append(data)
        count += len(data)
        time.sleep(max(0, start + count / 176400 - time.monotonic()))


class Device(ctypes.Structure):
    _fields_ = [("name", ctypes.c_char_p), ("driver", ctypes.c_char_p), ("flags", ctypes.c_uint32)]


bass = ctypes.CDLL(glob.glob("/data/app-*/plexamp/treble/linux-x64/libbass.so")[0])
bass.BASS_StreamCreateFile.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_uint64, ctypes.c_uint64, ctypes.c_uint32]
device, i = Device(), 0
while bass.BASS_GetDeviceInfo(i, ctypes.byref(device)):
    print(" device", i, device.name, device.driver, device.flags, flush=True)
    i += 1
assert bass.BASS_Init(-1, 44100, 0, None, None), f"no output, error {bass.BASS_ErrorGetCode()}"
stream = bass.BASS_StreamCreateFile(0, b"/tmp/tone.wav", 0, 0, 0)
threading.Thread(target=read, daemon=True).start()
assert stream and bass.BASS_ChannelPlay(stream, 0), f"it doesn't play, error {bass.BASS_ErrorGetCode()}"
time.sleep(SECONDS)
sound = b"".join(heard)
samples = struct.unpack(f"<{len(sound) // 4 * 2}h", sound[: len(sound) // 4 * 4])
# a sine has no jump: a hole would make one
jumps = sum(abs(a - b) > 600 for a, b in zip(samples[::2], samples[2::2]))
print(f" {len(sound) / 176400:.2f} s of sound, peak {max(samples)}, jumps {jumps}", flush=True)
assert abs(len(sound) / 176400 - SECONDS) < 0.5 and 7900 < max(samples) < 8100 and jumps <= 1, "the sound isn't right"
