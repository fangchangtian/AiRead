$ErrorActionPreference='Stop'
Set-Location (Join-Path $PSScriptRoot '../../backend')
$bin=if($env:PG_BIN){$env:PG_BIN}else{'C:\Program Files\PostgreSQL\18\bin'}
$dir=Join-Path $env:TEMP ('ai742_'+[guid]::NewGuid().ToString('N'))
function Get-ReaderTestPort {
    $listener = [System.Net.Sockets.TcpListener]::new([System.Net.IPAddress]::Loopback, 0)
    try {
        $listener.Start()
        return $listener.LocalEndpoint.Port
    } finally {
        $listener.Stop()
    }
}
$port=Get-ReaderTestPort
& "$bin\initdb.exe" -D $dir -U pgtest -A trust --encoding=UTF8 --locale=C | Out-Null
if($LASTEXITCODE){throw 'init failed'}
& "$bin\pg_ctl.exe" -D $dir -l "$dir\log" -o "-h 127.0.0.1 -p $port" -w start
if($LASTEXITCODE){Get-Content "$dir\log" -Tail 8; throw "pg start failed"}
try{
& "$bin\createdb.exe" -h 127.0.0.1 -p $port -U pgtest workspace
if($LASTEXITCODE){throw "db creation failed"}
$env:TEST_WORKSPACE_POSTGRES_URL="postgresql://pgtest@127.0.0.1:$port/workspace"
$env:WORKSPACE_FIXTURES=$dir
$api=Get-ReaderTestPort
$env:API_TARGET="http://127.0.0.1:$api"
$env:DEV_USER_ID="workspace-reader"
$env:PLAYWRIGHT_PORT=Get-ReaderTestPort
$proc=Start-Process -FilePath (Get-Command python).Source -ArgumentList "-m tests.app.reading.workspace_server `"$dir`" $api" -PassThru -WindowStyle Hidden -RedirectStandardError "$dir\errors.txt" -RedirectStandardOutput "$dir\output.txt"
try{
for($i=0;$i -lt 40;$i++){if($proc.HasExited){throw 'server failed'};try{Invoke-RestMethod "$env:API_TARGET/health" -TimeoutSec 1 | Out-Null;break}catch{Start-Sleep -Milliseconds 400}}
if($i -ge 40){throw "API startup timed out"}
Set-Location ../frontend
$suite=if($env:WORKSPACE_BYOK -eq '1'){'byok.spec.ts'}else{'--grep-invert=BYOK'}
& .\node_modules\.bin\playwright.cmd test --reporter=list --workers=1 $suite
$code=$LASTEXITCODE
}finally{if(!$proc.HasExited){$proc.Kill();$proc.WaitForExit()};Get-Content "$dir\errors.txt" -Tail 30}
}finally{& "$bin\pg_ctl.exe" -D $dir -m fast -w stop}
exit $code

