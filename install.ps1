# Установка SubaruDiag. Работает на Windows 7, 8, 10, 11 (PowerShell 2.0 и новее).
# Программа ставится в свою папку вместе со «встроенным» Python — система не меняется.
$ErrorActionPreference = 'Stop'
$src  = Split-Path -Parent $MyInvocation.MyCommand.Path
$dest = Join-Path $env:LOCALAPPDATA 'SubaruDiag'
$pyUrl = 'https://www.python.org/ftp/python/3.8.10/python-3.8.10-embed-win32.zip'
Write-Host '=== Установка SubaruDiag ===' -ForegroundColor Cyan

function Unzip($zip, $to) {
    New-Item -ItemType Directory -Force -Path $to | Out-Null
    $shell = New-Object -ComObject Shell.Application
    $shell.NameSpace($to).CopyHere($shell.NameSpace($zip).Items(), 0x14)
}

function Find-SystemPython([bool]$only32) {
    $cands = @()
    foreach ($l in @('py', "$env:LOCALAPPDATA\Programs\Python\Launcher\py.exe", "$env:WINDIR\py.exe")) {
        foreach ($v in @('-3-32', '-3')) {
            if ($only32 -and $v -eq '-3') { continue }
            try { $p = & $l $v -c "import sys;print(sys.executable)" 2>$null; if ($p) { $cands += "$p".Trim() } } catch {}
        }
    }
    $globs = @("$env:LOCALAPPDATA\Programs\Python\Python3*\python.exe", "${env:ProgramFiles(x86)}\Python3*\python.exe",
               "$env:ProgramFiles\Python3*\python.exe", "C:\Python3*\python.exe")
    $cands += Get-ChildItem $globs -ErrorAction SilentlyContinue | ForEach-Object { $_.FullName }
    foreach ($c in $cands) {
        $w = Join-Path (Split-Path $c) 'pythonw.exe'
        if (Test-Path $w) {
            $bits = & $c -c "import struct;print(struct.calcsize('P')*8)" 2>$null
            if (-not $only32 -or "$bits".Trim() -eq '32') { return $w }
        }
    }
    return $null
}

# 1. Копирование программы (свои данные пользователя не перезаписываем)
New-Item -ItemType Directory -Force -Path $dest | Out-Null
# общие настройки — копируем, только если их ещё нет; личные данные — не копируем никогда
$keep = @('modules.json', 'dtc_custom.json', 'update_sources.json', 'sync.json')
$personal = @('learned.json', 'service_backup.json', 'settings.json', 'kb_modules.json', 'kb_codes.json')
robocopy $src $dest /E /NFL /NDL /NJH /NJS /NP /XD logs reports backup outbox share window python roms __pycache__ /XF $keep $personal install.bat install.ps1 | Out-Null
foreach ($f in $keep) {
    $s = Join-Path $src "data\$f"; $d = Join-Path $dest "data\$f"
    if ((Test-Path $s) -and -not (Test-Path $d)) { Copy-Item $s $d }
}

# 2. Python: встроенный в папку программы (32-бит — нужен для OpenPort, работает и на 64-битной Windows)
$pyDir = Join-Path $dest 'python'
$pyw = Join-Path $pyDir 'pythonw.exe'
$localZip = Join-Path $src 'python-3.8.10-embed-win32.zip'
if (-not (Test-Path $pyw) -and (Test-Path $localZip)) {
    Write-Host 'Распаковываю Python из папки установки...'
    Unzip $localZip $pyDir
}
if (-not (Test-Path $pyw)) {
    Write-Host 'Загружаю встроенный Python (около 8 МБ)...'
    $zip = Join-Path $env:TEMP 'subarudiag_python.zip'
    Remove-Item $zip -ErrorAction SilentlyContinue
    try {
        try { [Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor 3072 } catch {}
        (New-Object Net.WebClient).DownloadFile($pyUrl, $zip)
    } catch {
        # запасной способ для старых Windows
        & certutil.exe -urlcache -split -f $pyUrl $zip | Out-Null
        if (-not (Test-Path $zip)) { & bitsadmin.exe /transfer subarudiag /download /priority normal $pyUrl $zip | Out-Null }
    }
    if (Test-Path $zip) {
        Unzip $zip $pyDir
        Remove-Item $zip -ErrorAction SilentlyContinue
    } else {
        Write-Host 'Не удалось загрузить Python автоматически.' -ForegroundColor Yellow
        Write-Host "Скачайте вручную: $pyUrl" -ForegroundColor Yellow
        Write-Host 'и положите файл рядом с install.bat, затем запустите установку снова.' -ForegroundColor Yellow
    }
}
if (-not (Test-Path $pyw)) {
    $pyw = Find-SystemPython $true
    if (-not $pyw) { $pyw = Find-SystemPython $false }
}
if (-not $pyw) {
    Write-Host 'Python не найден и не загрузился. Подключите интернет и запустите установку снова,' -ForegroundColor Red
    Write-Host 'или установите Python 3.8 (32-bit) с python.org.' -ForegroundColor Red
    Read-Host 'Нажмите Enter'
    exit 1
}
$check = & ($pyw -replace 'pythonw\.exe$', 'python.exe') -c "import ctypes, json, http.server; print('ok')" 2>&1
if ("$check" -notmatch 'ok') {
    Write-Host 'Python не запускается. На Windows 7 установите обновление KB2999226 (Universal C Runtime) и повторите.' -ForegroundColor Red
    Write-Host "$check"
    Read-Host 'Нажмите Enter'
    exit 1
}
Write-Host "Python: $pyw"

# 3. Значки
$shell = New-Object -ComObject WScript.Shell
foreach ($folder in @([Environment]::GetFolderPath('Desktop'), [Environment]::GetFolderPath('Programs'))) {
    $lnk = $shell.CreateShortcut((Join-Path $folder 'SubaruDiag.lnk'))
    $lnk.TargetPath = $pyw
    $lnk.Arguments = '"' + (Join-Path $dest 'main.py') + '" --app'
    $lnk.WorkingDirectory = $dest
    $lnk.IconLocation = (Join-Path $dest 'app.ico') + ',0'
    $lnk.Description = 'SubaruDiag'
    $lnk.Save()
}
$un = $shell.CreateShortcut((Join-Path ([Environment]::GetFolderPath('Programs')) 'Удалить SubaruDiag.lnk'))
$un.TargetPath = 'powershell.exe'
$un.Arguments = '-NoProfile -ExecutionPolicy Bypass -File "' + (Join-Path $dest 'uninstall.ps1') + '"'
$un.Save()

Write-Host ''
Write-Host 'Готово! Значок SubaruDiag на рабочем столе и в меню «Пуск».' -ForegroundColor Green
Remove-Item (Join-Path $dest 'window') -Recurse -Force -ErrorAction SilentlyContinue   # старое место профиля окна
Write-Host "Папку $dest можно скопировать на флешку и запускать файлом run.bat на любом компьютере."
Start-Process -FilePath $pyw -ArgumentList ('"' + (Join-Path $dest 'main.py') + '" --app') -WorkingDirectory $dest
Start-Sleep -Seconds 3
