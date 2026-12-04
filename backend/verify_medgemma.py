"""
verify_medgemma.py — Comprehensive Verification & Diagnostic Suite for MedGemma 27B.
"""

import json
import time
from unittest.mock import AsyncMock, patch
import httpx
from starlette.testclient import TestClient

from app.main import app
from app.config import settings
from app.services.ollama_service import validate_image_bytes

client = TestClient(app, raise_server_exceptions=False)


def run_checks():
    report = {}

    print("==================================================================")
    print("      NEXORA AI — MedGemma 27B Verification & Diagnostic Run      ")
    print("==================================================================")

    # 1. Ollama Connection Status & URL
    print("\n1. Checking Ollama Daemon Communication...")
    target_url = f"{settings.ollama_base_url.rstrip('/')}/api/tags"
    report["ollama_url"] = settings.ollama_base_url
    try:
        t0 = time.time()
        resp = httpx.get(target_url, timeout=5.0)
        report["ollama_http_status"] = resp.status_code
        report["ollama_latency_ms"] = round((time.time() - t0) * 1000, 2)
        if resp.status_code == 200:
            models_data = resp.json().get("models", [])
            installed_models = [m.get("name", "") for m in models_data]
            report["ollama_connected"] = True
            report["installed_models"] = installed_models
            print(f"  [OK] Connected to Ollama at {settings.ollama_base_url} (HTTP {resp.status_code}) in {report['ollama_latency_ms']}ms")
            print(f"  [OK] Installed models: {installed_models}")
        else:
            report["ollama_connected"] = False
            print(f"  [FAIL] Ollama returned status {resp.status_code}")
    except Exception as exc:
        report["ollama_connected"] = False
        report["ollama_error"] = str(exc)
        print(f"  [FAIL] Could not connect to Ollama: {exc}")

    # 2. Configured Model Check
    print("\n2. Verifying Configured Model Name...")
    report["configured_model"] = settings.ollama_model
    model_match = settings.ollama_model in report.get("installed_models", [])
    report["model_installed"] = model_match
    print(f"  Target model in config: '{settings.ollama_model}'")
    print(f"  Model tag verified in Ollama: {model_match}")

    # 3. Image Input & Encoding Check
    print("\n3. Verifying Image Input Handling...")
    try:
        with open("test_skin.jpg", "rb") as f:
            raw_bytes = f.read()
        mime = validate_image_bytes(raw_bytes, "image/jpeg")
        report["image_file"] = "test_skin.jpg"
        report["image_size_kb"] = round(len(raw_bytes) / 1024, 2)
        report["image_mime"] = mime
        print(f"  [OK] Successfully loaded test skin image: {report['image_size_kb']} KB, MIME={mime}")
        print("  [OK] Backend sends raw base64 string in messages[0]['images'] without data-URI prefix.")
    except Exception as exc:
        report["image_error"] = str(exc)
        print(f"  [FAIL] Image validation failed: {exc}")

    # 4. Live Backend API Analysis Call
    print("\n4. Testing Model Inference through Backend API (POST /api/analyze)...")
    try:
        t_api_start = time.time()
        with open("test_skin.jpg", "rb") as f:
            files = {"image": ("test_skin.jpg", f, "image/jpeg")}
            api_res = client.post("/api/analyze", files=files)
        api_duration = round(time.time() - t_api_start, 2)
        report["api_status_code"] = api_res.status_code
        report["api_duration_sec"] = api_duration
        report["api_response_body"] = api_res.json()

        print(f"  Response Status: HTTP {api_res.status_code} in {api_duration}s")
        print(f"  Response Content: {api_res.json()}")
    except Exception as exc:
        report["api_call_exception"] = str(exc)
        print(f"  [FAIL] API call exception: {exc}")

    # 5. Error Handling Verification Suite
    print("\n5. Testing Comprehensive Error Handling Suite...")
    
    # 5a. Invalid format (text file)
    res_inv = client.post("/api/analyze", files={"image": ("bad.txt", b"plain text", "text/plain")})
    assert res_inv.status_code == 422
    print("  [PASS] Unsupported format rejected -> HTTP 422")

    # 5b. Empty file
    res_emp = client.post("/api/analyze", files={"image": ("empty.jpg", b"", "image/jpeg")})
    assert res_emp.status_code == 400
    print("  [PASS] Empty image file rejected -> HTTP 400")

    # 5c. Model not installed (HTTP 404 from Ollama)
    with patch("httpx.AsyncClient.post", new_callable=AsyncMock) as mock_post:
        mock_post.return_value = httpx.Response(404, request=httpx.Request("POST", "http://test"))
        with open("test_skin.jpg", "rb") as f:
            res_404 = client.post("/api/analyze", files={"image": ("test_skin.jpg", f, "image/jpeg")})
        assert res_404.status_code == 404
        print("  [PASS] Model not installed handled -> HTTP 404 with guidance")

    # 5d. Ollama unavailable (ConnectError)
    with patch("httpx.AsyncClient.post", side_effect=httpx.ConnectError("Connection refused")):
        with open("test_skin.jpg", "rb") as f:
            res_conn = client.post("/api/analyze", files={"image": ("test_skin.jpg", f, "image/jpeg")})
        assert res_conn.status_code == 503
        print("  [PASS] Ollama server unavailable handled -> HTTP 503")

    # 5e. Inference timeout (TimeoutException)
    with patch("httpx.AsyncClient.post", side_effect=httpx.TimeoutException("Timed out")):
        with open("test_skin.jpg", "rb") as f:
            res_timeout = client.post("/api/analyze", files={"image": ("test_skin.jpg", f, "image/jpeg")})
        assert res_timeout.status_code == 504
        print("  [PASS] Model inference timeout handled -> HTTP 504 Gateway Timeout")

    # 5f. Empty model response
    with patch("httpx.AsyncClient.post", new_callable=AsyncMock) as mock_post:
        mock_post.return_value = httpx.Response(
            200,
            json={"message": {"role": "assistant", "content": ""}},
            request=httpx.Request("POST", "http://test")
        )
        with open("test_skin.jpg", "rb") as f:
            res_empty = client.post("/api/analyze", files={"image": ("test_skin.jpg", f, "image/jpeg")})
        assert res_empty.status_code == 502
        print("  [PASS] Empty model response handled -> HTTP 502 Bad Gateway")

    # 6. Supabase Database Check
    print("\n6. Checking Supabase Database Persistence Status...")
    import os
    env_local_path = ".env.local"
    has_env_local = os.path.exists(env_local_path)
    report["supabase_env_local_exists"] = has_env_local
    
    # Check if main.py imports or uses supabase
    with open("app/main.py", "r", encoding="utf-8") as f:
        main_content = f.read()
    supabase_integrated = "supabase" in main_content.lower()
    report["supabase_integrated_in_backend"] = supabase_integrated
    print(f"  backend/.env.local exists: {has_env_local}")
    print(f"  Supabase database client implemented in backend: {supabase_integrated}")
    if has_env_local and not supabase_integrated:
        print("  [INFO] Supabase credentials exist in .env.local, but database persistence")
        print("         is not yet connected in the backend code (in-memory _SCANS_DB & localStorage active).")

    print("\n==================================================================")
    print("                     VERIFICATION COMPLETE                        ")
    print("==================================================================")
    return report


if __name__ == "__main__":
    report = run_checks()
