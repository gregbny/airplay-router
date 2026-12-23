"""Makes a pretend film: 5.1 with a French and an English track, and nothing to download or to hear.

Scenes are made to be hard: loops that repeat exactly, silences, quiet talk, two dubbings that only
differ by the voices. macOS only (voices come from `say`, written to files).
"""

import subprocess
import sys
from pathlib import Path

import numpy as np

RATE = 48000
SCENE = 45  # seconds
KINDS = ["talk", "action", "loop", "talk", "silence", "ambience", "talk_music", "loop", "action", "talk"]
WORDS = {
    "fr": "la nuit tombe sur le port et personne ne répond il faut partir avant demain regarde cette lumière "
    "je ne sais pas pourquoi tu restes ici attends moi près de la gare nous avons perdu le dernier message "
    "écoute bien ce bruit derrière la porte mon frère arrive jamais encore peut être dix minutes",
    "en": "the night falls on the harbour and nobody answers we must leave before morning look at that light "
    "i do not know why you stay here wait for me by the station we lost the last message listen to the noise "
    "behind the door my brother is coming never again maybe ten minutes",
}
VOICES = {"fr": "Thomas", "en": "Samantha"}


def speech(language, seconds, rng, work):
    """Random sentences with pauses, at 48 kHz."""
    words = WORDS[language].split()
    text = ". ".join(" ".join(rng.choice(words, rng.integers(3, 11))) for _ in range(int(seconds / 2.2)))
    aiff = work / "speech.aiff"
    subprocess.run(["say", "-v", VOICES[language], "-o", aiff, text], check=True)
    raw = subprocess.run(["ffmpeg", "-v", "error", "-i", aiff, "-f", "f32le", "-ac", "1", "-ar", str(RATE), "-"],
                         check=True, capture_output=True).stdout
    sound = np.frombuffer(raw, np.float32)[: int(seconds * RATE)]
    return np.pad(sound, (0, int(seconds * RATE) - len(sound))) * 0.5


def noise(n, rng, slope=0.8, low=30, high=15000):
    """Coloured noise, unlike any other."""
    f = np.fft.rfftfreq(n, 1 / RATE)
    shape = np.where((f > low) & (f < high), 1 / np.maximum(f, 1) ** slope, 0)
    x = np.fft.irfft(shape * np.exp(2j * np.pi * rng.random(len(f))), n)
    return x / np.sqrt(np.mean(x**2))


def loop(n, rng):
    """Two bars repeated exactly: the ear, or a correlation, can't tell which one it is."""
    beat = RATE // 2
    bar = np.zeros(8 * beat)
    t = np.arange(beat) / RATE
    for i in range(8):
        f = 110 * 2 ** (rng.choice([0, 3, 5, 7, 10, 12]) / 12)
        bar[i * beat : (i + 1) * beat] = sum(np.sin(2 * np.pi * f * k * t) / k for k in range(1, 7)) * np.exp(-5 * t)
    return np.tile(bar, n // len(bar) + 1)[:n] * 0.12


def make(work, scenes, seed):
    rng = np.random.default_rng(seed)
    n = SCENE * RATE
    films = {"fr": [], "en": []}
    for i in range(scenes):
        kind = KINDS[i % len(KINDS)]
        base = np.zeros((6, n))  # FL FR FC LFE SL SR
        if kind == "silence":
            base += 2e-5 * rng.standard_normal((6, n))
        else:
            for c in (0, 1, 4, 5):
                base[c] += 0.004 * noise(n, rng)
        if kind == "ambience":
            for c in (0, 1, 4, 5):
                base[c] += 0.02 * noise(n, rng, 0.5)
        if kind in ("loop", "talk_music"):
            a, b = loop(n, rng), loop(n, rng)
            level = 1 if kind == "loop" else 0.4
            base[0] += level * (a + 0.5 * b)
            base[1] += level * (0.5 * a + b)
            base[4] += level * 0.4 * np.roll(a, 900)
            base[5] += level * 0.4 * np.roll(b, 900)
        if kind == "action":
            for _ in range(40):
                at, length = rng.integers(0, n - RATE), rng.integers(RATE // 10, RATE)
                hit = noise(length, rng, 0.6) * np.exp(-6 * np.arange(length) / length) * rng.uniform(0.05, 0.3)
                base[rng.choice([0, 1, 4, 5]), at : at + length] += hit
                base[3, at : at + length] += np.sin(2 * np.pi * 45 * np.arange(length) / RATE) * np.exp(-4 * np.arange(length) / length) * 0.3
        for language in films:
            x = base.copy()
            if "talk" in kind:
                x[2] += speech(language, SCENE, rng, work)
            films[language].append(x.astype(np.float32))
    command = ["ffmpeg", "-v", "error", "-y"]
    for language, x in films.items():
        x = np.clip(np.concatenate(x, axis=1), -1, 1)
        (work / f"{language}.f32").write_bytes(x.T.tobytes())
        command += ["-f", "f32le", "-ar", str(RATE), "-ch_layout", "5.1(side)", "-i", work / f"{language}.f32"]
    command += ["-map", "0", "-map", "1", "-c:a:0", "eac3", "-b:a:0", "640k", "-c:a:1", "ac3", "-b:a:1", "448k",
                "-metadata:s:a:0", "language=fre", "-metadata:s:a:1", "language=eng", work / "film.mkv"]
    subprocess.run(command, check=True)
    for language in films:
        (work / f"{language}.f32").unlink()


if __name__ == "__main__":
    folder = Path(sys.argv[1])
    folder.mkdir(parents=True, exist_ok=True)
    make(folder, int(sys.argv[2]), 7)
