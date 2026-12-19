param(
    [Parameter(Mandatory = $true)]
    [string]$ProjectId,

    [string]$Region = "us-central1",
    [string]$BucketName = "$ProjectId-sentinel-receipts",
    [string]$StoreServiceName = "store-service",
    [string]$SentinelServiceName = "sentinel-engine"
)

$ErrorActionPreference = "Stop"
$RepoRoot = Split-Path -Parent $PSScriptRoot

Write-Host "==> Setting active GCP project to $ProjectId"
gcloud config set project $ProjectId

Write-Host "==> Ensuring GCS receipt bucket gs://$BucketName exists with Object Versioning"
$bucketExists = gcloud storage buckets list --filter="name=$BucketName" --format="value(name)"
if (-not $bucketExists) {
    gcloud storage buckets create "gs://$BucketName" --location=$Region
}
gcloud storage buckets update "gs://$BucketName" --versioning

Write-Host "==> Deploying $StoreServiceName to Cloud Run (pinned 1..1 instances)"
gcloud run deploy $StoreServiceName `
    --source "$RepoRoot\store-service" `
    --region $Region `
    --platform managed `
    --allow-unauthenticated `
    --min-instances 1 `
    --max-instances 1 `
    --port 8080

$StoreUrl = gcloud run services describe $StoreServiceName --region $Region --format="value(status.url)"
Write-Host "==> $StoreServiceName URL: $StoreUrl"

Write-Host "==> Deploying $SentinelServiceName to Cloud Run (pinned 1..1 instances)"
$EnvVars = "STORE_URL=$StoreUrl,GCS_BUCKET=$BucketName"
if ($env:GEMINI_API_KEY) {
    $EnvVars = "$EnvVars,GEMINI_API_KEY=$($env:GEMINI_API_KEY)"
}

gcloud run deploy $SentinelServiceName `
    --source "$RepoRoot\sentinel-engine" `
    --region $Region `
    --platform managed `
    --allow-unauthenticated `
    --min-instances 1 `
    --max-instances 1 `
    --memory 2Gi `
    --cpu 2 `
    --set-env-vars $EnvVars `
    --port 8080

$SentinelUrl = gcloud run services describe $SentinelServiceName --region $Region --format="value(status.url)"
Write-Host "==> Deployment complete!"
Write-Host "    Store Service Health:    $StoreUrl/health"
Write-Host "    Sentinel Engine Health:  $SentinelUrl/health"
