# Удаление SubaruDiag
$dest = Join-Path $env:LOCALAPPDATA 'SubaruDiag'
$a = Read-Host 'Удалить SubaruDiag вместе с отчётами и историей машин? (да/нет)'
if ($a -notmatch '^(д|y)') { exit }
foreach ($f in @([Environment]::GetFolderPath('Desktop'), [Environment]::GetFolderPath('Programs'))) {
    Remove-Item (Join-Path $f 'SubaruDiag.lnk') -ErrorAction SilentlyContinue
}
Remove-Item (Join-Path ([Environment]::GetFolderPath('Programs')) 'Удалить SubaruDiag.lnk') -ErrorAction SilentlyContinue
Set-Location $env:TEMP
Remove-Item $dest -Recurse -Force -ErrorAction SilentlyContinue
Write-Host 'SubaruDiag удалён.'
Start-Sleep -Seconds 2
