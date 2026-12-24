<#
.SYNOPSIS
    Installation automatique de LocalMeetings sur un PC Windows (sans droits Administrateur).
.DESCRIPTION
    1. Verifie Python 3.10+
    2. Copie l'application dans %LOCALAPPDATA%\LocalMeetings\app\
    3. Cree le venv ~\whisper-stt\venv et installe les librairies Python
    4. Installe les modeles Whisper (copie locale si dossier models\ present, sinon telechargement depuis GitHub Release - zero requete HuggingFace)
    5. Cree les raccourcis Bureau et Demarrage Windows puis lance l'icone dans la barre des taches
.EXAMPLE
    powershell -NoProfile -ExecutionPolicy Bypass -File .\Install-Auto.ps1
.EXAMPLE
    powershell -NoProfile -ExecutionPolicy Bypass -File .\Install-Auto.ps1 -Models small
#>
[CmdletBinding()]
param(
    [string]$InstallDir = (Join-Path $env:LOCALAPPDATA "LocalMeetings\app"),
    [string]$VenvPath = (Join-Path $env:USERPROFILE "whisper-stt\venv"),
    [string]$ModelDir = (Join-Path $env:USERPROFILE "whisper-stt\models"),
    [string[]]$Models = @("small", "medium"),
    [string]$ReleaseBaseUrl = "https://github.com/devops-aws-ci/LocalMeetings/releases/download/v1.0",
    [switch]$SkipModels,
    [switch]$NoStartup,
    [switch]$NoStart
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$pkgDir = Split-Path -Parent $MyInvocation.MyCommand.Path

Write-Host "=== Installation automatique de LocalMeetings ==="

# 1. Verification de Python 3.10+
$pyCmd = Get-Command python -ErrorAction SilentlyContinue
if (-not $pyCmd) {
    throw "Python n'est pas installe ou absent du PATH. Installer Python 3.11 ou 3.12 (avec 'Add Python to PATH') puis relancer Install-Auto.ps1."
}
$pyVerText = (& python --version 2>&1) -join " "
Write-Host "[1/6] Python detecte : $pyVerText"
if ($pyVerText -match 'Python\s+(\d+)\.(\d+)') {
    $maj = [int]$Matches[1]; $min = [int]$Matches[2]
    if ($maj -lt 3 -or ($maj -eq 3 -and $min -lt 10)) {
        throw "Python 3.10+ requis (version detectee : $pyVerText)."
    }
}

# 2. Copie de l'application dans %LOCALAPPDATA%\LocalMeetings\app
Write-Host "[2/6] Copie de l'application vers : $InstallDir"
if (-not (Test-Path $InstallDir)) { New-Item -ItemType Directory -Path $InstallDir -Force | Out-Null }
$appFiles = @(
    "enregistrer_reunion.py",
    "transcrire_reunion.py",
    "reunion_tray.py",
    "installer_prerequis_reunion.ps1",
    "Uninstall-Auto.ps1",
    "README.md"
)
foreach ($f in $appFiles) {
    $src = Join-Path $pkgDir $f
    if (Test-Path $src) { Copy-Item -Path $src -Destination (Join-Path $InstallDir $f) -Force }
}
$targetGlossaire = Join-Path $InstallDir "glossaire.json"
if (-not (Test-Path $targetGlossaire)) {
    Copy-Item -Path (Join-Path $pkgDir "glossaire.json") -Destination $targetGlossaire -Force
}

# 3. Creation du venv et installation des paquets Python
Write-Host "[3/6] Preparation du venv et des librairies Python..."
$prereqScript = Join-Path $InstallDir "installer_prerequis_reunion.ps1"
& $prereqScript -VenvPath $VenvPath -ModelDir $ModelDir -InstallPackages -IncludeTray
if ($LASTEXITCODE -ne 0) { throw "Echec installation des prerequis Python ($LASTEXITCODE)." }

# 4. Provisioning des modeles Whisper (zero requete HuggingFace)
$bundledModelsDir = Join-Path $pkgDir "models"
$modelList = @($Models | ForEach-Object { $_ -split "," } | ForEach-Object { $_.Trim() } | Where-Object { $_ })

if (-not $SkipModels) {
    if (Test-Path $bundledModelsDir) {
        $bundled = @(Get-ChildItem -Path $bundledModelsDir -Directory -Filter "models--*" -ErrorAction SilentlyContinue)
        if ($bundled.Count -gt 0) {
            Write-Host "[4/6] Copie locale des modeles inclus dans le dossier (100% hors-ligne)..."
            if (-not (Test-Path $ModelDir)) { New-Item -ItemType Directory -Path $ModelDir -Force | Out-Null }
            foreach ($m in $bundled) {
                $dst = Join-Path $ModelDir $m.Name
                Write-Host "  -> $($m.Name)"
                if (Test-Path $dst) { Remove-Item -Path $dst -Recurse -Force }
                Copy-Item -Path $m.FullName -Destination $dst -Recurse -Force
            }
        }
    } elseif ($modelList.Count -gt 0 -and $ReleaseBaseUrl) {
        Write-Host "[4/6] Telechargement des modeles ($($modelList -join ', ')) depuis GitHub Release (hors HuggingFace)..."
        & $prereqScript -VenvPath $VenvPath -ModelDir $ModelDir -Models $modelList -ReleaseBaseUrl $ReleaseBaseUrl
        if ($LASTEXITCODE -ne 0) { throw "Echec telechargement des modeles ($LASTEXITCODE)." }
    } else {
        Write-Host "[4/6] Aucun modele telecharge (verifier le cache local ci-dessous)."
    }
} else {
    Write-Host "[4/6] Etape modeles ignoree (-SkipModels)."
}

# 5. Creation des raccourcis Bureau et Demarrage Windows (sans droits Admin)
Write-Host "[5/6] Creation des raccourcis Windows..."
$pythonwExe = Join-Path $VenvPath "Scripts\pythonw.exe"
$trayScript = Join-Path $InstallDir "reunion_tray.py"
$wsh = New-Object -ComObject WScript.Shell

$desktopLnk = Join-Path ([Environment]::GetFolderPath("Desktop")) "Reunions Locales.lnk"
$sc = $wsh.CreateShortcut($desktopLnk)
$sc.TargetPath = $pythonwExe
$sc.Arguments = "`"$trayScript`""
$sc.WorkingDirectory = $InstallDir
$sc.Description = "Enregistrement et transcription locale de reunions (Ctrl+Alt+R)"
$sc.Save()

if (-not $NoStartup) {
    $startupLnk = Join-Path ([Environment]::GetFolderPath("Startup")) "Reunions Locales.lnk"
    $sc2 = $wsh.CreateShortcut($startupLnk)
    $sc2.TargetPath = $pythonwExe
    $sc2.Arguments = "`"$trayScript`""
    $sc2.WorkingDirectory = $InstallDir
    $sc2.Description = "Demarrage automatique Reunions Locales"
    $sc2.Save()
    Write-Host "  -> Raccourcis crees : Bureau + Demarrage Windows"
} else {
    Write-Host "  -> Raccourci cree : Bureau uniquement"
}

# 6. Controle final (paquets, modeles locaux et peripheriques WASAPI)
Write-Host "[6/6] Verification finale (100% hors-ligne)..."
& $prereqScript -VenvPath $VenvPath -ModelDir $ModelDir -CheckOnly
$pythonExe = Join-Path $VenvPath "Scripts\python.exe"
& $pythonExe (Join-Path $InstallDir "enregistrer_reunion.py") --list-devices

if (-not $NoStart) {
    Write-Host "`nDemarrage de l'icone dans la barre des taches..."
    Start-Process -FilePath $pythonwExe -ArgumentList "`"$trayScript`"" -WorkingDirectory $InstallDir
}

Write-Host "`n=== Installation terminee ==="
Write-Host "Raccourci clavier global : Ctrl+Alt+R (Demarrer / Arreter)"
Write-Host "Transcriptions generees  : $env:LOCALAPPDATA\LocalMeetings\reunions\"