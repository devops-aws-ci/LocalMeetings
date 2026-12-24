"""Icone barre des taches Windows + raccourci Ctrl+Alt+R pour enregistrer et transcrire localement.

Responsabilite unique :
  - offrir un bouton tray Windows (vert = pret, rouge = capture WASAPI en cours,
    orange = transcription locale en arriere-plan) et un raccourci clavier global Ctrl+Alt+R ;
  - orchestrer `Tools/enregistrer_reunion.py` (capture bi-piste) puis `Tools/transcrire_reunion.py`
    (transcription 100% hors-ligne vers `doc/99-Sources/reunions/`) via une file d'attente locale.

Prerequis (installes via `Tools\\installer_prerequis_reunion.ps1 -InstallPackages -IncludeTray`) :
  pystray, Pillow

Lancement (sans fenetre console) :
  ~\\whisper-stt\\venv\\Scripts\\pythonw.exe Tools\\reunion_tray.py
"""
import argparse
import ctypes
from ctypes import wintypes
from datetime import datetime
import os
from pathlib import Path
import queue
import subprocess
import sys
import threading
import time

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parent
REC_SCRIPT = SCRIPT_DIR / "enregistrer_reunion.py"
STT_SCRIPT = SCRIPT_DIR / "transcrire_reunion.py"

APP_DIR = Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "LocalMeetings"
CAPTURES_DIR = APP_DIR / "captures"
LOG_PATH = APP_DIR / "tray.log"


def resolve_reunions_dir() -> Path:
    env_dir = os.environ.get("LOCAL_MEETINGS_OUT")
    if env_dir:
        return Path(env_dir)
    if (REPO_ROOT / "doc").is_dir():
        return REPO_ROOT / "doc" / "99-Sources" / "reunions"
    return APP_DIR / "reunions"


REUNIONS_DIR = resolve_reunions_dir()

# Constantes Win32 RegisterHotKey (Ctrl + Alt + R)
WM_HOTKEY = 0x0312
MOD_ALT = 0x0001
MOD_CONTROL = 0x0002
MOD_NOREPEAT = 0x4000
VK_R = 0x52
HOTKEY_ID = 1

CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def log_line(msg: str) -> None:
    APP_DIR.mkdir(parents=True, exist_ok=True)
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with LOG_PATH.open("a", encoding="utf-8") as f:
        f.write(f"[{ts}] {msg}\n")


def make_icon_image(color: str):
    from PIL import Image, ImageDraw

    size = 64
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    palette = {
        "green": ((34, 160, 82, 255), (255, 255, 255, 255)),
        "red": ((214, 48, 49, 255), (255, 255, 255, 255)),
        "orange": ((230, 126, 34, 255), (255, 255, 255, 255)),
    }
    fill, inner = palette.get(color, palette["green"])
    draw.ellipse((4, 4, size - 4, size - 4), fill=fill)
    if color == "red":
        # Carre blanc (Stop)
        draw.rectangle((22, 22, 42, 42), fill=inner)
    elif color == "orange":
        # Trois points (Transcription)
        for cx in (20, 32, 44):
            draw.ellipse((cx - 4, 28, cx + 4, 36), fill=inner)
    else:
        # Micro stylise (Pret)
        draw.rounded_rectangle((25, 16, 39, 36), radius=7, fill=inner)
        draw.rectangle((30, 36, 34, 46), fill=inner)
        draw.rectangle((23, 44, 41, 48), fill=inner)
    return img


def find_python_cli() -> str:
    """Retourne python.exe meme si le tray a ete lance avec pythonw.exe."""
    exe = Path(sys.executable)
    if exe.name.lower() == "pythonw.exe":
        cand = exe.with_name("python.exe")
        if cand.exists():
            return str(cand)
    return str(exe)


class MeetingTrayController:
    def __init__(self, model: str = "medium", purge_days: int = 7):
        self.model = model
        self.purge_days = purge_days
        self.python_cli = find_python_cli()
        self.lock = threading.Lock()
        self.rec_proc: subprocess.Popen | None = None
        self.stop_file: Path | None = None
        self.rec_started_at: float | None = None
        self.before_sessions: set[str] = set()
        self.transcribing = False
        self.stt_queue: queue.Queue[Path | None] = queue.Queue()
        self.shutdown_event = threading.Event()
        self.icon = None
        self.icons = {
            "green": make_icon_image("green"),
            "red": make_icon_image("red"),
            "orange": make_icon_image("orange"),
        }

        self.worker_thread = threading.Thread(target=self._stt_worker, name="stt-worker", daemon=True)
        self.worker_thread.start()

    def _refresh_icon(self) -> None:
        if self.icon is None:
            return
        if self.rec_proc is not None and self.rec_proc.poll() is None:
            self.icon.icon = self.icons["red"]
            self.icon.title = f"Reunions Locales - ENREGISTREMENT ({self.model}) [Ctrl+Alt+R]"
        elif self.transcribing or not self.stt_queue.empty():
            self.icon.icon = self.icons["orange"]
            self.icon.title = f"Reunions Locales - Transcription locale ({self.model})..."
        else:
            self.icon.icon = self.icons["green"]
            self.icon.title = f"Reunions Locales - Pret ({self.model}) [Ctrl+Alt+R]"
        try:
            self.icon.update_menu()
        except Exception:
            pass

    def _notify(self, title: str, message: str) -> None:
        log_line(f"NOTIFY | {title} : {message}")
        if self.icon is not None:
            try:
                self.icon.notify(message, title)
            except Exception:
                pass

    def is_recording(self) -> bool:
        return self.rec_proc is not None and self.rec_proc.poll() is None

    def toggle_recording(self, *_args) -> None:
        with self.lock:
            if self.is_recording():
                self._stop_recording_locked()
            else:
                self._start_recording_locked()

    def _start_recording_locked(self) -> None:
        CAPTURES_DIR.mkdir(parents=True, exist_ok=True)
        self.before_sessions = {p.name for p in CAPTURES_DIR.iterdir() if p.is_dir()}
        self.stop_file = APP_DIR / f"stop_{os.getpid()}_{int(time.time())}.flag"
        if self.stop_file.exists():
            self.stop_file.unlink()

        title = f"Reunion-{datetime.now().strftime('%Hh%M')}"
        cmd = [
            self.python_cli,
            str(REC_SCRIPT),
            "--title", title,
            "--out-root", str(CAPTURES_DIR),
            "--stop-file", str(self.stop_file),
        ]
        log_line("START REC : " + " ".join(cmd))
        self.rec_proc = subprocess.Popen(
            cmd,
            cwd=str(SCRIPT_DIR),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=CREATE_NO_WINDOW,
        )
        self.rec_started_at = time.monotonic()
        self._refresh_icon()
        self._notify("Capture demarree", f"Enregistrement local WASAPI actif ({title}). Ctrl+Alt+R pour arreter.")

    def _stop_recording_locked(self) -> None:
        proc = self.rec_proc
        stop_file = self.stop_file
        before = set(self.before_sessions)
        self.rec_proc = None
        self.stop_file = None
        self.rec_started_at = None

        if proc is None:
            return

        log_line("STOP REC demande")
        threading.Thread(
            target=self._finalize_recording,
            args=(proc, stop_file, before),
            daemon=True,
        ).start()

    def _finalize_recording(self, proc: subprocess.Popen, stop_file: Path | None, before: set[str]) -> None:
        try:
            if stop_file is not None:
                stop_file.write_text("stop\n", encoding="utf-8")
            out, _ = proc.communicate(timeout=15)
            if out:
                for line in out.strip().splitlines():
                    log_line(f"REC | {line}")
        except subprocess.TimeoutExpired:
            proc.terminate()
            log_line("REC | Arret force apres timeout")
        finally:
            if stop_file is not None and stop_file.exists():
                try:
                    stop_file.unlink()
                except OSError:
                    pass

        # Retrouver le dossier de capture cree
        new_dirs = sorted(
            [p for p in CAPTURES_DIR.iterdir() if p.is_dir() and p.name not in before],
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        if new_dirs:
            session_dir = new_dirs[0]
            log_line(f"ENQUEUE STT : {session_dir.name} (model={self.model})")
            self.stt_queue.put(session_dir)
            self._notify("Capture terminee", f"Transcription locale ({self.model}) lancee en arriere-plan.")
        else:
            log_line("WARN | Aucun dossier de capture detecte apres arret.")
            self._notify("Capture arretee", "Aucun dossier audio trouve (voir tray.log).")
        self._refresh_icon()

    def _stt_worker(self) -> None:
        while not self.shutdown_event.is_set():
            try:
                session_dir = self.stt_queue.get(timeout=0.5)
            except queue.Empty:
                continue
            if session_dir is None:
                break

            self.transcribing = True
            self._refresh_icon()
            try:
                cmd = [
                    self.python_cli,
                    str(STT_SCRIPT),
                    str(session_dir),
                    "--model", self.model,
                ]
                if self.purge_days > 0:
                    cmd.extend(["--purge-audio-days", str(self.purge_days)])

                log_line("START STT : " + " ".join(cmd))
                proc = subprocess.run(
                    cmd,
                    cwd=str(SCRIPT_DIR),
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    creationflags=CREATE_NO_WINDOW,
                )
                for stream_txt in (proc.stdout, proc.stderr):
                    if stream_txt:
                        for line in stream_txt.strip().splitlines():
                            log_line(f"STT | {line}")

                if proc.returncode == 0:
                    self._notify(
                        "Transcription prete",
                        f"{session_dir.name}.md ajoute dans {REUNIONS_DIR.name}/.",
                    )
                else:
                    self._notify(
                        "Erreur transcription",
                        f"Code retour {proc.returncode} sur {session_dir.name} (voir tray.log).",
                    )
            except Exception as exc:
                log_line(f"STT ERROR | {exc}")
                self._notify("Erreur transcription", str(exc))
            finally:
                self.transcribing = False
                self.stt_queue.task_done()
                self._refresh_icon()

    def set_model(self, model_name: str):
        def _handler(_icon, _item):
            self.model = model_name
            log_line(f"Modele actif change -> {model_name}")
            self._refresh_icon()
        return _handler

    def open_reunions_dir(self, *_args) -> None:
        REUNIONS_DIR.mkdir(parents=True, exist_ok=True)
        os.startfile(str(REUNIONS_DIR))

    def open_log_file(self, *_args) -> None:
        log_line("Ouverture tray.log demandee")
        os.startfile(str(LOG_PATH))

    def quit_app(self, icon, _item) -> None:
        log_line("Fermeture tray demandee")
        with self.lock:
            if self.is_recording():
                self._stop_recording_locked()
        self.shutdown_event.set()
        self.stt_queue.put(None)
        icon.stop()

    def _hotkey_loop(self) -> None:
        user32 = ctypes.windll.user32
        if not user32.RegisterHotKey(None, HOTKEY_ID, MOD_CONTROL | MOD_ALT | MOD_NOREPEAT, VK_R):
            log_line("WARN | Impossible d'enregistrer le raccourci Ctrl+Alt+R (deja utilise).")
            return
        log_line("Raccourci global Ctrl+Alt+R actif.")
        msg = wintypes.MSG()
        try:
            while not self.shutdown_event.is_set():
                # PeekMessage non bloquant pour pouvoir quitter proprement
                if user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 1):
                    if msg.message == WM_HOTKEY and msg.wParam == HOTKEY_ID:
                        self.toggle_recording()
                else:
                    time.sleep(0.1)
        finally:
            user32.UnregisterHotKey(None, HOTKEY_ID)

    def run(self) -> int:
        import pystray

        hotkey_thread = threading.Thread(target=self._hotkey_loop, name="hotkey-loop", daemon=True)
        hotkey_thread.start()

        menu = pystray.Menu(
            pystray.MenuItem(
                lambda _item: "Arrêter l'enregistrement (Ctrl+Alt+R)" if self.is_recording() else "Démarrer l'enregistrement (Ctrl+Alt+R)",
                self.toggle_recording,
                default=True,
            ),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem(
                "Modèle : medium (défaut, haute précision)",
                self.set_model("medium"),
                checked=lambda _item: self.model == "medium",
                radio=True,
            ),
            pystray.MenuItem(
                "Modèle : small (rapide 3x)",
                self.set_model("small"),
                checked=lambda _item: self.model == "small",
                radio=True,
            ),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("Ouvrir le dossier des transcriptions", self.open_reunions_dir),
            pystray.MenuItem("Ouvrir le journal (tray.log)", self.open_log_file),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("Quitter", self.quit_app),
        )

        self.icon = pystray.Icon(
            "local-meetings",
            self.icons["green"],
            f"Reunions Locales - Pret ({self.model}) [Ctrl+Alt+R]",
            menu,
        )
        log_line(f"Tray demarre (model={self.model}, purge_days={self.purge_days})")
        self.icon.run()
        return 0


def parser_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Bouton tray Windows pour la capture et transcription locale des reunions.")
    p.add_argument("-m", "--model", default="medium", choices=["medium", "small"], help="Modele Whisper par defaut.")
    p.add_argument("--purge-days", type=int, default=7, help="Purge auto des captures audio transcrites de plus de N jours (0 = desactive).")
    return p.parse_args()


def main() -> int:
    args = parser_args()
    try:
        import pystray  # noqa: F401
        from PIL import Image  # noqa: F401
    except ImportError:
        print(
            "Dependances manquantes ('pystray' / 'Pillow').\n"
            "Executer : powershell -NoProfile -ExecutionPolicy Bypass -File Tools\\installer_prerequis_reunion.ps1 -InstallPackages -IncludeTray",
            file=sys.stderr,
        )
        return 1

    ctrl = MeetingTrayController(model=args.model, purge_days=args.purge_days)
    return ctrl.run()


if __name__ == "__main__":
    raise SystemExit(main())
