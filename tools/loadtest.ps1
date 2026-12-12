# ============================================================================
#  假观众压测（Windows 版）—— 每个观众 = 一个 curl 进程，一直拉着从机的流
#
#  用法：
#    * 双击同目录的「压测.bat」，按提示回答
#    * 或者命令行： powershell -ExecutionPolicy Bypass -File 压测.ps1 -Ip 192.168.1.23 -Count 20 -Minutes 15
#
#  重要：**关掉这个对话窗口，所有假观众就一起停了**（它们和窗口在同一个控制台里）。
#        窗口开着就一直跑，到达设定时长也会自己收尾。
# ============================================================================
param(
    [string]$Ip = "",
    [int]$Count = 0,
    [int]$IntervalSec = 0,
    [int]$Minutes = -1,
    [string]$Url = "",
    [switch]$Yes
)

$ErrorActionPreference = 'Stop'
try { [Console]::OutputEncoding = [System.Text.Encoding]::UTF8 } catch {}

function Say($t) { Write-Host $t }

Say ""
Say "=============================================="
Say "  假观众压测 —— 只拉流，不装任何软件"
Say "  （关掉这个窗口 = 立刻停止所有假观众）"
Say "=============================================="

# ---------- 已知节点（主机 + 各从机）----------
$edges = @(
    @{ name = '主机（本机）'; ip = '192.168.1.10' },
    @{ name = '低楼层节点';   ip = '192.168.1.21' },
    @{ name = '高楼层节点';   ip = '192.168.1.22' },
    @{ name = '中楼层节点';   ip = '192.168.1.23' },
    @{ name = '图书馆节点';   ip = '192.168.1.24'  },
    @{ name = '车间节点';     ip = '192.168.1.25' }
)

if (-not $Ip) {
    Say ""
    Say "选一台节点（主机或从机；也可以直接输 IP）："
    for ($i = 0; $i -lt $edges.Count; $i++) {
        Say ("  {0}) {1}   {2}" -f ($i + 1), $edges[$i].name, $edges[$i].ip)
    }
    $ans = Read-Host "  回车 = 1（主机）"
    if ([string]::IsNullOrWhiteSpace($ans)) { $ans = '1' }
    if ($ans -match '^\d+$' -and [int]$ans -ge 1 -and [int]$ans -le $edges.Count) {
        $Ip = $edges[[int]$ans - 1].ip
    } else {
        $Ip = $ans.Trim()
    }
}

if ($Count -le 0) {
    $ans = Read-Host "  多少个观众（回车 = 10）"
    if ([string]::IsNullOrWhiteSpace($ans)) { $ans = '10' }
    $Count = [int]$ans
}

if ($IntervalSec -le 0) {
    $ans = Read-Host "  每隔几秒连一个（回车 = 2）"
    if ([string]::IsNullOrWhiteSpace($ans)) { $ans = '2' }
    $IntervalSec = [int]$ans
}

if ($Minutes -lt 0) {
    $ans = Read-Host "  跑多少分钟（回车 = 15，0 = 一直跑到关窗口）"
    if ([string]::IsNullOrWhiteSpace($ans)) { $ans = '15' }
    $Minutes = [int]$ans
}

$url = if ($Url) { $Url } else { "http://$Ip`:8888/live/livestream.flv" }

# ---------- 先探一下这台在不在、有没有在播 ----------
Say ""
Say "检查目标：$url"
try {
    $st = Invoke-RestMethod -Uri "http://$Ip`:8888/streamstatus?stream=livestream" -TimeoutSec 6
    if ($st.live -eq $false) {
        Say "  注意：这台探测到【当前没在播】。假观众会一直等，直到主播推流为止。"
    } else {
        Say ("  在播：是（推流端 {0} 个）" -f $st.publishers)
    }
} catch {
    Say "  连不上这台（$($_.Exception.Message)）。IP 或网络可能不对，先确认再跑。"
    if (-not $Yes) {
        $go = Read-Host "  仍然继续？(y/N)"
        if ($go -notmatch '^[yY]') { return }
    }
}

Say ""
Say ("即将起 {0} 个假观众，每 {1} 秒一个，目标 {2}" -f $Count, $IntervalSec, $Ip)
Say ("预估出口带宽：约 {0} Mbps（按每个 8Mbps 估）" -f ($Count * 8))
if (-not $Yes) {
    $go = Read-Host "开始？(Y/n)"
    if ($go -match '^[nN]') { return }
}

# ---------- 起观众 ----------
$procs = New-Object System.Collections.ArrayList
$start = Get-Date
$maxSec = if ($Minutes -gt 0) { $Minutes * 60 } else { 0 }
$curl = Join-Path $env:SystemRoot 'System32\curl.exe'
if (-not (Test-Path $curl)) { $curl = 'curl.exe' }

try {
    for ($i = 1; $i -le $Count; $i++) {
        # -NoNewWindow：和本窗口同一个控制台 → 关窗口时它们一起被杀掉
        $p = Start-Process -FilePath $curl `
            -ArgumentList @('-s', '-o', 'NUL', $url) `
            -NoNewWindow -PassThru
        [void]$procs.Add($p)
        Say ("  [{0}] 第 {1}/{2} 个观众已连上（PID {3}）" -f (Get-Date -Format 'HH:mm:ss'), $i, $Count, $p.Id)
        if ($i -lt $Count) { Start-Sleep -Seconds $IntervalSec }
    }

    Say ""
    Say "全部连上了。窗口开着就一直跑；关掉窗口立刻全停。"
    Say ""

    # ---------- 盯着 ----------
    while ($true) {
        Start-Sleep -Seconds 10
        $alive = @($procs | Where-Object { -not $_.HasExited })
        $elapsed = [int]((Get-Date) - $start).TotalSeconds
        $ts = [TimeSpan]::FromSeconds($elapsed)
        Say ("  [{0}] 还在跑：{1}/{2}" -f $ts.ToString('hh\:mm\:ss'), $alive.Count, $Count)
        if ($maxSec -gt 0 -and $elapsed -ge $maxSec) {
            Say ""
            Say "到时间了，开始收尾 ..."
            break
        }
        if ($alive.Count -eq 0) {
            Say ""
            Say "所有假观众都退出了（可能主播停了流，或者网络断了）。"
            break
        }
    }
} finally {
    Say ""
    Say "正在停止全部假观众 ..."
    foreach ($p in $procs) {
        try { if (-not $p.HasExited) { Stop-Process -Id $p.Id -Force -ErrorAction SilentlyContinue } } catch {}
    }
    Say "已全部停止。"
}

exit 0
