"""Free AI image generation via Pollinations.ai — no API key required.

v2.1: Added image cache — same prompt+style returns cached result within
1 hour, saving API calls and reducing latency for popular requests.
"""

from __future__ import annotations

import asyncio
import hashlib
import time
from pathlib import Path
from typing import Any

import httpx

from nexus_ai_agent.core.ssrf_guard import SafeAsyncTransport
from nexus_ai_agent.observability.logging import get_logger

log = get_logger(__name__)

# Style presets for image generation
STYLES: dict[str, str] = {
    "realistic": "photorealistic, 8k, ultra detailed, professional photography",
    "anime": "anime style, vibrant colors, detailed illustration, studio ghibli",
    "digital": "digital art, concept art, artstation, trending",
    "oil": "oil painting, classical art, renaissance style, detailed brushstrokes",
    "watercolor": "watercolor painting, soft colors, artistic, delicate",
    "pixel": "pixel art, 16-bit, retro game style, nostalgic",
    "3d": "3d render, octane render, unreal engine, cinematic lighting",
    "comic": "comic book style, bold lines, vibrant, graphic novel",
    "minimal": "minimalist, clean, simple, modern design",
    "fantasy": "fantasy art, magical, ethereal, epic, dramatic lighting",
}

# Size presets
SIZES: dict[str, str] = {
    "square": "1024x1024",
    "landscape": "1792x1024",
    "portrait": "1024x1792",
    "wide": "1536x640",
    "tall": "640x1536",
}

#: Fixed, user-facing failure text.  Never interpolated: an exception message
#: can echo the provider URL or an upstream payload.
_GENERATION_FAILED_TEXT = "❌ تولید تصویر ناموفق بود. لطفاً دوباره تلاش کنید."

# Rate limiting: max 1 request per user per 30 seconds
_last_request: dict[int, float] = {}

# ── v2.1: Image cache ──────────────────────────────────────────────
# Cache key: hash(prompt+style+size) → (filepath, timestamp)
_image_cache: dict[str, tuple[str, float]] = {}
_CACHE_TTL = 3600  # 1 hour


def _prompt_digest12(prompt: str) -> str:
    """First 12 hex chars of the prompt digest, for logs that must not carry it."""
    return hashlib.sha256(prompt.encode("utf-8")).hexdigest()[:12]


def _cache_key(prompt: str, style: str, size: str) -> str:
    """Generate a deterministic cache key."""
    raw = f"{prompt}||{style}||{size}"
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


def _check_cache(prompt: str, style: str, size: str) -> str | None:
    """Return cached image path if available and not expired."""
    key = _cache_key(prompt, style, size)
    entry = _image_cache.get(key)
    if entry is None:
        return None
    filepath, ts = entry
    if time.monotonic() - ts > _CACHE_TTL:
        # Expired
        _image_cache.pop(key, None)
        return None
    if not Path(filepath).exists():
        # File was deleted
        _image_cache.pop(key, None)
        return None
    return filepath


def _store_cache(prompt: str, style: str, size: str, filepath: str) -> None:
    """Store an image in the cache."""
    key = _cache_key(prompt, style, size)
    _image_cache[key] = (filepath, time.monotonic())


def _check_rate_limit(user_id: int, cooldown: float = 30.0) -> bool:
    """Return True if user can make a request."""
    now = time.monotonic()
    last = _last_request.get(user_id, 0)
    if now - last < cooldown:
        return False
    _last_request[user_id] = now
    return True


def _rate_limit_remaining(user_id: int, cooldown: float = 30.0) -> int:
    """Seconds until user can make another request."""
    now = time.monotonic()
    last = _last_request.get(user_id, 0)
    remaining = int(cooldown - (now - last))
    return max(0, remaining)


class ImageGenEngine:
    """Pollinations.ai free image generation — zero cost, no API key.

    v2.1: Includes image caching for repeated prompts.
    """

    BASE_URL = "https://image.pollinations.ai/prompt"

    def __init__(self, output_dir: str = "data/images") -> None:
        self._output_dir = Path(output_dir)
        self._output_dir.mkdir(parents=True, exist_ok=True)

    async def generate(
        self,
        prompt: str,
        *,
        style: str = "realistic",
        size: str = "1024x1024",
        seed: int | None = None,
        user_id: int = 0,
    ) -> dict[str, Any]:
        """Generate an image from text prompt.

        Returns dict with keys: success, path, prompt, style, size, error.
        """
        # v2.1: Check cache first (skip for seeded requests — they should be unique)
        if seed is None:
            cached = _check_cache(prompt, style, size)
            if cached is not None:
                log.info(
                    "image_cache_hit",
                    prompt_chars=len(prompt),
                    prompt_sha256_12=_prompt_digest12(prompt),
                    style=style,
                )
                return {
                    "success": True,
                    "path": cached,
                    "prompt": prompt,
                    "style": style,
                    "size": size,
                    "error": None,
                }

        if not _check_rate_limit(user_id):
            remaining = _rate_limit_remaining(user_id)
            return {
                "success": False,
                "path": None,
                "prompt": prompt,
                "style": style,
                "size": size,
                "error": f"⏳ لطفاً {remaining} ثانیه صبر کنید.",
            }

        # Build enhanced prompt with style
        style_suffix = STYLES.get(style, "")
        full_prompt = f"{prompt}, {style_suffix}" if style_suffix else prompt

        # Build URL
        encoded_prompt = httpx.URL(full_prompt, params={}).path.strip("/")
        w, h = size.split("x") if "x" in size else ("1024", "1024")
        params: dict[str, str] = {
            "width": w,
            "height": h,
            "nologo": "true",
            "nofeed": "true",
        }
        if seed is not None:
            params["seed"] = str(seed)

        url = httpx.URL(
            f"{self.BASE_URL}/{encoded_prompt}",
            params=params,
        )

        try:
            # ``SafeAsyncTransport`` re-resolves and re-checks EVERY connection,
            # including every redirect hop, and refuses any non-https scheme.  A
            # redirect is therefore never followed blindly: the hop would have to
            # pass the same public-address and https gates as the first request.
            async with httpx.AsyncClient(
                timeout=120.0, transport=SafeAsyncTransport(), follow_redirects=False
            ) as client:
                resp = await client.get(str(url))
                if resp.status_code != 200:
                    return {
                        "success": False,
                        "path": None,
                        "prompt": prompt,
                        "style": style,
                        "size": size,
                        "error": f"❌ خطای API: {resp.status_code}",
                    }
                # Save image
                img_hash = hashlib.sha256(f"{prompt}{style}{time.time()}".encode()).hexdigest()[:12]
                filename = f"img_{img_hash}.png"
                filepath = self._output_dir / filename
                filepath.write_bytes(resp.content)
                log.info(
                    "image_generated",
                    prompt_chars=len(prompt),
                    prompt_sha256_12=_prompt_digest12(prompt),
                    style=style,
                    size=len(resp.content),
                )

                # v2.1: Store in cache
                if seed is None:
                    _store_cache(prompt, style, size, str(filepath))

                return {
                    "success": True,
                    "path": str(filepath),
                    "prompt": prompt,
                    "style": style,
                    "size": size,
                    "error": None,
                }
        except (asyncio.TimeoutError, httpx.TimeoutException):
            # httpx raises its own TimeoutException from a real request, so a
            # bare ``except asyncio.TimeoutError`` never fired on a timeout and
            # the user was told "generation failed" instead of "timed out".
            return {
                "success": False,
                "path": None,
                "prompt": prompt,
                "style": style,
                "size": size,
                "error": "⏳ زمان تولید عکس به پایان رسید. لطفاً دوباره تلاش کنید.",
            }
        except Exception as e:
            # The user sees a fixed message; the exception text stays server-side
            # (it can carry a URL, a path or an upstream payload) and the message
            # itself is logged as a stable event name.
            log.error("image_gen_error", error_type=type(e).__name__)
            return {
                "success": False,
                "path": None,
                "prompt": prompt,
                "style": style,
                "size": size,
                "error": _GENERATION_FAILED_TEXT,
            }

    def list_styles(self) -> str:
        """Return formatted list of available styles."""
        lines = ["🎨 استایل‌های موجود:\n━━━━━━━━━━━━━━━━━━"]
        for key, desc in STYLES.items():
            lines.append(f"  • {key} — {desc.split(',')[0].strip()}")
        lines.append("\n💡 استفاده: /image <توضیح> --style <استایل>")
        lines.append(f"📏 سایزها: {', '.join(SIZES.keys())}")
        return "\n".join(lines)

    def get_status(self) -> str:
        """Get engine status."""
        img_count = len(list(self._output_dir.glob("*.png")))
        cache_count = len(_image_cache)
        return (
            f"🎨 Image Generation Engine\n"
            f"━━━━━━━━━━━━━━━━━━\n"
            f"🌐 سرویس: Pollinations.ai (رایگان)\n"
            f"💰 هزینه: ۰\n"
            f"🔑 API Key: لازم نیست\n"
            f"🖼️ عکس‌های تولیدشده: {img_count}\n"
            f"📦 کش فعال: {cache_count} تصویر\n"
            f"📐 سایز: 1024x1024 پیش‌فرض"
        )
