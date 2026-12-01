param([Parameter(Mandatory=$true)][string]$Wheel)
$ErrorActionPreference = 'Stop'
$root = Join-Path $PWD '.tmp'
$runtime = Join-Path $root 'windows-runtime'
if (Test-Path $runtime) { throw 'Use an empty .tmp/windows-runtime directory for each build.' }
$archive = Join-Path $root 'python-embed.zip'
$pythonVersion = '3.13.12'
Invoke-WebRequest "https://www.python.org/ftp/python/$pythonVersion/python-$pythonVersion-embed-amd64.zip" -OutFile $archive
Expand-Archive $archive $runtime
uv pip install --python 3.13 --target "$runtime/site-packages" $Wheel
if ($LASTEXITCODE) { exit $LASTEXITCODE }
& "$runtime/python.exe" packaging/ripgrep.py "$runtime/tools"
if ($LASTEXITCODE) { exit $LASTEXITCODE }
Add-Content (Get-ChildItem "$runtime/python*._pth").FullName 'site-packages'
& "$runtime/python.exe" -m praxis2 --version
if ($LASTEXITCODE) { exit $LASTEXITCODE }
$wheelName = Split-Path $Wheel -Leaf
$version = $wheelName.Split('-')[1]
& "${env:ProgramFiles(x86)}\Inno Setup 6\ISCC.exe" "/DVersion=$version" packaging/windows.iss
if ($LASTEXITCODE) { exit $LASTEXITCODE }
$installer = Join-Path $root "release/Praxis2-$version-Windows-x64-Setup.exe"
$installed = Join-Path $root 'installer smoke'
$setup = Start-Process -FilePath $installer -ArgumentList "/VERYSILENT /SUPPRESSMSGBOXES /NORESTART /NOICONS /DIR=`"$installed`"" -Wait -PassThru
if ($setup.ExitCode) { exit $setup.ExitCode }
try {
    uv run --no-project --python 3.13 python packaging/smoke.py $Wheel "$installed/python.exe"
    if ($LASTEXITCODE) { throw 'Installed artifact smoke test failed.' }
} finally {
    $uninstall = Start-Process -FilePath "$installed/unins000.exe" -ArgumentList '/VERYSILENT /SUPPRESSMSGBOXES /NORESTART' -Wait -PassThru
    if ($uninstall.ExitCode) { throw 'Uninstall failed.' }
}
