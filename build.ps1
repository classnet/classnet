# 把 classnet 打包成单文件可执行程序：dist\cn.exe
# 用法: powershell -ExecutionPolicy Bypass -File build.ps1
$ErrorActionPreference = 'Stop'
Push-Location $PSScriptRoot
try {
    python -m pip install --quiet --upgrade pyinstaller
    python -m PyInstaller --onefile --console --name cn --clean --noconfirm cn.py
    $exe = Join-Path $PSScriptRoot 'dist\cn.exe'
    if (Test-Path $exe) {
        $size = [math]::Round((Get-Item $exe).Length / 1MB, 1)
        Write-Host "已生成: $exe ($size MB)"
    } else {
        Write-Host '打包失败: 没有生成 dist\cn.exe'
        exit 1
    }
} finally {
    Pop-Location
}
