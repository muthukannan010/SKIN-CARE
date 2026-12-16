"""
supabase_service.py — Persistent skin analysis history via Supabase PostgREST.

Uses httpx against the configured Supabase REST API (`/rest/v1/skin_analyses`).
Never stores large Base64 image strings in PostgreSQL and enforces user-level
ownership on all reads and deletions using the authenticated backend user_id.
"""

import logging
from typing import Any, Dict, List, Optional

import httpx
from fastapi import HTTPException, status

from app.config import settings

logger = logging.getLogger(__name__)

TABLE_NAME = "skin_analyses"


def _get_supabase_headers(prefer: Optional[str] = None) -> tuple[str, Dict[str, str]]:
    base_url = settings.resolved_supabase_url
    api_key = settings.resolved_supabase_key
    if not base_url or not api_key:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Supabase database is not configured. Set SUPABASE_URL and SUPABASE_KEY.",
        )

    headers = {
        "apikey": api_key,
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    if prefer:
        headers["Prefer"] = prefer
    return f"{base_url}/rest/v1/{TABLE_NAME}", headers


def _parse_content_range_total(header_val: Optional[str], fallback: int) -> int:
    if not header_val or "/" not in header_val:
        return fallback
    total_str = header_val.split("/")[-1].strip()
    try:
        return int(total_str)
    except ValueError:
        return fallback


def _mime_to_ext(mime_type: str) -> str:
    mapping = {
        "image/jpeg": "jpg",
        "image/png": "png",
        "image/webp": "webp",
        "image/bmp": "bmp",
    }
    return mapping.get(mime_type.lower(), "jpg")


async def upload_skin_image(
    image_bytes: bytes,
    user_id: str,
    scan_id: str,
    mime_type: str = "image/jpeg",
) -> str:
    """
    Upload a validated skin image to a private Supabase Storage bucket
    using a user-scoped path: `{user_id}/{scan_id}.{ext}`.
    """
    base_url = settings.resolved_supabase_url
    api_key = settings.resolved_supabase_key
    if not base_url or not api_key:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Supabase storage is not configured.",
        )

    ext = _mime_to_ext(mime_type)
    object_path = f"{user_id}/{scan_id}.{ext}"
    endpoint = f"{base_url}/storage/v1/object/{settings.supabase_storage_bucket}/{object_path}"
    headers = {
        "apikey": api_key,
        "Authorization": f"Bearer {api_key}",
        "Content-Type": mime_type,
        "x-upsert": "true",
    }

    try:
        async with httpx.AsyncClient(timeout=20.0) as client:
            resp = await client.post(endpoint, headers=headers, content=image_bytes)
        if resp.status_code not in (200, 201):
            logger.error("Supabase storage upload failed (HTTP %d): %s", resp.status_code, resp.text[:300])
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="Failed to store skin image in private storage.",
            )
        return object_path
    except httpx.TimeoutException:
        raise HTTPException(
            status_code=status.HTTP_504_GATEWAY_TIMEOUT,
            detail="Image upload to storage timed out.",
        )
    except httpx.ConnectError:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Unable to connect to Supabase storage.",
        )


async def create_signed_image_url(storage_path: str, expires_in: int = 3600) -> Optional[str]:
    """Generate a short-lived signed URL for a private Supabase Storage object."""
    if not storage_path:
        return None
    base_url = settings.resolved_supabase_url
    api_key = settings.resolved_supabase_key
    if not base_url or not api_key:
        return None

    endpoint = f"{base_url}/storage/v1/object/sign/{settings.supabase_storage_bucket}/{storage_path}"
    headers = {
        "apikey": api_key,
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.post(endpoint, headers=headers, json={"expiresIn": expires_in})
        if resp.status_code == 200:
            signed = resp.json().get("signedURL") or resp.json().get("signedUrl")
            if signed:
                return f"{base_url}/storage/v1{signed}" if signed.startswith("/") else signed
    except Exception as exc:
        logger.warning("Failed to sign storage URL for %s: %s", storage_path, exc)
    return None


async def delete_skin_image(storage_path: Optional[str]) -> None:
    """Safely delete an image object from private Supabase Storage."""
    if not storage_path:
        return
    base_url = settings.resolved_supabase_url
    api_key = settings.resolved_supabase_key
    if not base_url or not api_key:
        return

    endpoint = f"{base_url}/storage/v1/object/{settings.supabase_storage_bucket}/{storage_path}"
    headers = {
        "apikey": api_key,
        "Authorization": f"Bearer {api_key}",
    }
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.delete(endpoint, headers=headers)
        if resp.status_code not in (200, 204, 404):
            logger.warning("Supabase storage delete returned HTTP %d for %s", resp.status_code, storage_path)
    except Exception as exc:
        logger.warning("Failed to delete storage object %s: %s", storage_path, exc)


async def save_analysis(record: Dict[str, Any], user_id: str) -> Dict[str, Any]:
    """
    Persist a validated analysis record to Supabase PostgreSQL for the authenticated user.
    Excludes Base64 image_url to avoid bloating PostgreSQL.
    """
    endpoint, headers = _get_supabase_headers(prefer="return=representation")
    payload = {
        "id": record["id"],
        "user_id": user_id,
        "predicted_condition": record["predicted_condition"],
        "confidence": record.get("confidence"),
        "predictions": record.get("predictions", []),
        "description": record["description"],
        "symptoms": record.get("symptoms", []),
        "possible_causes": record.get("possible_causes", []),
        "supportive_care": record.get("supportive_care", []),
        "prevention": record.get("prevention", []),
        "when_to_see_doctor": record.get("when_to_see_doctor", []),
        "emergency_warning_signs": record.get("emergency_warning_signs", []),
        "model_version": record["model_version"],
        "image_path": record.get("image_path"),
        "analyzed_at": record["analyzed_at"],
    }

    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.post(endpoint, headers=headers, json=payload)
        if resp.status_code not in (200, 201):
            logger.error("Supabase insert failed (HTTP %d): %s", resp.status_code, resp.text[:300])
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="Failed to save analysis history to database.",
            )
        rows = resp.json()
        return rows[0] if isinstance(rows, list) and rows else payload
    except httpx.TimeoutException:
        raise HTTPException(
            status_code=status.HTTP_504_GATEWAY_TIMEOUT,
            detail="Database request timed out while saving analysis.",
        )
    except httpx.ConnectError:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Unable to connect to Supabase database.",
        )


async def list_analyses(user_id: str, page: int = 1, per_page: int = 10) -> Dict[str, Any]:
    """Retrieve paginated analysis history owned by the authenticated user."""
    endpoint, headers = _get_supabase_headers(prefer="count=exact")
    offset = max(0, (page - 1) * per_page)
    params = {
        "user_id": f"eq.{user_id}",
        "order": "analyzed_at.desc",
        "limit": str(per_page),
        "offset": str(offset),
    }

    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.get(endpoint, headers=headers, params=params)
        if resp.status_code not in (200, 206):
            logger.error("Supabase list failed (HTTP %d): %s", resp.status_code, resp.text[:300])
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="Failed to retrieve analysis history from database.",
            )
        items: List[Dict[str, Any]] = resp.json()
        for item in items:
            if item.get("image_path") and not item.get("image_url"):
                item["image_url"] = await create_signed_image_url(item["image_path"])
        total = _parse_content_range_total(resp.headers.get("Content-Range"), len(items))
        return {
            "items": items,
            "total": total,
            "page": page,
            "per_page": per_page,
            "has_next": (offset + per_page) < total,
        }
    except httpx.TimeoutException:
        raise HTTPException(
            status_code=status.HTTP_504_GATEWAY_TIMEOUT,
            detail="Database request timed out while loading history.",
        )
    except httpx.ConnectError:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Unable to connect to Supabase database.",
        )


async def get_analysis(scan_id: str, user_id: str) -> Dict[str, Any]:
    """Retrieve a single analysis record if owned by the authenticated user."""
    endpoint, headers = _get_supabase_headers()
    params = {
        "id": f"eq.{scan_id}",
        "user_id": f"eq.{user_id}",
        "limit": "1",
    }

    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.get(endpoint, headers=headers, params=params)
        if resp.status_code != 200:
            logger.error("Supabase get failed (HTTP %d): %s", resp.status_code, resp.text[:300])
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="Failed to retrieve analysis record from database.",
            )
        rows = resp.json()
        if not rows:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Scan record not found.")
        record = rows[0]
        if record.get("image_path") and not record.get("image_url"):
            record["image_url"] = await create_signed_image_url(record["image_path"])
        return record
    except httpx.TimeoutException:
        raise HTTPException(
            status_code=status.HTTP_504_GATEWAY_TIMEOUT,
            detail="Database request timed out while loading analysis.",
        )
    except httpx.ConnectError:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Unable to connect to Supabase database.",
        )


async def delete_analysis(scan_id: str, user_id: str) -> Dict[str, str]:
    """Delete an analysis record owned by the authenticated user."""
    endpoint, headers = _get_supabase_headers(prefer="return=representation")
    params = {
        "id": f"eq.{scan_id}",
        "user_id": f"eq.{user_id}",
    }

    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.delete(endpoint, headers=headers, params=params)
        if resp.status_code not in (200, 204):
            logger.error("Supabase delete failed (HTTP %d): %s", resp.status_code, resp.text[:300])
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="Failed to delete analysis record from database.",
            )
        deleted_rows = resp.json() if resp.text else []
        if not deleted_rows:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Scan record not found.")
        return {"message": "Analysis deleted successfully."}
    except httpx.TimeoutException:
        raise HTTPException(
            status_code=status.HTTP_504_GATEWAY_TIMEOUT,
            detail="Database request timed out while deleting analysis.",
        )
    except httpx.ConnectError:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Unable to connect to Supabase database.",
        )


async def get_dashboard_stats(user_id: str) -> Dict[str, Any]:
    """Aggregate dashboard statistics for the authenticated user."""
    history = await list_analyses(user_id=user_id, page=1, per_page=5)
    recent = history["items"]
    latest = recent[0] if recent else None
    return {
        "total_analyses": history["total"],
        "recent_analyses": recent,
        "latest_prediction": latest.get("predicted_condition") if latest else None,
        "latest_confidence": latest.get("confidence") if latest else None,
    }
