$ErrorActionPreference = 'Stop'
$projectRoot = Split-Path -Parent $PSScriptRoot
Set-Location -LiteralPath $projectRoot
$logFile = Join-Path $projectRoot ('data/morning_dispatch_' + (Get-Date -Format 'yyyyMMdd') + '.log')
Add-Content -LiteralPath $logFile -Value ((Get-Date -Format o) + ' Checking the scheduled GitHub crawl.')
try {
    $gh = Get-Command gh.exe -ErrorAction SilentlyContinue
    $exe = if ($gh) { $gh.Source } else { Join-Path $env:ProgramFiles 'GitHub CLI\gh.exe' }
    if (!(Test-Path -LiteralPath $exe)) { throw 'GitHub CLI was not found.' }
    # Windows PowerShell treats native progress on stderr as a terminating error under Stop.
    $ErrorActionPreference = 'Continue'
    $nowVN = [DateTimeOffset]::UtcNow.ToOffset([TimeSpan]::FromHours(7))
    $morning = [DateTimeOffset]::new($nowVN.Year, $nowVN.Month, $nowVN.Day, 5, 0, 0, $nowVN.Offset)
    if ($nowVN -lt $morning) { exit 0 }
    $sources = 'tenders,prices,ycbg,dav'
    $python = Get-Command python.exe -ErrorAction SilentlyContinue
    if ($python) {
        $pending = & $python.Source scripts/cloud_daily.py --pending 2>$null
        if ($LASTEXITCODE -eq 0 -and $pending -eq 'none') {
            Add-Content -LiteralPath $logFile -Value 'All four sources verified today.'
            exit 0
        }
        if ($LASTEXITCODE -eq 0 -and $pending -match '^(tenders|prices|ycbg|dav)(,(tenders|prices|ycbg|dav))*$') {
            $sources = $pending
        }
    }
    $retryDelays = @(15, 45)
    $transient = 'error connecting|could not resolve|no such host|timed? out|timeout|temporarily unavailable|HTTP 5\d\d|connection reset|connection refused'
    for ($attempt = 0; $attempt -le $retryDelays.Count; $attempt++) {
        if ($attempt -gt 0) { Start-Sleep -Seconds $retryDelays[$attempt - 1] }

        $recent = & $exe run list --repo dankezo/BaoAnSearcher --workflow daily-crawl.yml --branch master --limit 20 --json databaseId,createdAt,event,status,conclusion 2>&1
        $code = $LASTEXITCODE
        if ($code -eq 0) {
            $covered = @($recent | ConvertFrom-Json -ErrorAction Stop | ForEach-Object { $_ } | Where-Object {
                $_.status -ne 'completed' -and [DateTimeOffset]::Parse($_.createdAt) -gt $nowVN.AddMinutes(-15)
            })
            if ($covered.Count) {
                Add-Content -LiteralPath $logFile -Value "Workflow just started ($($covered[0].databaseId))."
                exit 0
            }

            Add-Content -LiteralPath $logFile -Value "Requesting verification for $sources."
            $result = & $exe workflow run daily-crawl.yml --repo dankezo/BaoAnSearcher --ref master --field "only=$sources" --field 'days=3' --field 'daily=true' 2>&1
            $code = $LASTEXITCODE
            $stage = 'Dispatch'
        } else {
            # Recheck the queue before dispatching, including after an ambiguous dispatch error.
            $result = $recent
            $stage = 'Queue lookup'
        }
        $result | Out-File -FilePath $logFile -Append -Encoding utf8
        Add-Content -LiteralPath $logFile -Value "$stage attempt $($attempt + 1) exited $code."
        if ($code -eq 0 -or $attempt -eq $retryDelays.Count -or ($result -join ' ') -notmatch $transient) { exit $code }
    }
} catch {
    Add-Content -LiteralPath $logFile -Value $_.Exception.Message
    exit 1
}
