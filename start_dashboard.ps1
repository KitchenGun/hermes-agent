# Hermes Agent Dashboard — LM Studio 연동
# 실행: powershell -ExecutionPolicy Bypass -File "E:\hermes-agent\start_dashboard.ps1"

$ErrorActionPreference = "Stop"
$venvPython = "E:\hermes-agent\venv\Scripts\python.exe"
$hermesRoot  = "E:\hermes-agent"
$port        = 9119
$logOut      = "$hermesRoot\dashboard.log"
$logErr      = "$hermesRoot\dashboard_err.log"

# LM Studio 연결 확인
try {
    $resp = Invoke-WebRequest -Uri "http://127.0.0.1:1234/v1/models" -TimeoutSec 3 -UseBasicParsing
    Write-Host "[OK] LM Studio 서버 확인됨 (포트 1234)" -ForegroundColor Green
} catch {
    Write-Host "[WARN] LM Studio 서버가 응답하지 않습니다. 먼저 LM Studio를 실행하세요." -ForegroundColor Yellow
}

# 기존 프로세스 종료
$old = Get-Process -Name "python" -ErrorAction SilentlyContinue |
       Where-Object { $_.CommandLine -like "*uvicorn*web_server*" }
if ($old) { $old | Stop-Process -Force }

# Dashboard 시작
Write-Host "[>>] Dashboard 시작중 → http://127.0.0.1:$port" -ForegroundColor Cyan
$proc = Start-Process -FilePath $venvPython `
    -ArgumentList "-m", "uvicorn", "hermes_cli.web_server:app",
                  "--host", "127.0.0.1", "--port", "$port" `
    -WorkingDirectory $hermesRoot `
    -RedirectStandardOutput $logOut `
    -RedirectStandardError  $logErr `
    -PassThru -WindowStyle Hidden

Start-Sleep -Seconds 3

# 브라우저 열기
Start-Process "http://127.0.0.1:$port"
Write-Host "[OK] Dashboard PID $($proc.Id) — http://127.0.0.1:$port" -ForegroundColor Green
Write-Host "     로그: $logErr"
