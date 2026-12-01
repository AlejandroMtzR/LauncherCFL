# Genera los DOS ejecutables de un release en dist\release-<versión>-<fecha>\
#
#   CFL-Launcher-real.exe  -> launcher completo (PyInstaller, main.spec).
#                             Lleva DENTRO el actualizador (updater\CFL-Updater.exe).
#   CFL-Launcher.exe       -> puente/actualizador liviano (tools\UpdateBridge.cs).
#                             Los launchers viejos (<= 5.3.5) lo descargan y él
#                             baja SIEMPRE el último CFL-Launcher-real.exe.
#                             También sirve como instalador para usuarios nuevos.
#
# La versión sale de UN solo lugar: LAUNCHER_VERSION en core\launcherUpdate.py
# (el actualizador C# la recibe en un BuildInfo.cs generado aquí).
#
# Uso (desde la raíz del proyecto):
#   powershell -ExecutionPolicy Bypass -File tools\build_release.ps1
#   powershell -ExecutionPolicy Bypass -File tools\build_release.ps1 -SkipTests
#
# Después crea un release de GitHub con tag EXACTAMENTE igual a la versión
# (p. ej. 5.4.0, sin "v") y sube LOS DOS archivos. No marques el release
# como "pre-release": /releases/latest los ignora.
param([switch]$SkipTests)

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root

$py = Join-Path $root ".venv\Scripts\python.exe"
if (-not (Test-Path $py)) { throw "No se encontró $py (crea el entorno .venv)" }

$version = (Select-String -Path "core\launcherUpdate.py" -Pattern '^LAUNCHER_VERSION\s*=\s*"([^"]+)"').Matches[0].Groups[1].Value
if (-not $version) { throw "No se pudo leer LAUNCHER_VERSION de core\launcherUpdate.py" }
Write-Host "== Release $version ==" -ForegroundColor Cyan

if (-not $SkipTests) {
    Write-Host "-- Tests" -ForegroundColor Cyan
    & $py -m unittest discover -s tests
    if ($LASTEXITCODE -ne 0) { throw "Los tests fallaron; no se genera el release." }
}

$stamp   = Get-Date -Format "yyyyMMdd"
$outDir  = Join-Path $root "dist\release-$version-$stamp"
$tmpDist = Join-Path $root "build\release-$version-$stamp-dist"
$workDir = Join-Path $root "build\release-$version-$stamp-work"
$updDir  = Join-Path $root "build\updater"
New-Item -ItemType Directory -Force $outDir, $updDir | Out-Null

# ── 1) Actualizador C# (va dentro del launcher y como CFL-Launcher.exe) ──
Write-Host "-- Actualizador C# (CFL-Updater.exe / CFL-Launcher.exe)" -ForegroundColor Cyan
Set-Content -Path (Join-Path $updDir "BuildInfo.cs") -Encoding UTF8 -Value @"
// Generado por tools\build_release.ps1 — no editar.
internal static class BuildInfo { public const string Version = "$version"; }
"@
$csc = Join-Path $env:WINDIR "Microsoft.NET\Framework64\v4.0.30319\csc.exe"
if (-not (Test-Path $csc)) { $csc = Join-Path $env:WINDIR "Microsoft.NET\Framework\v4.0.30319\csc.exe" }
$updaterExe = Join-Path $updDir "CFL-Updater.exe"
& $csc /nologo /target:winexe /optimize+ /platform:anycpu `
    "/win32icon:assets\logo.ico" `
    /reference:System.Windows.Forms.dll /reference:System.Drawing.dll /reference:System.Web.Extensions.dll `
    "/out:$updaterExe" `
    tools\UpdateBridge.cs (Join-Path $updDir "BuildInfo.cs")
if ($LASTEXITCODE -ne 0) { throw "csc falló" }

# ── 2) Launcher completo ────────────────────────────────────────────────
Write-Host "-- PyInstaller (CFL-Launcher-real.exe)" -ForegroundColor Cyan
& $py -m PyInstaller main.spec --noconfirm --clean --distpath $tmpDist --workpath $workDir
if ($LASTEXITCODE -ne 0) { throw "PyInstaller falló" }
Copy-Item (Join-Path $tmpDist "CFL-Launcher.exe") (Join-Path $outDir "CFL-Launcher-real.exe") -Force
Copy-Item $updaterExe (Join-Path $outDir "CFL-Launcher.exe") -Force

# ── 3) Verificación: cada exe arranca y reporta la versión correcta ─────
Write-Host "-- Prueba de arranque (--self-test --report)" -ForegroundColor Cyan
$sums = @()
foreach ($exe in @("CFL-Launcher-real.exe", "CFL-Launcher.exe")) {
    $path = Join-Path $outDir $exe
    $report = Join-Path $env:TEMP ("cfl-selftest-" + [guid]::NewGuid().ToString("N") + ".json")
    $sw = [Diagnostics.Stopwatch]::StartNew()
    $p = Start-Process -FilePath $path -ArgumentList @("--self-test", "--report", "`"$report`"") -PassThru -Wait -WindowStyle Hidden
    $sw.Stop()
    if ($p.ExitCode -ne 0) { throw "$exe no pasó --self-test (código $($p.ExitCode))" }
    if (-not (Test-Path $report)) { throw "$exe no escribió su reporte de versión" }
    $got = (Get-Content $report -Raw | ConvertFrom-Json).version
    Remove-Item $report -Force
    if ($got -ne $version) { throw "$exe reporta v$got pero el release es v$version" }
    $info = Get-Item $path
    $hash = (Get-FileHash $path -Algorithm SHA256).Hash.ToLower()
    $sums += "$hash  $exe"
    Write-Host ("   OK  {0,-24} v{1}  {2,6:N1} MB  arranque {3,4:N1} s  SHA256 {4}" -f $exe, $got, ($info.Length / 1MB), $sw.Elapsed.TotalSeconds, $hash)
}
$sums | Set-Content -Path (Join-Path $outDir "SHA256SUMS.txt") -Encoding ASCII

Write-Host ""
Write-Host "Listo: $outDir" -ForegroundColor Green
Write-Host "1) Crea el release de GitHub con tag '$version' (sin 'v', NO pre-release)."
Write-Host "2) Sube CFL-Launcher-real.exe y CFL-Launcher.exe (los dos)."
Write-Host "   Launchers >= 5.3.6 bajan el -real; los viejos bajan el puente, que trae el -real."
