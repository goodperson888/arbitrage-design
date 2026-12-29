# Windows PowerShell 5.1, UTF-8 BOM. Build substitutes checksums for this release.
param([string]$Target)
$ErrorActionPreference = 'Stop'

# Use the same built-in .NET API as launch.ps1. The Windows PowerShell
# utility module may not be discoverable under an inherited PSModulePath.
function Read-Sha256([string]$FileName) {
    $algorithm = [Security.Cryptography.SHA256]::Create()
    try {
        $stream = [IO.File]::OpenRead($FileName)
        try { return [BitConverter]::ToString($algorithm.ComputeHash($stream)).Replace('-', '').ToLowerInvariant() }
        finally { $stream.Dispose() }
    } finally { $algorithm.Dispose() }
}

function Test-Install([string]$Folder) {
    # A previous update may have moved build-info.json before interruption.
    return [IO.File]::Exists([IO.Path]::Combine($Folder, 'runtime\python.exe')) -and (
        [IO.File]::Exists([IO.Path]::Combine($Folder, 'build-info.json')) -or
        [IO.Directory]::Exists([IO.Path]::Combine($Folder, '.arb-updating')))
}

try {
    if (-not $Target) {
        # Also handle Explorer's extra extraction folder around the update ZIP.
        $folder = [IO.DirectoryInfo]::new($PSScriptRoot)
        for ($i = 0; $i -lt 3 -and $null -ne $folder; $i++) {
            if (Test-Install $folder.FullName) {
                $Target = $folder.FullName
                break
            }
            $folder = $folder.Parent
        }
        $sibling = [IO.Path]::GetFullPath([IO.Path]::Combine($PSScriptRoot, '..\ArbitrageDesign'))
        if ($Target) {
            Write-Host "已识别原程序目录：$Target"
        } elseif (Test-Install $sibling) {
            Write-Host "发现原程序目录：$sibling"
            $Target = Read-Host '按回车使用此目录，或粘贴其他完整程序目录（不是数据目录）'
            if (-not $Target) { $Target = $sibling }
        } else {
            $Target = Read-Host '请粘贴原程序目录（含 开启.cmd 的文件夹，不是数据目录）'
        }
    }
    $Target = $Target.Trim().Trim('"')
    if ($Target -notmatch '^[A-Za-z]:[\\/]') { throw '请选择本地磁盘上的完整安装目录。' }
    $Target = [IO.Path]::GetFullPath($Target).TrimEnd('\')
    if ($Target.Length -le 3) { throw '不能选择磁盘根目录。' }
    $python = Join-Path $Target 'runtime\python.exe'
    $script = Join-Path $PSScriptRoot 'update.py'
    if (-not [IO.File]::Exists($script) -or -not [IO.File]::Exists((Join-Path $PSScriptRoot 'program.zip'))) {
        throw '缺少 update.py 或 program.zip，请把更新包的四个文件一起解压。'
    }
    foreach ($file in @($python, $script)) {
        $item = Get-Item -LiteralPath $file -Force
        while ($null -ne $item) {
            if ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) { throw '不支持链接或挂载点。' }
            if ($item -is [IO.DirectoryInfo]) { $item = $item.Parent } else { $item = $item.Directory }
        }
    }
    if ((Read-Sha256 $python) -ne '@PYTHON@') {
        throw '原环境不兼容或损坏，请下载 Windows 完整包。'
    }
    if ((Read-Sha256 $script) -ne '@UPDATER@') {
        throw '更新工具校验失败，请重新下载并解压。'
    }
    & $python -I -B -X utf8 -u $script $Target '@PROGRAM@'
    exit $LASTEXITCODE
} catch {
    Write-Host "更新未完成：$($_.Exception.Message)" -ForegroundColor Red
    Write-Host '请先完整解压更新包并选择原完整安装目录；没有运行环境请下载完整包。'
    exit 1
}
