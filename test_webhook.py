import requests
import json

# Replace with your live URL or localhost for testing
URL = "http://localhost:8080/webhook"

payload = {
    "contact_id": "test_contact_123",
    "first_name": "John",
    "last_message": "I'm interested in the offer but busy now.",
    "conversation_id": "conv_456",
    "phone": "+1234567890",
    "full_history": [
        {"role": "user", "content": "I'm interested in the offer but busy now."},
        {"role": "assistant", "content": "No problem! When would be a better time?"},
        {"role": "user", "content": "Maybe next week."}
    ]
}

def test_webhook():
    print(f"Sending test payload to {URL}...")
    try:
        response = requests.post(URL, json=payload, headers={"X-GHL-Signature": "test_sig"})
        print(f"Status: {response.status_code}")
        print(f"Response: {response.json()}")
    except Exception as e:
        print(f"Error: {e}")

if __name__ == "__main__":
    test_webhook()
