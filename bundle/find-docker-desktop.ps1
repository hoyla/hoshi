# Locate an installed Docker Desktop for both the installer and the launcher.
# A fresh install may not yet have put the CLI on this process's PATH.
foreach ($directory in @(
  (Join-Path $env:LOCALAPPDATA 'Programs\DockerDesktop'),
  (Join-Path $env:ProgramFiles 'Docker\Docker')
)) {
  $app = Join-Path $directory 'Docker Desktop.exe'
  if ([System.IO.File]::Exists($app)) {
    $bin = Join-Path $directory 'resources\bin'
    if (-not (Get-Command docker -ErrorAction SilentlyContinue) -and
        [System.IO.File]::Exists((Join-Path $bin 'docker.exe'))) {
      $env:PATH = "$bin;$env:PATH"
    }
    return $app
  }
}
