# Optional Task Scheduler action; this script does not register a task.
$ErrorActionPreference = 'Stop'
& wsl.exe -d Ubuntu -- bash -lc 'cd ~/game-data-platform && exec bash scripts/collect-at-login.sh'
exit $LASTEXITCODE
