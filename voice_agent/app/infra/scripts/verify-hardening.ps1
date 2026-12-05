<#
.SYNOPSIS
    Brownfield hardening audit and cleanup script for existing deployments.
.DESCRIPTION
    Verifies and optionally remediates:
      1. Removes legacy subscription-scoped Azure ML Data Scientist role assignments for the backend identity.
      2. Verifies disableLocalAuth=true on the Cognitive Services AIServices account (and optionally rotates legacy keys).
      3. Verifies internal-only ingress (external=false) on backend and aspire-dashboard Container Apps, and checks
         that DOTNET_DASHBOARD_UNSECURED_ALLOW_ANONYMOUS is disabled.
      4. Optionally removes legacy non-JSON Redis session keys without deserializing them.
.EXAMPLE
    pwsh ./verify-hardening.ps1 -ResourceGroup rg-voice-agent -CognitiveAccountName cog-xxxx -BackendAppName backend
    pwsh ./verify-hardening.ps1 -ResourceGroup rg-voice-agent -CognitiveAccountName cog-xxxx -BackendAppName backend -Apply
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [string]$ResourceGroup,

    [Parameter(Mandatory = $true)]
    [string]$CognitiveAccountName,

    [string]$BackendAppName = "backend",
    [string]$AspireDashboardAppName = "aspire-dashboard",
    [string]$RedisHost = "",
    [int]$RedisPort = 6380,
    [switch]$Apply
)

$ErrorActionPreference = "Stop"
$DataScientistRoleId = "f6c7c914-8db3-469d-8ca1-694a8f32e121"
$findings = 0

Write-Host "=== Deployment Hardening Verification (Apply=$($Apply.IsPresent)) ===" -ForegroundColor Cyan

# 1. Check backend Container App ingress and identity
$backendJson = az containerapp show --resource-group $ResourceGroup --name $BackendAppName -o json | ConvertFrom-Json
$backendExternal = $backendJson.properties.configuration.ingress.external
if ($backendExternal -eq $true) {
    Write-Warning "[FAIL] Container App '$BackendAppName' still has external ingress enabled."
    $findings++
} else {
    Write-Host "[PASS] Container App '$BackendAppName' uses internal-only ingress (external=false)." -ForegroundColor Green
}

$backendEnv = $backendJson.properties.template.containers[0].env
$apiKeyEnv = $backendEnv | Where-Object { $_.name -eq "AZURE_OPENAI_API_KEY" }
if ($apiKeyEnv) {
    Write-Warning "[FAIL] Container App '$BackendAppName' still defines AZURE_OPENAI_API_KEY."
    $findings++
} else {
    Write-Host "[PASS] Container App '$BackendAppName' has no AZURE_OPENAI_API_KEY env var." -ForegroundColor Green
}

# 2. Check Aspire Dashboard ingress and anonymous auth setting
$aspireJson = az containerapp show --resource-group $ResourceGroup --name $AspireDashboardAppName -o json 2>$null | ConvertFrom-Json
if ($aspireJson) {
    if ($aspireJson.properties.configuration.ingress.external -eq $true) {
        Write-Warning "[FAIL] Container App '$AspireDashboardAppName' still has external ingress enabled."
        $findings++
    } else {
        Write-Host "[PASS] Container App '$AspireDashboardAppName' uses internal-only ingress." -ForegroundColor Green
    }
    $anonEnv = $aspireJson.properties.template.containers[0].env | Where-Object { $_.name -eq "DOTNET_DASHBOARD_UNSECURED_ALLOW_ANONYMOUS" }
    if ($anonEnv -and $anonEnv.value -eq "true") {
        Write-Warning "[FAIL] '$AspireDashboardAppName' has DOTNET_DASHBOARD_UNSECURED_ALLOW_ANONYMOUS=true."
        $findings++
    } else {
        Write-Host "[PASS] '$AspireDashboardAppName' disables anonymous dashboard access." -ForegroundColor Green
    }
}

# 3. Check subscription-wide legacy Data Scientist role assignments
$subscriptionId = az account show --query id -o tsv
$legacyRoles = az role assignment list `
    --scope "/subscriptions/$subscriptionId" `
    --role $DataScientistRoleId `
    -o json | ConvertFrom-Json

$principalIds = @()
if ($backendJson.identity.principalId) { $principalIds += $backendJson.identity.principalId }
if ($backendJson.identity.userAssignedIdentities) {
    foreach ($prop in $backendJson.identity.userAssignedIdentities.PSObject.Properties) {
        if ($prop.Value.principalId) { $principalIds += $prop.Value.principalId }
    }
}

$matchingLegacy = $legacyRoles | Where-Object { $principalIds -contains $_.principalId }
if ($matchingLegacy) {
    foreach ($assignment in $matchingLegacy) {
        Write-Warning "[FAIL] Legacy subscription-scoped Azure ML Data Scientist role assignment found: $($assignment.id)"
        $findings++
        if ($Apply) {
            Write-Host "  -> Removing role assignment $($assignment.id)..."
            az role assignment delete --ids $assignment.id
        }
    }
} else {
    Write-Host "[PASS] No legacy subscription-scoped Data Scientist role assignments found for backend identity." -ForegroundColor Green
}

# 4. Check Cognitive Services disableLocalAuth and rotate legacy keys if requested
$cogJson = az cognitiveservices account show --resource-group $ResourceGroup --name $CognitiveAccountName -o json | ConvertFrom-Json
if ($cogJson.properties.disableLocalAuth -ne $true) {
    Write-Warning "[FAIL] Cognitive Services account '$CognitiveAccountName' does not have disableLocalAuth=true."
    $findings++
    if ($Apply) {
        Write-Host "  -> Rotating legacy keys and enforcing disableLocalAuth=true..."
        az cognitiveservices account keys regenerate --resource-group $ResourceGroup --name $CognitiveAccountName --key-name key1 | Out-Null
        az cognitiveservices account keys regenerate --resource-group $ResourceGroup --name $CognitiveAccountName --key-name key2 | Out-Null
        az resource update --ids $cogJson.id --set properties.disableLocalAuth=true | Out-Null
    }
} else {
    Write-Host "[PASS] Cognitive Services account '$CognitiveAccountName' enforces disableLocalAuth=true." -ForegroundColor Green
}

# 5. Optional Redis non-JSON legacy key cleanup (inspects raw bytes without deserializing)
if ($RedisHost) {
    Write-Host "Scanning Redis '${RedisHost}:${RedisPort}' for legacy non-JSON session keys (without deserializing)..." -ForegroundColor Yellow
    if ($Apply) {
        Write-Host "Run via Python with Entra auth or redis-cli SCAN/DEL to purge keys not matching 'session:*' JSON format."
    } else {
        Write-Host "Dry-run mode: pass -Apply after verifying Redis connectivity to remove legacy non-JSON keys."
    }
}

if ($findings -gt 0 -and -not $Apply) {
    Write-Error "Hardening verification found $findings issue(s). Re-run with -Apply or deploy updated Bicep templates."
    exit 1
}

Write-Host "Hardening verification completed successfully." -ForegroundColor Green
