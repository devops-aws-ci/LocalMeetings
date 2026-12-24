<#
.SYNOPSIS
    Installe ou verifie les prerequis locaux (venv Python, libs, modeles Whisper) pour l'outillage de reunion.
.DESCRIPTION
    Script dedie exclusivement a l'approvisionnement des dependances externes (pip, modeles).
    Les scripts de traitement quotidien (enregistrer_reunion.py, transcrire_reunion.py, transcrire_video.py)
    fonctionnent strictement hors-ligne (HF_HUB_OFFLINE=1, local_files_only=True) et n'effectuent aucun appel reseau.
.EXAMPLE
    # Controle 100% local (aucun appel reseau)
    powershell -NoProfile -ExecutionPolicy Bypass -File Tools\installer_prerequis_reunion.ps1 -CheckOnly
.EXAMPLE
    # Installer les libs Python manquantes (dont le tray) sans toucher aux modeles
    powershell -NoProfile -ExecutionPolicy Bypass -File Tools\installer_prerequis_reunion.ps1 -InstallPackages -IncludeTray
.EXAMPLE
    # Telecharger les modeles depuis une GitHub Release (zero requete HuggingFace)
    powershell -NoProfile -ExecutionPolicy Bypass -File Tools\installer_prerequis_reunion.ps1 -Models small,medium -ReleaseBaseUrl "https://github.com/devops-aws-ci/LocalMeetings/releases/download/v1.0"
#>
[CmdletBinding()]
param(
    [string]$VenvPath = (Join-Path $env:USERPROFILE "whisper-stt\venv"),
    [string]$ModelDir = (Join-Path $env:USERPROFILE "whisper-stt\models"),
    [switch]$CheckOnly,
    [switch]$InstallPackages,
    [switch]$IncludeTray,
    [string[]]$Models = @(),
    [string]$ReleaseBaseUrl = "",
    [switch]$Force
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$pyExe = Join-Path $VenvPath "Scripts\python.exe"
$pipExe = Join-Path $VenvPath "Scripts\pip.exe"

$basePackages = @("faster-whisper", "PyAudioWPatch", "numpy", "av")
$trayPackages = @("pystray", "Pillow")
$targetPackages = if ($IncludeTray) { $basePackages + $trayPackages } else { $basePackages }

function Test-LocalModelComplete {
    param([string]$Dir, [string]$ModelName)
    if (-not (Test-Path $Dir)) { return $false }
    $dirs = @(Get-ChildItem -Path $Dir -Directory -Filter "models--*" -ErrorAction SilentlyContinue |
        Where-Object { $_.Name -match ("faster-whisper-" + [regex]::Escape($ModelName) + "$") })
    foreach ($d in $dirs) {
        $hasBin = @(Get-ChildItem -Path $d.FullName -Recurse -File -ErrorAction SilentlyContinue |
            Where-Object { $_.Name -eq "model.bin" -and $_.Length -gt 10MB }).Count -gt 0
        if ($hasBin) { return $true }
    }
    return $false
}

function Show-LocalModels {
    param([string]$Dir)
    Write-Host "`n=== Modeles Whisper presents localement ($Dir) ==="
    if (-not (Test-Path $Dir)) {
        Write-Host "  (dossier absent)"
        return
    }
    $dirs = @(Get-ChildItem -Path $Dir -Directory -Filter "models--*" -ErrorAction SilentlyContinue | Sort-Object Name)
    if ($dirs.Count -eq 0) {
        Write-Host "  (aucun modele en cache)"
        return
    }
    foreach ($d in $dirs) {
        $files = @(Get-ChildItem -Path $d.FullName -Recurse -File -ErrorAction SilentlyContinue)
        $sumBytes = if ($files.Count -gt 0) { ($files | Measure-Object Length -Sum).Sum } else { 0 }
        $sizeMo = [math]::Round(($sumBytes / 1MB), 1)
        $hasBin = @($files | Where-Object { $_.Name -eq "model.bin" -and $_.Length -gt 10MB }).Count -gt 0
        $etat = if ($hasBin) { "[COMPLET]" } else { "[INCOMPLET - model.bin absent]" }
        Write-Host ("  - {0} ({1} Mo) {2}" -f $d.Name, $sizeMo, $etat)
    }
}

function Show-InstalledPackages {
    param([string]$PythonPath, [string[]]$Packages)
    Write-Host "`n=== Paquets Python dans le venv ==="
    if (-not (Test-Path $PythonPath)) {
        Write-Host "  [ABSENT] Venv introuvable : $PythonPath"
        return
    }
    $script = @'
import importlib.metadata as md, sys
for pkg in sys.argv[1:]:
    try:
        print('  [OK]     ' + pkg + ' == ' + md.version(pkg))
    except md.PackageNotFoundError:
        print('  [MANQUE] ' + pkg)
'@
    & $PythonPath -c $script @Packages
}

$modelList = @($Models | ForEach-Object { $_ -split "," } | ForEach-Object { $_.Trim() } | Where-Object { $_ })

if ($CheckOnly -or (-not $InstallPackages -and $modelList.Count -eq 0)) {
    Write-Host "Mode verification locale uniquement (aucun appel reseau)."
    Write-Host "Venv     : $VenvPath (existe=$(Test-Path $pyExe))"
    Write-Host "Modeles  : $ModelDir"
    Show-InstalledPackages -PythonPath $pyExe -Packages ($basePackages + $trayPackages)
    Show-LocalModels -Dir $ModelDir
    if (-not $CheckOnly) {
        Write-Host "`nPour installer les libs : -InstallPackages [-IncludeTray]"
        Write-Host "Pour telecharger un modele (GitHub Release) : -Models small,medium -ReleaseBaseUrl <url>"
    }
    exit 0
}

if (-not (Test-Path $pyExe)) {
    Write-Host "Creation du venv Python : $VenvPath"
    $parent = Split-Path -Parent $VenvPath
    if (-not (Test-Path $parent)) { New-Item -ItemType Directory -Path $parent -Force | Out-Null }
    & python -m venv $VenvPath
    if ($LASTEXITCODE -ne 0) { throw "Echec creation venv ($LASTEXITCODE)." }
}

if ($InstallPackages) {
    Write-Host "Installation des paquets Python : $($targetPackages -join ', ')"
    & $pipExe install --upgrade @targetPackages
    if ($LASTEXITCODE -ne 0) { throw "Echec pip install ($LASTEXITCODE)." }
}

if ($modelList.Count -gt 0) {
    if (-not (Test-Path $ModelDir)) { New-Item -ItemType Directory -Path $ModelDir -Force | Out-Null }

    if ($ReleaseBaseUrl) {
        Add-Type -AssemblyName System.IO.Compression.FileSystem
        [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
        $base = $ReleaseBaseUrl.TrimEnd("/")

        foreach ($name in $modelList) {
            if (-not $Force -and (Test-LocalModelComplete -Dir $ModelDir -ModelName $name)) {
                Write-Host "  [DEJA PRESENT] Modele '$name' complet en cache local, telechargement ignore."
                continue
            }
            $zipName = "whisper-$name.zip"
            $url = "$base/$zipName"
            $tmpZip = Join-Path $env:TEMP ("$zipName-" + [guid]::NewGuid().ToString("N") + ".zip")
            try {
                Write-Host "Telechargement depuis GitHub Release : $url ..."
                $prevProgress = $ProgressPreference
                $ProgressPreference = "SilentlyContinue"
                try {
                    Invoke-WebRequest -Uri $url -OutFile $tmpZip -UseBasicParsing
                }
                finally {
                    $ProgressPreference = $prevProgress
                }
                Write-Host "Extraction vers $ModelDir ..."
                # Extraction dans un dossier temporaire puis deplacement propre pour ecraser un eventuel cache incomplet
                $tmpExtract = Join-Path $env:TEMP ("extract-" + [guid]::NewGuid().ToString("N"))
                [System.IO.Compression.ZipFile]::ExtractToDirectory($tmpZip, $tmpExtract)
                foreach ($sub in @(Get-ChildItem -Path $tmpExtract -Directory)) {
                    $dst = Join-Path $ModelDir $sub.Name
                    if (Test-Path $dst) { Remove-Item -Path $dst -Recurse -Force }
                    Move-Item -Path $sub.FullName -Destination $dst
                }
                Remove-Item -Path $tmpExtract -Recurse -Force -ErrorAction SilentlyContinue
                Write-Host "  [OK] Modele '$name' installe hors HuggingFace."
            }
            finally {
                if (Test-Path $tmpZip) { Remove-Item -Path $tmpZip -Force -ErrorAction SilentlyContinue }
            }
        }
    } else {
        $env:HF_HUB_DISABLE_SYMLINKS_WARNING = "1"
        $env:HF_HUB_DISABLE_XET = "1"
        Remove-Item Env:HF_HUB_OFFLINE -ErrorAction SilentlyContinue

        $dlScript = @'
import sys
from faster_whisper import download_model
model_dir = sys.argv[1]
for name in sys.argv[2:]:
    print('Telechargement du modele ' + name + ' vers ' + model_dir + '...', flush=True)
    path = download_model(name, cache_dir=model_dir)
    print('  [OK] ' + name + ' -> ' + path, flush=True)
'@
        & $pyExe -c $dlScript $ModelDir @modelList
        if ($LASTEXITCODE -ne 0) { throw "Echec telechargement modele ($LASTEXITCODE)." }
    }
}

Show-InstalledPackages -PythonPath $pyExe -Packages ($basePackages + $trayPackages)
Show-LocalModels -Dir $ModelDir
