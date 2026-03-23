# switch-env.ps1 -- merge .env.shared and .env.<env> into .env
#
# Usage:
#   .\switch-env.ps1 dev
#   .\switch-env.ps1 prod
#   .\switch-env.ps1 stg

param (
    [string]$Env
)

$Valid = @("dev", "stg", "prod")

if ($Env -notin $Valid) {
    Write-Error "Usage: .\switch-env.ps1 <env>  (env must be one of: $($Valid -join ', '))"
    exit 1
}

$Shared = ".env.shared"
$EnvFile = ".env.$Env"
$Output = ".env"

foreach ($File in @($Shared, $EnvFile)) {
    if (-not (Test-Path $File)) {
        Write-Error "Required file not found: $File"
        exit 1
    }
}

Get-Content $Shared, $EnvFile | Set-Content $Output

Write-Host "Switched to $Env environment. ($Shared + $EnvFile -> $Output)"
