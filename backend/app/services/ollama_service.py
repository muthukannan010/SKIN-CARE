"""
ollama_service.py — MedGemma 27B vision analysis via Ollama chat API.

Handles:
  - Image decoding, validation, and base64 transmission to Ollama.
  - Medical analysis prompt design instructing MedGemma 27B to provide visible
    observations, differential considerations, explanations, precautions, and
    recommendations to consult a dermatologist.
  - Strict preservation of the frontend API contract (AnalysisResult).
  - Robust exception handling for connection errors, timeouts, missing models,
    and OOM/server errors with sanitized logging (no image data or credentials).
"""

import asyncio
import base64
import json
import logging
import re
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional
from uuid import uuid4

import httpx
from fastapi import HTTPException, status
from pydantic import BaseModel, Field, ValidationError, field_validator

from app.config import settings

logger = logging.getLogger(__name__)

# Serialize local Ollama vision inference to prevent concurrent OOM/CPU thrashing
_inference_semaphore = asyncio.Semaphore(1)

# Valid image magic byte prefixes
MAGIC_BYTES = {
    b"\xff\xd8\xff": "image/jpeg",
    b"\x89PNG\r\n\x1a\n": "image/png",
    b"RIFF": "image/webp",  # WebP begins with RIFF...WEBP
    b"BM": "image/bmp",
}


def validate_image_bytes(data: bytes, declared_content_type: Optional[str] = None) -> str:
    """
    Validate that bytes represent a valid supported image (JPEG, PNG, WebP, BMP).
    Returns the resolved MIME type.
    """
    if not data or len(data) == 0:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="The uploaded image file is empty.",
        )

    max_bytes = settings.max_upload_size_mb * 1024 * 1024
    if len(data) > max_bytes:
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail=f"Image exceeds the maximum allowed size of {settings.max_upload_size_mb} MB.",
        )

    # Detect format from magic bytes
    resolved_type: Optional[str] = None
    for magic, mime in MAGIC_BYTES.items():
        if data.startswith(magic):
            if magic == b"RIFF" and b"WEBP" not in data[:16]:
                continue
            resolved_type = mime
            break

    if not resolved_type:
        # Fall back to declared content type if recognized
        if declared_content_type and declared_content_type.lower() in [
            "image/jpeg",
            "image/jpg",
            "image/png",
            "image/webp",
            "image/bmp",
        ]:
            resolved_type = "image/jpeg" if "jpeg" in declared_content_type or "jpg" in declared_content_type else declared_content_type
        else:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Unsupported image format. Please upload a clear photo in JPG, PNG, or WebP format.",
            )

    return resolved_type


class MedGemmaAnalysisSchema(BaseModel):
    """Strict Pydantic schema for validating MedGemma's structured JSON output."""

    predicted_condition: str = Field(..., min_length=1)
    observations: str = Field(..., min_length=1)
    explanation: str = Field(..., min_length=1)
    symptoms: List[str] = Field(default_factory=list)
    possible_causes: List[str] = Field(default_factory=list)
    supportive_care: List[str] = Field(default_factory=list)
    prevention: List[str] = Field(default_factory=list)
    when_to_see_doctor: List[str] = Field(default_factory=list)
    emergency_warning_signs: List[str] = Field(default_factory=list)

    @field_validator("predicted_condition", "observations", "explanation")
    @classmethod
    def _must_not_be_blank(cls, v: str) -> str:
        cleaned = v.strip()
        if not cleaned:
            raise ValueError("Field must not be blank.")
        return cleaned


def _build_analysis_prompt() -> str:
    """
    Build the medically cautious preliminary observation prompt for MedGemma.
    Instructs the model to return strict JSON without fabricating confidence scores
    or definitive diagnoses.
    """
    return (
        "You are an AI assistant designed to provide preliminary observations about skin images. "
        "Examine the provided image and describe only visible features, such as color, texture, "
        "shape, and distribution. If the image quality is insufficient, explain the limitations. "
        "Do not claim a definitive diagnosis, do not invent findings, do not fabricate confidence "
        "scores, and do not prescribe medication. Recommend consulting a qualified dermatologist "
        "for medical evaluation.\n\n"
        "Respond ONLY with a valid JSON object matching this exact schema:\n"
        "{\n"
        '  "predicted_condition": "Brief preliminary visual category (not a definitive diagnosis)",\n'
        '  "observations": "Objective description of visible color, texture, shape, borders, and distribution",\n'
        '  "explanation": "Brief explanation of what these visual features may indicate and image limitations",\n'
        '  "symptoms": [],\n'
        '  "possible_causes": [],\n'
        '  "supportive_care": ["General non-prescription skin care precaution if appropriate"],\n'
        '  "prevention": [],\n'
        '  "when_to_see_doctor": ["Consult a qualified dermatologist for clinical evaluation and diagnosis"],\n'
        '  "emergency_warning_signs": []\n'
        "}"
    )


def _extract_json_payload(raw_text: str) -> Dict[str, Any]:
    """
    Extract and parse JSON from the model's text response, handling potential
    markdown code blocks (```json ... ```) or surrounding prose.
    """
    cleaned = raw_text.strip()

    # Strip markdown code fences if present
    if cleaned.startswith("```"):
        lines = cleaned.splitlines()
        if len(lines) >= 2:
            if lines[0].startswith("```"):
                lines = lines[1:]
            if lines and lines[-1].strip() == "```":
                lines = lines[:-1]
            cleaned = "\n".join(lines).strip()

    # Find first '{' and last '}'
    start_idx = cleaned.find("{")
    end_idx = cleaned.rfind("}")
    if start_idx != -1 and end_idx != -1 and end_idx > start_idx:
        candidate = cleaned[start_idx : end_idx + 1]
        try:
            parsed = json.loads(candidate)
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError as decode_err:
            logger.warning("JSON parsing of candidate block failed: %s", decode_err)

    # Direct parse attempt
    try:
        parsed = json.loads(cleaned)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError as decode_err:
        logger.error("Failed to parse JSON from model response: %s", decode_err)

    raise HTTPException(
        status_code=status.HTTP_502_BAD_GATEWAY,
        detail="Model returned malformed or incomplete JSON that could not be parsed.",
    )


async def check_ollama_health() -> Dict[str, Any]:
    """
    Verify connectivity to Ollama and check whether the configured model is installed.
    """
    url = f"{settings.ollama_base_url.rstrip('/')}/api/tags"
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.get(url)
            if resp.status_code == 200:
                tags_data = resp.json()
                models = [m.get("name", "") for m in tags_data.get("models", [])]
                model_installed = settings.ollama_model in models or any(
                    m.startswith(f"{settings.ollama_model}:") for m in models
                )
                return {
                    "connected": True,
                    "base_url": settings.ollama_base_url,
                    "target_model": settings.ollama_model,
                    "model_installed": model_installed,
                    "available_models": models,
                }
            return {
                "connected": False,
                "error": f"Ollama returned HTTP status {resp.status_code}",
                "base_url": settings.ollama_base_url,
            }
    except httpx.ConnectError:
        return {
            "connected": False,
            "error": f"Unable to connect to Ollama at {settings.ollama_base_url}",
            "base_url": settings.ollama_base_url,
        }
    except Exception as exc:
        return {
            "connected": False,
            "error": str(exc),
            "base_url": settings.ollama_base_url,
        }


async def analyze_skin_image_with_medgemma(
    image_bytes: bytes,
    filename: str,
    declared_content_type: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Submits the uploaded skin image to MedGemma 27B via Ollama's chat API.
    Returns the normalized AnalysisResult dictionary conforming to the frontend schema.
    """
    # 1. Validate image
    resolved_mime = validate_image_bytes(image_bytes, declared_content_type)
    file_size_kb = len(image_bytes) / 1024
    logger.info(
        "Initiating MedGemma analysis: file=%s, size=%.1f KB, mime=%s, model=%s",
        filename,
        file_size_kb,
        resolved_mime,
        settings.ollama_model,
    )

    # 2. Base64 encode image for Ollama API
    # Ollama expects raw base64 string without data URI prefix in messages[].images
    b64_image = base64.b64encode(image_bytes).decode("utf-8")
    preview_data_url = f"data:{resolved_mime};base64,{b64_image}"

    # 3. Build prompt and Ollama chat payload
    prompt_text = _build_analysis_prompt()
    chat_payload = {
        "model": settings.ollama_model,
        "messages": [
            {
                "role": "user",
                "content": prompt_text,
                "images": [b64_image],
            }
        ],
        "format": "json",
        "options": {
            "num_ctx": settings.ollama_num_ctx,
            "num_predict": settings.ollama_num_predict,
            **({"num_gpu": settings.ollama_num_gpu} if settings.ollama_num_gpu is not None else {}),
        },
        "stream": False,
    }

    # 4. Dispatch request to Ollama
    chat_endpoint = f"{settings.ollama_base_url.rstrip('/')}/api/chat"
    t_start = time.time()

    try:
        async with _inference_semaphore:
            async with httpx.AsyncClient(timeout=settings.ollama_timeout) as client:
                response = await client.post(
                    chat_endpoint,
                    json=chat_payload,
                    headers={"Content-Type": "application/json"},
                )

        duration_sec = time.time() - t_start
        logger.info(
            "Ollama response received: status=%d, latency=%.2fs",
            response.status_code,
            duration_sec,
        )

        if response.status_code == 404:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=(
                    f"Model '{settings.ollama_model}' is not loaded or not found in Ollama. "
                    f"Verify using `ollama list` or install it with `ollama pull {settings.ollama_model}`."
                ),
            )

        if response.status_code != 200:
            err_text = response.text
            # Sanitize error detail for client while logging server-side
            logger.error("Ollama API returned HTTP %d: %s", response.status_code, err_text)
            
            # Check for memory allocation / OOM error
            if (
                "failed to allocate buffer" in err_text
                or "out-of-memory" in err_text
                or "CPU_REPACK" in err_text
                or "CUDA_Host" in err_text
            ):
                raise HTTPException(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    detail=(
                        f"Ollama server has insufficient host memory to load {settings.ollama_model}. "
                        "A 27B parameter model requires substantial RAM/VRAM. "
                        "Ensure your system has adequate available memory or that GPU hardware acceleration is active."
                    ),
                )
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail=f"Ollama inference error (HTTP {response.status_code}): {err_text[:200]}",
            )

        response_json = response.json()
        message_content = response_json.get("message", {}).get("content", "")
        if not message_content.strip():
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="Ollama returned an empty response.",
            )
        logger.info("MedGemma actual response received: %s", message_content.strip())

    except httpx.ConnectError as conn_err:
        logger.error("Failed to connect to Ollama at %s: %s", settings.ollama_base_url, conn_err)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=(
                f"Cannot connect to Ollama runtime at {settings.ollama_base_url}. "
                "Ensure Ollama is running (`ollama serve`)."
            ),
        )
    except asyncio.CancelledError:
        logger.warning("MedGemma inference request was cancelled by client for file=%s", filename)
        raise
    except httpx.TimeoutException:
        logger.error(
            "Ollama request timed out after %.1fs for model %s",
            settings.ollama_timeout,
            settings.ollama_model,
        )
        raise HTTPException(
            status_code=status.HTTP_504_GATEWAY_TIMEOUT,
            detail=(
                f"Analysis timed out after {settings.ollama_timeout} seconds. "
                "The 27B model inference took longer than the configured timeout threshold."
            ),
        )

    # 5. Parse and strictly validate structured output with Pydantic
    raw_parsed = _extract_json_payload(message_content)
    try:
        validated = MedGemmaAnalysisSchema.model_validate(raw_parsed)
    except ValidationError as val_err:
        logger.error("MedGemma response failed schema validation: %s", val_err)
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Model response failed structured schema validation.",
        )

    combined_description = (
        f"### Preliminary Visual Observations\n{validated.observations}\n\n"
        f"### Explanation & Limitations\n{validated.explanation}\n\n"
        f"*Disclaimer: This is an informational AI observation, not a medical diagnosis. "
        f"Please consult a qualified dermatologist for clinical evaluation.*"
    )

    when_to_see_doctor = validated.when_to_see_doctor or [
        "Consult a qualified dermatologist for an accurate clinical evaluation and diagnosis."
    ]

    analysis_id = f"scan_{uuid4().hex[:12]}"
    analyzed_at = datetime.now(timezone.utc).isoformat()

    analysis_result = {
        "id": analysis_id,
        "image_url": preview_data_url,
        "predicted_condition": validated.predicted_condition,
        "confidence": None,
        "predictions": [],
        "description": combined_description,
        "symptoms": validated.symptoms,
        "possible_causes": validated.possible_causes,
        "supportive_care": validated.supportive_care,
        "prevention": validated.prevention,
        "when_to_see_doctor": when_to_see_doctor,
        "emergency_warning_signs": validated.emergency_warning_signs,
        "model_version": settings.ollama_model,
        "analyzed_at": analyzed_at,
        "user_id": "user_current",
    }

    return {
        "result": analysis_result,
        "message": f"Analysis completed successfully with {settings.ollama_model}.",
    }

