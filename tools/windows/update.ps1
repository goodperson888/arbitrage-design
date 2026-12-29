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

try {
    if (-not $Target) {
        $sibling = Join-Path (Split-Path -Parent $PSScriptRoot) 'ArbitrageDesign'
        if (Test-Path -LiteralPath (Join-Path $sibling 'runtime\python.exe') -PathType Leaf) {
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
    $item = Get-Item -LiteralPath $python -Force
    while ($null -ne $item) {
        if ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) { throw '不支持链接或挂载点。' }
        if ($item -is [IO.DirectoryInfo]) { $item = $item.Parent } else { $item = $item.Directory }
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
