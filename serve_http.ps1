# js-retrieval MCP HTTP 服务模式启动器
# 绑定 VMware 适配器 IP：只有这台虚拟机网络（192.168.254.0/24）能访问，
# 物理网卡/公网不可达。防火墙规则请配对（见下）。
#
# 手动启动：    powershell -File serve_http.ps1
# 开机自启：    schtasks /create /tn "js-retrieval-mcp" /tr "powershell -NoProfile -WindowStyle Hidden -File C:\Users\User\Desktop\Pentest_Program\mcp\js-retrieval\serve_http.ps1" /sc onlogon /rl limited
# 防火墙(管理员, 一次性): netsh advfirewall firewall add rule name="js-retrieval MCP (VMnet8)" dir=in action=allow protocol=TCP localport=8765 remoteip=192.168.254.0/24
# 存活检查：    GET http://192.168.254.1:8765/mcp 返回 4xx 即代表进程活着
$ErrorActionPreference = 'Stop'
$here = Split-Path -Parent $MyInvocation.MyCommand.Path

$env:JS_RETRIEVAL_TRANSPORT = 'http'
$env:JS_RETRIEVAL_HOST = '192.168.254.1'   # VMnet8 适配器 IP；改动网段时同步改
$env:JS_RETRIEVAL_PORT = '8765'

# venv 里 js_retrieval 是 editable 安装, `python -m` 本就任意 cwd 可跑;
# Set-Location 是保险带——即使 venv 重建时忘掉 -e 也不静默变行为
# (data/roots 等数据路径在 config.py 已锚定项目根, 不受 cwd 影响)
Set-Location $here
& (Join-Path $here '.venv\Scripts\python.exe') -m js_retrieval.server
