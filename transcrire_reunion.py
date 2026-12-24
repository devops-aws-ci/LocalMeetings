"""Transcription locale bi-piste (faster-whisper) + glossaire + benchmark + index Markdown.

Responsabilite unique :
  - transcrire en 100% local (hors-ligne strict) un dossier de capture (`distant.wav` + `micro.wav` + `meta.json`)
    ou un fichier audio/video unique avec `faster-whisper` (CPU int8, Silero VAD) ;
  - appliquer les corrections phonetiques d'un glossaire JSON local (`glossaire.json` ou `glossaire_zephyr.json`) ;
  - produire une fiche Markdown chronologique (`[HH:MM:SS] **Moi**` / `**Interlocuteurs**`)
    et tenir a jour `index.json` + `README.md` ;
  - proposer un mode `--benchmark small,medium` pour comparer precision et vitesse.
"""
import argparse
from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import re
import shutil
import sys
import time
import unicodedata
import wave

import numpy as np

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parent


def resolve_default_glossaire() -> Path:
    for name in ("glossaire_zephyr.json", "glossaire.json"):
        cand = SCRIPT_DIR / name
        if cand.exists():
            return cand
    return SCRIPT_DIR / "glossaire.json"


def resolve_default_reunions_dir() -> Path:
    env_dir = os.environ.get("LOCAL_MEETINGS_OUT")
    if env_dir:
        return Path(env_dir)
    doc_dir = REPO_ROOT / "doc"
    if doc_dir.is_dir():
        return doc_dir / "99-Sources" / "reunions"
    local_app = os.environ.get("LOCALAPPDATA")
    if local_app:
        return Path(local_app) / "LocalMeetings" / "reunions"
    return Path.home() / "LocalMeetings" / "reunions"


GLOSSAIRE_PATH = resolve_default_glossaire()
REUNIONS_DIR = resolve_default_reunions_dir()
INDEX_PATH = REUNIONS_DIR / "index.json"
README_PATH = REUNIONS_DIR / "README.md"
DEFAULT_MODEL_DIR = Path(os.environ.get("WHISPER_MODEL_DIR", str(Path.home() / "whisper-stt" / "models")))

INDEX_START = "<!-- INDEX-START -->"
INDEX_END = "<!-- INDEX-END -->"
SILENCE_PEAK_THRESHOLD = 1e-4


def formater_horodatage(secondes: float) -> str:
    if secondes < 0:
        secondes = 0.0
    total_s = int(round(secondes))
    s = total_s % 60
    total_m = total_s // 60
    m = total_m % 60
    h = total_m // 60
    return f"{h:02d}:{m:02d}:{s:02d}"


def slugify(text: str, max_len: int = 64) -> str:
    norm = unicodedata.normalize("NFKD", text)
    ascii_only = "".join(c for c in norm if not unicodedata.combining(c))
    slug = re.sub(r"[^a-z0-9]+", "-", ascii_only.lower()).strip("-")
    if len(slug) > max_len:
        slug = slug[:max_len].rsplit("-", 1)[0] or slug[:max_len]
    return slug or "reunion"


def charger_glossaire(path: Path) -> tuple[str, list[tuple[re.Pattern, str]]]:
    if not path.exists():
        return "", []
    data = json.loads(path.read_text(encoding="utf-8"))
    prompt = str(data.get("initial_prompt", "")).strip()
    regles: list[tuple[re.Pattern, str]] = []
    for item in data.get("remplacements", []):
        pat = item.get("pattern")
        rep = item.get("replacement", "")
        if pat:
            regles.append((re.compile(pat, re.IGNORECASE), rep))
    return prompt, regles


def appliquer_glossaire(texte: str, regles: list[tuple[re.Pattern, str]]) -> tuple[str, int]:
    total = 0
    resultat = texte
    for pat, rep in regles:
        resultat, nb = pat.subn(rep, resultat)
        total += nb
    return resultat, total


def charger_audio_16k(chemin: Path) -> np.ndarray:
    """Charge un WAV 16 kHz mono directement, sinon decode via PyAV."""
    if not chemin.exists() or chemin.stat().st_size == 0:
        return np.zeros(0, dtype=np.float32)

    if chemin.suffix.lower() == ".wav":
        try:
            with wave.open(str(chemin), "rb") as wf:
                if wf.getnchannels() == 1 and wf.getsampwidth() == 2 and wf.getframerate() == 16000:
                    raw = wf.readframes(wf.getnframes())
                    if not raw:
                        return np.zeros(0, dtype=np.float32)
                    return np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
        except (wave.Error, EOFError):
            return np.zeros(0, dtype=np.float32)

    import av

    resampler = av.audio.resampler.AudioResampler(format="fltp", layout="mono", rate=16000)
    blocs = []
    with av.open(str(chemin), mode="r") as container:
        flux = next((s for s in container.streams if s.type == "audio"), None)
        if flux is None:
            raise RuntimeError(f"Aucune piste audio trouvee dans : {chemin}")
        for frame in container.decode(flux):
            for resampled in resampler.resample(frame):
                arr = resampled.to_ndarray()
                if arr.ndim > 1:
                    arr = arr[0]
                blocs.append(arr.astype(np.float32, copy=False))
        for resampled in resampler.resample(None):
            arr = resampled.to_ndarray()
            if arr.ndim > 1:
                arr = arr[0]
            blocs.append(arr.astype(np.float32, copy=False))
    if not blocs:
        return np.zeros(0, dtype=np.float32)
    return np.concatenate(blocs)


def resoudre_pistes(entree: Path) -> tuple[dict, list[tuple[str, Path]]]:
    """Retourne (meta, [(label_locuteur, chemin_audio), ...])."""
    if entree.is_dir():
        meta_path = entree / "meta.json"
        meta = json.loads(meta_path.read_text(encoding="utf-8")) if meta_path.exists() else {}
        pistes: list[tuple[str, Path]] = []
        distant = entree / "distant.wav"
        micro = entree / "micro.wav"
        if distant.exists():
            pistes.append(("Interlocuteurs", distant))
        if micro.exists():
            pistes.append(("Moi", micro))
        if not pistes:
            raise FileNotFoundError(f"Aucun fichier distant.wav ou micro.wav trouve dans : {entree}")
        meta.setdefault("session_id", entree.name)
        meta.setdefault("title", entree.name)
        return meta, pistes

    if entree.is_file():
        mtime = datetime.fromtimestamp(entree.stat().st_mtime)
        meta = {
            "session_id": f"{mtime.strftime('%Y-%m-%d_%H%M%S')}_{slugify(entree.stem)}",
            "title": entree.stem,
            "started_at": mtime.isoformat(timespec="seconds"),
        }
        return meta, [("Audio", entree)]

    raise FileNotFoundError(f"Chemin introuvable : {entree}")


def transcrire_pistes(
    modele,
    pistes: list[tuple[str, Path]],
    langue: str | None,
    beam_size: int,
    utiliser_vad: bool,
    prompt: str,
    regles: list[tuple[re.Pattern, str]],
) -> tuple[list[dict], dict]:
    t0 = time.time()
    tous_segments: list[dict] = []
    duree_max = 0.0
    corrections_totales = 0
    stats_pistes = {}

    for speaker, chemin in pistes:
        audio = charger_audio_16k(chemin)
        duree_piste = len(audio) / 16000.0
        duree_max = max(duree_max, duree_piste)
        pic = float(np.max(np.abs(audio))) if audio.size > 0 else 0.0

        if audio.size == 0 or pic < SILENCE_PEAK_THRESHOLD:
            print(f"  [{speaker}] Piste silencieuse ({duree_piste:.1f}s, pic={pic:.5f}), ignoree.", flush=True)
            stats_pistes[speaker] = {"duration_sec": round(duree_piste, 1), "segments": 0, "silent": True}
            continue

        print(f"  [{speaker}] Transcription de {chemin.name} ({formater_horodatage(duree_piste)})...", flush=True)
        generateur, _info = modele.transcribe(
            audio,
            language=langue,
            beam_size=beam_size,
            vad_filter=utiliser_vad,
            vad_parameters={"min_silence_duration_ms": 500} if utiliser_vad else None,
            initial_prompt=prompt or None,
            condition_on_previous_text=True,
        )

        nb_seg = 0
        for seg in generateur:
            texte = seg.text.strip()
            if not texte:
                continue
            texte_corrige, nb_corr = appliquer_glossaire(texte, regles)
            corrections_totales += nb_corr
            tous_segments.append({
                "start": float(seg.start),
                "end": float(seg.end),
                "speaker": speaker,
                "text": texte_corrige,
            })
            nb_seg += 1

        stats_pistes[speaker] = {"duration_sec": round(duree_piste, 1), "segments": nb_seg, "silent": False}

    tous_segments.sort(key=lambda s: (s["start"], s["end"]))
    elapsed = time.time() - t0
    ratio = (duree_max / elapsed) if elapsed > 0 and duree_max > 0 else 0.0

    resume = {
        "duration_sec": round(duree_max, 1),
        "elapsed_sec": round(elapsed, 1),
        "realtime_factor": round(ratio, 2),
        "segments_count": len(tous_segments),
        "glossary_corrections": corrections_totales,
        "tracks": stats_pistes,
    }
    return tous_segments, resume


def regrouper_tours_de_parole(segments: list[dict]) -> list[dict]:
    tours: list[dict] = []
    for seg in segments:
        if (
            tours
            and tours[-1]["speaker"] == seg["speaker"]
            and (seg["start"] - tours[-1]["end"]) <= 2.5
            and (seg["end"] - tours[-1]["start"]) <= 45.0
        ):
            tours[-1]["end"] = seg["end"]
            tours[-1]["text"] += " " + seg["text"]
        else:
            tours.append({
                "start": seg["start"],
                "end": seg["end"],
                "speaker": seg["speaker"],
                "text": seg["text"],
            })
    return tours


def generer_markdown(meta: dict, segments: list[dict], stats: dict, nom_modele: str, compute_type: str) -> str:
    titre = meta.get("title") or meta.get("session_id") or "Reunion locale"
    started = meta.get("started_at") or datetime.now().isoformat(timespec="seconds")
    tours = regrouper_tours_de_parole(segments)

    lignes = [
        f"# {titre}",
        "",
        "## Métadonnées",
        "",
        f"- **Session locale** : `{meta.get('session_id', '-')}`",
        f"- **Date de capture** : `{started}`",
        f"- **Durée audio** : `{formater_horodatage(stats['duration_sec'])}`",
        f"- **Modèle local** : `faster-whisper` (`{nom_modele}`, `{compute_type}`, 100 % offline)",
        f"- **Temps de transcription** : `{stats['elapsed_sec']:.1f}s` (`{stats['realtime_factor']:.2f}x` temps réel)",
        f"- **Corrections glossaire** : `{stats['glossary_corrections']}`",
        f"- **Généré le** : `{datetime.now().strftime('%d/%m/%Y %H:%M')}`",
        "",
        "## Transcription intégrale",
        "",
    ]

    if not tours:
        lignes.append("_Aucun segment vocal détecté._")
        lignes.append("")
    else:
        for tour in tours:
            ts = formater_horodatage(tour["start"])
            lignes.append(f"**[{ts}] {tour['speaker']}** : {tour['text']}")
            lignes.append("")

    return "\n".join(lignes)


def charger_index() -> dict:
    if INDEX_PATH.exists():
        return json.loads(INDEX_PATH.read_text(encoding="utf-8"))
    return {"updated_at": None, "sessions": {}}


def sauver_index_et_readme(index: dict) -> None:
    REUNIONS_DIR.mkdir(parents=True, exist_ok=True)
    index["updated_at"] = datetime.now().isoformat(timespec="seconds")
    INDEX_PATH.write_text(json.dumps(index, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    entrees = sorted(
        index.get("sessions", {}).values(),
        key=lambda e: e.get("started_at", ""),
        reverse=True,
    )
    lignes_tab = [
        "| Date | Réunion | Durée | Modèle | Exploité `doc/` |",
        "|---|---|---|---|---|",
    ]
    for e in entrees:
        if e.get("excluded"):
            continue
        date_txt = (e.get("started_at") or "")[:16].replace("T", " ")
        md_file = e.get("md_file", "")
        titre = e.get("title", md_file).replace("|", "/")
        duree = formater_horodatage(float(e.get("duration_sec", 0.0)))
        modele = e.get("model", "-")
        etat = "Oui" if e.get("doc_integrated") else "En attente"
        lien = f"[{titre}](./{md_file})" if md_file else titre
        lignes_tab.append(f"| {date_txt} | {lien} | `{duree}` | `{modele}` | {etat} |")

    bloc = INDEX_START + "\n" + "\n".join(lignes_tab) + "\n" + INDEX_END
    if README_PATH.exists():
        contenu = README_PATH.read_text(encoding="utf-8")
        if INDEX_START in contenu and INDEX_END in contenu:
            debut = contenu.index(INDEX_START)
            fin = contenu.index(INDEX_END) + len(INDEX_END)
            nouveau = contenu[:debut] + bloc + contenu[fin:]
        else:
            nouveau = contenu.rstrip() + "\n\n" + bloc + "\n"
    else:
        nouveau = (
            "# Réunions transcrites localement (100 % offline)\n\n"
            "Archive locale des réunions capturées en WASAPI bi-piste (`Tools/enregistrer_reunion.py`) "
            "et transcrites sur le poste via `faster-whisper` (`Tools/transcrire_reunion.py`), "
            "sans aucun envoi audio ni texte vers un service cloud.\n\n"
            + bloc + "\n"
        )
    README_PATH.write_text(nouveau, encoding="utf-8")


def gerer_commandes_index(args: argparse.Namespace) -> int | None:
    if args.list_pending:
        index = charger_index()
        pending = [
            e for e in sorted(index.get("sessions", {}).values(), key=lambda x: x.get("started_at", ""))
            if not e.get("doc_integrated") and not e.get("excluded")
        ]
        print(f"EnAttenteDoc={len(pending)}")
        for e in pending:
            print(f"[PENDING-DOC] {e.get('md_file')} ({e.get('started_at', '')[:16]})")
        return 0

    if args.mark_integrated:
        index = charger_index()
        cibles = [t.strip() for t in (args.targets or "").split(",") if t.strip()]
        now_iso = datetime.now().isoformat(timespec="seconds")
        maj = 0
        for cle in args.mark_integrated:
            for sid, e in index.get("sessions", {}).items():
                if cle in (sid, e.get("md_file")):
                    e["doc_integrated"] = True
                    e["doc_integrated_at"] = now_iso
                    if cibles:
                        e["doc_targets"] = cibles
                    maj += 1
        sauver_index_et_readme(index)
        print(f"Sessions marquees integrees : {maj}")
        return 0

    if args.exclude:
        index = charger_index()
        maj = 0
        for cle in args.exclude:
            for sid, e in index.get("sessions", {}).items():
                if cle in (sid, e.get("md_file")):
                    e["excluded"] = True
                    md_path = REUNIONS_DIR / e.get("md_file", "")
                    if md_path.exists():
                        md_path.unlink()
                    maj += 1
        sauver_index_et_readme(index)
        print(f"Sessions exclues : {maj}")
        return 0

    return None


def purger_anciens_audios(captures_root: Path, jours: int) -> None:
    if jours <= 0 or not captures_root.exists():
        return
    limite = datetime.now() - timedelta(days=jours)
    index = charger_index()
    transcrits = set(index.get("sessions", {}).keys())
    supprimes = 0
    for d in captures_root.iterdir():
        if not d.is_dir():
            continue
        if d.name not in transcrits:
            continue
        mtime = datetime.fromtimestamp(d.stat().st_mtime)
        if mtime < limite:
            shutil.rmtree(d, ignore_errors=True)
            supprimes += 1
    print(f"Purge audio (> {jours}j et deja transcrits) : {supprimes} dossier(s) supprime(s).")


def parser_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="Transcrit localement une capture de reunion bi-piste (faster-whisper)."
    )
    p.add_argument("entree", nargs="?", type=Path, help="Dossier de capture ou fichier audio/video.")
    p.add_argument("-m", "--model", default="medium", help="Modele Whisper (defaut : medium).")
    p.add_argument(
        "--benchmark", default=None,
        help="Liste de modeles separes par virgule a comparer (ex. small,medium,large-v3-turbo).",
    )
    p.add_argument("-l", "--language", default="fr", help="Code langue ISO (defaut : fr ; 'auto' pour auto).")
    p.add_argument("--device", default="cpu", choices=["cpu", "cuda", "auto"], help="Peripherique (defaut : cpu).")
    p.add_argument("--compute-type", default="int8", help="Type de calcul CTranslate2 (defaut : int8).")
    p.add_argument("--threads", type=int, default=max(1, os.cpu_count() or 4), help="Threads CPU.")
    p.add_argument("--beam-size", type=int, default=5, help="Taille du beam search (defaut : 5).")
    p.add_argument("--no-vad", action="store_true", help="Desactive le filtre VAD Silero.")
    p.add_argument("--glossaire", type=Path, default=GLOSSAIRE_PATH, help="Fichier JSON du glossaire local.")
    p.add_argument("--model-dir", type=Path, default=DEFAULT_MODEL_DIR, help="Cache local des modeles.")
    p.add_argument("--out-dir", type=Path, default=REUNIONS_DIR, help="Dossier cible des fiches Markdown.")
    p.add_argument("--no-index", action="store_true", help="Ne met pas a jour doc/99-Sources/reunions/index.json.")
    p.add_argument("--list-pending", action="store_true", help="Liste les reunions locales en attente d'integration doc/.")
    p.add_argument("--mark-integrated", nargs="+", default=None, help="Marque une ou plusieurs sessions integrees.")
    p.add_argument("--targets", default="", help="Fiches doc/ mises a jour (avec --mark-integrated).")
    p.add_argument("--exclude", nargs="+", default=None, help="Exclut une ou plusieurs sessions hors perimetre.")
    p.add_argument("--purge-audio-days", type=int, default=0, help="Supprime les captures audio transcrites de plus de N jours.")
    p.add_argument("--captures-root", type=Path, default=None, help="Dossier racine des captures pour --purge-audio-days.")
    return p.parse_args()


def lister_modeles_locaux(model_dir: Path) -> list[str]:
    if not model_dir.exists():
        return []
    noms: list[str] = []
    for d in sorted(model_dir.iterdir()):
        if d.is_dir() and d.name.startswith("models--"):
            part = d.name.split("--")[-1]
            part = re.sub(r"^faster-whisper-", "", part)
            noms.append(part)
    return noms


def charger_modele_offline(WhisperModel, nom: str, device: str, compute_type: str, threads: int, model_dir: Path):
    """Charge un modele Whisper strictement depuis le cache local (zero requete reseau)."""
    try:
        return WhisperModel(
            nom,
            device=device,
            compute_type=compute_type,
            cpu_threads=threads,
            download_root=str(model_dir),
            local_files_only=True,
        )
    except Exception as exc:
        dispo = lister_modeles_locaux(model_dir)
        dispo_txt = ", ".join(dispo) if dispo else "aucun"
        raise RuntimeError(
            f"Modele '{nom}' introuvable en cache local ({model_dir}). "
            f"Modeles disponibles hors-ligne : {dispo_txt}. "
            f"Pour approvisionner un nouveau modele, utiliser installer_prerequis_reunion.ps1 -Models {nom}."
        ) from exc


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")

    args = parser_args()

    rc_index = gerer_commandes_index(args)
    if rc_index is not None:
        return rc_index

    if args.purge_audio_days > 0:
        racine = args.captures_root or (Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "LocalMeetings" / "captures")
        purger_anciens_audios(racine, args.purge_audio_days)
        if not args.entree:
            return 0

    if not args.entree:
        print("Specifiez un dossier de capture / fichier audio, ou une option (--list-pending, etc.).", file=sys.stderr)
        return 2

    try:
        meta, pistes = resoudre_pistes(args.entree)
    except FileNotFoundError as exc:
        print(str(exc), file=sys.stderr)
        return 1

    # Verrouillage strictement hors-ligne : zero requete reseau vers HuggingFace
    os.environ["HF_HUB_OFFLINE"] = "1"
    os.environ["TRANSFORMERS_OFFLINE"] = "1"
    os.environ["HF_HUB_DISABLE_TELEMETRY"] = "1"
    os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")
    try:
        from faster_whisper import WhisperModel
    except ImportError:
        print(
            "Le module 'faster_whisper' n'est pas installe dans cet interpreteur Python.\n"
            "Utiliser : ~\\whisper-stt\\venv\\Scripts\\python.exe",
            file=sys.stderr,
        )
        return 1

    prompt, regles = charger_glossaire(args.glossaire)
    langue = None if args.language.lower() == "auto" else args.language
    args.model_dir.mkdir(parents=True, exist_ok=True)

    # Mode benchmark multi-modeles (n'ecrit pas dans doc/, sort dans <capture>/benchmark/)
    if args.benchmark:
        modeles = [m.strip() for m in args.benchmark.split(",") if m.strip()]
        bench_dir = (args.entree if args.entree.is_dir() else args.entree.parent) / "benchmark"
        bench_dir.mkdir(parents=True, exist_ok=True)
        resultats = []

        for nom in modeles:
            print(f"\n=== Benchmark modele : {nom} ({args.device}/{args.compute_type}, {args.threads} threads) ===", flush=True)
            try:
                t_load = time.time()
                modele = charger_modele_offline(
                    WhisperModel,
                    nom=nom,
                    device=args.device,
                    compute_type=args.compute_type,
                    threads=args.threads,
                    model_dir=args.model_dir,
                )
                load_sec = round(time.time() - t_load, 1)

                segments, stats = transcrire_pistes(
                    modele=modele,
                    pistes=pistes,
                    langue=langue,
                    beam_size=args.beam_size,
                    utiliser_vad=not args.no_vad,
                    prompt=prompt,
                    regles=regles,
                )
                md = generer_markdown(meta, segments, stats, nom, args.compute_type)
                cible = bench_dir / f"transcript_{slugify(nom)}.md"
                cible.write_text(md, encoding="utf-8")

                resultats.append({
                    "model": nom,
                    "load_sec": load_sec,
                    "elapsed_sec": stats["elapsed_sec"],
                    "duration_sec": stats["duration_sec"],
                    "realtime_factor": stats["realtime_factor"],
                    "segments": stats["segments_count"],
                    "corrections": stats["glossary_corrections"],
                    "output": str(cible),
                })
            except Exception as exc:
                print(f"  [ERREUR] Modele '{nom}' ignore : {exc}", file=sys.stderr, flush=True)

        print("\n=== Synthese Benchmark ===")
        print(f"{'Modele':<16} {'Chargement':>10} {'Transcr.':>10} {'Vitesse':>10} {'Segments':>9} {'Corr.':>6}")
        print("-" * 67)
        for r in resultats:
            print(
                f"{r['model']:<16} {r['load_sec']:>9.1f}s {r['elapsed_sec']:>9.1f}s "
                f"{r['realtime_factor']:>8.2f}x {r['segments']:>9d} {r['corrections']:>6d}"
            )
        (bench_dir / "benchmark.json").write_text(
            json.dumps(resultats, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
        )
        print(f"\nFichiers de comparaison ecrits dans : {bench_dir}")
        return 0

    # Mode normal : transcription vers doc/99-Sources/reunions/
    print(f"Chargement hors-ligne du modele '{args.model}' ({args.device}/{args.compute_type}, {args.threads} threads)...", flush=True)
    try:
        modele = charger_modele_offline(
            WhisperModel,
            nom=args.model,
            device=args.device,
            compute_type=args.compute_type,
            threads=args.threads,
            model_dir=args.model_dir,
        )
    except RuntimeError as exc:
        print(str(exc), file=sys.stderr)
        return 1

    segments, stats = transcrire_pistes(
        modele=modele,
        pistes=pistes,
        langue=langue,
        beam_size=args.beam_size,
        utiliser_vad=not args.no_vad,
        prompt=prompt,
        regles=regles,
    )

    args.out_dir.mkdir(parents=True, exist_ok=True)
    sid = meta.get("session_id") or datetime.now().strftime("%Y-%m-%d_%H%M%S")
    md_name = f"{sid}.md"
    md_path = args.out_dir / md_name
    md_path.write_text(generer_markdown(meta, segments, stats, args.model, args.compute_type), encoding="utf-8")

    print(
        f"\nTranscription terminee en {stats['elapsed_sec']:.1f}s "
        f"({stats['realtime_factor']:.2f}x temps reel) -> {md_path}",
        flush=True,
    )

    if not args.no_index and args.out_dir.resolve() == REUNIONS_DIR.resolve():
        index = charger_index()
        index.setdefault("sessions", {})[sid] = {
            "session_id": sid,
            "title": meta.get("title", sid),
            "started_at": meta.get("started_at", datetime.now().isoformat(timespec="seconds")),
            "duration_sec": stats["duration_sec"],
            "model": args.model,
            "md_file": md_name,
            "doc_integrated": False,
            "excluded": False,
        }
        sauver_index_et_readme(index)
        print(f"Index mis a jour : {INDEX_PATH}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
