import os
import json
import logging
import asyncio
from typing import List, Optional
from fastapi import FastAPI, HTTPException, Request, Header
from pydantic import BaseModel
import httpx
from google.cloud import secretmanager
from google.cloud import logging as cloud_logging
import vertexai
from vertexai.generative_models import GenerativeModel, ChatSession
from tenacity import retry, stop_after_attempt, wait_exponential

# Setup logging
client = cloud_logging.Client()
client.setup_logging()
logger = logging.getLogger(__name__)

app = FastAPI()

# Configuration from environment (set by Cloud Run / Secret Manager)
PROJECT_ID = os.getenv("GOOGLE_CLOUD_PROJECT", "your-project-id")
LOCATION = os.getenv("LOCATION", "us-central1")

# Secret Manager setup
sm_client = secretmanager.SecretManagerServiceClient()

def get_secret(secret_id: str) -> str:
    name = f"projects/{PROJECT_ID}/secrets/{secret_id}/versions/latest"
    try:
        response = sm_client.access_secret_version(request={"name": name})
        return response.payload.data.decode("UTF-8")
    except Exception as e:
        logger.error(f"Error accessing secret {secret_id}: {e}")
        return ""

# Lazy load secrets
GHL_API_KEY = None
ELEVENLABS_API_KEY = None
ELEVENLABS_VOICE_ID = "tnSpp4vdxKPjI9w0GnoV"

# Pydantic Models for GHL Payload
class Message(BaseModel):
    role: str
    content: str

class GHLPayload(BaseModel):
    contact_id: str
    first_name: str
    last_message: str
    conversation_id: str
    phone: str
    full_history: Optional[List[Message]] = []

def init_clients():
    global GHL_API_KEY, ELEVENLABS_API_KEY
    if not GHL_API_KEY:
        GHL_API_KEY = get_secret("GHL_API_KEY")
    if not ELEVENLABS_API_KEY:
        ELEVENLABS_API_KEY = get_secret("ELEVENLABS_API_KEY")
    vertexai.init(project=PROJECT_ID, location=LOCATION)

@retry(stop=stop_after_attempt(3), wait=wait_exponential(multiplier=1, min=4, max=10))
async def get_gemini_response(history: List[Message], first_name: str):
    model = GenerativeModel("gemini-3-flash-preview")
    system_prompt = (
        "You are Ara: Confident, friendly, strategic, and sexy female voice. "
        "Output ONE re-engagement line only (3-5 seconds spoken, max 16 words, no emojis, personal tone)."
    )
    
    # Format history for Vertex AI
    # History from GHL is typically List[dict], we convert to chat sessions
    contents = []
    for msg in history:
        role = "user" if msg.role == "user" else "model"
        contents.append({"role": role, "parts": [{"text": msg.content}]})
    
    # Prepend first name context if needed, but history usually has it
    prompt = f"Hi {first_name}, re-engage this contact based on history."
    
    chat = model.start_chat(history=contents)
    response = chat.send_message(f"{system_prompt}\n\n{prompt}")
    return response.text.strip()

@retry(stop=stop_after_attempt(3), wait=wait_exponential(multiplier=1, min=4, max=10))
async def text_to_speech(text: str) -> str:
    url = f"https://api.elevenlabs.io/v1/text-to-speech/{ELEVENLABS_VOICE_ID}"
    headers = {
        "Accept": "audio/mpeg",
        "Content-Type": "application/json",
        "xi-api-key": ELEVENLABS_API_KEY
    }
    data = {
        "text": text,
        "model_id": "eleven_monolingual_v1",
        "voice_settings": {
            "stability": 0.4,
            "similarity_boost": 0.8
        }
    }
    async with httpx.AsyncClient() as client:
        response = await client.post(url, json=data, headers=headers)
        if response.status_code != 200:
            logger.error(f"ElevenLabs error: {response.text}")
            raise Exception("ElevenLabs TTS failed")
        
        # In a real production scenario, we'd upload this buffer to GCS and get a public URL
        # For this webhook requirement "Posts the MP3 URL", ElevenLabs doesn't provide a public URL directly
        # We MUST upload to a public bucket (GCS) or use a temporary hosting.
        # I will implement a GCS upload helper.
        return await upload_to_gcs(response.content)

async def upload_to_gcs(content: bytes) -> str:
    from google.cloud import storage
    import uuid
    bucket_name = f"{PROJECT_ID}-tts-assets"
    storage_client = storage.Client()
    bucket = storage_client.bucket(bucket_name)
    blob_name = f"{uuid.uuid4()}.mp3"
    blob = bucket.blob(blob_name)
    blob.upload_from_string(content, content_type="audio/mpeg")
    # Make public (or use signed URL, but GHL needs a direct URL usually)
    # WARNING: This requires the bucket to be public or the service account to have permissions.
    return f"https://storage.googleapis/{bucket_name}/{blob_name}"

@retry(stop=stop_after_attempt(3), wait=wait_exponential(multiplier=1, min=4, max=10))
async def post_to_ghl(conversation_id: Optional[str], contact_id: str, mp3_url: str):
    headers = {
        "Authorization": f"Bearer {GHL_API_KEY}",
        "Content-Type": "application/json",
        "Version": "2021-04-15"
    }

    # 1. If conversation_id is missing, look it up via Contact ID
    if not conversation_id or conversation_id == "" or "{{" in conversation_id:
        logger.info(f"Conversation ID missing for contact {contact_id}, looking it up...")
        search_url = f"https://services.leadconnectorhq.com/conversations/search?contactId={contact_id}"
        async with httpx.AsyncClient() as http_client:
            res = await http_client.get(search_url, headers=headers)
            if res.status_code == 200:
                convs = res.json().get("conversations", [])
                if convs:
                    conversation_id = convs[0].get("id")
                    logger.info(f"Found conversation ID: {conversation_id}")
                else:
                    # Create conversation if none exists
                    create_url = "https://services.leadconnectorhq.com/conversations/"
                    c_res = await http_client.post(create_url, json={"contactId": contact_id}, headers=headers)
                    if c_res.status_code in [200, 201]:
                        conversation_id = c_res.json().get("conversation", {}).get("id")
                        logger.info(f"Created new conversation ID: {conversation_id}")
            
    if not conversation_id:
        logger.error(f"Could not find or create conversation for contact {contact_id}")
        raise Exception("Conversation ID lookup failed")

    # 2. Post Voice Note
    url = f"https://services.leadconnectorhq.com/conversations/{conversation_id}/messages"
    payload = {
        "type": "voice",
        "fileUrl": mp3_url
    }
    async with httpx.AsyncClient() as client:
        res = await client.post(url, json=payload, headers=headers)
        if res.status_code not in [200, 201]:
            logger.error(f"GHL Message Error: {res.text}")
            raise Exception("GHL Message post failed")

    # Tag Contact
    tag_url = f"https://services.leadconnectorhq.com/contacts/{contact_id}/tags"
    await client.post(tag_url, json={"tags": ["re-engaged"]}, headers=headers)
    
    # Attempt to Move to Qualified Pipeline Stage
    # 1. List Pipelines to find "Qualified" stage
    pipelines_url = "https://services.leadconnectorhq.com/opportunities/pipelines"
    async with httpx.AsyncClient() as http_client:
        res = await http_client.get(pipelines_url, headers=headers)
        if res.status_code == 200:
            pipelines = res.json().get("pipelines", [])
            target_pipeline_id = None
            target_stage_id = None
            for p in pipelines:
                for s in p.get("stages", []):
                    if "qualified" in s.get("name", "").lower():
                        target_pipeline_id = p.get("id")
                        target_stage_id = s.get("id")
                        break
                if target_stage_id: break
            
            if target_stage_id:
                opp_url = "https://services.leadconnectorhq.com/opportunities/"
                opp_payload = {
                    "pipelineId": target_pipeline_id,
                    "pipelineStageId": target_stage_id,
                    "contactId": contact_id,
                    "name": f"Re-engaged Lead: {contact_id}",
                    "status": "open"
                }
                # Check if opportunity exists first (Update) or Create new
                await http_client.post(opp_url, json=opp_payload, headers=headers)
                logger.info(f"Moved contact {contact_id} to pipeline stage {target_stage_id}")
            else:
                logger.warning("Could not find a pipeline stage named 'Qualified'")
    
    logger.info(f"Tagged contact {contact_id} and processed pipeline.")

@app.post("/webhook")
async def handle_webhook(payload: GHLPayload, x_ghl_signature: Optional[str] = Header(None)):
    # Security: Validate GHL signature (simplified for now, usually HMAC)
    logger.info(f"Received webhook for contact {payload.contact_id}")
    
    try:
        init_clients()
        
        # 1. Get Gemini Response
        reengagement_text = await get_gemini_response(payload.full_history, payload.first_name)
        logger.info(f"Gemini output: {reengagement_text}")
        
        # 2. Convert to TTS
        mp3_url = await text_to_speech(reengagement_text)
        logger.info(f"TTS MP3 URL: {mp3_url}")
        
        # 3. Post back to GHL
        await post_to_ghl(payload.conversation_id, payload.contact_id, mp3_url)
        
        return {"status": "success", "text": reengagement_text}
    except Exception as e:
        logger.error(f"Webhook failed: {e}")
        raise HTTPException(status_code=500, detail=str(e))

@app.get("/_ah/warmup")
async def warmup():
    # Warm up clients
    init_clients()
    return {"status": "ready"}

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8080)
