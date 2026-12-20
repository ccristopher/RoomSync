param(
    [string]$Python = "python",
    [string]$Iscc = "ISCC.exe"
)

$ErrorActionPreference = "Stop"
$PSNativeCommandUseErrorActionPreference = $true
$root = Split-Path -Parent $PSScriptRoot
$runtimeVersion = "3.14.3"
$runtime = Join-Path $root "dist/installer-runtime"
$inputs = Join-Path $root "dist/installer-inputs"
$constraints = Join-Path $PSScriptRoot "constraints.txt"

Push-Location $root
try {
    $version = & $Python -c "import platform, struct; print(platform.python_version(), struct.calcsize('P') * 8)"
    if ($version -ne "$runtimeVersion 64") {
        throw "Build with Python $runtimeVersion x64. Pass its executable with -Python."
    }
    if (-not (Test-Path (Join-Path $root "roomsync/_ui/index.html"))) {
        throw "UI bundle missing. Run 'pnpm --dir ui install --frozen-lockfile && pnpm --dir ui run build' first."
    }
    if (Test-Path $runtime) {
        throw "Move the previous staging directory out of dist/installer-runtime before rebuilding."
    }
    New-Item -ItemType Directory -Force $inputs | Out-Null
    $archive = Join-Path $inputs "python-$runtimeVersion-embed-amd64.zip"
    if (-not (Test-Path $archive)) {
        Invoke-WebRequest "https://www.python.org/ftp/python/$runtimeVersion/python-$runtimeVersion-embed-amd64.zip" -OutFile $archive
    }
    if ((Get-FileHash -LiteralPath $archive -Algorithm SHA256).Hash -ne "AD4961A479DEDBEB7C7D113253F8DB1B1935586B73C27488712BEEC4F2C894E6") {
        throw "The Python runtime archive did not match the release checksum."
    }
    Expand-Archive -LiteralPath $archive -DestinationPath $runtime
    $libraries = Join-Path $runtime "Lib/site-packages"
    Add-Content -LiteralPath (Join-Path $runtime "python314._pth") -Value @("Lib/site-packages", "import site")
    & $Python -m pip wheel . --no-deps -w $inputs
    $appVersion = & $Python -c "import pathlib, tomllib; print(tomllib.loads(pathlib.Path('pyproject.toml').read_text(encoding='utf-8'))['project']['version'])"
    $wheel = (Resolve-Path (Join-Path $inputs "roomsync-$appVersion-py3-none-any.whl")).Path
    $ml = @("torch==2.11.0+cpu", "torchaudio==2.11.0+cpu", "beat-this==1.1.0")
    & $Python -m pip install --target $libraries --constraint $constraints --extra-index-url "https://download.pytorch.org/whl/cpu" "$($wheel)[ml]" @ml
    & (Join-Path $runtime "python.exe") -c "import beat_this.inference, roomsync.desktop.app, torchaudio, torch; assert torch.version.cuda is None"
    $bootstrap = Join-Path $root "dist/MicrosoftEdgeWebview2Setup.exe"
    Invoke-WebRequest "https://go.microsoft.com/fwlink/p/?LinkId=2124703" -OutFile $bootstrap
    $signature = Get-AuthenticodeSignature -LiteralPath $bootstrap
    if ($signature.Status -ne "Valid" -or $signature.SignerCertificate.Subject -notmatch "Microsoft Corporation") {
        throw "The WebView2 bootstrapper needs a valid Microsoft signature."
    }
    & $Iscc "/DAppVersion=$appVersion" (Join-Path $PSScriptRoot "RoomSync.iss")
}
finally {
    Pop-Location
}
