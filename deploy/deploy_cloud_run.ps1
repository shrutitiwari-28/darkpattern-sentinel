param(
    [Parameter(Mandatory = $true)]
    [string]$ProjectId,

    [string]$Region = "asia-south1",
    [string]$VertexLocation = "us-central1",
    [string]$BucketName = "$ProjectId-sentinel-receipts",
    [string]$StoreServiceName = "store-service",
    [string]$SentinelServiceName = "sentinel-engine",
    [string]$GeminiModel = "gemini-3.7-flash"
)

$ErrorActionPreference = "Stop"
$RepoRoot = Split-Path -Parent $PSScriptRoot

Write-Host "==> Setting active GCP project to $ProjectId"
gcloud config set project $ProjectId

Write-Host "==> Ensuring GCS bucket gs://$BucketName exists with Object Versioning (NO locked retention policy)"
$bucketExists = gcloud storage buckets list --filter="name=$BucketName" --format="value(name)"
if (-not $bucketExists) {
    gcloud storage buckets create "gs://$BucketName" --location=$Region
}
gcloud storage buckets update "gs://$BucketName" --versioning

Write-Host "==> Resolving runtime service account & granting roles/storage.objectAdmin + roles/aiplatform.user"
$ProjectNumber = gcloud projects describe $ProjectId --format="value(projectNumber)"
$RuntimeSa = "$ProjectNumber-compute@developer.gserviceaccount.com"

gcloud storage buckets add-iam-policy-binding "gs://$BucketName" `
    --member="serviceAccount:$RuntimeSa" `
    --role="roles/storage.objectAdmin"

gcloud projects add-iam-policy-binding $ProjectId `
    --member="serviceAccount:$RuntimeSa" `
    --role="roles/aiplatform.user"

Write-Host "==> Deploying $StoreServiceName to Cloud Run ($Region, pinned 1..1 instances)"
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

Write-Host "==> Deploying $SentinelServiceName to Cloud Run ($Region, 2Gi/2CPU, timeout 300s, no-cpu-throttling, 1..1)"
$EnvVars = @(
    "STORE_URL=$StoreUrl",
    "GCS_BUCKET=$BucketName",
    "GOOGLE_GENAI_USE_VERTEXAI=true",
    "GOOGLE_CLOUD_PROJECT=$ProjectId",
    "GOOGLE_CLOUD_LOCATION=$VertexLocation",
    "GEMINI_MODEL=$GeminiModel",
    "ENABLE_TAMPER_DEMO=1"
) -join ","

gcloud run deploy $SentinelServiceName `
    --source "$RepoRoot\sentinel-engine" `
    --region $Region `
    --platform managed `
    --allow-unauthenticated `
    --min-instances 1 `
    --max-instances 1 `
    --memory 2Gi `
    --cpu 2 `
    --timeout 300 `
    --no-cpu-throttling `
    --set-env-vars $EnvVars `
    --port 8080

$SentinelUrl = gcloud run services describe $SentinelServiceName --region $Region --format="value(status.url)"

Write-Host "==> Binding ENGINE_ORIGIN=$SentinelUrl on both Cloud Run services"
gcloud run services update $StoreServiceName `
    --region $Region `
    --update-env-vars "ENGINE_ORIGIN=$SentinelUrl"

gcloud run services update $SentinelServiceName `
    --region $Region `
    --update-env-vars "ENGINE_ORIGIN=$SentinelUrl"

Write-Host "==> Cloud Run deployment complete!"
Write-Host "    Store Service:    $StoreUrl/health"
Write-Host "    Sentinel Engine:  $SentinelUrl/health"
