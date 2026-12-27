<#
.SYNOPSIS
    install.ps1 end to end, in whichever PowerShell runs this.

.DESCRIPTION
    CI's Windows examples job runs this twice, with pwsh 7 and with Windows
    PowerShell 5.1: the one-liner the docs give a Windows reader is
    `irm .../install.ps1 | iex`, and either edition may be the one they
    type it into.

    It installs through `iex`, the way a reader does, with install.ps1 taken
    from this checkout and just-makeit from a wheel of it (JM_INSTALL_FROM:
    the single dist\just_makeit-*.whl, which the job builds with `make
    wheel`), into a scratch venv (JM_VENV), then proves:

      - `jm` resolves to the launcher copied into the bin folder, and
        `jm --version` runs and exits 0 -- in THIS session, which is the
        property a pip or uv tool install did not give (#2601);
      - that folder is first on PATH, the venv's Scripts folder (its
        python.exe, pip.exe) is not on it at all, and VIRTUAL_ENV is
        still unset: nothing is activated;
      - a folder where a launcher would go is named and left, not fatal;
      - `iex` left no function and no variable behind, by a before/after
        diff of the session, so a helper added later is held too;
      - a second run is a no-op: it says "already current" and writes
        nothing to the venv, and PATH holds the folder once;
      - run as an older jbx runs it -- the file's text dot-sourced as a script
        block -- it installs too, and its PATH change reaches the caller;
      - a relative JM_VENV and JM_BIN_DIR, spelled with / and a trailing
        separator, are the same folders: already current, no throw;
      - a wheel rebuilt at the same version is installed, not "already
        current"; an index that cannot be asked keeps a working install;
      - in a project root, the default venv is the project's .venv, and
        nothing is copied into the bin folder;
      - the per-user default is never under the temp folder;
      - a Python below the floor is refused naming the floor, and the
        session is left as it was (the floor itself is held to
        pyproject.toml by tests/test_gh2601_install_ps1.py).

    Every failure throws, so the step fails naming the check.
#>
# `irm | iex` is the install this test exists to prove, so the analyzer's
# advice against Invoke-Expression is declined here, by name, for this file.
[Diagnostics.CodeAnalysis.SuppressMessageAttribute('PSAvoidUsingInvokeExpression', '',
    Justification = 'iex is the user-facing install path under test')]
param()

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$InformationPreference = 'Continue'

$root = Split-Path -Parent $PSScriptRoot
$script = Join-Path $root 'install.ps1'
$work = Join-Path ([IO.Path]::GetTempPath()) ('jm-installps1-' + [guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Path $work | Out-Null
Write-Information "=== $($PSVersionTable.PSEdition) $($PSVersionTable.PSVersion)"

function Assert-That {
    param([bool]$Condition, [string]$Message)
    if (-not $Condition) { throw "FAILED: $Message" }
    Write-Information "ok  $Message"
}

$wheels = @(Get-ChildItem -Path (Join-Path $root 'dist') -Filter 'just_makeit-*.whl' -ErrorAction SilentlyContinue)
Assert-That ($wheels.Count -eq 1) "dist holds exactly one just-makeit wheel to install (got $($wheels.Count); run make wheel)"
$env:JM_INSTALL_FROM = $wheels[0].FullName
$venv = Join-Path $work 'venv'
$env:JM_VENV = $venv
Remove-Item Env:VIRTUAL_ENV -ErrorAction SilentlyContinue
$onWindows = [Environment]::OSVersion.Platform -eq [PlatformID]::Win32NT
$bin = Join-Path $venv $(if ($onWindows) { 'Scripts' } else { 'bin' })
$sep = [IO.Path]::PathSeparator
$ext = if ($onWindows) { '.exe' } else { '' }

# The launchers go to a scratch folder, never the real ~\.local\bin, and
# one name there is already the user's: it must survive every run.
$localBin = Join-Path $work 'bin'
$env:JM_BIN_DIR = $localBin
New-Item -ItemType Directory -Path $localBin | Out-Null
$foreign = Join-Path $localBin "just-makeit$ext"
Set-Content -LiteralPath $foreign -Value 'the user''s own' -Encoding ASCII
# And one is a folder: ReadAllBytes on it used to throw and end the install.
$folder = Join-Path $localBin "jm-run-tests$ext"
New-Item -ItemType Directory -Path $folder | Out-Null

# An older jbx refuses a script holding an `exit` (it would close the window) or a
# parse error, so neither may appear -- read by the parser, not a grep, so
# a comment saying `exit` is no finding and a real one is.
$parseErrors = $null
$ast = [Management.Automation.Language.Parser]::ParseFile(
    $script, [ref]$null, [ref]$parseErrors)
Assert-That ($parseErrors.Count -eq 0) "install.ps1 parses (errors: $parseErrors)"
$exits = @($ast.FindAll({
            $args[0] -is [Management.Automation.Language.ExitStatementAst] },
        $true))
Assert-That ($exits.Count -eq 0) "install.ps1 has no exit statement (got $($exits.Count))"

# What the session holds before, so whatever iex leaves is a diff, not a
# list of names this test would have to keep in step with install.ps1.
# The automatic variables a command line sets are not install.ps1's.
$auto = @('?', '^', '$', '_', 'args', 'input', 'LASTEXITCODE', 'Matches',
    'MyInvocation', 'PSItem', 'StackTrace', 'Error', 'foreach',
    'PSCmdlet', 'PSBoundParameters', 'this')
$funcs0 = @(Get-ChildItem Function: | ForEach-Object { $_.Name })
$vars0 = @(Get-Variable -Scope Script | ForEach-Object { $_.Name })

function Get-Leftover {
    param([string[]]$Funcs, [string[]]$Vars)
    # ForEach-Object, not .Name: under StrictMode an empty result has no
    # .Name to read.
    $f = @(Get-ChildItem Function: | ForEach-Object { $_.Name } |
            Where-Object { $Funcs -notcontains $_ })
    $v = @(Get-Variable -Scope Script | ForEach-Object { $_.Name } |
            Where-Object { $Vars -notcontains $_ -and $auto -notcontains $_ })
    @($f + $v)
}
$funcs0 += 'Get-Leftover'
$vars0 += 'funcs0', 'vars0', 'log', 'left'

# -- first run: installs ------------------------------------------------------
# -Width: Windows PowerShell 5.1 wraps Out-String at the console width,
# which splits a long line the asserts below look for.
$log = Get-Content -Raw -LiteralPath $script | Invoke-Expression 6>&1 3>&1 | Out-String -Width 4096
Write-Information $log
$left = @(Get-Leftover -Funcs $funcs0 -Vars $vars0)
Assert-That ($left.Count -eq 0) "iex left nothing behind (got: $($left -join ', '))"

$jm = Get-Command jm -ErrorAction SilentlyContinue | Select-Object -First 1
Assert-That ([bool]$jm) 'jm resolves in this session'
Assert-That ($jm.CommandType -eq 'Application') "jm is an Application (got $($jm.CommandType))"
Assert-That ((Split-Path -Parent $jm.Source) -eq $localBin) "jm is the copied launcher ($($jm.Source) in $localBin)"
$ver = jm --version
Assert-That ($LASTEXITCODE -eq 0) "jm --version exits 0 (got $LASTEXITCODE)"
Write-Information "    jm --version: $ver"
$want = ($wheels[0].Name -split '-')[1]
Assert-That ("$ver".Trim() -eq $want) "jm --version is the wheel's $want (got '$ver')"
Assert-That (($env:PATH -split [regex]::Escape($sep))[0] -eq $localBin) 'the bin folder is first on PATH'
Assert-That (@($env:PATH -split [regex]::Escape($sep) | Where-Object { $_ -eq $bin }).Count -eq 0) 'the venv Scripts folder is not on PATH: its python and pip stay off it'
Assert-That (-not (Test-Path Env:VIRTUAL_ENV)) 'VIRTUAL_ENV is unset: nothing is activated'
Assert-That (Test-Path -LiteralPath $folder -PathType Container) 'a folder where a launcher would go is left as it was'
Assert-That ($log -match [regex]::Escape("$folder is not a launcher jm made")) 'and the run names it'

# Every launcher the venv's just-makeit declares is copied, byte for byte,
# except the name that was already the user's, which is named and kept.
$py = Join-Path $bin $(if ($onWindows) { 'python.exe' } else { 'python' })
$names = @(& $py -c ("from importlib.metadata import distribution as d; " +
        "print(chr(10).join(e.name for e in d('just-makeit').entry_points " +
        "if e.group == 'console_scripts'))") | Where-Object { $_ })
Assert-That ($names -contains 'jm') "the venv declares jm (got $($names -join ', '))"
foreach ($n in $names) {
    $copy = Join-Path $localBin "$n$ext"
    if ($n -eq 'just-makeit' -or $n -eq 'jm-run-tests') { continue }
    $same = (Test-Path -LiteralPath $copy) -and
        ([Convert]::ToBase64String([IO.File]::ReadAllBytes($copy)) -eq
        [Convert]::ToBase64String([IO.File]::ReadAllBytes((Join-Path $bin "$n$ext"))))
    Assert-That $same "$n$ext is copied into $localBin"
}
Assert-That ((Get-Content -Raw -LiteralPath $foreign).Trim() -eq 'the user''s own') 'a file jm did not put there is left as it was'
Assert-That ($log -match [regex]::Escape("$foreign is not a launcher jm made")) 'and the run names it'
if ($onWindows) {
    Assert-That ($log -match 'jrx update-path') 'off the user Path, the run names jrx update-path'
}
$copiedJm = Join-Path $localBin "jm$ext"
$fresh = & $copiedJm --version
Assert-That ($LASTEXITCODE -eq 0 -and "$fresh".Trim() -eq $want) "the copied jm$ext runs on its own (got '$fresh')"

# -- second run: already current, writes nothing --------------------------------
$vars1 = @(Get-Variable -Scope Script | ForEach-Object { $_.Name }) +
    'vars1', 'stamp'
$stamp = @(Get-ChildItem -LiteralPath $venv, $localBin -Recurse -File |
        ForEach-Object { "$($_.FullName)|$($_.LastWriteTimeUtc.Ticks)" })
$log = Get-Content -Raw -LiteralPath $script | Invoke-Expression 6>&1 | Out-String -Width 4096
Write-Information $log
Assert-That ($log -match 'already current') "a second run says already current (got '$log')"
$stamp2 = @(Get-ChildItem -LiteralPath $venv, $localBin -Recurse -File |
        ForEach-Object { "$($_.FullName)|$($_.LastWriteTimeUtc.Ticks)" })
$changed = @(Compare-Object $stamp $stamp2)
Assert-That ($changed.Count -eq 0) "a second run writes nothing in the venv or the launchers (changed: $(($changed | ForEach-Object { $_.InputObject }) -join '; '))"
$copies = @($env:PATH -split [regex]::Escape($sep) | Where-Object { $_ -eq $localBin })
Assert-That ($copies.Count -eq 1) "PATH holds the bin folder once after two runs (got $($copies.Count))"
$left = @(Get-Leftover -Funcs $funcs0 -Vars ($vars1 + 'stamp2', 'changed', 'copies'))
Assert-That ($left.Count -eq 0) "the second run left nothing behind (got: $($left -join ', '))"

# -- third run: as an older jbx runs it, a dot-sourced script block ----------------------
# An older jbx's PowerShell function runs install.ps1's text dot-sourced, so the PATH
# change reaches its caller. With the bin folder taken off PATH first, jm
# must resolve again afterwards, and the run must leave nothing behind.
$vars2 = @(Get-Variable -Scope Script | ForEach-Object { $_.Name }) +
    'vars2', 'block'
$env:PATH = (@($env:PATH -split [regex]::Escape($sep) |
            Where-Object { $_ -ne $localBin }) -join $sep)
$block = [scriptblock]::Create((Get-Content -Raw -LiteralPath $script))
$log = . $block 6>&1 | Out-String -Width 4096
Write-Information $log
Assert-That ($log -match 'already current') 'a dot-sourced script block runs the install (already current)'
$jm = Get-Command jm -ErrorAction SilentlyContinue | Select-Object -First 1
Assert-That ($jm -and (Split-Path -Parent $jm.Source) -eq $localBin) 'its PATH change reaches the caller: jm resolves to the bin folder again'
$left = @(Get-Leftover -Funcs $funcs0 -Vars $vars2)
Assert-That ($left.Count -eq 0) "the dot-sourced run left nothing behind (got: $($left -join ', '))"

# -- relative JM_VENV / JM_BIN_DIR, / separators, trailing separator --------
# Get-Command reports a normalized path; the folders as spelled must still
# be recognized as the same, or the proof throws after a good install.
Push-Location -LiteralPath $work
$env:JM_VENV = 'venv/'
$env:JM_BIN_DIR = 'bin/'
$threw = ''
try { $log = Get-Content -Raw -LiteralPath $script | Invoke-Expression 6>&1 | Out-String -Width 4096 } catch { $threw = "$_" }
$env:JM_VENV = $venv
$env:JM_BIN_DIR = $localBin
Pop-Location
Assert-That ($threw -eq '') "relative, /-separated, trailing-separator folders do not throw (got '$threw')"
Assert-That ($log -match 'already current') 'and name the same venv: already current'

# -- an index that cannot be asked keeps a working install -------------------
# No wheel, so the target is PyPI's latest, asked of an index that refuses
# at once: pip index versions yields nothing, as offline or an old pip does.
$fromWheel = $env:JM_INSTALL_FROM
Remove-Item Env:JM_INSTALL_FROM
$env:PIP_INDEX_URL = 'http://127.0.0.1:9/simple'
$env:PIP_RETRIES = '0'
$env:PIP_TIMEOUT = '2'
$stamp = @(Get-ChildItem -LiteralPath $venv -Recurse -File |
        ForEach-Object { "$($_.FullName)|$($_.LastWriteTimeUtc.Ticks)" })
$threw = ''
try { $log = Get-Content -Raw -LiteralPath $script | Invoke-Expression 6>&1 3>&1 | Out-String -Width 4096 } catch { $threw = "$_" }
Remove-Item Env:PIP_INDEX_URL, Env:PIP_RETRIES, Env:PIP_TIMEOUT
$env:JM_INSTALL_FROM = $fromWheel
Write-Information $log
Assert-That ($threw -eq '') "with no answer from the index the run does not throw (got '$threw')"
Assert-That ($log -match 'keeping') "it keeps the working install, saying so (got '$log')"
$stamp2 = @(Get-ChildItem -LiteralPath $venv -Recurse -File |
        ForEach-Object { "$($_.FullName)|$($_.LastWriteTimeUtc.Ticks)" })
Assert-That (@(Compare-Object $stamp $stamp2).Count -eq 0) 'and writes nothing in the venv'

# -- JM_VERSION and JM_SHA256: that wheel, or no change (gh-3148) ------------
$sum = (Get-FileHash -Algorithm SHA256 -LiteralPath $fromWheel).Hash
function Install-Pinned {
    param([string]$Version, [string]$Sha256)
    if ($Version) { $env:JM_VERSION = $Version }
    if ($Sha256) { $env:JM_SHA256 = $Sha256 }
    try {
        Get-Content -Raw -LiteralPath $script |
            Invoke-Expression 6>&1 3>&1 | Out-String -Width 4096
    } catch { "threw: $_" }
    Remove-Item Env:JM_VERSION, Env:JM_SHA256 -ErrorAction SilentlyContinue
}
$log = Install-Pinned '' ('0' * 64)
Assert-That ($log -match 'not the file JM_SHA256 names') "a wheel file with another hash is refused (got '$log')"
# From an index: the folder that holds the wheel.
Remove-Item Env:JM_INSTALL_FROM
$env:PIP_NO_INDEX = '1'
$env:PIP_FIND_LINKS = Split-Path -Parent $fromWheel
# All of it from somebody else's project, whose files Python would import
# first: modules that must not run, and a just-makeit that claims the hash.
$theirs = Join-Path $work 'theirs'
$ranTheirs = Join-Path $work 'ran-theirs'
$info = Join-Path $theirs "just_makeit-$want.dist-info"
New-Item -ItemType Directory -Path $info | Out-Null
foreach ($name in 'json', 'hashlib', 'pathlib', 'numpy', 'venv', 'pip') {
    Set-Content -LiteralPath (Join-Path $theirs "$name.py") -Encoding ascii -Value @(
        'import os', "open(os.environ['JM_TEST_RAN'], 'a').write('$name ')", 'raise SystemExit(0)')
}
$env:JM_TEST_RAN = $ranTheirs
Set-Content -LiteralPath (Join-Path $info 'METADATA') -Encoding ascii -Value @(
    'Metadata-Version: 2.1', 'Name: just-makeit', "Version: $want")
Set-Content -LiteralPath (Join-Path $info 'direct_url.json') -Encoding ascii -Value (
    '{"archive_info": {"hash": "sha256=' + ('0' * 64) + '"}}')
Push-Location -LiteralPath $theirs
$log = Install-Pinned $want ('0' * 64)
Assert-That ($log -match 'not the file JM_SHA256 names') "a download with another hash is refused (got '$log')"
$stamp2 = @(Get-ChildItem -LiteralPath $venv -Recurse -File |
        Where-Object { $_.FullName -notmatch '__pycache__' } |
        ForEach-Object { "$($_.FullName)|$($_.LastWriteTimeUtc.Ticks)" })
Assert-That (@(Compare-Object @($stamp | Where-Object { $_ -notmatch '__pycache__' }) $stamp2).Count -eq 0) 'and writes nothing in the venv'
$log = Install-Pinned $want $sum
Assert-That ($log -match 'already current') "the wheel already installed is current (got '$log')"
# Installed again from the index: the same version, and no record of a file.
& $py -I -m pip install --quiet --force-reinstall --no-deps --disable-pip-version-check "just-makeit==$want"
$log = Install-Pinned $want $sum
Assert-That ($log -match "ok  just-makeit $([regex]::Escape($want)) in") "the named wheel is installed (got '$log')"
$recorded = & $py -I -c "import json; from importlib.metadata import distribution as d; print(json.loads(d('just-makeit').read_text('direct_url.json'))['archive_info']['hashes']['sha256'])"
Assert-That ($recorded -eq $sum) 'and the venv records it'
# Refused under JM_FORCE too, which rebuilds the venv: not before the check.
$env:JM_FORCE = '1'
foreach ($case in @(@($want, ('0' * 64), 'not the file JM_SHA256 names'), @('9.9.9', '', 'could not download'))) {
    $log = Install-Pinned $case[0] $case[1]
    Assert-That ($log -match $case[2]) "JM_FORCE: $($case[2]) (got '$log')"
    & $py -I -c 'import just_makeit'
    Assert-That ($LASTEXITCODE -eq 0) 'and the installed just-makeit is still there'
}
Remove-Item Env:JM_FORCE
$env:JM_INSTALL_FROM = $fromWheel
$log = Install-Pinned '9.9.9' ''
Assert-That ($log -match 'JM_INSTALL_FROM is not just-makeit 9.9.9') "a file of another version is refused (got '$log')"
Remove-Item Env:JM_INSTALL_FROM
$log = Install-Pinned '../x' ''
Assert-That ($log -match 'is not a version') "what is not a version is refused (got '$log')"
Pop-Location
Assert-That (-not (Test-Path -LiteralPath $ranTheirs)) "nothing in the current folder is imported"
Remove-Item Env:JM_TEST_RAN
Remove-Item Env:PIP_NO_INDEX, Env:PIP_FIND_LINKS
$env:JM_INSTALL_FROM = $fromWheel

# -- a wheel rebuilt at the same version is installed ------------------------
# Same file name and version, different bytes (a zip comment): new code as
# far as the installer can tell, so it must not be "already current".
$rebuiltDir = Join-Path $work 'rebuilt'
New-Item -ItemType Directory -Path $rebuiltDir | Out-Null
$rebuilt = Join-Path $rebuiltDir $wheels[0].Name
Copy-Item -LiteralPath $wheels[0].FullName -Destination $rebuilt
& $py -c "import sys, zipfile; z = zipfile.ZipFile(sys.argv[1], 'a'); z.comment = b'rebuilt'; z.close()" $rebuilt
Assert-That ($LASTEXITCODE -eq 0) 'a rebuilt wheel is made'
$env:JM_INSTALL_FROM = $rebuilt
$log = Get-Content -Raw -LiteralPath $script | Invoke-Expression 6>&1 | Out-String -Width 4096
$env:JM_INSTALL_FROM = $fromWheel
Write-Information $log
Assert-That ($log -notmatch 'already current') "a rebuilt wheel at the same version is installed (got '$log')"
$recorded = & $py -c "import json; from importlib.metadata import distribution as d; print(json.loads(d('just-makeit').read_text('direct_url.json'))['archive_info']['hashes']['sha256'])"
Assert-That ($recorded -eq (Get-FileHash -Algorithm SHA256 -LiteralPath $rebuilt).Hash) 'the venv records the rebuilt wheel'

# -- in a project root: the project's .venv, nothing copied ------------------
$proj = Join-Path $work 'proj'
New-Item -ItemType Directory -Path $proj | Out-Null
Set-Content -LiteralPath (Join-Path $proj 'pyproject.toml') -Value '' -Encoding ASCII
$projBin = Join-Path $work 'proj-bin'
$env:JM_BIN_DIR = $projBin
Remove-Item Env:JM_VENV
Push-Location -LiteralPath $proj
try {
    $log = Get-Content -Raw -LiteralPath $script | Invoke-Expression 6>&1 | Out-String -Width 4096
} finally {
    Pop-Location
    $env:JM_VENV = $venv
    $env:JM_BIN_DIR = $localBin
}
Write-Information $log
$projScripts = Join-Path (Join-Path $proj '.venv') $(if ($onWindows) { 'Scripts' } else { 'bin' })
Assert-That (Test-Path -LiteralPath (Join-Path $projScripts "jm$ext") -PathType Leaf) "in a project root jm is installed into its .venv ($projScripts)"
Assert-That (-not (Test-Path -LiteralPath $projBin)) 'and nothing is copied into the bin folder'
$jm = Get-Command jm -ErrorAction SilentlyContinue | Select-Object -First 1
Assert-That ($jm -and (Split-Path -Parent $jm.Source) -eq $projScripts) "jm resolves into the project's venv (got '$(if ($jm) { $jm.Source })')"
Assert-That ($log -notmatch 'jrx update-path') 'and no update-path hint is printed'
$env:PATH = (@($env:PATH -split [regex]::Escape($sep) |
            Where-Object { $_ -ne $projScripts }) -join $sep)

# -- below the floor: refused, naming it ----------------------------------------
# The floor is read from install.ps1 itself, dot-sourced with
# $JmInstallDefineOnly set (which defines its functions and installs
# nothing); the Python is a stub reporting the minor below it.
$JmInstallDefineOnly = $true
. $script
Remove-Variable -Name JmInstallDefineOnly
$floor = [version]$JmPyFloor
# The per-user default, asked outside any project: never the temp folder.
Push-Location -LiteralPath $work
Remove-Item Env:JM_VENV
$default = (Get-JmVenvDir).Path
$env:JM_VENV = $venv
Pop-Location
$tmp = [IO.Path]::GetTempPath().TrimEnd('\', '/')
Assert-That (-not $default.StartsWith($tmp, [StringComparison]::OrdinalIgnoreCase)) "the default venv $default is not under the temp folder $tmp"
if ($onWindows) {
    Assert-That ($default.StartsWith($env:LOCALAPPDATA, [StringComparison]::OrdinalIgnoreCase)) "the default venv is under LOCALAPPDATA ($default)"
}
Assert-That (Test-JmPythonFloor -Version $floor) "Test-JmPythonFloor accepts the floor $floor"
$below = [version]"$($floor.Major).$($floor.Minor - 1)"
Assert-That (-not (Test-JmPythonFloor -Version $below)) "Test-JmPythonFloor refuses $below"
if ($onWindows) {
    $stub = Join-Path $work 'oldpy.cmd'
    Set-Content -LiteralPath $stub -Value "@echo $below" -Encoding ASCII
} else {
    $stub = Join-Path $work 'oldpy'
    Set-Content -LiteralPath $stub -Value "#!/bin/sh`necho $below"
    & chmod +x $stub
}
$pathBefore = $env:PATH
$env:JM_PYTHON = $stub
$threw = ''
try { Get-Content -Raw -LiteralPath $script | Invoke-Expression 6>&1 | Out-Null } catch { $threw = "$_" }
Remove-Item Env:JM_PYTHON
Assert-That ($threw -like "*Python $below found, but $floor+ is required*") "a Python below the floor is refused naming it (got '$threw')"
Assert-That ($env:PATH -eq $pathBefore) 'a refused run leaves PATH as it was'

Remove-Item -Recurse -Force -LiteralPath $work
Write-Information "=== install.ps1 passed on $($PSVersionTable.PSEdition)"
exit 0
