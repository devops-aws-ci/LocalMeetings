# LocalMeetings — Capture & Transcription de réunions 100 % locale

Outil autonome Windows permettant d'enregistrer vos réunions en **2 pistes audio séparées** (son sortant du PC via **Windows WASAPI Loopback** + votre microphone) et de les transcrire **100 % localement hors-ligne** (`faster-whisper`), sans jamais envoyer d'audio ni de texte vers un service cloud.

## Prérequis

- **Windows 10 ou Windows 11** (64 bits).
- **Python 3.10, 3.11 ou 3.12** dans le `PATH` (`python --version`).
- Aucun droit Administrateur requis, aucun pilote audio virtuel à installer.

## Installation automatique sur un nouveau PC

```powershell
git clone https://github.com/devops-aws-ci/LocalMeetings.git
cd LocalMeetings
powershell -NoProfile -ExecutionPolicy Bypass -File .\Install-Auto.ps1
```

Ce que fait `Install-Auto.ps1` automatiquement :
1. Vérifie la version de Python.
2. Copie l'application dans `%LOCALAPPDATA%\LocalMeetings\app\`.
3. Crée le venv `%USERPROFILE%\whisper-stt\venv` et installe les librairies Python (`faster-whisper`, `PyAudioWPatch`, `numpy`, `av`, `pystray`, `Pillow`).
4. Télécharge les modèles Whisper `small` et `medium` depuis la **GitHub Release `v1.0`** de ce dépôt vers `%USERPROFILE%\whisper-stt\models\` (**zéro requête vers `huggingface.co`**).
5. Crée les raccourcis **Bureau** (`Reunions Locales`) et **Démarrage Windows** (`shell:startup`).
6. Vérifie les périphériques audio WASAPI et démarre l'icône dans la barre des tâches.

### Options d'installation utiles

```powershell
# Installer uniquement le modèle rapide small (~440 Mo)
powershell -NoProfile -ExecutionPolicy Bypass -File .\Install-Auto.ps1 -Models small

# Ne pas ajouter au démarrage automatique Windows
powershell -NoProfile -ExecutionPolicy Bypass -File .\Install-Auto.ps1 -NoStartup
```

## Utilisation quotidienne

Une icône apparaît dans la zone de notification Windows (en bas à droite) :

| Couleur | État | Action |
|---|---|---|
| **Vert** | Prêt | Appuyez sur **`Ctrl+Alt+R`** (ou clic droit → *Démarrer l'enregistrement*) |
| **Rouge** | Enregistrement en cours | Appuyez sur **`Ctrl+Alt+R`** à la fin de la réunion pour arrêter |
| **Orange** | Transcription locale en cours | Patientez (vous pouvez déjà démarrer une autre réunion, elle sera mise en file) |

- **Transcriptions générées** : `%LOCALAPPDATA%\LocalMeetings\reunions\` (clic droit → *Ouvrir le dossier des transcriptions*).
- **Captures audio temporaires** : `%LOCALAPPDATA%\LocalMeetings\captures\` (hors OneDrive ; purgées automatiquement après 7 jours une fois transcrites).
- **Modèles disponibles** : clic droit sur l'icône → **`medium`** (défaut, haute précision, ~1,2× temps réel sur CPU récent) ou **`small`** (rapide ~3× temps réel).
- **Vocabulaire métier personnalisé** : éditer `%LOCALAPPDATA%\LocalMeetings\app\glossaire.json` (`initial_prompt` + `remplacements`).

## Utilisation en ligne de commande (optionnel)

```powershell
# Lister les périphériques WASAPI Loopback et Micro détectés
~\whisper-stt\venv\Scripts\python.exe "$env:LOCALAPPDATA\LocalMeetings\app\enregistrer_reunion.py" --list-devices

# Capturer manuellement (Ctrl+C pour arrêter)
~\whisper-stt\venv\Scripts\python.exe "$env:LOCALAPPDATA\LocalMeetings\app\enregistrer_reunion.py" --title "Point-Equipe"

# Transcrire un fichier audio/vidéo existant 100 % hors-ligne
~\whisper-stt\venv\Scripts\python.exe "$env:LOCALAPPDATA\LocalMeetings\app\transcrire_reunion.py" "C:\chemin\audio.mp3" --model medium
```

## Dépannage et contrôle hors-ligne

- **Journal d'activité** : `%LOCALAPPDATA%\LocalMeetings\tray.log` (clic droit → *Ouvrir le journal*).
- **Contrôle de santé hors-ligne (zéro réseau)** :
  ```powershell
  powershell -NoProfile -ExecutionPolicy Bypass -File "$env:LOCALAPPDATA\LocalMeetings\app\installer_prerequis_reunion.ps1" -CheckOnly
  ```

## Désinstallation

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File "$env:LOCALAPPDATA\LocalMeetings\app\Uninstall-Auto.ps1"
```
*(Ajoutez `-PurgeData` pour supprimer également toutes les transcriptions et captures locales.)*

## CI/CD — Publication automatique des modèles (GitHub Actions)

Le workflow `.github/workflows/release.yml` télécharge les modèles Whisper directement depuis un runner GitHub Actions (sans aucun appel à `huggingface.co` depuis votre poste), les prépare au format Windows sans symlinks et les publie dans une GitHub Release (`whisper-small.zip`, `whisper-medium.zip`).

- **Déclenchement automatique** : pousser un tag `v*` (`git tag v1.0 && git push origin v1.0`).
- **Déclenchement manuel** : onglet **Actions** → **Release Whisper Models** → **Run workflow** (choix du tag et des modèles, ex. `small,medium`).