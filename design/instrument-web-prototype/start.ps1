$ErrorActionPreference = 'Stop'
Push-Location $PSScriptRoot
try {
    $nodeCommand = Get-Command node -ErrorAction SilentlyContinue
    if (-not $nodeCommand) {
        throw 'Node.js 22.12+ is required. Install Node.js, reopen PowerShell, and run this script again.'
    }
    $nodePath = $nodeCommand.Source
    if (-not (Test-Path -LiteralPath 'node_modules/vite/bin/vite.js')) {
        $pnpmCommand = Get-Command pnpm -ErrorAction SilentlyContinue
        if ($pnpmCommand) {
            & $pnpmCommand.Source install --frozen-lockfile
        } else {
            $npxCommand = Get-Command npx.cmd -ErrorAction SilentlyContinue
            if ($npxCommand) {
                & $npxCommand.Source pnpm install --frozen-lockfile
            } else {
                throw 'pnpm (or Node.js with npx) is required to install frontend dependencies using pnpm-lock.yaml. Run "npm install -g pnpm" or use npx.'
            }
        }
        if ($LASTEXITCODE -ne 0) { throw 'Dependency installation failed.' }
    }
    & $nodePath 'node_modules/vite/bin/vite.js' --host 127.0.0.1
} finally {
    Pop-Location
}
