<#
.SYNOPSIS
  Set up TravelinEU on Windows: Python environment, skill links and MCP registration for
  Claude Code and Codex.

.DESCRIPTION
  Safe to re-run. After moving or renaming this folder, close Claude and Codex, then run it
  again from the new location: it points both clients at the new path.

  powershell -NoProfile -ExecutionPolicy Bypass -File scripts\install.ps1
#>
param([switch]$SkipClaude, [switch]$SkipCodex)
$ErrorActionPreference = 'Stop'

$repo = Split-Path -Parent $PSScriptRoot
$python = Join-Path $repo '.venv\Scripts\python.exe'
$server = Join-Path $repo 'server\server.py'
$skill = Join-Path $repo 'skill'
$skillName = 'travel-local-systems'
$mcpName = 'travel'

Write-Host "TravelinEU at $repo"

# 1. Python environment
if (-not (Test-Path $python)) {
    Write-Host 'Creating .venv'
    & python -m venv (Join-Path $repo '.venv')
    if ($LASTEXITCODE) { throw 'python -m venv failed; install Python 3.10+ first' }
}
& $python -m pip install --disable-pip-version-check -q -r (Join-Path $repo 'requirements.txt')
if ($LASTEXITCODE) { throw 'pip install failed' }
& $python -X utf8 -c "import sys; sys.path.insert(0, r'$repo\server'); import server; print('server imports ok')"
if ($LASTEXITCODE) { throw 'server does not import' }

# Optional: compile the tour search if Visual Studio's C++ tools are installed. Without them
# plan_tour uses the same search in Python, which is fine for small tours only.
& $python -X utf8 (Join-Path $repo 'server\tour.py')
if ($LASTEXITCODE) { Write-Warning 'C++ tour search not built; plan_tour falls back to Python' }

# 2. Personal profile: never committed; start from the template on first install
$profileFile = Join-Path $skill 'profile.md'
if (-not (Test-Path $profileFile)) {
    Copy-Item (Join-Path $skill 'profile.example.md') $profileFile
    Write-Host "Created $profileFile from the template: fill it in (home base, interests, food, budget)."
}

# 3. Skill links: a junction per client, so both read this repo's skill folder
function Set-SkillLink([string]$root) {
    if (-not (Test-Path (Split-Path -Parent $root))) { return }
    if (-not (Test-Path $root)) { New-Item -ItemType Directory -Path $root | Out-Null }
    $link = Join-Path $root $skillName
    # List the parent so a junction left dangling by a rename is found too.
    $entry = Get-ChildItem -LiteralPath $root -Force | Where-Object { $_.Name -eq $skillName }
    if ($entry) {
        if (-not ($entry.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
            Write-Warning "$link is a real folder, not a link; left untouched"
            return
        }
        cmd /c rmdir "$link" | Out-Null   # removes the link only, never its target
    }
    New-Item -ItemType Junction -Path $link -Target $skill | Out-Null
    Write-Host "skill linked: $link"
}
Set-SkillLink (Join-Path $HOME '.claude\skills')
Set-SkillLink (Join-Path $HOME '.codex\skills')

# 4. Claude Code (user scope)
function Find-Claude {
    $cmd = Get-Command claude -ErrorAction SilentlyContinue
    if ($cmd) { return $cmd.Source }
    $hit = Get-ChildItem "$env:LOCALAPPDATA\Claude-Data\*\claude-code\*\*\claude.exe" -ErrorAction SilentlyContinue |
        Sort-Object LastWriteTime -Descending | Select-Object -First 1
    if ($hit) { return $hit.FullName }
}
if (-not $SkipClaude) {
    $claude = Find-Claude
    if ($claude) {
        & $claude mcp remove $mcpName -s user 2>$null | Out-Null
        & $claude mcp add --scope user $mcpName -- $python -X utf8 $server
    } else {
        Write-Warning "Claude Code CLI not found. Register by hand:"
        Write-Host "  claude mcp add --scope user $mcpName -- `"$python`" -X utf8 `"$server`""
    }
}

# 5. Codex
function Find-Codex {
    $cmd = Get-Command codex -ErrorAction SilentlyContinue
    if ($cmd) { return $cmd.Source }
    $pkg = Get-AppxPackage -Name 'OpenAI.Codex' -ErrorAction SilentlyContinue |
        Sort-Object Version -Descending | Select-Object -First 1
    if ($pkg) {
        $exe = Join-Path $pkg.InstallLocation 'app\resources\codex.exe'
        if (Test-Path $exe) { return $exe }
    }
}
if (-not $SkipCodex) {
    $codex = Find-Codex
    $config = Join-Path $HOME '.codex\config.toml'
    if ($codex) {
        if (Test-Path $config) { Copy-Item $config "$config.bak-travelineu" -Force }
        & $codex mcp remove $mcpName 2>$null | Out-Null
        & $codex mcp add $mcpName -- $python -X utf8 $server
        # Flight grids and busy Overpass mirrors can outlast Codex's default 60 s tool timeout.
        $text = [IO.File]::ReadAllText($config)
        $header = "[mcp_servers.$mcpName]"
        if ($text.Contains($header) -and -not ($text -match "(?s)\[mcp_servers\.$mcpName\][^\[]*tool_timeout_sec")) {
            $text = $text.Replace($header, "$header`nstartup_timeout_sec = 30`ntool_timeout_sec = 300")
            [IO.File]::WriteAllText($config, $text, (New-Object Text.UTF8Encoding $false))
        }
        & $codex mcp get $mcpName
    } else {
        Write-Warning "Codex CLI not found. Add this to $config by hand:"
        Write-Host "  [mcp_servers.$mcpName]"
        Write-Host "  command = '$python'"
        Write-Host "  args = [`"-X`", `"utf8`", '$server']"
        Write-Host "  tool_timeout_sec = 300"
    }
}

Write-Host 'Done. Start a new Claude or Codex session to load the skill and the travel tools.'
