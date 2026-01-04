#!/bin/bash

# Configuration
GCLOUD_PATH="$HOME/google-cloud-sdk/bin/gcloud"
GSUTIL_PATH="$HOME/google-cloud-sdk/bin/gsutil"
export CLOUDSDK_PYTHON="/usr/local/bin/python3.12"

PROJECT_ID="gen-lang-client-0432524056"
SERVICE_NAME="ara-reengagement-webhook"
REGION="us-central1"
BUCKET_NAME="$PROJECT_ID-tts-assets"

echo "Deploying $SERVICE_NAME to $PROJECT_ID in $REGION..."

# 1. Ensure project is set
$GCLOUD_PATH config set project $PROJECT_ID

# 2. Enable Services
echo "Enabling Services..."
$GCLOUD_PATH services enable secretmanager.googleapis.com aiplatform.googleapis.com storage.googleapis.com run.googleapis.com --quiet

# 3. Create Secrets and Bucket
echo "Setting up Secrets and Bucket..."
( $GCLOUD_PATH secrets create GHL_API_KEY --replication-policy="automatic" || true )
echo -n "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJsb2NhdGlvbl9pZCI6ImxhOGRFd0JNT05jY3ZSS3E2cW82IiwidmVyc2lvbiI6MSwiaWF0IjoxNzQ1MDQwMzAwMjc1LCJzdWIiOiJqbHNFV3JzTUV4bWtGSE1YRTlzcCJ9.ZqHsosU6--7YLZxSv8tvS2rJ2aevLiMIhF9nmiQUpe0" | $GCLOUD_PATH secrets versions add GHL_API_KEY --data-file=-

( $GCLOUD_PATH secrets create ELEVENLABS_API_KEY --replication-policy="automatic" || true )
echo -n "1d6f0cb488cd19c64bfa8c8b6a040ae0ee92242fc8dfbeef269b8187f5df0f0e" | $GCLOUD_PATH secrets versions add ELEVENLABS_API_KEY --data-file=-

# Use gcloud storage
echo "Creating/Configuring Bucket..."
( $GCLOUD_PATH storage buckets create gs://$BUCKET_NAME --location=$REGION || true )
# Disable Public Access Prevention
( $GCLOUD_PATH resource-manager org-policies disable-enforce storage.publicAccessPrevention --project=$PROJECT_ID || true )
( $GCLOUD_PATH storage buckets update gs://$BUCKET_NAME --no-public-access-prevention || true )
( $GCLOUD_PATH storage buckets add-iam-policy-binding gs://$BUCKET_NAME --member=allUsers --role=roles/storage.objectViewer || echo "Warning: Could not make bucket public." )

# 4. Build and Deploy to Cloud Run
echo "Building and Deploying..."
$GCLOUD_PATH run deploy $SERVICE_NAME \
  --source . \
  --region $REGION \
  --project $PROJECT_ID \
  --allow-unauthenticated \
  --min-instances 1 \
  --set-env-vars "GOOGLE_CLOUD_PROJECT=$PROJECT_ID,LOCATION=$REGION" \
  --update-secrets="GHL_API_KEY=GHL_API_KEY:latest,ELEVENLABS_API_KEY=ELEVENLABS_API_KEY:latest" \
  --quiet

# 5. Permissions for Service Account
echo "Configuring Permissions..."
SERVICE_ACCOUNT=$($GCLOUD_PATH run services describe $SERVICE_NAME --region $REGION --project $PROJECT_ID --format 'value(spec.template.spec.serviceAccountName)')
if [ -z "$SERVICE_ACCOUNT" ]; then
    PROJECT_NUMBER=$($GCLOUD_PATH projects describe $PROJECT_ID --format 'value(projectNumber)')
    SERVICE_ACCOUNT="$PROJECT_NUMBER-compute@developer.gserviceaccount.com"
fi

# Function to add IAM binding with retries for concurrency conflicts
add_iam_binding() {
    local role=$1
    echo "Adding $role to $SERVICE_ACCOUNT..."
    for i in {1..5}; do
        if $GCLOUD_PATH projects add-iam-policy-binding $PROJECT_ID \
            --member="serviceAccount:$SERVICE_ACCOUNT" \
            --role="$role" --condition=None --quiet; then
            return 0
        else
            echo "Conflict or error adding $role. Retrying ($i/5)..."
            sleep 2
        fi
    done
    return 1
}

add_iam_binding "roles/secretmanager.secretAccessor"
add_iam_binding "roles/storage.objectAdmin"
add_iam_binding "roles/aiplatform.user"

# 6. Get the URL
SERVICE_URL=$($GCLOUD_PATH run services describe $SERVICE_NAME --platform managed --region $REGION --project $PROJECT_ID --format 'value(status.url)')

echo "------------------------------------------------"
echo "Deployment Complete!"
echo "Webhook URL: ${SERVICE_URL}/webhook"
echo "Warmup URL: ${SERVICE_URL}/_ah/warmup"
echo "------------------------------------------------"
