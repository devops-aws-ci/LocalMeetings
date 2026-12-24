"""Capture audio locale de reunion en 2 pistes separees (WASAPI Loopback + Micro).

Responsabilite unique :
  - enregistrer en 100% local (aucun flux reseau) le son sortant du PC (`distant.wav`)
    et le microphone (`micro.wav`) en PCM 16 kHz mono ;
  - utiliser une unique instance `PyAudio()` dans le thread principal avec callbacks
    (requis pour la stabilite PortAudio/WASAPI sous Windows) ;
  - flusher regulierement sur disque et ecrire `meta.json` dans le dossier de capture
    (stocke hors OneDrive / hors Git).

Prerequis (dans le venv `~\\whisper-stt\\venv`) :
  pip install PyAudioWPatch numpy

Exemples :
  ~\\whisper-stt\\venv\\Scripts\\python.exe Tools\\enregistrer_reunion.py --list-devices
  ~\\whisper-stt\\venv\\Scripts\\python.exe Tools\\enregistrer_reunion.py --title "Daily Zephyr"
  ~\\whisper-stt\\venv\\Scripts\\python.exe Tools\\enregistrer_reunion.py --title "Test-60s" --duration 60
"""
import argparse
from datetime import datetime
import json
import os
from pathlib import Path
import queue
import re
import signal
import sys
import time
import unicodedata
import wave

import numpy as np

TARGET_RATE = 16000
FLUSH_INTERVAL_SEC = 10.0


def default_captures_dir() -> Path:
    env_dir = os.environ.get("LOCAL_MEETINGS_CAPTURES")
    if env_dir:
        return Path(env_dir)
    local_app = os.environ.get("LOCALAPPDATA")
    if local_app:
        return Path(local_app) / "LocalMeetings" / "captures"
    return Path.home() / "LocalMeetings" / "captures"


def slugify(text: str, max_len: int = 56) -> str:
    norm = unicodedata.normalize("NFKD", text)
    ascii_only = "".join(c for c in norm if not unicodedata.combining(c))
    slug = re.sub(r"[^a-z0-9]+", "-", ascii_only.lower()).strip("-")
    if len(slug) > max_len:
        slug = slug[:max_len].rsplit("-", 1)[0] or slug[:max_len]
    return slug or "reunion"


def resample_to_mono_int16(raw_bytes: bytes, channels: int, src_rate: int) -> bytes:
    """Convertit un bloc PCM16 multi-canal en PCM16 mono 16 kHz."""
    if not raw_bytes:
        return b""
    samples = np.frombuffer(raw_bytes, dtype=np.int16)
    if channels > 1:
        usable = (samples.size // channels) * channels
        if usable == 0:
            return b""
        samples = samples[:usable].reshape(-1, channels).mean(axis=1)
    else:
        samples = samples.astype(np.float32, copy=False)

    if src_rate != TARGET_RATE and samples.size > 1:
        dst_len = max(1, int(round(samples.size * TARGET_RATE / src_rate)))
        x_old = np.linspace(0.0, 1.0, num=samples.size, endpoint=False)
        x_new = np.linspace(0.0, 1.0, num=dst_len, endpoint=False)
        samples = np.interp(x_new, x_old, samples)

    clipped = np.clip(np.rint(samples), -32768, 32767).astype(np.int16)
    return clipped.tobytes()


def find_default_loopback(pa, pyaudio_mod) -> dict:
    wasapi_info = pa.get_host_api_info_by_type(pyaudio_mod.paWASAPI)
    default_out = pa.get_device_info_by_index(wasapi_info["defaultOutputDevice"])
    if default_out.get("isLoopbackDevice"):
        return default_out
    for dev in pa.get_loopback_device_info_generator():
        if default_out["name"] in dev["name"]:
            return dev
    raise RuntimeError(
        f"Aucun peripherique WASAPI Loopback trouve pour la sortie par defaut : {default_out['name']}"
    )


def find_default_mic(pa, pyaudio_mod) -> dict:
    wasapi_info = pa.get_host_api_info_by_type(pyaudio_mod.paWASAPI)
    idx = wasapi_info.get("defaultInputDevice", -1)
    if idx is None or idx < 0:
        raise RuntimeError("Aucun microphone WASAPI par defaut detecte.")
    return pa.get_device_info_by_index(idx)


def list_devices(pa, pyaudio_mod) -> None:
    print("=== Peripheriques WASAPI Loopback (son sortant PC) ===")
    try:
        def_lb = find_default_loopback(pa, pyaudio_mod)["index"]
    except Exception:
        def_lb = -1
    for dev in pa.get_loopback_device_info_generator():
        marque = " [DEFAUT]" if dev["index"] == def_lb else ""
        print(
            f"  [{dev['index']:2d}] {dev['name']} "
            f"({int(dev['defaultSampleRate'])} Hz, {dev['maxInputChannels']} ch){marque}"
        )

    print("\n=== Microphones WASAPI (entree) ===")
    wasapi_idx = pa.get_host_api_info_by_type(pyaudio_mod.paWASAPI)["index"]
    try:
        def_mic = find_default_mic(pa, pyaudio_mod)["index"]
    except Exception:
        def_mic = -1
    for i in range(pa.get_device_count()):
        dev = pa.get_device_info_by_index(i)
        if dev["hostApi"] == wasapi_idx and dev["maxInputChannels"] > 0 and not dev.get("isLoopbackDevice"):
            marque = " [DEFAUT]" if dev["index"] == def_mic else ""
            print(
                f"  [{dev['index']:2d}] {dev['name']} "
                f"({int(dev['defaultSampleRate'])} Hz, {dev['maxInputChannels']} ch){marque}"
            )


class TrackStream:
    """Gere un flux audio PortAudio en mode callback + ecriture WAV 16 kHz mono."""

    def __init__(self, name: str, is_loopback: bool, device_index: int | None, wav_path: Path):
        self.track_name = name
        self.is_loopback = is_loopback
        self.device_index = device_index
        self.wav_path = wav_path
        self.q: queue.Queue[bytes] = queue.Queue()
        self.stream = None
        self.wf: wave.Wave_write | None = None
        self.channels = 1
        self.src_rate = TARGET_RATE
        self.stats = {
            "track": name,
            "file": wav_path.name,
            "device_name": None,
            "frames_written": 0,
            "reconnects": 0,
            "errors": [],
        }

    def open_wav(self) -> None:
        self.wf = wave.open(str(self.wav_path), "wb")
        self.wf.setnchannels(1)
        self.wf.setsampwidth(2)
        self.wf.setframerate(TARGET_RATE)

    def open_stream(self, pa, pyaudio_mod) -> None:
        if self.device_index is not None:
            dev = pa.get_device_info_by_index(self.device_index)
        elif self.is_loopback:
            dev = find_default_loopback(pa, pyaudio_mod)
        else:
            dev = find_default_mic(pa, pyaudio_mod)

        self.stats["device_name"] = dev["name"]
        self.channels = max(1, int(dev["maxInputChannels"]))
        self.src_rate = int(dev["defaultSampleRate"])
        frames_per_buffer = max(512, int(self.src_rate * 0.1))

        def _callback(in_data, _frame_count, _time_info, _status):
            if in_data:
                self.q.put(in_data)
            return (None, pyaudio_mod.paContinue)

        self.stream = pa.open(
            format=pyaudio_mod.paInt16,
            channels=self.channels,
            rate=self.src_rate,
            input=True,
            input_device_index=int(dev["index"]),
            frames_per_buffer=frames_per_buffer,
            stream_callback=_callback,
        )
        self.stream.start_stream()

    def drain_and_sync(self, elapsed_sec: float) -> None:
        if self.wf is None:
            return
        got_audio = False
        while True:
            try:
                raw = self.q.get_nowait()
            except queue.Empty:
                break
            pcm = resample_to_mono_int16(raw, self.channels, self.src_rate)
            if pcm:
                self.wf.writeframes(pcm)
                self.stats["frames_written"] += len(pcm) // 2
                got_audio = True

        # En WASAPI Loopback, aucun callback n'est declenche quand le PC est totalement muet :
        # on complete en silence pour garder une horloge exacte synchronisee avec le micro.
        if not got_audio:
            written_sec = self.stats["frames_written"] / TARGET_RATE
            gap = elapsed_sec - written_sec
            if gap >= 0.2:
                n_samples = int(gap * TARGET_RATE)
                self.wf.writeframes(b"\x00\x00" * n_samples)
                self.stats["frames_written"] += n_samples

    def flush(self) -> None:
        if self.wf is not None:
            self.wf._file.flush()

    def close_stream(self) -> None:
        if self.stream is not None:
            try:
                if self.stream.is_active():
                    self.stream.stop_stream()
                self.stream.close()
            except Exception:
                pass
            self.stream = None

    def close_wav(self) -> None:
        if self.wf is not None:
            try:
                self.wf.close()
            except Exception:
                pass
            self.wf = None


def parser_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="Enregistrement local bi-piste (WASAPI Loopback + Micro) en WAV 16 kHz mono."
    )
    p.add_argument("--list-devices", action="store_true", help="Liste les peripheriques WASAPI detectes et quitte.")
    p.add_argument("-t", "--title", default="Reunion", help="Titre de la reunion (defaut : Reunion).")
    p.add_argument("-o", "--out-root", type=Path, default=default_captures_dir(), help="Dossier racine des captures.")
    p.add_argument("--loopback-index", type=int, default=None, help="Index WASAPI Loopback specifique.")
    p.add_argument("--mic-index", type=int, default=None, help="Index microphone WASAPI specifique.")
    p.add_argument("--no-mic", action="store_true", help="Capture uniquement le son sortant du PC (sans micro).")
    p.add_argument("--no-loopback", action="store_true", help="Capture uniquement le microphone.")
    p.add_argument("--duration", type=int, default=0, help="Duree maximale en secondes (0 = jusqu'a Ctrl+C).")
    p.add_argument(
        "--stop-file", type=Path, default=None,
        help="Chemin d'un fichier sentinelle : sa creation arrete proprement la capture (usage tray/automatisation).",
    )
    return p.parse_args()


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")

    args = parser_args()

    try:
        import pyaudiowpatch as pyaudio
    except ImportError:
        print(
            "Le module 'PyAudioWPatch' n'est pas installe dans cet interpreteur Python.\n"
            "Installer dans votre venv : ~\\whisper-stt\\venv\\Scripts\\pip.exe install PyAudioWPatch",
            file=sys.stderr,
        )
        return 1

    pa = pyaudio.PyAudio()
    try:
        if args.list_devices:
            list_devices(pa, pyaudio)
            return 0

        if args.no_mic and args.no_loopback:
            print("Impossible d'utiliser --no-mic et --no-loopback en meme temps.", file=sys.stderr)
            return 2

        started_at = datetime.now()
        session_id = f"{started_at.strftime('%Y-%m-%d_%H%M%S')}_{slugify(args.title)}"
        session_dir = args.out_root / session_id
        session_dir.mkdir(parents=True, exist_ok=True)

        stop_requested = False

        def handle_signal(_signum, _frame):
            nonlocal stop_requested
            stop_requested = True

        signal.signal(signal.SIGINT, handle_signal)
        if hasattr(signal, "SIGTERM"):
            signal.signal(signal.SIGTERM, handle_signal)

        tracks: list[TrackStream] = []
        if not args.no_loopback:
            tracks.append(TrackStream("distant", True, args.loopback_index, session_dir / "distant.wav"))
        if not args.no_mic:
            tracks.append(TrackStream("micro", False, args.mic_index, session_dir / "micro.wav"))

        for tr in tracks:
            tr.open_wav()
            try:
                tr.open_stream(pa, pyaudio)
                print(f"  [{tr.track_name:7s}] {tr.stats['device_name']} ({tr.src_rate} Hz, {tr.channels} ch)", flush=True)
            except Exception as exc:
                tr.stats["errors"].append(f"Ouverture initiale : {exc}")
                print(f"  [{tr.track_name:7s}] Erreur ouverture : {exc}", file=sys.stderr, flush=True)

        print(f"Capture demarree : {session_dir}", flush=True)
        print("Appuyer sur Ctrl+C pour arreter proprement.", flush=True)

        t0 = time.monotonic()
        last_flush = t0
        try:
            while not stop_requested:
                elapsed = time.monotonic() - t0
                if args.duration > 0 and elapsed >= args.duration:
                    break
                if args.stop_file and args.stop_file.exists():
                    break

                for tr in tracks:
                    tr.drain_and_sync(elapsed)
                    if tr.stream is not None and not tr.stream.is_active():
                        tr.close_stream()
                        try:
                            tr.open_stream(pa, pyaudio)
                            tr.stats["reconnects"] += 1
                            print(f"  [{tr.track_name:7s}] Flux audio reconnecte.", flush=True)
                        except Exception as exc:
                            tr.stats["errors"].append(f"{datetime.now().strftime('%H:%M:%S')} : {exc}")

                now = time.monotonic()
                if now - last_flush >= FLUSH_INTERVAL_SEC:
                    for tr in tracks:
                        tr.flush()
                    last_flush = now

                time.sleep(0.05)
        except KeyboardInterrupt:
            pass
        finally:
            elapsed_final = time.monotonic() - t0
            for tr in tracks:
                tr.close_stream()
                tr.drain_and_sync(elapsed_final)
                tr.close_wav()

        ended_at = datetime.now()
        duration_sec = round(elapsed_final, 1)

        meta = {
            "session_id": session_id,
            "title": args.title,
            "started_at": started_at.isoformat(timespec="seconds"),
            "ended_at": ended_at.isoformat(timespec="seconds"),
            "duration_sec": duration_sec,
            "sample_rate": TARGET_RATE,
            "tracks": [tr.stats for tr in tracks],
        }
        (session_dir / "meta.json").write_text(
            json.dumps(meta, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
        )

        print(f"\nCapture terminee ({duration_sec:.1f}s) -> {session_dir}", flush=True)
        for tr in tracks:
            wav_file = session_dir / tr.stats["file"]
            taille_ko = (wav_file.stat().st_size / 1024.0) if wav_file.exists() else 0.0
            print(
                f"  - {tr.track_name:7s} : {tr.stats['device_name']} "
                f"({taille_ko:.0f} Ko, reconnexions={tr.stats['reconnects']})",
                flush=True,
            )
        return 0
    finally:
        pa.terminate()


if __name__ == "__main__":
    raise SystemExit(main())
