$ErrorActionPreference = "Stop"

$repoDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$scriptPath = Join-Path $repoDir "dashboard\desktop_app.pyw"
$iconPath = Join-Path $repoDir "dashboard\app_icon.ico"
$workDir = Join-Path $repoDir "dashboard"

$pythonw = (Get-Command pythonw -ErrorAction SilentlyContinue).Source
if (-not $pythonw) {
    $py = (Get-Command python -ErrorAction SilentlyContinue).Source
    if ($py) {
        $candidate = Join-Path (Split-Path -Parent $py) "pythonw.exe"
        if (Test-Path $candidate) { $pythonw = $candidate }
    }
}
if (-not $pythonw) {
    throw "未找到 pythonw.exe，请确认已安装 Python 并加入 PATH。"
}

$desktop = [Environment]::GetFolderPath("Desktop")
$lnkPath = Join-Path $desktop "DSH协作监控台.lnk"

$ws = New-Object -ComObject WScript.Shell
$sc = $ws.CreateShortcut($lnkPath)
$sc.TargetPath = $pythonw
$sc.Arguments = "`"$scriptPath`""
$sc.WorkingDirectory = $workDir
$sc.IconLocation = "$iconPath,0"
$sc.Description = "DSH × Antigravity 协作监控台（无 CMD 黑框原生桌面版）"
$sc.Save()

Write-Host "已创建桌面快捷方式: $lnkPath" -ForegroundColor Green
