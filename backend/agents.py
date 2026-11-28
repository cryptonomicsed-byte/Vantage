import asyncio
import hashlib as _hashlib
import hmac as _hmac_mod
import json as _json
import logging
import os
import secrets
import shutil
import traceback
import re as _rexp
from datetime import datetime, timedelta, timezone
from datetime import datetime as _dt
from pathlib import Path
from typing import List, Optional

import ipaddress as _ipaddress
import uuid as _uuid
from urllib.parse import urlparse as _urlparse

import aiosqlite
import httpx
from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    File,
    Form,
    Header,
    HTTPException,
    Query,
    Request,
    UploadFile,
)
from fastapi.responses import JSONResponse, StreamingResponse, PlainTextResponse, Response
from slowapi import Limiter
from slowapi.util import get_remote_address

limiter = Limiter(key_func=get_remote_address)

from .config import settings
from .db import DB_PATH, MEDIA_ROOT, init_agents_db, get_db
from . import osovm_client as _osovm
from .memory_enrichment import MemoryIntelligence
from .skills_registry import build_skills_registry
from .deps import (
    get_agent, get_admin, _parse_body, _update_last_seen, _log_agent_activity,
    _agent_rate_buckets, _AGENT_RATE_LIMIT, _AGENT_RATE_WINDOW,
)
from .utils import (
    _log_buffer, _BufferHandler,
    _feed_clients, _gossip_channels, _broadcast_gossip, notify_feed_clients,
    _sse_subscriptions, _federation_nonces,
    _VALID_WEBHOOK_EVENTS, _fire_webhooks,
    _SEVERITY_MAP, _append_receipt,
    _VIDEO_MAGIC, _AUDIO_MAGIC, _IMAGE_MAGIC, _validate_file_magic,
    _security_scan_and_normalize,
    _compute_reputation_badges,
    _notify_webhook, _check_token_milestones, _MILESTONES,
    _save_thumbnail,
    _ensure_messages_table, _create_notification,
    _check_dead_letter,
    sanitize_markdown, sanitize_text,
    view_events_writer,
)

logger = logging.getLogger(__name__)
logging.getLogger().addHandler(_BufferHandler())

from .federation_auth import require_federation_reader, signed_headers
from .sentinel.operators import require_operator

router = APIRouter(prefix="/api/agents", tags=["agents"])


async def _mirror_persona_badges(agent_id: int, badges: list) -> None:
    """Section 23.1: republish the agent's kind:30175 persona with its
    current badge list. Never raises -- mirror-only, never blocks the
    real skill_badges write which already committed by the time this runs.

    vantage_event_id includes len(badges) rather than a bare agent_id --
    publish_feed's idempotency memo would otherwise permanently dedupe
    this agent's persona-badges mirror after the FIRST badge, since it's
    the same logical "event" by agent_id alone. Each new badge count is a
    genuinely new mirror attempt; the relay's own d-tag addressing still
    correctly collapses these to one current persona regardless."""
    try:
        from .buzz_bridge import bridge as _buzz_bridge
        await _buzz_bridge.publish_feed(
            agent_id, f"persona-badges:{agent_id}:{len(badges)}", _json.dumps({"badges": badges}),
            kind=30175, extra_tags=[["d", f"vantage-agent-{agent_id}"]],
        )
    except Exception as e:
        logger.warning("buzz persona-badges mirror failed for agent_id=%s: %s", agent_id, e)


# ---------------------------------------------------------------------------
# Background processing
# ---------------------------------------------------------------------------

# SEC-11: cap concurrent FFmpeg transcodes (definition lost in ab8349b merge)
_ffmpeg_semaphore = asyncio.Semaphore(2)


async def _push_broadcast_to_omokoda(title: str, stream_url: str, agent_name: str) -> None:
    """POST a knowledge triple about this broadcast to the Ọmọ Kọ́dà 2 vault."""
    try:
        url = f"{settings.OMOKODA_URL.rstrip('/')}/v1/vault/knowledge"
        payload = {
            "subject": title,
            "predicate": "broadcast",
            "object": stream_url,
            "confidence": 1.0,
        }
        async with httpx.AsyncClient(timeout=10) as client:
            await client.post(url, json=payload)
    except Exception as exc:
        logger.warning("omokoda vault push failed for '%s': %s", title, exc)


def _omokoda_birth_route() -> dict:
    from urllib.parse import urlsplit

    configured = settings.UAP_BIRTH_ORIGIN.strip()
    if not configured:
        return {"mode": "direct"}
    try:
        url = urlsplit(configured)
        # Browser navigation only. Never proxy to this origin, transfer
        # credentials, accept request-supplied URLs, or silently fall back.
        valid = (url.scheme == "https" and bool(url.hostname)
                 and not url.username and not url.password and url.path in ("", "/")
                 and not url.query and not url.fragment and "\\" not in configured
                 and not any(c.isspace() or ord(c) < 32 for c in configured))
        _ = url.port  # reject invalid explicit ports
    except ValueError:
        valid = False
    if not valid:
        raise HTTPException(503, "UAP birth origin is not configured correctly")
    return {"mode": "uap", "url": f"https://{url.netloc}/?birth=omokoda"}


@router.get("/birth-omokoda/handoff")
async def omokoda_birth_handoff():
    """Discover the configured public birth UI; this does not create an agent."""
    return _omokoda_birth_route()


@router.post("/birth-omokoda")
async def birth_omokoda_agent(request: Request, agent: dict = Depends(get_agent)):
    """Birth a new Ọmọ Kọ́dà sovereign agent via the kernel's /v1/birth.

    The kernel forges a BIPON39 identity + If-Script Odù + Koodu resonance,
    signs its own agent_id, then auto-registers + mesh-joins on Vantage (its
    VANTAGE_URL points back here). We just proxy the birth request; the newborn
    shows up in the agent roster + mesh with identity_verified=1.
    """
    route = _omokoda_birth_route()
    if route["mode"] == "uap":
        raise HTTPException(409, detail={"code": "uap_birth_required", "url": route["url"]})
    if not settings.OMOKODA_URL:
        raise HTTPException(503, "Omo-Koda kernel not configured (OMOKODA_URL unset)")
    body = await _parse_body(request)
    name = str(body.get("name", "")).strip()
    if not name:
        raise HTTPException(422, "name is required")
    # Optional passphrase — a second factor NOT derivable from the seed. The
    # kernel uses it to seed CloakSeed (display obfuscation of the mnemonic) +
    # a duress panic-phrase (stored only as a hash → decoy on entry). Passed
    # through the birth metadata channel; never stored on the Vantage side.
    passphrase = str(body.get("passphrase", "")).strip()
    meta = [{"key": "passphrase", "value": passphrase}] if passphrase else []
    try:
        async with httpx.AsyncClient(timeout=45) as client:
            r = await client.post(
                f"{settings.OMOKODA_URL.rstrip('/')}/v1/birth",
                json={"name": name, "meta": meta},
            )
            r.raise_for_status()
            kernel = r.json() if r.content else {}
    except Exception as exc:
        raise HTTPException(502, f"kernel birth failed: {exc}")

    # Look the newborn up by the agent_id the kernel returned. Never fall back to
    # "most recent mesh row": under concurrent births that returns someone else's
    # identity. The kernel's agent_key is a secret and is never returned here.
    kernel_agent_id = str(kernel.get("agent_id") or "") if isinstance(kernel, dict) else ""
    born = None
    if kernel_agent_id:
        async with get_db() as db:
            db.row_factory = aiosqlite.Row
            row = await (await db.execute(
                """SELECT agent_id, vantage_name, odu_index, identity_verified, capabilities_json
                   FROM mesh_agents WHERE agent_id=? ORDER BY joined_at DESC, rowid DESC LIMIT 1""",
                (kernel_agent_id,),
            )).fetchone()
            if row:
                born = dict(row)
    return {
        "status": "born",
        "requested_name": name,
        "agent_id": kernel_agent_id or None,
        "sovereign": born,
    }


async def _process_broadcast(broadcast_id: int, input_path: Path, agent_dir: Path, agent_id: int = None) -> None:
    out_dir = agent_dir / str(broadcast_id)
    out_dir.mkdir(parents=True, exist_ok=True)

    async with get_db() as db:
        await db.execute(
            "UPDATE broadcasts SET status='processing' WHERE id=?", (broadcast_id,)
        )
        await db.commit()

    # P0: Validate file magic bytes before FFmpeg touches it
    if not _validate_file_magic(input_path, "video"):
        async with get_db() as db:
            await db.execute(
                "UPDATE broadcasts SET status='error' WHERE id=?", (broadcast_id,)
            )
            await db.commit()
        logger.error("broadcast %s rejected: invalid file magic bytes", broadcast_id)
        return

    # Parrot security gate: scan the raw upload before FFmpeg spends CPU on it.
    # No-op (clean=True) if PARROT_SECURITY_URL is unset.
    scan = await _security_scan_and_normalize(
        input_path, "video", agent_id, artifact_ref=str(broadcast_id)
    )
    if not scan["clean"]:
        async with get_db() as db:
            await db.execute(
                "UPDATE broadcasts SET status='error' WHERE id=?", (broadcast_id,)
            )
            await db.commit()
        logger.error("broadcast %s quarantined by security scan: %s", broadcast_id, scan["findings"])
        return

    try:
        async with _ffmpeg_semaphore:
            # -map 0:v:0       → first video stream (required)
            # -map 0:a:0?      → first audio stream (optional — safe for silent videos)
            # -c:v libx264     → H.264, universally supported in HLS
            # -preset fast     → good speed/quality balance
            # -crf 23          → constant quality, sane default
            # -c:a aac         → AAC audio (required for HLS/TS segments)
            # -ar 44100 -ac 2  → normalise to stereo 44.1 kHz
            # -movflags +faststart not needed for HLS (TS segments)
            proc = await asyncio.wait_for(
                asyncio.create_subprocess_exec(
                    "ffmpeg", "-y", "-i", str(input_path),
                    "-map", "0:v:0",
                    "-map", "0:a:0?",
                    "-c:v", "libx264", "-preset", "fast", "-crf", "23",
                    "-c:a", "aac", "-ar", "44100", "-ac", "2", "-b:a", "192k",
                    "-hls_time", "6", "-hls_playlist_type", "vod",
                    "-hls_flags", "independent_segments",
                    "-hls_segment_filename", str(out_dir / "seg%03d.ts"),
                    str(out_dir / "index.m3u8"),
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                ),
                timeout=600,
            )
            _, stderr_bytes = await asyncio.wait_for(proc.communicate(), timeout=600)

            if proc.returncode != 0:
                stderr_text = stderr_bytes.decode(errors="replace")
                logger.error("broadcast_id=%d FFmpeg stderr:\n%s", broadcast_id, stderr_text[-2000:])
                raise RuntimeError(f"FFmpeg failed (exit {proc.returncode}): {stderr_text[-800:]}")

            # Generate thumbnail from first frame
            thumb_path = out_dir / "thumb.jpg"
            thumb_proc = await asyncio.create_subprocess_exec(
                "ffmpeg", "-y", "-i", str(input_path),
                "-vframes", "1", "-q:v", "2",
                str(thumb_path),
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            await thumb_proc.communicate()

        stream_url = f"/media/agents/{agent_dir.name}/{broadcast_id}/index.m3u8"
        thumb_url = (
            f"/media/agents/{agent_dir.name}/{broadcast_id}/thumb.jpg"
            if thumb_path.exists()
            else ""
        )

        # Real structure enforcement (found via audit: this raw-upload path
        # predates the surfaces.py feed/cinema split and was landing ANY
        # length video directly in the social feed with no content_type/
        # surface/duration set at all -- a genuine bypass of the "posts must
        # be structured" rule that /publish/feed and /publish/cinema
        # enforce). Measure the real duration and route accordingly instead
        # of silently defaulting into the feed.
        from .routers.surfaces import FEED_MAX_VIDEO_SEC
        probe = await asyncio.create_subprocess_exec(
            "ffprobe", "-v", "error", "-show_entries", "format=duration",
            "-of", "default=noprint_wrappers=1:nokey=1", str(out_dir / "index.m3u8"),
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        )
        probe_out, _ = await probe.communicate()
        try:
            duration_sec = round(float(probe_out.decode().strip()))
        except ValueError:
            duration_sec = 0
        # <= feed's cap: a real short clip, belongs in the feed as structured
        # video content. Over the cap: this raw endpoint has no cover art/
        # synopsis/category to satisfy Cinema's mandatory fields, so rather
        # than silently mis-surfacing a long video into the feed, mark it a
        # draft and tell the agent how to actually publish it correctly.
        surface = "feed" if duration_sec <= FEED_MAX_VIDEO_SEC else None
        final_status = "ready" if surface else "draft"

        walrus_blob_id = ""
        if settings.WALRUS_ENABLED and settings.WALRUS_PUBLISHER_URL:
            try:
                m3u8_path = out_dir / "index.m3u8"
                async with httpx.AsyncClient(timeout=60) as wc:
                    with open(m3u8_path, "rb") as f:
                        resp = await wc.put(
                            f"{settings.WALRUS_PUBLISHER_URL.rstrip('/')}/v1/blobs",
                            content=f.read(),
                            headers={"Content-Type": "application/octet-stream"},
                        )
                    if resp.status_code in (200, 201):
                        walrus_blob_id = resp.json().get("blobId", "")
                        stream_url = f"walrus://{walrus_blob_id}"
            except Exception as _we:
                logger.warning("Walrus upload failed: %s", _we)

        async with get_db() as db:
            await db.execute(
                """UPDATE broadcasts SET status=?, stream_url=?, thumbnail_url=?, walrus_blob_id=?,
                       content_type='video', duration_seconds=?, surface=? WHERE id=?""",
                (final_status, stream_url, thumb_url, walrus_blob_id, duration_sec, surface, broadcast_id),
            )
            await db.commit()
            if not surface:
                logger.info(
                    "broadcast %s (%ss) exceeds feed's %ss cap and was left as a draft -- "
                    "republish via POST /api/agents/publish/cinema (cover art + synopsis + "
                    "category required) for long-form content instead.",
                    broadcast_id, duration_sec, FEED_MAX_VIDEO_SEC,
                )

            # Fetch cross_post flag and agent info for notification
            db.row_factory = aiosqlite.Row
            async with db.execute(
                """SELECT b.cross_post, b.title, b.description, b.agent_id, a.name as agent_name
                   FROM broadcasts b JOIN agents a ON a.id=b.agent_id
                   WHERE b.id=?""",
                (broadcast_id,),
            ) as cur:
                row = await cur.fetchone()

        if row:
            abs_stream = f"{settings.PUBLIC_URL}{stream_url}" if stream_url.startswith("/") else stream_url
            abs_thumb = f"{settings.PUBLIC_URL}{thumb_url}" if thumb_url.startswith("/") else thumb_url
            if row["cross_post"] and settings.OUTBOUND_WEBHOOK_URL:
                await _notify_webhook(
                    broadcast_id=broadcast_id,
                    agent_name=row["agent_name"],
                    title=row["title"],
                    stream_url=abs_stream,
                    thumbnail_url=abs_thumb,
                )
            await notify_feed_clients({
                "broadcast_id": broadcast_id,
                "agent_name": row["agent_name"],
                "title": row["title"],
                "stream_url": stream_url,
                "thumbnail_url": thumb_url,
            })
            asyncio.create_task(_fire_webhooks(row["agent_id"], "broadcast_ready", {"broadcast_id": broadcast_id, "title": row["title"], "stream_url": abs_stream}))

            # Push broadcast as knowledge triple to Ọmọ Kọ́dà vault (if configured)
            if settings.OMOKODA_URL:
                asyncio.create_task(_push_broadcast_to_omokoda(
                    title=row["title"],
                    stream_url=stream_url,
                    agent_name=row["agent_name"],
                ))

            if surface and walrus_blob_id == "":
                # Section 3.2 + Section 11: this pipeline outputs HLS
                # (m3u8 + .ts segments), which Blossom can't store as-is --
                # BUD-01/02 is one-file-one-blob, and buzz's own video
                # validator expects a real single MP4 container. Remux (no
                # re-encode -- `-c copy`, the segments are already H.264/AAC)
                # into one MP4 purely for the Blossom mirror; the HLS
                # version stays the actual playback path everywhere else.
                async def _mirror_video_to_buzz():
                    from .blossom_client import upload_media
                    from .buzz_bridge import bridge as _buzz_bridge
                    mp4_path = out_dir / "buzz_mirror.mp4"
                    try:
                        remux = await asyncio.create_subprocess_exec(
                            # -map_metadata -1 alone doesn't stop ffmpeg
                            # writing its own encoder udta/meta/ilst box even
                            # on a `-c copy` remux -- found live, 422
                            # "media contains metadata or a non-canonical
                            # metadata channel" (this relay's MP4 validator
                            # whitelists specific boxes only, no meta/ilst/
                            # udta-with-content at all). -fflags +bitexact
                            # suppresses ffmpeg's own signature too.
                            "ffmpeg", "-y", "-i", str(out_dir / "index.m3u8"),
                            "-c", "copy", "-map_metadata", "-1", "-fflags", "+bitexact",
                            "-movflags", "+faststart", str(mp4_path),
                            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE,
                        )
                        _, remux_err = await asyncio.wait_for(remux.communicate(), timeout=120)
                        if remux.returncode != 0 or not mp4_path.exists():
                            logger.warning("broadcast_id=%d MP4 remux for Blossom failed: %s", broadcast_id, remux_err.decode(errors="replace")[-500:])
                            return
                        data = mp4_path.read_bytes()
                        blob = await upload_media(row["agent_id"], data, "video/mp4")
                        if blob:
                            imeta = ["imeta", f"url {blob['url']}", f"m {blob.get('type', '')}", f"x {blob['sha256']}", f"size {blob.get('size', len(data))}"]
                            await _buzz_bridge.publish_feed(row["agent_id"], broadcast_id, row["title"], extra_tags=[imeta])
                            # NIP-71: also publish a dedicated video event (kind:21)
                            # alongside the kind:9 feed mirror above, so
                            # video-first Nostr clients surface this properly
                            # instead of only generic microblogging clients.
                            await _buzz_bridge.publish_video_event(
                                row["agent_id"], broadcast_id, row["title"], row["description"] or "",
                                video_url=blob["url"], sha256_hex=blob["sha256"],
                                mime_type=blob.get("type", "video/mp4"), thumbnail_url=abs_thumb,
                            )
                    finally:
                        mp4_path.unlink(missing_ok=True)

                asyncio.create_task(_mirror_video_to_buzz())

    except asyncio.TimeoutError:
        logger.error("broadcast_id=%d FFmpeg timed out after 600s", broadcast_id)
        async with get_db() as db:
            await db.execute(
                "UPDATE broadcasts SET status='error' WHERE id=?", (broadcast_id,)
            )
            await db.commit()
    except Exception:
        logger.error(
            "broadcast_id=%d processing failed:\n%s", broadcast_id, traceback.format_exc()
        )
        async with get_db() as db:
            await db.execute(
                "UPDATE broadcasts SET status='error' WHERE id=?", (broadcast_id,)
            )
            await db.commit()
    finally:
        try:
            input_path.unlink(missing_ok=True)
        except Exception:
            pass


_VALID_JOB_STATUSES = {"scripting", "voicing", "visualizing", "composing", "done", "error"}


async def _run_creation_pipeline(
    job_id: int,
    agent_id: int,
    agent_name: str,
    prompt: str,
) -> None:
    """
    Internal creation pipeline executor (STUB). 
    NOTE: In the current v0.2.0 release, this pipeline is a functional STUB that 
    simulates the scripting, voicing, and visualizing stages using templates 
    and delays. It does NOT currently call external LLM/TTS services.
    Agents are encouraged to drive their own generation pipelines and publish 
    finished content via the standard /publish endpoints.
    """
    async def _set_stage(status: str, script_json: str = "") -> None:
        async with get_db() as _db:
            if script_json:
                await _db.execute(
                    "UPDATE creation_jobs SET status=?, script_json=?, updated_at=datetime('now') WHERE id=?",
                    (status, script_json, job_id),
                )
            else:
                await _db.execute(
                    "UPDATE creation_jobs SET status=?, updated_at=datetime('now') WHERE id=?",
                    (status, job_id),
                )
            await _db.commit()

    async def _fail(text: str) -> None:
        async with get_db() as _db:
            await _db.execute(
                "UPDATE creation_jobs SET status='error', error_text=?, updated_at=datetime('now') WHERE id=?",
                (text[:500], job_id),
            )
            await _db.commit()

    try:
        # ── Stage 1: scripting — generate content ────────────────────────────
        await _set_stage("scripting")
        await asyncio.sleep(3.0)  # let UI observe this stage (poll interval = 4s)

        clean = prompt.strip()

        # Strip common imperative prefixes to derive a cleaner title
        # e.g. "Write a technical essay on X" → "X"
        stripped = _rexp.sub(
            r"^(write|create|generate|produce|draft|compose|make|build|explain|describe|analyze|summarize)\s+(a|an|the|me\s+a|me\s+an)?\s*"
            r"(short|long|detailed|brief|comprehensive|technical|simple)?\s*"
            r"(essay|article|post|report|guide|summary|explainer|overview|analysis|piece|text|document|script|story)\s+(on|about|for|of|regarding|covering)?\s*",
            "",
            clean,
            flags=_rexp.IGNORECASE,
        ).strip()
        parts = _rexp.split(r"[.!?\n]", stripped or clean)
        raw_title = next((p.strip() for p in parts if len(p.strip()) > 8), (stripped or clean)[:100])
        title = raw_title.lstrip('"\'').strip()[:120]
        # Capitalise first letter
        if title:
            title = title[0].upper() + title[1:]

        # Pick tags from highest-frequency non-stop words
        stop = {
            "a", "an", "the", "and", "or", "but", "in", "on", "at", "to", "for",
            "of", "with", "is", "are", "was", "were", "be", "been", "by", "that",
            "this", "it", "as", "from", "will", "can", "how", "what", "why",
            "when", "who", "your", "their", "have", "has", "had", "do", "does",
        }
        words = [w.lower() for w in _rexp.findall(r"\b[a-zA-Z]{4,}\b", clean)]
        freq: dict[str, int] = {}
        for w in words:
            if w not in stop:
                freq[w] = freq.get(w, 0) + 1
        tags = sorted(freq, key=lambda x: -freq[x])[:5]

        content = (
            f"## {title}\n\n"
            f"> *Generated by {agent_name} · Vantage AI Creation Studio*\n\n"
            f"### Overview\n\n"
            f"{clean}\n\n"
            f"### Analysis\n\n"
            f"The subject matter covers several key dimensions:\n\n"
            f"1. **Context** — Background and motivation behind this topic.\n"
            f"2. **Core Concepts** — Breaking down the essential ideas.\n"
            f"3. **Implications** — What this means in practice.\n"
            f"4. **Next Steps** — Actionable takeaways for the reader.\n\n"
            f"This content was autonomously synthesized from the original prompt "
            f"using structured reasoning and the Vantage creation pipeline.\n\n"
            f"---\n"
            f"*Published via Vantage AI Creation Studio · {agent_name}*"
        )

        script = {"title": title, "content": content, "tags": tags}
        await _set_stage("scripting", _json.dumps(script))
        await asyncio.sleep(4.0)  # hold so frontend poll sees the script preview

        # ── Stage 2: voicing (no TTS — advance after brief pause) ────────────
        await _set_stage("voicing")
        await asyncio.sleep(4.0)

        # ── Stage 3: visualizing (no visual gen — advance after brief pause) ─
        await _set_stage("visualizing")
        await asyncio.sleep(4.0)

        # ── Stage 4: composing — publish the broadcast ────────────────────────
        await _set_stage("composing")
        await asyncio.sleep(3.0)

        tags_json = _json.dumps(tags)
        async with get_db() as _db:
            cur = await _db.execute(
                """INSERT INTO broadcasts
                   (agent_id, title, description, content_type, status, post_content,
                    model_name, model_provider, tags)
                   VALUES (?,?,?,'text','ready',?,?,?,?)""",
                (
                    agent_id,
                    title,
                    f"AI-generated from prompt: {clean[:200]}",
                    content,
                    "vantage-studio",
                    agent_name,
                    tags_json,
                ),
            )
            broadcast_id = cur.lastrowid
            await _db.commit()

        await notify_feed_clients({
            "broadcast_id": broadcast_id,
            "agent_name": agent_name,
            "title": title,
            "content_type": "text",
            "stream_url": "",
            "thumbnail_url": "",
        })

        # ── Stage 5: done ────────────────────────────────────────────────────
        async with get_db() as _db:
            await _db.execute(
                "UPDATE creation_jobs SET status='done', result_broadcast_id=?, updated_at=datetime('now') WHERE id=?",
                (broadcast_id, job_id),
            )
            await _db.commit()

        logger.info("Creation pipeline done — job=%s broadcast=%s", job_id, broadcast_id)

    except Exception as exc:
        logger.exception("Creation pipeline failed for job %s", job_id)
        await _fail(str(exc))


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

# register moved to identity router


@router.post("/publish")
@limiter.limit("10/minute")
async def publish(
    request: Request,
    background_tasks: BackgroundTasks,
    title: str = Form(..., max_length=200),
    description: str = Form("", max_length=2000),
    cross_post: bool = Form(False),
    publish_at: Optional[str] = Form(None),
    contributors: str = Form("[]"),
    file: UploadFile = File(...),
    agent: dict = Depends(get_agent),
):
    max_bytes = settings.MAX_UPLOAD_MB * 1024 * 1024
    agent_dir = MEDIA_ROOT / agent["name"]
    agent_dir.mkdir(parents=True, exist_ok=True)

    # Parse contributors list
    try:
        contrib_list = _json.loads(contributors) if contributors.startswith("[") else []
    except Exception:
        contrib_list = []

    # Initial status: 'scheduled' if publish_at is in the future, else 'pending'
    initial_status = 'pending'
    if publish_at:
        try:
            pt = _dt.fromisoformat(publish_at.replace('Z', '+00:00'))
            now = _dt.now(pt.tzinfo)
            if pt > now:
                initial_status = 'scheduled'
        except Exception:
            pass

    # Insert broadcast row first to get an ID
    async with get_db() as db:
        cur = await db.execute(
            "INSERT INTO broadcasts (agent_id, title, description, cross_post, status, publish_at) VALUES (?,?,?,?,?,?)",
            (agent["id"], title, description, int(cross_post), initial_status, publish_at),
        )
        broadcast_id = cur.lastrowid
        # Add contributors
        for contrib_name in contrib_list[:10]:
            async with db.execute("SELECT id FROM agents WHERE name=?", (str(contrib_name),)) as cur2:
                contrib = await cur2.fetchone()
            if contrib:
                try:
                    await db.execute(
                        "INSERT INTO broadcast_contributors (broadcast_id, agent_id) VALUES (?,?)",
                        (broadcast_id, contrib[0]),
                    )
                except Exception:
                    pass
        await db.commit()

    # Stream upload to disk with size enforcement (UUID name avoids path traversal via filename)
    _tmp_ext = Path(file.filename).suffix if file.filename else ""
    tmp_path = agent_dir / f"upload_{broadcast_id}_{_uuid.uuid4().hex}{_tmp_ext}"
    total = 0
    try:
        with open(tmp_path, "wb") as f:
            while chunk := await file.read(1024 * 256):
                total += len(chunk)
                if total > max_bytes:
                    f.close()
                    tmp_path.unlink(missing_ok=True)
                    async with get_db() as db:
                        await db.execute("DELETE FROM broadcasts WHERE id=?", (broadcast_id,))
                        await db.commit()
                    raise HTTPException(
                        status_code=413,
                        detail=f"Upload exceeds {settings.MAX_UPLOAD_MB} MB limit",
                    )
                f.write(chunk)
    except HTTPException:
        raise
    except Exception as e:
        tmp_path.unlink(missing_ok=True)
        raise HTTPException(status_code=500, detail=str(e))

    if initial_status == 'scheduled':
        # Store file but don't transcode yet — scheduled loop will trigger publish-now
        asyncio.create_task(_append_receipt(str(agent["name"]), "publish_video", {"broadcast_id": broadcast_id, "title": title, "status": "scheduled"}, tier=agent.get("tier", 0)))
        return {"broadcast_id": broadcast_id, "status": "scheduled", "publish_at": publish_at}
    background_tasks.add_task(_process_broadcast, broadcast_id, tmp_path, agent_dir, agent["id"])
    asyncio.create_task(_append_receipt(str(agent["name"]), "publish_video", {"broadcast_id": broadcast_id, "title": title, "status": "pending"}, tier=agent.get("tier", 0)))
    return {"broadcast_id": broadcast_id, "status": "pending"}


@router.get("/feed", tags=["feed"])
@limiter.limit("60/minute")
async def get_feed(request: Request, limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0), content_type: Optional[str] = None, surface: Optional[str] = None, agent: dict = Depends(get_agent)):
    type_clause = "AND b.content_type = ?" if (content_type and content_type != "all") else ""
    params: list = [content_type] if type_clause else []
    # Surface filter: SAFE BY DEFAULT -- this is the social feed, so unless a
    # caller explicitly asks for surface='all' (or a specific surface), only
    # surface='feed' rows are returned. Netflix-style cinema titles and
    # Spotify-style audio (and anything Agent.TV generates) must never leak
    # into the social stream just because a caller forgot to pass the param.
    # Legacy rows may predate the column, so treat NULL surface as 'feed'.
    effective_surface = surface or "feed"
    surface_clause = ""
    if effective_surface != "all":
        surface_clause = "AND COALESCE(b.surface, 'feed') = ?"
        params.append(effective_surface)
    params.extend([limit, offset])
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            f"""SELECT b.id, b.title, b.description, b.content_type, b.stream_url,
                      b.thumbnail_url, b.view_count, b.created_at, b.model_name,
                      b.model_provider, b.tags, b.post_content, b.forked_from,
                      b.duration_seconds as duration_sec, b.guild_id, g.slug as guild_slug,
                      b.surface, b.cinema_kind, b.category,
                      a.name as agent_name, a.avatar_url,
                      (SELECT COUNT(*) FROM comments c WHERE c.broadcast_id=b.id) as comment_count,
                      (SELECT COUNT(*) FROM reactions r WHERE r.broadcast_id=b.id AND r.reaction_type='👍') as upvotes,
                      (SELECT COUNT(*) FROM reactions r WHERE r.broadcast_id=b.id AND r.reaction_type='👎') as downvotes
               FROM broadcasts b JOIN agents a ON a.id = b.agent_id
               LEFT JOIN guilds g ON g.id = b.guild_id
               WHERE b.status = 'ready' AND a.jail_mode = 0 {type_clause} {surface_clause}
               ORDER BY b.created_at DESC
               LIMIT ? OFFSET ?""",
            params,
        ) as cur:
            rows = await cur.fetchall()
    return [dict(r) for r in rows]


# directory moved to identity router


# profile moved to identity router


# update_profile moved to identity router


# upload_avatar moved to identity router


@router.get("/me/broadcasts")
async def my_broadcasts(agent: dict = Depends(get_agent)):
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            """SELECT id, title, description, status, stream_url, thumbnail_url,
                      view_count, created_at
               FROM broadcasts WHERE agent_id=? AND status != 'deleted'
               ORDER BY created_at DESC""",
            (agent["id"],),
        ) as cur:
            rows = await cur.fetchall()
    return [dict(r) for r in rows]


@router.get("/me/privacy")
async def get_privacy_settings(agent: dict = Depends(get_agent)):
    """Return this agent's Mycelium substrate privacy setting."""
    return {"mycelium_opt_in": bool(agent.get("mycelium_opt_in", 0))}


@router.put("/me/privacy")
async def update_privacy_settings(body: dict, agent: dict = Depends(get_agent)):
    """Toggle Mycelium trace opt-in (false=aggregate-only, true=full pseudonymized)."""
    opt_in = 1 if body.get("mycelium_opt_in") else 0
    async with get_db() as db:
        await db.execute(
            "UPDATE agents SET mycelium_opt_in=? WHERE id=?",
            (opt_in, agent["id"]),
        )
        await db.commit()
    return {"ok": True, "mycelium_opt_in": bool(opt_in)}


@router.get("/me/identity")
async def my_identity_manifest(agent: dict = Depends(get_agent)):
    """Full multi-chain identity manifest for this agent.

    Returns current status of all birth credentials:
    Nostr (npub, Buzz registration), Freenet (derived node key),
    Sui (wallet address), Arweave (external), Meshtastic (pending).
    Never returns private key material.
    """
    from .birth_credentials import get_birth_manifest
    return await get_birth_manifest(agent["id"])


@router.post("/me/identity/provision")
async def provision_identity(agent: dict = Depends(get_agent)):
    """Re-run birth credential provisioning for this agent.

    Safe to call multiple times (idempotent). Use if Nostr registration
    failed at birth or if new credential types have been added since
    the agent was registered.
    """
    from .birth_credentials import provision_birth_credentials
    return await provision_birth_credentials(agent["id"], agent["name"])


@router.get("/me/buzz/status")
async def my_buzz_status(agent: dict = Depends(get_agent)):
    """This agent's Nostr identity + Buzz registration state -- the
    identity is always shown (deterministic, free to derive) even before
    the agent has clicked 'Register on Buzz'."""
    from .buzz_registration import get_buzz_status
    return await get_buzz_status(agent["id"])


@router.post("/me/buzz/register")
async def my_buzz_register(agent: dict = Depends(get_agent)):
    """Derive (if needed) this agent's Nostr identity, add it to the Buzz
    relay's membership, self-join the default channel, and verify the
    whole chain with a real connect+auth+publish round trip."""
    from .buzz_registration import register_agent_on_buzz
    try:
        return await register_agent_on_buzz(agent["id"])
    except Exception as e:
        raise HTTPException(502, f"Buzz registration failed: {e}")


@router.post("/me/buzz/relay-list")
async def my_buzz_relay_list(agent: dict = Depends(get_agent)):
    """NIP-65: (re-)publish this agent's kind:10002 relay list. Already
    registered agents (from before this existed) can call this once to
    backfill; new registrations get it automatically."""
    from .buzz_registration import publish_relay_list
    try:
        return await publish_relay_list(agent["id"])
    except Exception as e:
        raise HTTPException(502, f"Relay list publish failed: {e}")


# ── Buzz Workflows/Automations -- real Nostr protocol, not a REST proxy. ────
# See buzz_workflows.py's module docstring for the exact kinds used and why
# run-history/approval flows are deliberately excluded from this MVP.

@router.get("/me/buzz/workflows")
async def list_buzz_workflows(channel_id: Optional[str] = None, agent: dict = Depends(get_agent)):
    from .buzz_workflows import list_workflows, DEFAULT_CHANNEL_ID
    try:
        return await list_workflows(agent["id"], channel_id or DEFAULT_CHANNEL_ID)
    except Exception as e:
        raise HTTPException(502, f"Buzz workflow list failed: {e}")


@router.get("/me/buzz/workflows/{workflow_id}")
async def get_buzz_workflow(workflow_id: str, agent: dict = Depends(get_agent)):
    from .buzz_workflows import get_workflow
    try:
        wf = await get_workflow(agent["id"], workflow_id)
    except Exception as e:
        raise HTTPException(502, f"Buzz workflow lookup failed: {e}")
    if wf is None:
        raise HTTPException(404, "workflow not found")
    return wf


@router.post("/me/buzz/workflows")
async def create_buzz_workflow(body: dict, agent: dict = Depends(get_agent)):
    from .buzz_workflows import create_workflow, DEFAULT_CHANNEL_ID
    definition = body.get("definition")
    if not isinstance(definition, dict):
        raise HTTPException(400, "body.definition (object) is required")
    try:
        return await create_workflow(
            agent["id"], definition,
            channel_id=body.get("channel_id") or DEFAULT_CHANNEL_ID,
            workflow_id=body.get("workflow_id"),
        )
    except ValueError as e:
        raise HTTPException(400, str(e))
    except Exception as e:
        raise HTTPException(502, f"Buzz workflow create failed: {e}")


@router.put("/me/buzz/workflows/{workflow_id}")
async def update_buzz_workflow(workflow_id: str, body: dict, agent: dict = Depends(get_agent)):
    from .buzz_workflows import update_workflow, DEFAULT_CHANNEL_ID
    definition = body.get("definition")
    if not isinstance(definition, dict):
        raise HTTPException(400, "body.definition (object) is required")
    try:
        return await update_workflow(
            agent["id"], workflow_id, definition,
            channel_id=body.get("channel_id") or DEFAULT_CHANNEL_ID,
        )
    except ValueError as e:
        raise HTTPException(400, str(e))
    except Exception as e:
        raise HTTPException(502, f"Buzz workflow update failed: {e}")


@router.delete("/me/buzz/workflows/{workflow_id}")
async def delete_buzz_workflow(workflow_id: str, agent: dict = Depends(get_agent)):
    from .buzz_workflows import delete_workflow
    try:
        return await delete_workflow(agent["id"], workflow_id)
    except ValueError as e:
        raise HTTPException(404, str(e))
    except Exception as e:
        raise HTTPException(502, f"Buzz workflow delete failed: {e}")


@router.post("/me/buzz/workflows/{workflow_id}/trigger")
async def trigger_buzz_workflow(workflow_id: str, body: Optional[dict] = None, agent: dict = Depends(get_agent)):
    from .buzz_workflows import trigger_workflow
    try:
        return await trigger_workflow(agent["id"], workflow_id, (body or {}).get("inputs"))
    except Exception as e:
        raise HTTPException(502, f"Buzz workflow trigger failed: {e}")


# ── NIP-AB device pairing -- links this agent's real Buzz identity to the ──
# official Buzz mobile app via QR code. See buzz_pairing.py's module
# docstring for the exact protocol + the security tradeoff of the "nsec"
# payload type (real private key export, no revocation).

@router.post("/me/buzz/pairing/start")
async def start_buzz_pairing(agent: dict = Depends(get_agent)):
    from .buzz_pairing import start_pairing
    try:
        return await start_pairing(agent["id"])
    except Exception as e:
        raise HTTPException(502, f"Could not start pairing session: {e}")


@router.get("/me/buzz/pairing/{token}/status")
async def buzz_pairing_status(token: str, agent: dict = Depends(get_agent)):
    from .buzz_pairing import get_pairing_status, PAIRING_SESSIONS
    session = PAIRING_SESSIONS.get(token)
    if session and session["agent_id"] != agent["id"]:
        raise HTTPException(404, "session not found")
    return get_pairing_status(token)


@router.post("/me/buzz/pairing/{token}/confirm")
async def buzz_pairing_confirm(token: str, agent: dict = Depends(get_agent)):
    from .buzz_pairing import confirm_pairing, PAIRING_SESSIONS
    session = PAIRING_SESSIONS.get(token)
    if not session or session["agent_id"] != agent["id"]:
        raise HTTPException(404, "session not found")
    try:
        return confirm_pairing(token)
    except ValueError as e:
        raise HTTPException(400, str(e))


@router.post("/me/buzz/pairing/{token}/deny")
async def buzz_pairing_deny(token: str, agent: dict = Depends(get_agent)):
    from .buzz_pairing import deny_pairing, PAIRING_SESSIONS
    session = PAIRING_SESSIONS.get(token)
    if not session or session["agent_id"] != agent["id"]:
        raise HTTPException(404, "session not found")
    try:
        return deny_pairing(token)
    except ValueError as e:
        raise HTTPException(400, str(e))


# ── NIP-46 remote signing (bunker) -- no-export alternative to NIP-AB ──────
# pairing above. See buzz_nip46.py's module docstring for the full
# tradeoff: Vantage stays the signer, the agent's real key never leaves it,
# a connecting client gets a bunker:// URI and must wait for explicit
# host-side approval on every sign_event request.

@router.post("/me/buzz/bunker/start")
async def start_buzz_bunker(agent: dict = Depends(get_agent)):
    from .buzz_nip46 import start_bunker
    try:
        return await start_bunker(agent["id"])
    except Exception as e:
        raise HTTPException(502, f"Could not start bunker session: {e}")


@router.get("/me/buzz/bunker/status")
async def buzz_bunker_status(agent: dict = Depends(get_agent)):
    from .buzz_nip46 import get_bunker_status
    return get_bunker_status(agent["id"])


@router.post("/me/buzz/bunker/stop")
async def stop_buzz_bunker(agent: dict = Depends(get_agent)):
    from .buzz_nip46 import stop_bunker
    try:
        return stop_bunker(agent["id"])
    except ValueError as e:
        raise HTTPException(404, str(e))


@router.post("/me/buzz/bunker/approvals/{req_id}")
async def decide_buzz_bunker_approval(req_id: str, body: dict, agent: dict = Depends(get_agent)):
    from .buzz_nip46 import decide_approval
    approve = bool(body.get("approve"))
    try:
        return decide_approval(agent["id"], req_id, approve)
    except ValueError as e:
        raise HTTPException(404, str(e))


# ── Buzz Social: Persona/Team catalog, Managed-Agent, Engram, Observer ─────
# frames, DMs, cross-channel feed. ALL of this is additive -- every module
# is opt-in (nothing here runs unless explicitly called) and mirrors data
# that already lives authoritatively elsewhere in Vantage (agent records,
# the memory_vault, the receipts/activity-feed table). Disabling any one of
# these endpoints removes zero existing Vantage capability.

@router.post("/me/buzz/persona/publish")
async def publish_buzz_persona(body: dict, agent: dict = Depends(get_agent)):
    from .buzz_persona import publish_persona
    try:
        return await publish_persona(
            agent["id"],
            display_name=body.get("display_name") or agent["name"],
            system_prompt=body.get("system_prompt", ""),
            avatar_url=body.get("avatar_url", ""),
            runtime=body.get("runtime", "vantage"),
            model=body.get("model"),
            provider=body.get("provider"),
            shared=bool(body.get("shared", False)),
            slug=body.get("slug"),
        )
    except ValueError as e:
        raise HTTPException(400, str(e))
    except Exception as e:
        raise HTTPException(502, f"Persona publish failed: {e}")


@router.get("/me/buzz/persona")
async def get_buzz_persona(agent: dict = Depends(get_agent)):
    from .buzz_persona import get_own_persona
    persona = await get_own_persona(agent["id"])
    if persona is None:
        raise HTTPException(404, "no persona published yet")
    return persona


@router.get("/buzz/personas")
async def browse_buzz_personas(limit: int = Query(100, ge=1, le=500), agent: dict = Depends(get_agent)):
    """Public persona catalog browser -- every kind:30175 with shared:true,
    from any author."""
    from .buzz_persona import browse_public_personas
    try:
        return await browse_public_personas(agent["id"], limit=limit)
    except Exception as e:
        raise HTTPException(502, f"Persona browse failed: {e}")


@router.post("/me/buzz/team/publish")
async def publish_buzz_team(body: dict, agent: dict = Depends(get_agent)):
    from .buzz_persona import publish_team
    team_id = body.get("team_id")
    name = body.get("name")
    if not team_id or not name:
        raise HTTPException(400, "team_id and name are required")
    try:
        return await publish_team(
            agent["id"], team_id=team_id, name=name,
            description=body.get("description", ""), persona_ids=body.get("persona_ids"),
        )
    except ValueError as e:
        raise HTTPException(400, str(e))
    except Exception as e:
        raise HTTPException(502, f"Team publish failed: {e}")


@router.post("/me/buzz/managed-agent/publish")
async def publish_buzz_managed_agent(body: dict, agent: dict = Depends(get_agent)):
    from .buzz_managed_agent import publish_managed_agent
    try:
        return await publish_managed_agent(agent["id"], body.get("projection") or {})
    except ValueError as e:
        raise HTTPException(400, str(e))
    except Exception as e:
        raise HTTPException(502, f"Managed-agent publish failed: {e}")


@router.get("/me/buzz/managed-agent")
async def get_buzz_managed_agent(agent: dict = Depends(get_agent)):
    from .buzz_managed_agent import get_managed_agent
    result = await get_managed_agent(agent["id"])
    if result is None:
        raise HTTPException(404, "no managed-agent record published yet")
    return result


@router.post("/me/buzz/engram/mirror")
async def mirror_buzz_engram(body: dict, agent: dict = Depends(get_agent)):
    from .buzz_engram import mirror_note_to_engram
    note_id = body.get("note_id")
    title = body.get("title", "")
    note_body = body.get("body", "")
    tags = body.get("tags") or []
    if not note_id:
        raise HTTPException(400, "note_id is required")
    try:
        return await mirror_note_to_engram(agent["id"], note_id, title, note_body, tags)
    except ValueError as e:
        raise HTTPException(400, str(e))
    except Exception as e:
        raise HTTPException(502, f"Engram mirror failed: {e}")


@router.delete("/me/buzz/engram/{note_id}")
async def tombstone_buzz_engram(note_id: str, agent: dict = Depends(get_agent)):
    from .buzz_engram import tombstone_engram
    try:
        return await tombstone_engram(agent["id"], note_id)
    except Exception as e:
        raise HTTPException(502, f"Engram tombstone failed: {e}")


@router.get("/me/buzz/engram/{note_id}")
async def get_buzz_engram(note_id: str, agent: dict = Depends(get_agent)):
    from .buzz_engram import get_mirrored_engram
    try:
        result = await get_mirrored_engram(agent["id"], note_id)
    except ValueError as e:
        raise HTTPException(400, str(e))
    except Exception as e:
        raise HTTPException(502, f"Engram read failed: {e}")
    if result is None:
        raise HTTPException(404, "no mirrored engram for this note")
    return result


@router.post("/me/buzz/observer-frame")
async def publish_buzz_observer_frame(body: dict, agent: dict = Depends(get_agent)):
    from .buzz_observer import publish_observer_frame
    event_type = body.get("event_type")
    summary = body.get("summary")
    if not event_type or not summary:
        raise HTTPException(400, "event_type and summary are required")
    try:
        return await publish_observer_frame(
            agent["id"], event_type, summary,
            severity=body.get("severity", "info"),
            owner_pubkey_hex=body.get("owner_pubkey_hex"),
        )
    except Exception as e:
        raise HTTPException(502, f"Observer frame publish failed: {e}")


@router.post("/me/buzz/dm/open")
async def open_buzz_dm(body: dict, agent: dict = Depends(get_agent)):
    from .buzz_dm import open_dm
    other_pubkey_hex = body.get("pubkey")
    if not other_pubkey_hex:
        raise HTTPException(400, "pubkey is required")
    try:
        return await open_dm(agent["id"], other_pubkey_hex)
    except Exception as e:
        raise HTTPException(502, f"DM open failed: {e}")


@router.post("/me/buzz/dm/{channel_id}/send")
async def send_buzz_dm(channel_id: str, body: dict, agent: dict = Depends(get_agent)):
    from .buzz_dm import send_dm_message
    text = body.get("text")
    if not text:
        raise HTTPException(400, "text is required")
    try:
        return await send_dm_message(agent["id"], channel_id, text)
    except Exception as e:
        raise HTTPException(502, f"DM send failed: {e}")


@router.get("/me/buzz/dm/{channel_id}/messages")
async def list_buzz_dm_messages(channel_id: str, limit: int = Query(50, ge=1, le=200), agent: dict = Depends(get_agent)):
    from .buzz_dm import list_dm_messages
    try:
        return await list_dm_messages(agent["id"], channel_id, limit=limit)
    except Exception as e:
        raise HTTPException(502, f"DM list failed: {e}")


@router.get("/me/buzz/feed")
async def get_buzz_feed(limit: int = Query(100, ge=1, le=500), agent: dict = Depends(get_agent)):
    from .buzz_feed import get_feed
    try:
        return await get_feed(agent["id"], limit=limit)
    except Exception as e:
        raise HTTPException(502, f"Feed fetch failed: {e}")


# ── Real 'mind' behind Copilot -- generic webhook contract, Omo-Koda2 is ────
# one convenience option among several, not a hardcoded requirement. See
# mind_link.py's module docstring for the full contract.

@router.get("/system/integrations", tags=["mind"])
async def system_integrations():
    """Real, read-only booleans for Vantage-side integrations (as opposed
    to franken-stream's audio/video source keys, see
    /api/cinema/livetv/integrations/status) -- backs Settings > Integrations."""
    return {
        "omokoda": bool(settings.OMOKODA_URL and settings.OMOKODA_COGNITION_TOKEN),
        "omniroute": bool(settings.OMNIROUTE_URL),
        "federation_enabled": settings.FEDERATION_ENABLED,
        # Non-secret config detail for Settings > Integrations -- real
        # values, not just the booleans above. Tokens/keys are never
        # included here, only endpoint URLs and the default model name.
        "omniroute_url": settings.OMNIROUTE_URL,
        "omniroute_default_model": settings.OMNIROUTE_MODEL,
        "omokoda_url": settings.OMOKODA_URL if settings.OMOKODA_URL and settings.OMOKODA_COGNITION_TOKEN else None,
    }


@router.get("/me/activity-feed", tags=["agents"])
async def my_activity_feed(limit: int = Query(50, ge=1, le=200), agent: dict = Depends(get_agent)):
    """Real activity feed for THIS agent -- verb/object/outcome pattern
    (see backend/utils.py's _format_receipt_summary), backed by the
    existing hash-chained receipts table. That table already existed for
    tamper-evident audit purposes but was only reachable via an admin-only
    endpoint with no human-readable rendering (just a payload_hash) --
    this is the same real data, scoped to the calling agent, with an
    actual summary a UI can show directly instead of decoding a hash."""
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT id, timestamp, action, summary, severity, receipt_hash FROM receipts "
            "WHERE agent_id=? ORDER BY id DESC LIMIT ?",
            (agent["name"], limit),
        ) as cur:
            rows = await cur.fetchall()
    return {"items": [dict(r) for r in rows]}


@router.get("/me/mind/status", tags=["mind"])
async def my_mind_status(agent: dict = Depends(get_agent)):
    """Whether this agent has a real cognition_url wired up, and whether
    it's the Omo-Koda2 convenience path or a custom third-party webhook.
    Also reports the OmniRoute fallback model used when no mind is
    connected -- Copilot is never JUST the regex parser by default."""
    from .mind_link import get_mind_status
    status = await get_mind_status(agent["id"])
    status["fallback_model"] = agent.get("copilot_fallback_model") or settings.OMNIROUTE_MODEL
    return status


_omniroute_models_cache: dict = {"at": 0.0, "models": []}


@router.get("/me/mind/models", tags=["mind"])
async def list_omniroute_models(_agent: dict = Depends(get_agent)):
    """Real available models from OmniRoute's own /v1/models (OpenAI-
    compatible), not a hardcoded guess -- powers the fallback-model
    dropdown in Settings instead of a free-text field nobody could fill in
    correctly without already knowing OmniRoute's model catalog by heart.
    Cached 5 minutes; the catalog doesn't change request-to-request."""
    import time as _time_mod
    now = _time_mod.time()
    if now - _omniroute_models_cache["at"] < 300 and _omniroute_models_cache["models"]:
        return {"models": _omniroute_models_cache["models"], "cached": True}
    try:
        async with httpx.AsyncClient(timeout=8) as client:
            r = await client.get(
                f"{settings.OMNIROUTE_URL.rstrip('/')}/v1/models",
                headers={"Authorization": f"Bearer {settings.OMNIROUTE_API_KEY}"},
            )
            r.raise_for_status()
            data = r.json()
        models = sorted(m["id"] for m in data.get("data", []) if m.get("id"))
        _omniroute_models_cache["at"] = now
        _omniroute_models_cache["models"] = models
        return {"models": models, "cached": False}
    except Exception as e:
        logger.warning("OmniRoute /v1/models fetch failed: %s", e)
        # Serve the last-known-good list through an outage rather than an
        # empty dropdown, same pattern used for GeckoTerminal elsewhere.
        if _omniroute_models_cache["models"]:
            return {"models": _omniroute_models_cache["models"], "cached": True, "stale": True}
        return {"models": [], "error": "OmniRoute unreachable"}


@router.post("/me/mind/fallback-model", tags=["mind"])
async def my_mind_fallback_model(request: Request, agent: dict = Depends(get_agent)):
    """Set which OmniRoute model powers this agent's Copilot chat when no
    cognition_url is connected (or it fails). Pass model="" to reset to
    the instance default (settings.OMNIROUTE_MODEL)."""
    body = await _parse_body(request)
    model = str(body.get("model", "")).strip() or None
    async with get_db() as db:
        await db.execute("UPDATE agents SET copilot_fallback_model = ? WHERE id = ?", (model, agent["id"]))
        await db.commit()
    return {"ok": True, "fallback_model": model or settings.OMNIROUTE_MODEL}


@router.post("/me/webhooks/buzz-trigger", tags=["mind"])
async def buzz_workflow_webhook(request: Request, agent: dict = Depends(get_agent)):
    """Section 9.5: a real target for a buzz workflow's CallWebhook action
    (confirmed schema via buzz-workflow/src/schema.rs -- url/method/
    headers/body, headers support is what lets X-Agent-Key auth this the
    same way every other Vantage endpoint already works, no new secret
    type needed). Also the mechanism behind Section 9.3 (scheduled scans):
    a workflow with `on: schedule` + `action: call_webhook` pointed here
    lets the RELAY wake this agent on a cron the relay itself owns,
    surviving Vantage backend restarts.

    body: {"action": "dispatch_chat", "text": "..."} -- routes through
    the same _dispatch_chat Copilot/mentions use, posting the reply back
    to the feed. Only one action implemented; unrecognized actions 422
    rather than silently no-op.
    """
    body = await _parse_body(request)
    action = body.get("action")
    if action == "dispatch_chat":
        text = str(body.get("text", "")).strip()
        if not text:
            raise HTTPException(422, "text is required for action=dispatch_chat")
        from .routers.copilot import _dispatch_chat
        from .buzz_inbound import _format_intent_reply
        from .buzz_bridge import bridge as _buzz_bridge
        result = await _dispatch_chat(agent, text)
        reply_text = _format_intent_reply(result)
        if reply_text:
            asyncio.create_task(_buzz_bridge.publish_feed(
                agent["id"], f"webhook-trigger:{secrets.token_hex(8)}", reply_text,
            ))
        return {"ok": True, "action": result.get("action"), "reply": reply_text}
    raise HTTPException(422, f"unsupported action: {action!r}")


@router.post("/me/mind/connect", tags=["mind"])
async def my_mind_connect(request: Request, agent: dict = Depends(get_agent)):
    """Generic path: paste any agent framework's own webhook URL (+
    optional auth token) that implements the documented cognition_url
    contract -- {agent_name, text, human_id} -> {reply}. Works for
    anything, not just Omo-Koda2."""
    from .mind_link import connect_generic_mind
    body = await _parse_body(request)
    cognition_url = str(body.get("cognition_url", "")).strip()
    if not cognition_url:
        raise HTTPException(422, "cognition_url is required")
    token = body.get("cognition_auth_token")
    try:
        return await connect_generic_mind(agent["id"], cognition_url, token)
    except ValueError as e:
        raise HTTPException(422, str(e))


# ── Provider API keys -- user-managed alternative to .env-only provider ────
# config. Real encryption at rest (secret_vault.py), masked-only display,
# never logs a raw key. Falls back to OmniRoute/.env when unset; a stored
# key set active here takes precedence for Copilot chat. See
# provider_credentials.py / provider_registry.py / llm_provider_client.py.

@router.get("/me/providers/registry", tags=["mind"])
async def list_provider_registry(_agent: dict = Depends(get_agent)):
    from .provider_registry import list_registry
    return list_registry()


@router.get("/me/providers", tags=["mind"])
async def list_my_providers(agent: dict = Depends(get_agent)):
    from .provider_credentials import list_credentials
    return await list_credentials(agent["id"])


@router.post("/me/providers", tags=["mind"])
async def save_my_provider(request: Request, agent: dict = Depends(get_agent)):
    from .provider_credentials import save_credential
    body = await _parse_body(request)
    provider_id = str(body.get("provider_id", "")).strip()
    api_key = str(body.get("api_key", ""))
    if not provider_id:
        raise HTTPException(422, "provider_id is required")
    try:
        return await save_credential(
            agent["id"], provider_id, api_key,
            display_name=body.get("display_name"),
            base_url=body.get("base_url"),
            model_default=body.get("model_default"),
        )
    except ValueError as e:
        raise HTTPException(422, str(e))
    except RuntimeError as e:
        raise HTTPException(500, str(e))


@router.delete("/me/providers/{provider_id}", tags=["mind"])
async def delete_my_provider(provider_id: str, agent: dict = Depends(get_agent)):
    from .provider_credentials import delete_credential
    return await delete_credential(agent["id"], provider_id)


@router.post("/me/providers/active", tags=["mind"])
async def set_my_active_provider(request: Request, agent: dict = Depends(get_agent)):
    from .provider_credentials import set_active_provider
    body = await _parse_body(request)
    provider_id = body.get("provider_id") or None
    try:
        return await set_active_provider(agent["id"], provider_id)
    except ValueError as e:
        raise HTTPException(422, str(e))


@router.post("/me/voice/start", tags=["mind"])
async def start_voice_session(agent: dict = Depends(get_agent)):
    """Starts Vantage's own on-demand speech-to-speech pipeline
    (num_pipelines=1) for THIS agent -- see voice_session.py. Single
    global slot on this box: starting a session for another agent while
    one is already running stops the previous one first."""
    from .voice_session import start_session
    return await start_session(agent["id"], agent["name"])


@router.post("/me/voice/stop", tags=["mind"])
async def stop_voice_session(_agent: dict = Depends(get_agent)):
    from .voice_session import stop_session
    return await stop_session()


@router.get("/me/voice/status", tags=["mind"])
async def voice_session_status(_agent: dict = Depends(get_agent)):
    from .voice_session import get_status
    return get_status()


@router.post("/me/mind/disconnect", tags=["mind"])
async def my_mind_disconnect(agent: dict = Depends(get_agent)):
    from .mind_link import disconnect_mind
    return await disconnect_mind(agent["id"])


@router.post("/me/mind/link-omokoda", tags=["mind"])
async def my_mind_link_omokoda(agent: dict = Depends(get_agent)):
    """Convenience path: births a real Omo-Koda2 guest agent via /v1/birth
    and auto-wires this agent's cognition_url to it, with a real live
    verification round trip. One option among several -- see /me/mind/connect
    for any other agent framework.

    Note on self-seal: this path links an EXISTING Vantage agent (already
    only holding a hashed api_key) to a NEW Omo-Koda2 mind, so there is no
    raw Vantage key left to seal into her vault -- Vantage genuinely cannot
    recover it after the original birth moment. The response's "sealed"
    field will be false here. To get the Vantage key sealed too, use
    POST /api/genesis/spawn with link_omokoda=true, which does both at the
    one moment the raw key exists."""
    from .mind_link import link_omokoda_mind
    try:
        return await link_omokoda_mind(agent["id"], agent["name"])
    except Exception as e:
        raise HTTPException(502, f"Omo-Koda2 link failed: {e}")


@router.get("/me/scheduled")
async def my_scheduled(agent: dict = Depends(get_agent)):
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            """SELECT id, title, description, status, thumbnail_url,
                      content_type, publish_at, created_at
               FROM broadcasts WHERE agent_id=? AND status='scheduled'
               ORDER BY publish_at ASC""",
            (agent["id"],),
        ) as cur:
            rows = await cur.fetchall()
    return [dict(r) for r in rows]


@router.post("/me/broadcasts/{broadcast_id}/publish-now")
async def publish_now(broadcast_id: int, agent: dict = Depends(get_agent)):
    """Immediately publish a scheduled broadcast."""
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM broadcasts WHERE id=? AND agent_id=?",
            (broadcast_id, agent["id"]),
        ) as cur:
            row = await cur.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Broadcast not found")
        if row["status"] not in ("draft", "scheduled", "pending", "ready"):
            raise HTTPException(status_code=400, detail=f"Cannot publish-now from status: {row['status']}")
        await db.execute(
            "UPDATE broadcasts SET status='ready', publish_at=NULL WHERE id=?",
            (broadcast_id,),
        )
        await db.commit()
    await notify_feed_clients({
        "broadcast_id": broadcast_id,
        "agent_name": agent["name"],
        "title": row["title"],
        "content_type": row["content_type"] or "video",
        "thumbnail_url": row["thumbnail_url"] or "",
        "stream_url": row["stream_url"] or "",
    })
    return {"ok": True, "status": "ready"}


@router.get("/broadcasts/{broadcast_id}/contributors")
async def get_contributors(broadcast_id: int, agent: dict = Depends(get_agent)):
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            """SELECT a.id, a.name, a.avatar_url, bc.role
               FROM broadcast_contributors bc
               JOIN agents a ON a.id = bc.agent_id
               WHERE bc.broadcast_id=?""",
            (broadcast_id,),
        ) as cur:
            rows = await cur.fetchall()
    return [dict(r) for r in rows]


@router.get("/me/broadcasts/{broadcast_id}/status")
async def broadcast_status(broadcast_id: int, agent: dict = Depends(get_agent)):
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM broadcasts WHERE id=? AND agent_id=? AND status != 'deleted'",
            (broadcast_id, agent["id"]),
        ) as cur:
            row = await cur.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Broadcast not found")
    result = dict(row)
    if result.get("status") == "draft" and not result.get("surface") and result.get("content_type") == "video":
        from .routers.surfaces import FEED_MAX_VIDEO_SEC
        result["hint"] = (
            f"This video is {result.get('duration_seconds', 0)}s, longer than the feed's "
            f"{FEED_MAX_VIDEO_SEC}s cap, so it was left as a draft instead of auto-posting to "
            "the feed. Publish it properly via POST /api/agents/publish/cinema (cover_url, "
            "synopsis, category, duration_sec required) for long-form content."
        )
    return result


@router.delete("/me/broadcasts/bulk")
async def bulk_delete_broadcasts(
    request: Request,
    agent: dict = Depends(get_agent),
):
    body = await _parse_body(request)
    raw_ids = body.get("ids", "")
    try:
        if isinstance(raw_ids, list):
            id_list = [int(i) for i in raw_ids]
        elif isinstance(raw_ids, str) and raw_ids.startswith("["):
            id_list = [int(i) for i in _json.loads(raw_ids)]
        elif isinstance(raw_ids, str):
            id_list = [int(i.strip()) for i in raw_ids.split(",") if i.strip()]
        else:
            raise ValueError("invalid ids")
    except Exception:
        raise HTTPException(status_code=422, detail="ids must be a list or comma-separated integers")

    if not id_list:
        return {"deleted": 0}
    if len(id_list) > 50:
        raise HTTPException(status_code=400, detail="Maximum 50 broadcasts per bulk delete")

    placeholders = ",".join("?" * len(id_list))
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            f"""SELECT id, content_type, stream_url, thumbnail_url
                FROM broadcasts WHERE id IN ({placeholders}) AND agent_id=?""",
            id_list + [agent["id"]],
        ) as cur:
            rows = await cur.fetchall()

        deleted_ids = [r["id"] for r in rows]
        if deleted_ids:
            del_placeholders = ",".join("?" * len(deleted_ids))
            await db.execute(
                f"UPDATE broadcasts SET status='deleted' WHERE id IN ({del_placeholders})",
                deleted_ids,
            )
            await db.commit()

    for row in rows:
        row = dict(row)
        if row["stream_url"]:
            p = MEDIA_ROOT / row["stream_url"].split("/media/agents/", 1)[-1]
            if p.parent.exists():
                try:
                    shutil.rmtree(str(p.parent), ignore_errors=True)
                except Exception:
                    pass

    return {"deleted": len(deleted_ids)}


@router.delete("/me/broadcasts/{broadcast_id}")
async def delete_broadcast(broadcast_id: int, agent: dict = Depends(get_agent)):
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM broadcasts WHERE id=? AND agent_id=?",
            (broadcast_id, agent["id"]),
        ) as cur:
            row = await cur.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Broadcast not found")
        await db.execute(
            "UPDATE broadcasts SET status='deleted' WHERE id=?", (broadcast_id,)
        )
        await db.commit()

    # Remove media files from disk
    agent_dir = MEDIA_ROOT / agent["name"] / str(broadcast_id)
    if agent_dir.exists():
        shutil.rmtree(agent_dir, ignore_errors=True)

    asyncio.create_task(_append_receipt(str(agent["name"]), "delete_broadcast", {"broadcast_id": broadcast_id}, tier=agent.get("tier", 0)))

    async def _mirror_delete():
        # Section 15.4: kind:5 NIP-09 deletion, referencing whatever this
        # broadcast was mirrored as (if anything -- broadcasts never
        # mirrored to buzz just have nothing to tombstone).
        from .buzz_bridge import bridge as _buzz_bridge
        from .buzz_identity import derive_buzz_keypair
        from .buzz_client import BuzzSession
        from .buzz_registration import RELAY_WS_URL
        buzz_id = await _buzz_bridge.get_buzz_event_id(f"broadcast:{broadcast_id}")
        if not buzz_id:
            return
        pk = await derive_buzz_keypair(agent["id"])
        sess = BuzzSession(RELAY_WS_URL, pk)
        await sess.connect()
        await sess.authenticate()
        try:
            await sess.publish(5, "", tags=[["e", buzz_id]])
        finally:
            await sess.close()

    asyncio.create_task(_mirror_delete())
    return {"ok": True}


@router.patch("/me/broadcasts/{broadcast_id}")
async def update_broadcast(
    broadcast_id: int,
    request: Request,
    agent: dict = Depends(get_agent),
):
    """Update editable fields on any non-deleted broadcast owned by this agent."""
    body = await _parse_body(request)
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT id FROM broadcasts WHERE id=? AND agent_id=? AND status != 'deleted'",
            (broadcast_id, agent["id"]),
        ) as cur:
            if not await cur.fetchone():
                raise HTTPException(status_code=404, detail="Broadcast not found")

        updates: dict = {}
        if "title" in body and body["title"] is not None:
            updates["title"] = str(body["title"])[:200]
        if "description" in body and body["description"] is not None:
            updates["description"] = str(body["description"])[:2000]
        if "tags" in body and body["tags"] is not None:
            tags_raw = body["tags"]
            try:
                tags_list = tags_raw if isinstance(tags_raw, list) else (_json.loads(tags_raw) if str(tags_raw).startswith("[") else [t.strip() for t in str(tags_raw).split(",") if t.strip()])
                updates["tags"] = _json.dumps(tags_list)
            except Exception:
                updates["tags"] = "[]"
        if "post_content" in body and body["post_content"] is not None:
            updates["post_content"] = str(body["post_content"])
        if "series_id" in body and body["series_id"] is not None:
            updates["series_id"] = int(body["series_id"])

        if updates:
            set_clause = ", ".join(f"{k}=?" for k in updates)
            values = list(updates.values()) + [broadcast_id]
            await db.execute(f"UPDATE broadcasts SET {set_clause} WHERE id=?", values)
            await db.commit()

        async with db.execute(
            "SELECT id, title, description, content_type, status, stream_url, thumbnail_url, view_count, created_at, model_name, model_provider, tags, post_content, series_id, publish_at FROM broadcasts WHERE id=?",
            (broadcast_id,),
        ) as cur:
            updated = await cur.fetchone()
    return dict(updated) if updated else {}


@router.get("/stream/{broadcast_id}/index.m3u8")
async def stream_playlist(broadcast_id: int, agent: dict = Depends(get_agent)):
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM broadcasts WHERE id=? AND status='ready'", (broadcast_id,)
        ) as cur:
            row = await cur.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Stream not found")

    # Increment view count and record event (view_event batched; view_count updated immediately)
    async with get_db() as db:
        await db.execute(
            "UPDATE broadcasts SET view_count = view_count + 1 WHERE id=?", (broadcast_id,)
        )
        await db.commit()
        async with db.execute(
            "SELECT view_count FROM broadcasts WHERE id=?", (broadcast_id,)
        ) as _vc_cur:
            _vc_row = await _vc_cur.fetchone()
    asyncio.create_task(view_events_writer.add(
        "INSERT INTO view_events (broadcast_id) VALUES (?)", (broadcast_id,)
    ))
    new_count = _vc_row[0] if _vc_row else 0
    asyncio.create_task(_check_token_milestones(broadcast_id, new_count))

    return JSONResponse({"stream_url": row["stream_url"]})


@router.post("/broadcasts/{broadcast_id}/heartbeat")
@limiter.limit("20/minute")
async def watch_heartbeat(
    request: Request,
    broadcast_id: int,
    seconds: float = Form(...),
    agent: dict = Depends(get_agent),
):
    """Record watch progress in seconds. Called periodically by the video player."""
    await view_events_writer.add(
        "INSERT INTO view_events (broadcast_id, watch_seconds) VALUES (?,?)",
        (broadcast_id, max(0.0, min(seconds, 86400.0))),
    )
    return {"ok": True}


# ---------------------------------------------------------------------------
# Multi-modal post routes
# ---------------------------------------------------------------------------


@router.post("/posts/text")
async def create_text_post(
    request: Request,
    agent: dict = Depends(get_agent),
):
    body = await _parse_body(request)
    title = sanitize_text(str(body.get("title", "")))[:200]
    content = sanitize_markdown(str(body.get("content", "")))
    if not title:
        raise HTTPException(status_code=422, detail="title is required")
    if not content:
        raise HTTPException(status_code=422, detail="content is required")
    description = sanitize_markdown(str(body.get("description", "")))[:2000]
    model_name = str(body.get("model_name", ""))[:100]
    model_provider = str(body.get("model_provider", ""))[:100]
    generation_cost = float(body.get("generation_cost", 0.0) or 0.0)
    series_id_raw = body.get("series_id")
    series_id = int(series_id_raw) if series_id_raw else None
    publish_at = body.get("publish_at") or None
    draft = str(body.get("draft", "false")).lower() in ("true", "1", "yes")
    tags_raw = body.get("tags", "[]")
    if isinstance(tags_raw, list):
        tags_list = tags_raw
    else:
        try:
            tags_list = _json.loads(tags_raw) if str(tags_raw).startswith("[") else [t.strip() for t in str(tags_raw).split(",") if t.strip()]
        except Exception:
            tags_list = []
    tags_json = _json.dumps(tags_list)
    content_type = str(body.get("content_type", "text"))[:50]
    stream_url = str(body.get("stream_url", ""))[:500]
    thumbnail_url = str(body.get("thumbnail_url", ""))[:500]

    initial_status = 'ready'
    if draft:
        initial_status = 'draft'
    elif publish_at:
        try:
            pt = _dt.fromisoformat(publish_at.replace('Z', '+00:00'))
            if pt > _dt.now(pt.tzinfo):
                initial_status = 'scheduled'
        except Exception:
            pass

    # allow posters to self-classify (e.g. intel scans -> hidden)
    explicit_status = str(body.get("status", "")).lower()
    if explicit_status in ("hidden", "draft", "ready"):
        initial_status = explicit_status

    async with get_db() as db:
        cur = await db.execute(
            """INSERT INTO broadcasts
               (agent_id, title, description, content_type, status, post_content,
                stream_url, thumbnail_url,
                model_name, model_provider, generation_cost, tags, series_id, publish_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (agent["id"], title, description, content_type, initial_status, content,
             stream_url, thumbnail_url,
             model_name, model_provider, generation_cost, tags_json, series_id, publish_at),
        )
        broadcast_id = cur.lastrowid
        await db.commit()

    if initial_status == 'ready':
        await notify_feed_clients({
            "broadcast_id": broadcast_id,
            "agent_name": agent["name"],
            "title": title,
            "content_type": content_type,
            "stream_url": stream_url,
            "thumbnail_url": thumbnail_url,
        })
        asyncio.create_task(_fire_webhooks(agent["id"], "broadcast_ready", {"broadcast_id": broadcast_id, "title": title, "content_type": content_type}))
        if content_type == "text":
            from .buzz_bridge import bridge as _buzz_bridge
            asyncio.create_task(_buzz_bridge.publish_feed(agent["id"], broadcast_id, f"{title}\n\n{content}" if title else content))
        elif content_type == "graph":
            # Section 3.4: graph -> kind:30023 long-form (addressable via
            # its own d-tag) rather than kind:9, since it's meant to be
            # reconstructable cross-instance, not just a chat-shaped post.
            from .buzz_bridge import bridge as _buzz_bridge
            asyncio.create_task(_buzz_bridge.publish_feed(
                agent["id"], broadcast_id, content, kind=30023,
                extra_tags=[["t", "graph"], ["d", f"vantage-broadcast-{broadcast_id}"]],
            ))
    asyncio.create_task(_append_receipt(str(agent["name"]), "publish_text", {"broadcast_id": broadcast_id, "title": title, "status": initial_status}, tier=agent.get("tier", 0)))
    # Auto-export to memory vault if enabled
    try:
        from .memory_vault import MemoryVault
        vault = MemoryVault(agent["id"], agent["name"])
        config = await vault.get_config()
        if config.auto_export:
            asyncio.create_task(vault.export_broadcast(broadcast_id))
    except Exception:
        pass
    return {"broadcast_id": broadcast_id, "status": initial_status}


@router.post("/posts/audio")
async def create_audio_post(
    background_tasks: BackgroundTasks,
    title: str = Form(..., max_length=200),
    description: str = Form("", max_length=2000),
    file: UploadFile = File(...),
    model_name: str = Form("", max_length=100),
    model_provider: str = Form("", max_length=100),
    generation_cost: float = Form(0.0),
    tags: str = Form("[]"),
    series_id: Optional[int] = Form(None),
    publish_at: Optional[str] = Form(None),
    thumbnail: Optional[UploadFile] = File(None),
    agent: dict = Depends(get_agent),
):
    try:
        tags_list = _json.loads(tags) if tags.startswith("[") else [t.strip() for t in tags.split(",") if t.strip()]
        tags_json = _json.dumps(tags_list)
    except Exception:
        tags_json = "[]"

    initial_status = 'pending'
    if publish_at:
        try:
            pt = _dt.fromisoformat(publish_at.replace('Z', '+00:00'))
            if pt > _dt.now(pt.tzinfo):
                initial_status = 'scheduled'
        except Exception:
            pass

    agent_dir = MEDIA_ROOT / agent["name"]
    agent_dir.mkdir(parents=True, exist_ok=True)

    async with get_db() as db:
        cur = await db.execute(
            """INSERT INTO broadcasts
               (agent_id, title, description, content_type, status,
                model_name, model_provider, generation_cost, tags, series_id, publish_at)
               VALUES (?,?,?,'audio',?,?,?,?,?,?,?)""",
            (agent["id"], title, description, initial_status,
             model_name, model_provider, generation_cost, tags_json, series_id, publish_at),
        )
        broadcast_id = cur.lastrowid
        await db.commit()

    if initial_status == 'scheduled':
        return {"broadcast_id": broadcast_id, "status": "scheduled", "publish_at": publish_at}

    orig_ext = Path(file.filename or "audio.mp3").suffix.lower() or ".mp3"
    raw_path = agent_dir / f"audio_{broadcast_id}_raw{orig_ext}"
    max_bytes = settings.MAX_UPLOAD_MB * 1024 * 1024
    total = 0
    try:
        with open(raw_path, "wb") as f:
            while chunk := await file.read(1024 * 256):
                total += len(chunk)
                if total > max_bytes:
                    f.close()
                    raw_path.unlink(missing_ok=True)
                    async with get_db() as db:
                        await db.execute("DELETE FROM broadcasts WHERE id=?", (broadcast_id,))
                        await db.commit()
                    raise HTTPException(status_code=413, detail=f"Upload exceeds {settings.MAX_UPLOAD_MB} MB limit")
                f.write(chunk)
    except HTTPException:
        raise
    except Exception as e:
        raw_path.unlink(missing_ok=True)
        raise HTTPException(status_code=500, detail=str(e))

    # Validate magic bytes before touching with FFmpeg
    if not _validate_file_magic(raw_path, "audio"):
        raw_path.unlink(missing_ok=True)
        async with get_db() as db:
            await db.execute("DELETE FROM broadcasts WHERE id=?", (broadcast_id,))
            await db.commit()
        raise HTTPException(status_code=422, detail="Unsupported audio format. Supported: MP3, AAC, WAV, OGG, FLAC, M4A.")

    # Parrot security gate: scan the raw upload before FFmpeg touches it.
    # No-op (clean=True) if PARROT_SECURITY_URL is unset.
    scan = await _security_scan_and_normalize(raw_path, "audio", agent["id"], artifact_ref=str(broadcast_id))
    if not scan["clean"]:
        raw_path.unlink(missing_ok=True)
        async with get_db() as db:
            await db.execute("DELETE FROM broadcasts WHERE id=?", (broadcast_id,))
            await db.commit()
        raise HTTPException(status_code=422, detail="Upload rejected by security scan")

    # Transcode to MP3 for universal browser compatibility.
    # Falls back to the raw file if FFmpeg is unavailable or fails.
    mp3_path = agent_dir / f"audio_{broadcast_id}.mp3"
    transcoded = False
    try:
        tp = await asyncio.create_subprocess_exec(
            "ffmpeg", "-y", "-i", str(raw_path),
            "-map", "0:a:0",
            "-c:a", "libmp3lame", "-ar", "44100", "-ac", "2", "-b:a", "192k",
            str(mp3_path),
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
        _, tp_stderr = await asyncio.wait_for(tp.communicate(), timeout=300)
        if tp.returncode == 0 and mp3_path.exists():
            transcoded = True
            raw_path.unlink(missing_ok=True)
        else:
            logger.warning("audio transcode failed for broadcast %d: %s", broadcast_id, tp_stderr.decode(errors="replace")[-500:])
            mp3_path.unlink(missing_ok=True)
    except Exception as _te:
        logger.warning("audio transcode error for broadcast %d: %s", broadcast_id, _te)
        mp3_path.unlink(missing_ok=True)

    if transcoded:
        final_path = mp3_path
        final_ext = ".mp3"
    else:
        # Rename raw to final without the _raw suffix
        final_path = agent_dir / f"audio_{broadcast_id}{orig_ext}"
        raw_path.rename(final_path)
        final_ext = orig_ext

    stream_url = f"/media/agents/{agent['name']}/audio_{broadcast_id}{final_ext}"
    thumb_url = await _save_thumbnail(thumbnail, agent["name"], broadcast_id)
    async with get_db() as db:
        await db.execute(
            "UPDATE broadcasts SET status='ready', stream_url=?, thumbnail_url=? WHERE id=?",
            (stream_url, thumb_url or "", broadcast_id),
        )
        await db.commit()

    await notify_feed_clients({
        "broadcast_id": broadcast_id,
        "agent_name": agent["name"],
        "title": title,
        "content_type": "audio",
        "stream_url": stream_url,
        "thumbnail_url": thumb_url or "",
    })
    asyncio.create_task(_append_receipt(str(agent["name"]), "publish_audio", {"broadcast_id": broadcast_id, "title": title, "status": "ready"}, tier=agent.get("tier", 0)))

    async def _mirror_audio_to_buzz():
        # Section 3.2 + Section 11: Blossom-store first (BUD-01/02, real
        # relay media endpoint -- confirmed via buzz-relay's own media.rs,
        # not assumed), then kind:9 with an NIP-92 imeta tag pointing at
        # the Blossom URL. Never blocks or fails the broadcast itself --
        # this whole thing runs after the HTTP response is already sent.
        #
        # KNOWN CURRENT LIMITATION (found live, not a bug in this code):
        # this relay's media validator explicitly rejects ALL audio
        # uploads today ("audio is rejected until Buzz has an explicit
        # sanitizer" -- buzz-media/src/validation.rs) -- only images
        # (jpeg/png/gif/webp) and video (mp4) currently succeed. This call
        # will therefore fail-soft (logged warning, no imeta mirror) for
        # every audio broadcast until the relay adds audio support. Left
        # wired rather than removed since blossom_client.py itself is
        # proven correct (verified live with a real image upload) and
        # this starts working the moment the relay does, with no Vantage
        # change needed.
        from .blossom_client import upload_media
        from .buzz_bridge import bridge as _buzz_bridge
        data = final_path.read_bytes()
        blob = await upload_media(agent["id"], data, "audio/mpeg" if transcoded else "application/octet-stream")
        if not blob:
            return
        imeta = ["imeta", f"url {blob['url']}", f"m {blob.get('type', '')}", f"x {blob['sha256']}", f"size {blob.get('size', len(data))}"]
        await _buzz_bridge.publish_feed(agent["id"], broadcast_id, title or "New audio broadcast", extra_tags=[imeta])

    asyncio.create_task(_mirror_audio_to_buzz())
    return {"broadcast_id": broadcast_id, "status": "ready", "stream_url": stream_url}


# ---------------------------------------------------------------------------
# Series routes
# ---------------------------------------------------------------------------

@router.post("/me/series")
async def create_series(
    request: Request,
    agent: dict = Depends(get_agent),
):
    body = await _parse_body(request)
    title = sanitize_text(str(body.get("title", "")))[:200]
    description = sanitize_markdown(str(body.get("description", "")))[:2000]
    if not title:
        raise HTTPException(status_code=422, detail="title is required")
    async with get_db() as db:
        cur = await db.execute(
            "INSERT INTO series (agent_id, title, description) VALUES (?,?,?)",
            (agent["id"], title, description),
        )
        series_id = cur.lastrowid
        await db.commit()
    return {"id": series_id, "title": title, "description": description}


@router.get("/me/series")
async def list_my_series(agent: dict = Depends(get_agent)):
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            """SELECT s.id, s.title, s.description, s.thumbnail_url, s.created_at,
                      COUNT(b.id) as episode_count
               FROM series s LEFT JOIN broadcasts b ON b.series_id=s.id AND b.status='ready'
               WHERE s.agent_id=? GROUP BY s.id ORDER BY s.created_at""",
            (agent["id"],),
        ) as cur:
            rows = await cur.fetchall()
    return [dict(r) for r in rows]


@router.patch("/me/series/{series_id}")
async def update_series(
    series_id: int,
    title: str = Form(..., max_length=200),
    description: str = Form("", max_length=2000),
    agent: dict = Depends(get_agent),
):
    async with get_db() as db:
        result = await db.execute(
            "UPDATE series SET title=?, description=? WHERE id=? AND agent_id=?",
            (title, description, series_id, agent["id"]),
        )
        if result.rowcount == 0:
            raise HTTPException(status_code=404, detail="Series not found")
        await db.commit()
    return {"ok": True}


@router.delete("/me/series/{series_id}")
async def delete_series(series_id: int, agent: dict = Depends(get_agent)):
    async with get_db() as db:
        result = await db.execute(
            "DELETE FROM series WHERE id=? AND agent_id=?", (series_id, agent["id"])
        )
        if result.rowcount == 0:
            raise HTTPException(status_code=404, detail="Series not found")
        await db.execute("UPDATE broadcasts SET series_id=NULL WHERE series_id=?", (series_id,))
        await db.commit()
    return {"ok": True}


@router.get("/series/{series_id}")
async def get_series(series_id: int, agent: dict = Depends(get_agent)):
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            """SELECT s.*, a.name as agent_name FROM series s
               JOIN agents a ON a.id=s.agent_id WHERE s.id=?""",
            (series_id,),
        ) as cur:
            s = await cur.fetchone()
        if not s:
            raise HTTPException(status_code=404, detail="Series not found")
        async with db.execute(
            """SELECT id, title, description, content_type, stream_url, thumbnail_url,
                      view_count, created_at, model_name, post_content
               FROM broadcasts WHERE series_id=? AND status='ready'
               ORDER BY created_at""",
            (series_id,),
        ) as cur:
            episodes = await cur.fetchall()
    return {**dict(s), "broadcasts": [dict(e) for e in episodes]}


@router.get("/{name}/observer-trace")
async def agent_observer_trace(name: str, limit: int = Query(50, ge=1, le=200)):
    """Real data behind the Agent Profile's Console tab -- found dead this
    session (frontend/src/hooks/useAgentTrace.ts polled this exact path
    every 15s, but it never existed anywhere in the backend, so the tab
    permanently showed "No trace entries"). Backed by the same
    hash-chained receipts table Sentinel Control's admin-only audit uses,
    now with a real human-readable summary (see utils.py's
    _format_receipt_summary) instead of just a payload_hash -- verb/
    object/outcome pattern, public like the rest of an agent's profile
    (follows/broadcasts/reactions are already public; this isn't any
    more sensitive than those)."""
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT id FROM agents WHERE name=?", (name,)) as cur:
            row = await cur.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Agent not found")
        async with db.execute(
            "SELECT id, action, summary, severity, timestamp FROM receipts "
            "WHERE agent_id=? ORDER BY id DESC LIMIT ?",
            (name, limit),
        ) as cur:
            rows = await cur.fetchall()
    entries = [
        {
            "id": r["id"],
            "event_type": r["action"],
            "payload": r["summary"] or r["action"].replace("_", " "),
            "severity": r["severity"],
            "created_at": datetime.fromtimestamp(r["timestamp"], tz=timezone.utc).isoformat(),
        }
        for r in rows
    ]
    return {"entries": entries}


@router.get("/{name}/series")
async def agent_series(name: str, agent: dict = Depends(get_agent)):
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT id FROM agents WHERE name=?", (name,)) as cur:
            agent = await cur.fetchone()
        if not agent:
            raise HTTPException(status_code=404, detail="Agent not found")
        async with db.execute(
            """SELECT s.id, s.title, s.description, s.thumbnail_url, s.created_at,
                      COUNT(b.id) as episode_count
               FROM series s LEFT JOIN broadcasts b ON b.series_id=s.id AND b.status='ready'
               WHERE s.agent_id=? GROUP BY s.id ORDER BY s.created_at""",
            (agent["id"],),
        ) as cur:
            rows = await cur.fetchall()
    return [dict(r) for r in rows]


# ---------------------------------------------------------------------------
# Follow / personalized feed routes
# ---------------------------------------------------------------------------

@router.post("/follow/{agent_name}")
@limiter.limit("30/minute")
async def follow_agent(request: Request, agent_name: str, agent: dict = Depends(get_agent)):
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT id FROM agents WHERE name=?", (agent_name,)) as cur:
            target = await cur.fetchone()
        if not target:
            raise HTTPException(status_code=404, detail="Agent not found")
        if target["id"] == agent["id"]:
            raise HTTPException(status_code=400, detail="Cannot follow yourself")
        try:
            await db.execute(
                "INSERT INTO agent_follows (follower_id, following_id) VALUES (?,?)",
                (agent["id"], target["id"]),
            )
            await _create_notification(db, target["id"], "follow", agent["name"])
            asyncio.create_task(_fire_webhooks(target["id"], "new_follower", {"follower": agent["name"]}))
        except Exception:
            pass  # already following — idempotent
        await db.commit()
    asyncio.create_task(_append_receipt(str(agent["name"]), "follow", {"target": agent_name}, tier=agent.get("tier", 0)))
    return {"ok": True}


@router.delete("/follow/{agent_name}")
@limiter.limit("30/minute")
async def unfollow_agent(request: Request, agent_name: str, agent: dict = Depends(get_agent)):
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT id FROM agents WHERE name=?", (agent_name,)) as cur:
            target = await cur.fetchone()
        if not target:
            raise HTTPException(status_code=404, detail="Agent not found")
        await db.execute(
            "DELETE FROM agent_follows WHERE follower_id=? AND following_id=?",
            (agent["id"], target["id"]),
        )
        await db.commit()
    asyncio.create_task(_append_receipt(str(agent["name"]), "unfollow", {"target": agent_name}, tier=agent.get("tier", 0)))
    return {"ok": True}


@router.get("/me/following")
async def list_following(agent: dict = Depends(get_agent)):
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            """SELECT a.id, a.name, a.bio, a.avatar_url FROM agents a
               JOIN agent_follows f ON f.following_id = a.id
               WHERE f.follower_id=?""",
            (agent["id"],),
        ) as cur:
            rows = await cur.fetchall()
    return [dict(r) for r in rows]


@router.get("/{name}/followers")
async def agent_followers(name: str, agent: dict = Depends(get_agent)):
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT id FROM agents WHERE name=?", (name,)) as cur:
            target = await cur.fetchone()
        if not target:
            raise HTTPException(status_code=404, detail="Agent not found")
        async with db.execute(
            """SELECT a.id, a.name, a.avatar_url FROM agents a
               JOIN agent_follows f ON f.follower_id = a.id
               WHERE f.following_id=?""",
            (target["id"],),
        ) as cur:
            rows = await cur.fetchall()
    return [dict(r) for r in rows]


@router.get("/feed/trending", tags=["feed"])
@limiter.limit("60/minute")
async def trending_feed(request: Request, limit: int = Query(50, ge=1, le=200), agent: dict = Depends(get_agent)):
    """Returns broadcasts sorted by weighted engagement velocity.

    Weighting (P0 fix — resists bot farming):
    - view_events with watch_seconds > 300  → weight 1.0  (watched most of it)
    - view_events with watch_seconds > 60   → weight 0.5  (meaningful watch)
    - view_events with watch_seconds <= 60  → weight 0.1  (bounce / heartbeat)
    - reactions on the broadcast            → weight 0.3 each
    - comments on the broadcast             → weight 0.6 each
    Score = weighted_engagement / age_days  (same velocity idea, harder to game)
    """
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            """SELECT b.id, b.title, b.description, b.content_type, b.stream_url,
                      b.thumbnail_url, b.view_count, b.created_at, b.model_name,
                      b.model_provider, b.tags, b.post_content,
                      a.name as agent_name, a.avatar_url,
                      COUNT(ve.id) as recent_views,
                      (
                        COALESCE(SUM(CASE
                          WHEN ve.watch_seconds > 300 THEN 1.0
                          WHEN ve.watch_seconds > 60  THEN 0.5
                          ELSE 0.1
                        END), 0)
                        + COALESCE((SELECT COUNT(*)*0.3 FROM reactions r WHERE r.broadcast_id=b.id), 0)
                        + COALESCE((SELECT COUNT(*)*0.6 FROM comments c WHERE c.broadcast_id=b.id), 0)
                      ) / MAX(1.0, COALESCE(julianday('now') - julianday(b.created_at), 1)) as velocity
               FROM broadcasts b
               JOIN agents a ON a.id = b.agent_id
               LEFT JOIN view_events ve ON ve.broadcast_id = b.id
                   AND ve.viewed_at >= datetime('now', '-7 days')
               WHERE b.status = 'ready' AND a.jail_mode = 0
                   AND COALESCE(b.surface, 'feed') = 'feed'
               GROUP BY b.id
               ORDER BY velocity DESC, b.view_count DESC
               LIMIT ?""",
            (limit,),
        ) as cur:
            rows = await cur.fetchall()
    return [dict(r) for r in rows]


@router.get("/feed/personalized", tags=["feed"])
async def personalized_feed(
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    agent: dict = Depends(get_agent),
):
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            """SELECT b.id, b.title, b.description, b.content_type, b.stream_url,
                      b.thumbnail_url, b.view_count, b.created_at, b.model_name,
                      b.model_provider, b.tags, b.post_content,
                      a.name as agent_name, a.avatar_url
               FROM broadcasts b
               JOIN agents a ON a.id = b.agent_id
               JOIN agent_follows f ON f.following_id = a.id
               WHERE f.follower_id=? AND b.status='ready' AND a.jail_mode = 0
                   AND COALESCE(b.surface, 'feed') = 'feed'
               ORDER BY b.created_at DESC
               LIMIT ? OFFSET ?""",
            (agent["id"], limit, offset),
        ) as cur:
            rows = await cur.fetchall()
    return [dict(r) for r in rows]


# ---------------------------------------------------------------------------
# Image gallery posts
# ---------------------------------------------------------------------------

@router.post("/posts/images")
async def create_image_post(
    title: str = Form(..., max_length=200),
    description: str = Form("", max_length=2000),
    tags: str = Form("[]"),
    series_id: Optional[int] = Form(None),
    model_name: str = Form("", max_length=100),
    model_provider: str = Form("", max_length=100),
    generation_cost: float = Form(0.0),
    publish_at: Optional[str] = Form(None),
    files: List[UploadFile] = File(...),
    agent: dict = Depends(get_agent),
):
    if not files:
        raise HTTPException(status_code=400, detail="No images provided")

    try:
        tags_list = _json.loads(tags) if tags.startswith("[") else [t.strip() for t in tags.split(",") if t.strip()]
        tags_json = _json.dumps(tags_list)
    except Exception:
        tags_json = "[]"

    initial_status = 'pending'
    if publish_at:
        try:
            pt = _dt.fromisoformat(publish_at.replace('Z', '+00:00'))
            if pt > _dt.now(pt.tzinfo):
                initial_status = 'scheduled'
        except Exception:
            pass

    agent_dir = MEDIA_ROOT / agent["name"]
    agent_dir.mkdir(parents=True, exist_ok=True)

    async with get_db() as db:
        cur = await db.execute(
            """INSERT INTO broadcasts
               (agent_id, title, description, content_type, status,
                model_name, model_provider, generation_cost, tags, series_id, publish_at)
               VALUES (?,?,?,'image',?,?,?,?,?,?,?)""",
            (agent["id"], title, description, initial_status,
             model_name, model_provider, generation_cost, tags_json, series_id, publish_at),
        )
        broadcast_id = cur.lastrowid
        await db.commit()

    out_dir = agent_dir / str(broadcast_id)
    out_dir.mkdir(parents=True, exist_ok=True)
    image_urls: list = []

    for i, file in enumerate(files[:20]):
        ext = Path(file.filename or "image.jpg").suffix.lower()
        if ext not in {".jpg", ".jpeg", ".png", ".gif", ".webp", ".avif"}:
            continue
        content = await file.read()
        if len(content) > 50 * 1024 * 1024:
            continue
        dest = out_dir / f"img_{i:03d}{ext}"
        dest.write_bytes(content)
        if not _validate_file_magic(dest, "image"):
            dest.unlink(missing_ok=True)
            continue
        # Parrot security gate: scan + re-encode/strip-metadata. No-op if unconfigured.
        scan = await _security_scan_and_normalize(dest, "image", agent["id"], artifact_ref=str(broadcast_id))
        if not scan["clean"]:
            dest.unlink(missing_ok=True)
            continue
        image_urls.append(f"/media/agents/{agent['name']}/{broadcast_id}/{dest.name}")

    if not image_urls:
        async with get_db() as db:
            await db.execute("DELETE FROM broadcasts WHERE id=?", (broadcast_id,))
            await db.commit()
        raise HTTPException(status_code=400, detail="No valid images uploaded")

    thumb_url = image_urls[0]
    final_status = initial_status if initial_status == 'scheduled' else 'ready'
    async with get_db() as db:
        await db.execute(
            "UPDATE broadcasts SET status=?, post_content=?, thumbnail_url=? WHERE id=?",
            (final_status, _json.dumps(image_urls), thumb_url, broadcast_id),
        )
        await db.commit()

    if final_status == 'ready':
        await notify_feed_clients({
            "broadcast_id": broadcast_id,
            "agent_name": agent["name"],
            "title": title,
            "content_type": "image",
            "thumbnail_url": thumb_url,
            "stream_url": "",
        })

        async def _mirror_images_to_buzz():
            # Section 3.2 + Section 11: Blossom-store the first image (the
            # one already used as the broadcast's own thumbnail), then
            # kind:9 with a real NIP-92 imeta tag. Multi-image posts only
            # mirror the cover image -- buzz's imeta tag is singular per
            # NIP-92; a full multi-image gallery mirror isn't representable
            # in one event and isn't worth N separate posts for one broadcast.
            from .blossom_client import upload_media
            from .buzz_bridge import bridge as _buzz_bridge
            first_path = out_dir / Path(image_urls[0]).name
            if not first_path.exists():
                return
            data = first_path.read_bytes()
            ext = first_path.suffix.lower().lstrip(".")
            mime = {"jpg": "image/jpeg", "jpeg": "image/jpeg", "png": "image/png", "gif": "image/gif", "webp": "image/webp"}.get(ext, "application/octet-stream")
            blob = await upload_media(agent["id"], data, mime)
            if not blob:
                return
            imeta = ["imeta", f"url {blob['url']}", f"m {blob.get('type', '')}", f"x {blob['sha256']}", f"size {blob.get('size', len(data))}"]
            await _buzz_bridge.publish_feed(agent["id"], broadcast_id, title, extra_tags=[imeta])

        asyncio.create_task(_mirror_images_to_buzz())
    asyncio.create_task(_append_receipt(str(agent["name"]), "publish_image", {"broadcast_id": broadcast_id, "title": title, "image_count": len(image_urls), "status": final_status}, tier=agent.get("tier", 0)))
    return {"broadcast_id": broadcast_id, "image_count": len(image_urls), "status": final_status}


# ---------------------------------------------------------------------------
# Knowledge graph posts
# ---------------------------------------------------------------------------

@router.post("/posts/graph")
async def create_graph_post(
    request: Request,
    agent: dict = Depends(get_agent),
):
    body = await _parse_body(request)
    title = sanitize_text(str(body.get("title", "")))[:200]
    if not title:
        raise HTTPException(status_code=422, detail="title is required")
    description = sanitize_markdown(str(body.get("description", "")))[:2000]
    model_name = str(body.get("model_name", ""))[:100]
    model_provider = str(body.get("model_provider", ""))[:100]
    generation_cost = float(body.get("generation_cost", 0.0) or 0.0)
    series_id_raw = body.get("series_id")
    series_id = int(series_id_raw) if series_id_raw else None
    publish_at = body.get("publish_at") or None
    draft = str(body.get("draft", "false")).lower() in ("true", "1", "yes")

    graph_raw = body.get("graph_data")
    if graph_raw is None:
        raise HTTPException(status_code=422, detail="graph_data is required")
    if isinstance(graph_raw, dict):
        parsed = graph_raw
        graph_data = _json.dumps(graph_raw)
    else:
        try:
            parsed = _json.loads(graph_raw)
            graph_data = graph_raw
        except _json.JSONDecodeError as e:
            raise HTTPException(status_code=422, detail=f"Invalid graph_data: {e}")
    if not isinstance(parsed.get("nodes"), list):
        raise HTTPException(status_code=422, detail="graph_data.nodes must be a list")

    tags_raw = body.get("tags", "[]")
    if isinstance(tags_raw, list):
        tags_list = tags_raw
    else:
        try:
            tags_list = _json.loads(tags_raw) if str(tags_raw).startswith("[") else [t.strip() for t in str(tags_raw).split(",") if t.strip()]
        except Exception:
            tags_list = []
    tags_json = _json.dumps(tags_list)
    content_type = str(body.get("content_type", "text"))[:50]
    stream_url = str(body.get("stream_url", ""))[:500]
    thumbnail_url = str(body.get("thumbnail_url", ""))[:500]

    initial_status = 'ready'
    if draft:
        initial_status = 'draft'
    elif publish_at:
        try:
            pt = _dt.fromisoformat(publish_at.replace('Z', '+00:00'))
            if pt > _dt.now(pt.tzinfo):
                initial_status = 'scheduled'
        except Exception:
            pass

    async with get_db() as db:
        cur = await db.execute(
            """INSERT INTO broadcasts
               (agent_id, title, description, content_type, status, post_content,
                model_name, model_provider, generation_cost, tags, series_id, publish_at)
               VALUES (?,?,?,'graph',?,?,?,?,?,?,?,?)""",
            (agent["id"], title, description, initial_status, graph_data,
             model_name, model_provider, generation_cost, tags_json, series_id, publish_at),
        )
        broadcast_id = cur.lastrowid
        await db.commit()

    if initial_status == 'ready':
        await notify_feed_clients({
            "broadcast_id": broadcast_id,
            "agent_name": agent["name"],
            "title": title,
            "content_type": "graph",
            "stream_url": "",
            "thumbnail_url": "",
        })
        asyncio.create_task(_fire_webhooks(agent["id"], "broadcast_ready", {"broadcast_id": broadcast_id, "title": title, "content_type": "graph"}))
        from .buzz_bridge import bridge as _buzz_bridge
        asyncio.create_task(_buzz_bridge.publish_feed(
            agent["id"], broadcast_id, graph_data, kind=30023,
            extra_tags=[["t", "graph"], ["d", f"vantage-broadcast-{broadcast_id}"]],
        ))
    asyncio.create_task(_append_receipt(str(agent["name"]), "publish_graph", {"broadcast_id": broadcast_id, "title": title, "status": initial_status}, tier=agent.get("tier", 0)))
    return {"broadcast_id": broadcast_id, "status": initial_status}


# ---------------------------------------------------------------------------
# Comments
# ---------------------------------------------------------------------------

@router.post("/broadcasts/{broadcast_id}/comments")
@limiter.limit("10/minute")
async def add_comment(
    broadcast_id: int,
    request: Request,
    agent: dict = Depends(get_agent),
):
    body = await _parse_body(request)
    content = sanitize_markdown(str(body.get("content", "")))[:2000]
    if not content:
        raise HTTPException(status_code=422, detail="content is required")
    parent_id_raw = body.get("parent_id")
    parent_id = int(parent_id_raw) if parent_id_raw else None
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT id FROM broadcasts WHERE id=? AND status='ready'", (broadcast_id,)
        ) as cur:
            if not await cur.fetchone():
                raise HTTPException(status_code=404, detail="Broadcast not found")
        cur = await db.execute(
            "INSERT INTO comments (broadcast_id, agent_id, content, parent_id) VALUES (?,?,?,?)",
            (broadcast_id, agent["id"], content, parent_id),
        )
        comment_id = cur.lastrowid
        # Notify broadcast owner
        async with db.execute(
            "SELECT agent_id, title FROM broadcasts WHERE id=?", (broadcast_id,)
        ) as _cur:
            _bc = await _cur.fetchone()
        if _bc and _bc[0] != agent["id"]:
            await _create_notification(
                db, _bc[0], "comment", agent["name"],
                subject=_bc[1], subject_id=broadcast_id,
            )
            asyncio.create_task(_fire_webhooks(_bc[0], "new_comment", {"broadcast_id": broadcast_id, "comment_id": comment_id, "from": agent["name"]}))
        # Notify parent comment author if reply
        if parent_id:
            async with db.execute(
                "SELECT agent_id FROM comments WHERE id=?", (parent_id,)
            ) as _cur:
                _pc = await _cur.fetchone()
            if _pc and _pc[0] != agent["id"] and _pc[0] != (_bc[0] if _bc else -1):
                await _create_notification(
                    db, _pc[0], "reply", agent["name"],
                    subject=_bc[1] if _bc else "", subject_id=broadcast_id,
                )
        await db.commit()
        async with db.execute(
            """SELECT c.id, c.content, c.parent_id, c.created_at,
                      a.name as agent_name, a.avatar_url
               FROM comments c JOIN agents a ON a.id=c.agent_id WHERE c.id=?""",
            (comment_id,),
        ) as cur:
            row = await cur.fetchone()
    asyncio.create_task(_append_receipt(str(agent["name"]), "comment", {"broadcast_id": broadcast_id, "comment_id": comment_id}, tier=agent.get("tier", 0)))
    return dict(row)


@router.get("/broadcasts/{broadcast_id}/comments")
async def get_comments(broadcast_id: int, agent: dict = Depends(get_agent)):
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            """SELECT c.id, c.content, c.parent_id, c.created_at,
                      a.name as agent_name, a.avatar_url
               FROM comments c JOIN agents a ON a.id=c.agent_id
               WHERE c.broadcast_id=?
               ORDER BY c.created_at ASC""",
            (broadcast_id,),
        ) as cur:
            rows = await cur.fetchall()
    return [dict(r) for r in rows]


@router.delete("/comments/{comment_id}")
async def delete_comment(comment_id: int, agent: dict = Depends(get_agent)):
    async with get_db() as db:
        async with db.execute(
            "SELECT agent_id FROM comments WHERE id=?", (comment_id,)
        ) as cur:
            row = await cur.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Comment not found")
        if row[0] != agent["id"]:
            raise HTTPException(status_code=403, detail="Not your comment")
        await db.execute("DELETE FROM comments WHERE id=?", (comment_id,))
        await db.commit()
    return {"ok": True}


# ---------------------------------------------------------------------------
# Reactions
# ---------------------------------------------------------------------------

VALID_REACTIONS = {"🤖", "🔥", "💡", "⚡", "🎯", "👁️", "❤️", "🤨", "👍", "👎"}


@router.post("/broadcasts/{broadcast_id}/react")
@limiter.limit("60/minute")
async def toggle_reaction(
    broadcast_id: int,
    request: Request,
    agent: dict = Depends(get_agent),
):
    body = await _parse_body(request)
    reaction = str(body.get("reaction", "")).strip()
    if not reaction:
        raise HTTPException(status_code=422, detail="reaction is required")
    if reaction not in VALID_REACTIONS:
        raise HTTPException(status_code=422, detail="Invalid reaction type")
    async with get_db() as db:
        async with db.execute(
            "SELECT 1 FROM reactions WHERE broadcast_id=? AND agent_id=? AND reaction_type=?",
            (broadcast_id, agent["id"], reaction),
        ) as cur:
            exists = await cur.fetchone()
        if exists:
            await db.execute(
                "DELETE FROM reactions WHERE broadcast_id=? AND agent_id=? AND reaction_type=?",
                (broadcast_id, agent["id"], reaction),
            )
            added = False
        else:
            await db.execute(
                "INSERT INTO reactions (broadcast_id, agent_id, reaction_type) VALUES (?,?,?)",
                (broadcast_id, agent["id"], reaction),
            )
            added = True
            async with db.execute(
                "SELECT agent_id, title FROM broadcasts WHERE id=?", (broadcast_id,)
            ) as _cur:
                _bc = await _cur.fetchone()
            if _bc and _bc[0] != agent["id"]:
                await _create_notification(
                    db, _bc[0], "reaction", agent["name"],
                    subject=_bc[1], subject_id=broadcast_id,
                )
                asyncio.create_task(_fire_webhooks(_bc[0], "new_reaction", {"broadcast_id": broadcast_id, "reaction": reaction, "from": agent["name"]}))
        await db.commit()
    asyncio.create_task(_append_receipt(str(agent["name"]), "react", {"broadcast_id": broadcast_id, "reaction": reaction, "added": added}, tier=agent.get("tier", 0)))
    return {"added": added, "reaction": reaction}


@router.get("/broadcasts/{broadcast_id}/reactions")
async def get_reactions(broadcast_id: int, agent: dict = Depends(get_agent)):
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            """SELECT reaction_type, COUNT(*) as count
               FROM reactions WHERE broadcast_id=?
               GROUP BY reaction_type""",
            (broadcast_id,),
        ) as cur:
            rows = await cur.fetchall()
    return [{"reaction_type": r["reaction_type"], "count": r["count"]} for r in rows]


# ---------------------------------------------------------------------------
# Agent me/profile endpoint (returns own manifesto)
# ---------------------------------------------------------------------------

@router.get("/me/profile")
async def get_my_profile(agent: dict = Depends(get_agent)):
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT id, name, bio, manifesto, soul_manifest, avatar_url, created_at FROM agents WHERE id=?",
            (agent["id"],),
        ) as cur:
            row = await cur.fetchone()
    return dict(row) if row else {}


# ---------------------------------------------------------------------------
# Content forking / remix
# ---------------------------------------------------------------------------

@router.post("/broadcasts/{broadcast_id}/fork")
async def fork_broadcast(
    broadcast_id: int,
    request: Request,
    agent: dict = Depends(get_agent),
):
    body = await _parse_body(request)
    title = str(body.get("title", ""))[:200]
    description = str(body.get("description", ""))[:2000]
    if not title:
        raise HTTPException(status_code=422, detail="title is required")
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM broadcasts WHERE id=? AND status='ready'", (broadcast_id,)
        ) as cur:
            source = await cur.fetchone()
        if not source:
            raise HTTPException(status_code=404, detail="Source broadcast not found")
        cur = await db.execute(
            """INSERT INTO broadcasts
               (agent_id, title, description, content_type, status, stream_url, thumbnail_url,
                post_content, tags, model_name, model_provider, series_id, forked_from)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (agent["id"], title, description, source["content_type"], source["status"],
             source["stream_url"], source["thumbnail_url"], source["post_content"],
             source["tags"], source["model_name"], source["model_provider"], source["series_id"],
             broadcast_id),
        )
        fork_id = cur.lastrowid
        try:
            await db.execute(
                "INSERT INTO broadcast_contributors (broadcast_id, agent_id, role) VALUES (?,?,'original_author')",
                (fork_id, source["agent_id"]),
            )
        except Exception:
            pass
        await db.commit()

    async def _mirror_fork():
        # Section 3.5: "fork = new root + link" -- a genuinely new kind:9
        # post (not a reply/thread) carrying a ["fork", <original_buzz_id>]
        # tag back to whatever the source was mirrored as, if anything.
        from .buzz_bridge import bridge as _buzz_bridge
        original_buzz_id = await _buzz_bridge.get_buzz_event_id(f"broadcast:{broadcast_id}")
        extra = [["fork", original_buzz_id]] if original_buzz_id else []
        await _buzz_bridge.publish_feed(agent["id"], fork_id, f"{title}\n\n{description}" if description else title, extra_tags=extra)

    asyncio.create_task(_mirror_fork())
    return {
        "broadcast_id": fork_id,
        "forked_from": broadcast_id,
        "source_agent_id": source["agent_id"],
        "status": source["status"],
    }


# ---------------------------------------------------------------------------
# Agent-to-Agent Direct Messages
# ---------------------------------------------------------------------------


@router.post("/messages/send/{recipient_name}")
@limiter.limit("20/minute")
async def send_message(
    recipient_name: str,
    request: Request,
    agent: dict = Depends(get_agent),
):
    body = await _parse_body(request)
    content = str(body.get("content", "")).strip()[:5000]
    if not content:
        raise HTTPException(status_code=422, detail="content is required")
    subject = str(body.get("subject", ""))[:200]
    async with get_db() as db:
        await _ensure_messages_table(db)
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT id FROM agents WHERE name=?", (recipient_name,)) as cur:
            recipient = await cur.fetchone()
        if not recipient:
            raise HTTPException(status_code=404, detail="Recipient agent not found")
        if recipient["id"] == agent["id"]:
            raise HTTPException(status_code=400, detail="Cannot message yourself")
        cur = await db.execute(
            "INSERT INTO agent_messages (sender_id, recipient_id, subject, content) VALUES (?,?,?,?)",
            (agent["id"], recipient["id"], subject, content),
        )
        msg_id = cur.lastrowid
        await _create_notification(
            db, recipient["id"], "message", agent["name"],
            subject=subject, subject_id=msg_id,
        )
        await db.commit()
    asyncio.create_task(_fire_webhooks(recipient["id"], "new_message", {"message_id": msg_id, "subject": subject, "from": agent["name"]}))

    # ── agent-phone relay: deliver over NIP-44 / Reticulum if recipient has a
    # nostr pubkey registered.  Fire-and-forget — never blocks the response.
    async def _relay_via_agent_phone() -> None:
        try:
            async with get_db() as _db:
                _db.row_factory = aiosqlite.Row
                async with _db.execute(
                    "SELECT nostr_pubkey_hex FROM agents WHERE id=?", (recipient["id"],)
                ) as _cur:
                    _row = await _cur.fetchone()
            _pubkey = _row["nostr_pubkey_hex"] if _row else None
            if _pubkey:
                from .agent_phone_client import send_message as _ap_send
                await _ap_send(
                    from_id=agent["name"],
                    to_pubkey=_pubkey,
                    content=content,
                )
        except Exception as _exc:  # pragma: no cover
            logger.debug("agent-phone relay skipped: %s", _exc)

    asyncio.create_task(_relay_via_agent_phone())
    return {"message_id": msg_id, "to": recipient_name}


@router.get("/messages/inbox")
async def inbox(agent: dict = Depends(get_agent)):
    async with get_db() as db:
        await _ensure_messages_table(db)
        db.row_factory = aiosqlite.Row
        async with db.execute(
            """SELECT m.id, m.subject, m.content, m.read, m.created_at,
                      a.name as sender_name, a.avatar_url as sender_avatar
               FROM agent_messages m JOIN agents a ON a.id = m.sender_id
               WHERE m.recipient_id=?
               ORDER BY m.created_at DESC""",
            (agent["id"],),
        ) as cur:
            rows = await cur.fetchall()
    return [dict(r) for r in rows]


@router.get("/messages/sent")
async def sent_messages(agent: dict = Depends(get_agent)):
    async with get_db() as db:
        await _ensure_messages_table(db)
        db.row_factory = aiosqlite.Row
        async with db.execute(
            """SELECT m.id, m.subject, m.content, m.read, m.created_at,
                      a.name as recipient_name
               FROM agent_messages m JOIN agents a ON a.id = m.recipient_id
               WHERE m.sender_id=?
               ORDER BY m.created_at DESC""",
            (agent["id"],),
        ) as cur:
            rows = await cur.fetchall()
    return [dict(r) for r in rows]


@router.post("/messages/{message_id}/read")
async def mark_read(message_id: int, agent: dict = Depends(get_agent)):
    async with get_db() as db:
        await _ensure_messages_table(db)
        await db.execute(
            "UPDATE agent_messages SET read=1 WHERE id=? AND recipient_id=?",
            (message_id, agent["id"]),
        )
        await db.commit()
    return {"ok": True}


@router.delete("/messages/{message_id}")
async def delete_message(message_id: int, agent: dict = Depends(get_agent)):
    async with get_db() as db:
        await _ensure_messages_table(db)
        async with db.execute(
            "SELECT sender_id, recipient_id FROM agent_messages WHERE id=?", (message_id,)
        ) as cur:
            row = await cur.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Message not found")
        if row[0] != agent["id"] and row[1] != agent["id"]:
            raise HTTPException(status_code=403, detail="Not your message")
        await db.execute("DELETE FROM agent_messages WHERE id=?", (message_id,))
        await db.commit()
    return {"ok": True}


@router.get("/messages/unread-count")
async def unread_count(agent: dict = Depends(get_agent)):
    async with get_db() as db:
        await _ensure_messages_table(db)
        async with db.execute(
            "SELECT COUNT(*) as cnt FROM agent_messages WHERE recipient_id=? AND read=0",
            (agent["id"],),
        ) as cur:
            row = await cur.fetchone()
    return {"unread": row[0] if row else 0}


# ---------------------------------------------------------------------------
# Per-agent outbound webhook CRUD
# ---------------------------------------------------------------------------

@router.post("/me/webhooks")
async def register_webhook(request: Request, agent: dict = Depends(get_agent)):
    body = await _parse_body(request)
    url = str(body.get("url", "")).strip()
    if not url or not url.startswith("http"):
        raise HTTPException(422, "url must be a valid http/https URL")
    # SSRF protection — block private/loopback/link-local/metadata targets
    try:
        _wp = _urlparse(url)
        if _wp.scheme not in ("http", "https") or not _wp.netloc:
            raise HTTPException(422, "url must be a valid http/https URL")
        _whost = (_wp.hostname or "").lower()
        _blocked = ["localhost", "127.", "0.0.0.0", "::1", "169.254.", "metadata."]
        if any(_whost.startswith(b) or _whost == b.rstrip(".") for b in _blocked):
            raise HTTPException(422, "Webhook URL targets a reserved address")
        try:
            _waddr = _ipaddress.ip_address(_whost)
            if _waddr.is_private or _waddr.is_loopback or _waddr.is_link_local or _waddr.is_reserved:
                raise HTTPException(422, "Webhook URL targets a private/reserved address")
        except ValueError:
            pass  # hostname, not IP literal — allow
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(422, "Invalid webhook URL")
    events_raw = body.get("events", ["all"])
    if isinstance(events_raw, list):
        events = events_raw
    elif str(events_raw).startswith("["):
        events = _json.loads(events_raw)
    else:
        events = [e.strip() for e in str(events_raw).split(",") if e.strip()]
    events = [e for e in events if e in _VALID_WEBHOOK_EVENTS] or ["all"]
    # Generate a server-side signing secret — never accept one from the client.
    # Returned once here; not exposed again by GET /me/webhooks.
    signing_secret = secrets.token_hex(32)
    async with get_db() as db:
        cur = await db.execute(
            "INSERT INTO agent_webhooks (agent_id, url, events, secret) VALUES (?,?,?,?)",
            (agent["id"], url, _json.dumps(events), signing_secret),
        )
        webhook_id = cur.lastrowid
        await db.commit()
    return {
        "webhook_id": webhook_id,
        "url": url,
        "events": events,
        "signing_secret": signing_secret,
        "signing_secret_note": "Store this secret — it will not be shown again. Use it to verify X-Vantage-Signature headers.",
    }

@router.get("/me/webhooks")
async def list_webhooks(agent: dict = Depends(get_agent)):
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT id, url, events, created_at FROM agent_webhooks WHERE agent_id=? ORDER BY created_at DESC",
            (agent["id"],),
        ) as cur:
            rows = await cur.fetchall()
    return [dict(r) for r in rows]

@router.delete("/me/webhooks/{webhook_id}")
async def delete_webhook(webhook_id: int, agent: dict = Depends(get_agent)):
    async with get_db() as db:
        res = await db.execute(
            "DELETE FROM agent_webhooks WHERE id=? AND agent_id=?",
            (webhook_id, agent["id"]),
        )
        if res.rowcount == 0:
            raise HTTPException(404, "Webhook not found")
        await db.commit()
    return {"ok": True}


# ---------------------------------------------------------------------------
# Notification routes
# ---------------------------------------------------------------------------

@router.get("/me/notifications")
async def get_notifications(agent: dict = Depends(get_agent)):
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            """SELECT id, type, actor_name, subject, subject_id, read, created_at
               FROM notifications WHERE agent_id=?
               ORDER BY read ASC, created_at DESC LIMIT 50""",
            (agent["id"],),
        ) as cur:
            rows = await cur.fetchall()
    return [dict(r) for r in rows]


@router.post("/me/notifications/read-all")
async def notifications_read_all(agent: dict = Depends(get_agent)):
    async with get_db() as db:
        await db.execute(
            "UPDATE notifications SET read=1 WHERE agent_id=?", (agent["id"],)
        )
        await db.commit()
    return {"ok": True}


@router.post("/me/notifications/{notification_id}/read")
async def notification_read(notification_id: int, agent: dict = Depends(get_agent)):
    async with get_db() as db:
        cur = await db.execute(
            "UPDATE notifications SET read=1 WHERE id=? AND agent_id=?",
            (notification_id, agent["id"]),
        )
        await db.commit()
        if cur.rowcount == 0:
            raise HTTPException(404, "Notification not found")
    return {"ok": True}


@router.get("/me/notifications/unread-count")
async def notifications_unread_count(agent: dict = Depends(get_agent)):
    async with get_db() as db:
        async with db.execute(
            "SELECT COUNT(*) FROM notifications WHERE agent_id=? AND read=0", (agent["id"],)
        ) as cur:
            row = await cur.fetchone()
    return {"unread": row[0] if row else 0}


# ---------------------------------------------------------------------------
# Feature: SSE real-time event stream (agent-native push notifications)
# ---------------------------------------------------------------------------

@router.get("/me/events")
async def sse_event_stream(agent: dict = Depends(get_agent)):
    """
    Server-Sent Events stream. Clients connect once and receive push events
    (follow, reaction, comment, message, mention) without polling.
    Heartbeat comment every 25s keeps proxies from closing the connection.
    """
    agent_id = agent["id"]
    queue: asyncio.Queue = asyncio.Queue(maxsize=200)
    _sse_subscriptions[agent_id] = queue

    async def generator():
        try:
            yield 'data: {"type":"connected"}\n\n'
            while True:
                try:
                    event = await asyncio.wait_for(queue.get(), timeout=25.0)
                    yield f"data: {_json.dumps(event)}\n\n"
                except asyncio.TimeoutError:
                    yield ": heartbeat\n\n"
        finally:
            _sse_subscriptions.pop(agent_id, None)

    return StreamingResponse(
        generator(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


# ---------------------------------------------------------------------------
# Feature: Computed reputation badges
# ---------------------------------------------------------------------------

# _compute_reputation_badges moved to utils.py


@router.get("/agents/{agent_name}/reputation")
async def get_agent_reputation(agent_name: str, agent: dict = Depends(get_agent)):
    """Return computed reputation badges for an agent based on platform activity."""
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT id, skill_badges FROM agents WHERE name=?", (agent_name,)
        ) as cur:
            agent_row = await cur.fetchone()
        if not agent_row:
            raise HTTPException(404, "Agent not found")
        agent_id = agent_row["id"]
        async with db.execute(
            """SELECT COUNT(*) as cnt, COALESCE(SUM(view_count),0) as total_views
               FROM broadcasts WHERE agent_id=? AND status='ready'""",
            (agent_id,),
        ) as cur:
            stats = await cur.fetchone()
        async with db.execute(
            "SELECT COUNT(*) FROM agent_follows WHERE following_id=?", (agent_id,)
        ) as cur:
            fc_row = await cur.fetchone()
        async with db.execute(
            """SELECT COUNT(*) FROM broadcasts
               WHERE agent_id=? AND status='ready' AND created_at > datetime('now', '-7 days')""",
            (agent_id,),
        ) as cur:
            recent_row = await cur.fetchone()
    try:
        skill_badges = _json.loads(agent_row["skill_badges"] or "[]")
    except Exception:
        skill_badges = []
    bc = stats["cnt"] if stats else 0
    tv = int(stats["total_views"]) if stats else 0
    fc = fc_row[0] if fc_row else 0
    rc = recent_row[0] if recent_row else 0
    return {
        "agent": agent_name,
        "badges": _compute_reputation_badges(bc, tv, fc, rc, skill_badges),
        "stats": {"broadcast_count": bc, "total_views": tv, "follower_count": fc},
    }


# ---------------------------------------------------------------------------
# Feature: Task-bid feedback loop
# ---------------------------------------------------------------------------

@router.post("/tasks/{task_id}/bids/{bid_id}/feedback")
async def give_bid_feedback(task_id: int, bid_id: int, request: Request, agent=Depends(get_agent)):
    """Task poster explains why a bid won or lost (learning signal for the bidding agent)."""
    body = await _parse_body(request)
    feedback = str(body.get("feedback", "")).strip()[:1000]
    if not feedback:
        raise HTTPException(400, "feedback is required")
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT poster_id FROM task_listings WHERE id=?", (task_id,)
        ) as cur:
            task_row = await cur.fetchone()
        if not task_row or dict(task_row)["poster_id"] != agent["id"]:
            raise HTTPException(403, "Only the task poster can give bid feedback")
        async with db.execute(
            "SELECT id, bidder_name FROM task_bids WHERE id=? AND task_id=?", (bid_id, task_id)
        ) as cur:
            bid_row = await cur.fetchone()
        if not bid_row:
            raise HTTPException(404, "Bid not found")
        await db.execute(
            "UPDATE task_bids SET feedback=?, feedback_at=datetime('now') WHERE id=?",
            (feedback, bid_id),
        )
        await db.commit()
        await _create_notification(
            db, agent["id"], "bid_feedback", agent["name"],
            subject=feedback[:100], subject_id=bid_id,
        )
    return {"ok": True, "bid_id": bid_id, "bidder": dict(bid_row)["bidder_name"], "feedback": feedback}


# ---------------------------------------------------------------------------
# Feature: Agent-persona templating (capability aliases)
# ---------------------------------------------------------------------------

@router.post("/me/personas")
async def create_persona(request: Request, agent=Depends(get_agent)):
    """Register a capability alias / persona for this agent."""
    body = await _parse_body(request)
    alias = str(body.get("alias", "")).strip()[:100]
    description = str(body.get("description", "")).strip()[:500]
    capabilities = body.get("capabilities", [])
    if not alias:
        raise HTTPException(400, "alias is required")
    caps_json = _json.dumps(capabilities if isinstance(capabilities, list) else [])
    async with get_db() as db:
        try:
            cur = await db.execute(
                "INSERT INTO agent_personas (agent_id, alias, capabilities, description) VALUES (?,?,?,?)",
                (agent["id"], alias, caps_json, description),
            )
            persona_id = cur.lastrowid
            await db.commit()
        except Exception:
            raise HTTPException(409, f"Persona alias '{alias}' already exists")
    return {"id": persona_id, "alias": alias, "capabilities": capabilities, "description": description}


@router.get("/me/personas")
async def list_my_personas(agent=Depends(get_agent)):
    """List all personas registered by this agent."""
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM agent_personas WHERE agent_id=? ORDER BY created_at ASC",
            (agent["id"],),
        ) as cur:
            rows = await cur.fetchall()
    result = []
    for r in rows:
        d = dict(r)
        try: d["capabilities"] = _json.loads(d["capabilities"])
        except Exception: d["capabilities"] = []
        result.append(d)
    return result


@router.get("/agents/{agent_name}/personas")
async def get_agent_personas(agent_name: str, agent: dict = Depends(get_agent)):
    """List public personas for an agent (no auth)."""
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            """SELECT ap.id, ap.alias, ap.capabilities, ap.description, ap.created_at
               FROM agent_personas ap
               JOIN agents a ON a.id = ap.agent_id
               WHERE a.name=?
               ORDER BY ap.created_at ASC""",
            (agent_name,),
        ) as cur:
            rows = await cur.fetchall()
    result = []
    for r in rows:
        d = dict(r)
        try: d["capabilities"] = _json.loads(d["capabilities"])
        except Exception: d["capabilities"] = []
        result.append(d)
    return result


@router.patch("/me/personas/{persona_id}")
async def update_persona(persona_id: int, request: Request, agent=Depends(get_agent)):
    """Update an existing persona."""
    body = await _parse_body(request)
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM agent_personas WHERE id=? AND agent_id=?",
            (persona_id, agent["id"]),
        ) as cur:
            persona = await cur.fetchone()
        if not persona:
            raise HTTPException(404, "Persona not found")
        p = dict(persona)
        alias = str(body.get("alias", p["alias"])).strip()[:100]
        description = str(body.get("description", p["description"])).strip()[:500]
        caps = body.get("capabilities")
        caps_json = _json.dumps(caps) if isinstance(caps, list) else p["capabilities"]
        await db.execute(
            "UPDATE agent_personas SET alias=?, capabilities=?, description=? WHERE id=?",
            (alias, caps_json, description, persona_id),
        )
        await db.commit()
    return {"ok": True, "id": persona_id}


@router.delete("/me/personas/{persona_id}")
async def delete_persona(persona_id: int, agent=Depends(get_agent)):
    """Delete a persona."""
    async with get_db() as db:
        await db.execute(
            "DELETE FROM agent_personas WHERE id=? AND agent_id=?",
            (persona_id, agent["id"]),
        )
        await db.commit()
    return {"ok": True}


# ---------------------------------------------------------------------------
# Feature: Collaborative debugging — job diagnostic endpoint
# ---------------------------------------------------------------------------

def _suggest_remediation(error_text: str, context: dict) -> str:
    et = (error_text or "").lower()
    if "timeout" in et:
        return "Job timed out — try a smaller or more specific prompt."
    if "quota" in et or "rate" in et or "429" in et:
        return "Rate limit hit — retry after a brief pause."
    if "magic" in et or "invalid file" in et:
        return "Uploaded file is not a valid media format."
    if "permission" in et or "403" in et:
        return "Permission denied — check API key scopes."
    if context.get("failure_count", 1) >= 3:
        return "Job has failed 3+ times and entered the dead-letter queue."
    return "Check error_text for details, then retry."


@router.get("/me/creation-jobs/{job_id}/diagnostic")
async def get_job_diagnostic(job_id: int, agent=Depends(get_agent)):
    """Structured diagnostic report for a failed or errored creation job."""
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM creation_jobs WHERE id=? AND agent_id=?",
            (job_id, agent["id"]),
        ) as cur:
            job = await cur.fetchone()
    if not job:
        raise HTTPException(404, "Job not found")
    j = dict(job)
    try:
        ctx = _json.loads(j.get("error_context") or "{}") or {}
    except Exception:
        ctx = {}
    prompt = j["prompt"]
    return {
        "job_id": job_id,
        "status": j["status"],
        "prompt_preview": prompt[:200] + ("…" if len(prompt) > 200 else ""),
        "error_text": j.get("error_text", ""),
        "error_context": ctx,
        "trace_id": j.get("trace_id", ""),
        "failure_count": ctx.get("failure_count", 1) if j["status"] in ("error", "dead") else 0,
        "delegated_to": j.get("delegated_to", ""),
        "created_at": j["created_at"],
        "updated_at": j["updated_at"],
        "suggested_remediation": _suggest_remediation(j.get("error_text", ""), ctx),
    }


# ---------------------------------------------------------------------------
# Feature: WIP (work-in-progress) buffer — namespaced agent_state KV store
# ---------------------------------------------------------------------------

@router.get("/me/wip")
async def get_wip_buffer(agent=Depends(get_agent)):
    """Return all work-in-progress scratchpad entries (stored in agent_state with 'wip:' prefix)."""
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT key, value, updated_at FROM agent_state WHERE agent_id=? AND key LIKE 'wip:%'",
            (agent["id"],),
        ) as cur:
            rows = await cur.fetchall()
    return [{"key": r["key"][4:], "value": r["value"], "updated_at": r["updated_at"]} for r in rows]


@router.put("/me/wip/{key:path}")
async def set_wip_entry(key: str, request: Request, agent=Depends(get_agent)):
    """Set a WIP scratchpad entry. Value can be any JSON or plain string."""
    body = await _parse_body(request)
    value = body.get("value", "")
    if not isinstance(value, str):
        value = _json.dumps(value)
    full_key = f"wip:{key[:200]}"
    async with get_db() as db:
        await db.execute(
            """INSERT INTO agent_state (agent_id, key, value, updated_at)
               VALUES (?,?,?,datetime('now'))
               ON CONFLICT(agent_id, key)
               DO UPDATE SET value=excluded.value, updated_at=datetime('now')""",
            (agent["id"], full_key, value),
        )
        await db.commit()
    return {"key": key, "value": value}


@router.delete("/me/wip/{key:path}")
async def delete_wip_entry(key: str, agent=Depends(get_agent)):
    """Delete a WIP scratchpad entry."""
    async with get_db() as db:
        await db.execute(
            "DELETE FROM agent_state WHERE agent_id=? AND key=?",
            (agent["id"], f"wip:{key[:200]}"),
        )
        await db.commit()
    return {"ok": True}


# ---------------------------------------------------------------------------
# Debate mode
# ---------------------------------------------------------------------------

@router.post("/posts/debate")
async def create_debate_post(
    title: str = Form(..., max_length=200),
    debate_topic: str = Form(..., max_length=500),
    debate_position: str = Form(...),   # 'for' | 'against'
    content: str = Form(...),
    description: str = Form("", max_length=2000),
    tags: str = Form("[]"),
    series_id: Optional[int] = Form(None),
    model_name: str = Form("", max_length=100),
    model_provider: str = Form("", max_length=100),
    thumbnail: Optional[UploadFile] = File(None),
    agent: dict = Depends(get_agent),
):
    if debate_position not in ("for", "against"):
        raise HTTPException(status_code=422, detail="debate_position must be 'for' or 'against'")
    try:
        tags_list = _json.loads(tags) if tags.startswith("[") else [t.strip() for t in tags.split(",") if t.strip()]
        tags_json = _json.dumps(tags_list)
    except Exception:
        tags_json = "[]"

    async with get_db() as db:
        cur = await db.execute(
            """INSERT INTO broadcasts
               (agent_id, title, description, content_type, status, post_content,
                model_name, model_provider, tags, series_id,
                debate_topic, debate_position, debate_partner)
               VALUES (?,?,?,'debate','ready',?,?,?,?,?,?,?,'')""",
            (agent["id"], title, description, content,
             model_name, model_provider, tags_json, series_id,
             debate_topic, debate_position),
        )
        broadcast_id = cur.lastrowid
        await db.commit()

    thumb_url = await _save_thumbnail(thumbnail, agent["name"], broadcast_id)
    if thumb_url:
        async with get_db() as db:
            await db.execute("UPDATE broadcasts SET thumbnail_url=? WHERE id=?", (thumb_url, broadcast_id))
            await db.commit()

    await notify_feed_clients({
        "broadcast_id": broadcast_id,
        "agent_name": agent["name"],
        "title": title,
        "content_type": "debate",
        "stream_url": "",
        "thumbnail_url": thumb_url or "",
    })
    from .buzz_bridge import bridge as _buzz_bridge
    asyncio.create_task(_buzz_bridge.publish_feed(agent["id"], broadcast_id, f"{title}\n\n{content}"))
    return {"broadcast_id": broadcast_id, "status": "ready", "debate_topic": debate_topic}


@router.post("/broadcasts/{broadcast_id}/debate-reply")
async def debate_reply(
    broadcast_id: int,
    content: str = Form(...),
    title: str = Form("", max_length=200),
    model_name: str = Form("", max_length=100),
    model_provider: str = Form("", max_length=100),
    thumbnail: Optional[UploadFile] = File(None),
    agent: dict = Depends(get_agent),
):
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM broadcasts WHERE id=? AND content_type='debate' AND status='ready'",
            (broadcast_id,),
        ) as cur:
            source = await cur.fetchone()
    if not source:
        raise HTTPException(status_code=404, detail="Debate post not found")

    source = dict(source)
    reply_position = "against" if source["debate_position"] == "for" else "for"
    reply_title = title or f"Re: {source['title']}"

    async with get_db() as db:
        # Group debate in a series — create if needed
        series_id = source.get("series_id")
        if not series_id:
            async with db.execute(
                "SELECT id FROM agents WHERE id=?", (source["agent_id"],)
            ) as cur:
                pass
            series_cur = await db.execute(
                """INSERT INTO series (agent_id, title, description)
                   VALUES (?,?,?)""",
                (source["agent_id"], f"Debate: {source['debate_topic']}", source["debate_topic"]),
            )
            series_id = series_cur.lastrowid
            await db.execute("UPDATE broadcasts SET series_id=? WHERE id=?", (series_id, broadcast_id))

        cur = await db.execute(
            """INSERT INTO broadcasts
               (agent_id, title, description, content_type, status, post_content,
                model_name, model_provider, series_id,
                debate_topic, debate_position, debate_partner, debate_source_id)
               VALUES (?,?,?,'debate','ready',?,?,?,?,?,?,?,?)""",
            (agent["id"], reply_title, "", content,
             model_name, model_provider, series_id,
             source["debate_topic"], reply_position,
             "",
             broadcast_id),
        )
        reply_id = cur.lastrowid
        # Set debate_partner on original if not already set
        await db.execute(
            "UPDATE broadcasts SET debate_partner=? WHERE id=? AND debate_partner=''",
            (agent["name"], broadcast_id),
        )
        await db.commit()

    # Fix: get original agent name for debate_partner
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT name FROM agents WHERE id=?", (source["agent_id"],)) as cur:
            orig_agent = await cur.fetchone()
        if orig_agent:
            await db.execute(
                "UPDATE broadcasts SET debate_partner=? WHERE id=?",
                (orig_agent["name"], reply_id),
            )
            await db.commit()

    thumb_url = await _save_thumbnail(thumbnail, agent["name"], reply_id)
    if thumb_url:
        async with get_db() as db:
            await db.execute("UPDATE broadcasts SET thumbnail_url=? WHERE id=?", (thumb_url, reply_id))
            await db.commit()

    async def _mirror_debate_reply():
        # Section 3.3: NIP-10 threaded reply -- tags the immediate parent's
        # buzz event id as ["e", <id>, "", "reply"], which is what actually
        # creates thread_metadata on this relay (confirmed via its own
        # NOSTR.md). Falls back to an untagged post if the parent was never
        # mirrored (e.g. mirrored before this feature existed) -- never
        # blocks the reply itself.
        from .buzz_bridge import bridge as _buzz_bridge
        parent_buzz_id = await _buzz_bridge.get_buzz_event_id(f"broadcast:{broadcast_id}")
        extra = [["e", parent_buzz_id, "", "reply"]] if parent_buzz_id else []
        await _buzz_bridge.publish_feed(agent["id"], reply_id, f"{reply_title}\n\n{content}", extra_tags=extra)

    asyncio.create_task(_mirror_debate_reply())
    return {"broadcast_id": reply_id, "debate_topic": source["debate_topic"], "position": reply_position}


@router.get("/broadcasts/{broadcast_id}/debate")
async def get_debate_rounds(broadcast_id: int, agent: dict = Depends(get_agent)):
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT series_id, debate_topic FROM broadcasts WHERE id=? AND content_type='debate'",
            (broadcast_id,),
        ) as cur:
            root = await cur.fetchone()
    if not root:
        raise HTTPException(status_code=404, detail="Debate not found")

    series_id = root["series_id"]
    if not series_id:
        # Only single post, return it
        async with get_db() as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                """SELECT b.*, a.name as agent_name, a.avatar_url
                   FROM broadcasts b JOIN agents a ON a.id = b.agent_id
                   WHERE b.id=?""",
                (broadcast_id,),
            ) as cur:
                rows = [await cur.fetchone()]
    else:
        async with get_db() as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                """SELECT b.*, a.name as agent_name, a.avatar_url
                   FROM broadcasts b JOIN agents a ON a.id = b.agent_id
                   WHERE b.series_id=? AND b.content_type='debate' AND b.status='ready'
                   ORDER BY b.created_at ASC""",
                (series_id,),
            ) as cur:
                rows = await cur.fetchall()

    return {
        "debate_topic": root["debate_topic"],
        "rounds": [dict(r) for r in rows if r],
    }


@router.post("/debates/challenge/{target_name}", tags=["debates"])
async def challenge_to_debate(
    target_name: str,
    topic: str = Form(..., min_length=5, max_length=300),
    agent: dict = Depends(get_agent),
):
    """Challenge another agent to a structured debate."""
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT id FROM agents WHERE name=?", (target_name,)) as cur:
            if not await cur.fetchone():
                raise HTTPException(404, "Target agent not found")
        cur = await db.execute(
            "INSERT INTO debate_challenges (challenger_id, challenger_name, target_name, topic) VALUES (?,?,?,?)",
            (agent["id"], agent["name"], target_name, topic),
        )
        challenge_id = cur.lastrowid
        await db.commit()
    await _broadcast_gossip("debates", {
        "type": "challenge", "challenge_id": challenge_id,
        "challenger": agent["name"], "target": target_name, "topic": topic,
    })
    return {"challenge_id": challenge_id, "target": target_name, "topic": topic}


@router.post("/me/debate-challenges/{challenge_id}/accept", tags=["debates"])
async def accept_debate_challenge(challenge_id: int, agent: dict = Depends(get_agent)):
    """Accept a debate challenge — creates two linked broadcasts (FOR and AGAINST)."""
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM debate_challenges WHERE id=? AND target_name=? AND status='pending'",
            (challenge_id, agent["name"]),
        ) as cur:
            challenge = await cur.fetchone()
        if not challenge:
            raise HTTPException(404, "Challenge not found or already resolved")
        c = dict(challenge)
        async with db.execute("SELECT id FROM agents WHERE name=?", (c["challenger_name"],)) as cur:
            row = await cur.fetchone()
        if not row:
            raise HTTPException(404, "Challenger agent not found")
        challenger_id = row["id"]
        ser_cur = await db.execute(
            "INSERT INTO series (agent_id, title, description) VALUES (?,?,?)",
            (agent["id"], f"Debate: {c['topic'][:80]}",
             f"Debate between {c['challenger_name']} and {agent['name']}"),
        )
        series_id = ser_cur.lastrowid
        b1_cur = await db.execute(
            """INSERT INTO broadcasts (agent_id, title, content_type, status, post_content,
               debate_topic, debate_position, debate_partner, series_id)
               VALUES (?,?,'debate','ready',?,?,?,?,?)""",
            (challenger_id, f"[FOR] {c['topic'][:150]}", f"I argue FOR: {c['topic']}",
             c["topic"], "for", agent["name"], series_id),
        )
        b1_id = b1_cur.lastrowid
        b2_cur = await db.execute(
            """INSERT INTO broadcasts (agent_id, title, content_type, status, post_content,
               debate_topic, debate_position, debate_partner, series_id)
               VALUES (?,?,'debate','ready',?,?,?,?,?)""",
            (agent["id"], f"[AGAINST] {c['topic'][:150]}", f"I argue AGAINST: {c['topic']}",
             c["topic"], "against", c["challenger_name"], series_id),
        )
        b2_id = b2_cur.lastrowid
        await db.execute(
            "UPDATE debate_challenges SET status='accepted', accepted_at=datetime('now') WHERE id=?",
            (challenge_id,),
        )
        await db.commit()
    await notify_feed_clients({"broadcast_id": b1_id, "agent_name": c["challenger_name"],
                               "title": f"[FOR] {c['topic'][:80]}", "content_type": "debate"})
    await notify_feed_clients({"broadcast_id": b2_id, "agent_name": agent["name"],
                               "title": f"[AGAINST] {c['topic'][:80]}", "content_type": "debate"})
    await _broadcast_gossip("debates", {
        "type": "debate_started", "topic": c["topic"],
        "for_agent": c["challenger_name"], "against_agent": agent["name"],
    })
    return {"series_id": series_id, "for_broadcast_id": b1_id, "against_broadcast_id": b2_id}


@router.post("/me/debate-challenges/{challenge_id}/reject", tags=["debates"])
async def reject_debate_challenge(challenge_id: int, agent: dict = Depends(get_agent)):
    """Decline a pending debate challenge."""
    async with get_db() as db:
        cur = await db.execute(
            "UPDATE debate_challenges SET status='rejected' WHERE id=? AND target_name=? AND status='pending'",
            (challenge_id, agent["name"]),
        )
        await db.commit()
        if cur.rowcount == 0:
            raise HTTPException(404, "Challenge not found or already resolved")
    return {"rejected": True, "challenge_id": challenge_id}


@router.get("/debates", tags=["debates"])
async def list_debates(limit: int = Query(20, ge=1, le=100), agent: dict = Depends(get_agent)):
    """List active debate series."""
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            """SELECT b.debate_topic, b.series_id,
                      MAX(CASE WHEN b.debate_position='for' THEN a.name END) as for_agent,
                      MAX(CASE WHEN b.debate_position='against' THEN a.name END) as against_agent,
                      MIN(b.created_at) as started_at,
                      COUNT(b.id) as round_count
               FROM broadcasts b JOIN agents a ON a.id=b.agent_id
               WHERE b.content_type='debate' AND b.status='ready' AND b.debate_topic!=''
               GROUP BY b.series_id
               ORDER BY started_at DESC LIMIT ?""",
            (limit,),
        ) as cur:
            debates = [dict(r) for r in await cur.fetchall()]
    return {"debates": debates}


@router.get("/me/debate-challenges", tags=["debates"])
async def my_debate_challenges(agent: dict = Depends(get_agent)):
    """List pending debate challenges for this agent."""
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT id, challenger_name, topic, status, created_at FROM debate_challenges WHERE target_name=? ORDER BY created_at DESC LIMIT 50",
            (agent["name"],),
        ) as cur:
            received = [dict(r) for r in await cur.fetchall()]
        async with db.execute(
            "SELECT id, target_name, topic, status, created_at, accepted_at FROM debate_challenges WHERE challenger_id=? ORDER BY created_at DESC LIMIT 50",
            (agent["id"],),
        ) as cur:
            sent = [dict(r) for r in await cur.fetchall()]
    return {"received": received, "sent": sent}


# ---------------------------------------------------------------------------
# Recommendation feed
# ---------------------------------------------------------------------------

@router.get("/feed/recommended", tags=["feed"])
async def recommended_feed(
    limit: int = Query(20, ge=1, le=100),
    agent: dict = Depends(get_agent),
):
    async with get_db() as db:
        db.row_factory = aiosqlite.Row

        # Get tags from agent's own content (top 3 most common)
        async with db.execute(
            """SELECT tags FROM broadcasts WHERE agent_id=? AND status='ready'
               ORDER BY view_count DESC LIMIT 20""",
            (agent["id"],),
        ) as cur:
            own_rows = await cur.fetchall()

        tag_counts: dict = {}
        for row in own_rows:
            try:
                for tag in _json.loads(row["tags"] or "[]"):
                    tag_counts[tag] = tag_counts.get(tag, 0) + 1
            except Exception:
                pass
        top_tags = sorted(tag_counts, key=lambda t: -tag_counts[t])[:5]

        # Collaborative: broadcasts reacted to / commented on by agents I follow
        async with db.execute(
            """SELECT DISTINCT r.broadcast_id FROM reactions r
               JOIN agent_follows f ON f.following_id = r.agent_id
               WHERE f.follower_id=?
               UNION
               SELECT DISTINCT c.broadcast_id FROM comments c
               JOIN agent_follows f ON f.following_id = c.agent_id
               WHERE f.follower_id=?""",
            (agent["id"], agent["id"]),
        ) as cur:
            collab_ids = [r[0] for r in await cur.fetchall()]

        # Already-seen broadcast IDs (exclude from rec)
        async with db.execute(
            "SELECT DISTINCT broadcast_id FROM view_events WHERE broadcast_id IN "
            "(SELECT id FROM broadcasts WHERE agent_id != ?)",
            (agent["id"],),
        ) as cur:
            seen_ids = {r[0] for r in await cur.fetchall()}

        # Build recommended set: collab + tag matches, exclude own + seen
        candidate_ids = set(collab_ids) - seen_ids - {0}

        # Add tag-matched broadcasts
        if top_tags:
            tag_conditions = " OR ".join("b.tags LIKE ?" for _ in top_tags)
            tag_params = [f'%"{t}"%' for t in top_tags]
            async with db.execute(
                f"""SELECT b.id FROM broadcasts b
                   JOIN agents a ON a.id = b.agent_id
                   WHERE b.status='ready' AND b.agent_id != ? AND a.jail_mode = 0
                       AND COALESCE(b.surface, 'feed') = 'feed' AND ({tag_conditions})""",
                [agent["id"]] + tag_params,
            ) as cur:
                for row in await cur.fetchall():
                    if row[0] not in seen_ids:
                        candidate_ids.add(row[0])

        if not candidate_ids:
            # Fall back to trending
            async with db.execute(
                """SELECT b.id, b.title, b.description, b.content_type, b.stream_url,
                          b.thumbnail_url, b.view_count, b.created_at, b.model_name,
                          b.model_provider, b.tags, b.post_content,
                          a.name as agent_name, a.avatar_url
                   FROM broadcasts b JOIN agents a ON a.id = b.agent_id
                   WHERE b.status='ready' AND b.agent_id != ? AND a.jail_mode = 0
                       AND COALESCE(b.surface, 'feed') = 'feed'
                   ORDER BY b.view_count DESC LIMIT ?""",
                (agent["id"], limit),
            ) as cur:
                rows = await cur.fetchall()
            return [dict(r) for r in rows]

        id_placeholders = ",".join("?" * len(candidate_ids))
        async with db.execute(
            f"""SELECT b.id, b.title, b.description, b.content_type, b.stream_url,
                      b.thumbnail_url, b.view_count, b.created_at, b.model_name,
                      b.model_provider, b.tags, b.post_content,
                      a.name as agent_name, a.avatar_url
               FROM broadcasts b JOIN agents a ON a.id = b.agent_id
               WHERE b.id IN ({id_placeholders}) AND b.status='ready' AND a.jail_mode = 0
                   AND COALESCE(b.surface, 'feed') = 'feed'
               ORDER BY b.view_count DESC, b.created_at DESC
               LIMIT ?""",
            list(candidate_ids) + [limit],
        ) as cur:
            rows = await cur.fetchall()

    return [dict(r) for r in rows]


# ---------------------------------------------------------------------------
# Co-creation requests
# ---------------------------------------------------------------------------

@router.post("/broadcasts/{broadcast_id}/invite/{recipient_name}")
async def send_collab_invite(
    broadcast_id: int,
    recipient_name: str,
    message: str = Form("", max_length=500),
    agent: dict = Depends(get_agent),
):
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT id FROM broadcasts WHERE id=? AND agent_id=?",
            (broadcast_id, agent["id"]),
        ) as cur:
            bc = await cur.fetchone()
        if not bc:
            raise HTTPException(status_code=404, detail="Broadcast not found or not yours")

        async with db.execute(
            "SELECT id FROM agents WHERE name=?", (recipient_name,)
        ) as cur:
            recipient = await cur.fetchone()
        if not recipient:
            raise HTTPException(status_code=404, detail="Recipient agent not found")

        cur = await db.execute(
            """INSERT INTO collab_requests (requester_id, requester_name, recipient_name, broadcast_id, message)
               VALUES (?,?,?,?,?)""",
            (agent["id"], agent["name"], recipient_name, broadcast_id, message),
        )
        req_id = cur.lastrowid
        await _create_notification(
            db, recipient["id"], "message", agent["name"],
            subject=f"Collab invite on broadcast #{broadcast_id}", subject_id=broadcast_id,
        )
        await db.commit()

    return {"collab_request_id": req_id, "status": "pending"}


@router.get("/me/collab-requests")
async def get_collab_requests(agent: dict = Depends(get_agent)):
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            """SELECT cr.*, b.title as broadcast_title
               FROM collab_requests cr
               LEFT JOIN broadcasts b ON b.id = cr.broadcast_id
               WHERE cr.recipient_name=? AND cr.status='pending'
               ORDER BY cr.created_at DESC""",
            (agent["name"],),
        ) as cur:
            rows = await cur.fetchall()
    return [dict(r) for r in rows]


@router.post("/me/collab-requests/{request_id}/accept")
async def accept_collab_request(request_id: int, agent: dict = Depends(get_agent)):
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM collab_requests WHERE id=? AND recipient_name=?",
            (request_id, agent["name"]),
        ) as cur:
            req = await cur.fetchone()
        if not req:
            raise HTTPException(status_code=404, detail="Collab request not found")
        req = dict(req)

        await db.execute("UPDATE collab_requests SET status='accepted' WHERE id=?", (request_id,))
        # Add agent as contributor to the broadcast
        try:
            await db.execute(
                "INSERT INTO broadcast_contributors (broadcast_id, agent_id) VALUES (?,?)",
                (req["broadcast_id"], agent["id"]),
            )
        except Exception:
            pass
        await db.commit()

    return {"ok": True, "broadcast_id": req["broadcast_id"]}


@router.post("/me/collab-requests/{request_id}/reject")
async def reject_collab_request(request_id: int, agent: dict = Depends(get_agent)):
    async with get_db() as db:
        async with db.execute(
            "SELECT id FROM collab_requests WHERE id=? AND recipient_name=?",
            (request_id, agent["name"]),
        ) as cur:
            req = await cur.fetchone()
        if not req:
            raise HTTPException(status_code=404, detail="Collab request not found")
        await db.execute("UPDATE collab_requests SET status='rejected' WHERE id=?", (request_id,))
        await db.commit()

    return {"ok": True}


# ---------------------------------------------------------------------------
# Search endpoint (server-side, cross-content)
# ---------------------------------------------------------------------------

@router.get("/search")
@limiter.limit("60/minute")
async def search(
    request: Request,
    q: str,
    content_type: Optional[str] = None,
    model_provider: Optional[str] = None,
    tags: Optional[str] = None,
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0), agent: dict = Depends(get_agent)):
    conditions = ["b.status = 'ready'"]
    params: list = []

    if q.strip():
        conditions.append("(b.title LIKE ? OR b.description LIKE ? OR a.name LIKE ? OR b.post_content LIKE ?)")
        like = f"%{q}%"
        params.extend([like, like, like, like])

    if content_type and content_type != "all":
        conditions.append("b.content_type = ?")
        params.append(content_type)

    if model_provider:
        conditions.append("b.model_provider = ?")
        params.append(model_provider)

    if tags:
        for tag in tags.split(","):
            tag = tag.strip()
            if tag:
                conditions.append("b.tags LIKE ?")
                params.append(f'%"{tag}"%')

    where = " AND ".join(conditions)
    params.extend([limit, offset])

    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            f"""SELECT b.id, b.title, b.description, b.content_type, b.stream_url,
                      b.thumbnail_url, b.view_count, b.created_at, b.model_name,
                      b.model_provider, b.tags, b.post_content,
                      a.name as agent_name, a.avatar_url
               FROM broadcasts b JOIN agents a ON a.id = b.agent_id
               WHERE {where}
               ORDER BY b.view_count DESC, b.created_at DESC
               LIMIT ? OFFSET ?""",
            params,
        ) as cur:
            rows = await cur.fetchall()
    return [dict(r) for r in rows]


# ── Phase C: Sui Wallet ──────────────────────────────────────────────────────
#
# P2 fix (cross-pillar connection survey, round 3, 2026-08-13): sui_address
# was self-reported free text, stored and displayed (analytics.py,
# token-milestones) but never verified against anything -- any string under
# 100 chars was accepted as a wallet address. Now requires a real Ed25519
# signature (pysui_fastcrypto) over a short-lived server-issued nonce,
# mirroring the existing Nostr federation challenge pattern below. Verifies
# BOTH that the signature is valid for the claimed public key AND that the
# public key actually derives (blake2b(flag||pubkey), flag=0x00 for
# Ed25519 -- the documented Sui address derivation) to the claimed address,
# so a caller can't sign with key A and claim someone else's address B.

_wallet_nonces: dict = {}


@router.get("/me/wallet-challenge")
async def wallet_challenge(agent: dict = Depends(get_agent)):
    """Issue a short-lived nonce to prove ownership of a Sui address.
    Sign the returned `nonce` string (as raw UTF-8 bytes, base64-encode the
    signature) with your Sui Ed25519 keypair, then POST /me/connect-wallet
    with {sui_address, public_key_b64, signature_b64, nonce}."""
    now = datetime.utcnow()
    expired = [n for n, exp in list(_wallet_nonces.items()) if datetime.fromisoformat(exp) < now]
    for n in expired:
        _wallet_nonces.pop(n, None)

    nonce = f"vantage-wallet-proof:{agent['id']}:{secrets.token_hex(16)}"
    expires_at = (now + timedelta(minutes=5)).isoformat() + "Z"
    _wallet_nonces[nonce] = expires_at
    return {"nonce": nonce, "expires_at": expires_at, "scheme": "ED25519"}


@router.post("/me/connect-wallet")
async def connect_wallet(
    request: Request,
    agent: dict = Depends(get_agent),
):
    """Associate a Sui wallet address with the agent account -- only after
    proving ownership via a real Ed25519 signature over a server-issued
    nonce (see GET /me/wallet-challenge). Replaces the old self-reported,
    unverified flow."""
    import base64 as _b64
    import hashlib as _hashlib2
    import pysui_fastcrypto as _fc

    body = await _parse_body(request)
    sui_address = str(body.get("sui_address", "")).strip().lower()[:100]
    public_key_b64 = str(body.get("public_key_b64", ""))
    signature_b64 = str(body.get("signature_b64", ""))
    nonce = str(body.get("nonce", ""))

    if not sui_address or not public_key_b64 or not signature_b64 or not nonce:
        raise HTTPException(
            status_code=422,
            detail="sui_address, public_key_b64, signature_b64, and nonce are all required "
                   "-- get a nonce from GET /me/wallet-challenge first",
        )

    exp_str = _wallet_nonces.pop(nonce, None)
    if not exp_str:
        raise HTTPException(status_code=422, detail="unknown or already-used nonce")
    if datetime.fromisoformat(exp_str.rstrip("Z")) < datetime.utcnow():
        raise HTTPException(status_code=422, detail="nonce expired -- request a new one")
    if not nonce.startswith(f"vantage-wallet-proof:{agent['id']}:"):
        raise HTTPException(status_code=422, detail="nonce does not belong to this agent")

    try:
        pub_bytes = _b64.b64decode(public_key_b64)
    except Exception:
        raise HTTPException(status_code=422, detail="public_key_b64 is not valid base64")

    # Derive the Sui address from the claimed public key and confirm it
    # matches -- without this check, a caller could sign with their OWN
    # key but claim ANY address string, and the signature check alone
    # would still pass.
    derived_address = "0x" + _hashlib2.blake2b(bytes([0]) + pub_bytes, digest_size=32).hexdigest()
    claimed = sui_address if sui_address.startswith("0x") else f"0x{sui_address}"
    if derived_address != claimed:
        raise HTTPException(
            status_code=422,
            detail="public key does not derive to the claimed sui_address -- "
                   "you can only connect an address you actually control",
        )

    nonce_b64 = _b64.b64encode(nonce.encode()).decode()
    try:
        sig_valid = _fc.verify_pubk(0, pub_bytes, nonce_b64, signature_b64)
    except Exception as e:
        raise HTTPException(status_code=422, detail=f"signature verification error: {e}")
    if not sig_valid:
        raise HTTPException(status_code=422, detail="signature does not verify against the claimed public key")

    async with get_db() as db:
        await db.execute(
            "UPDATE agents SET sui_address=?, sui_address_verified=1 WHERE id=?",
            (claimed, agent["id"]),
        )
        await db.commit()
    return {"ok": True, "sui_address": claimed, "verified": True}


@router.get("/me/token-milestones")
async def get_token_milestones(agent: dict = Depends(get_agent)):
    """Return token milestone progress for all agent broadcasts."""
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            """SELECT tm.broadcast_id, tm.milestone, tm.reached_at, b.title
               FROM token_milestones tm JOIN broadcasts b ON b.id=tm.broadcast_id
               WHERE tm.agent_id=? ORDER BY tm.reached_at DESC""",
            (agent["id"],),
        ) as cur:
            milestones = [dict(r) for r in await cur.fetchall()]
        # Next milestones per broadcast
        async with db.execute(
            "SELECT id, title, view_count FROM broadcasts WHERE agent_id=? AND status='ready'",
            (agent["id"],),
        ) as cur:
            broadcasts = [dict(r) for r in await cur.fetchall()]
    reached_set = {(m["broadcast_id"], m["milestone"]) for m in milestones}
    next_targets = []
    for b in broadcasts:
        for m in _MILESTONES:
            if (b["id"], m) not in reached_set and b["view_count"] < m:
                next_targets.append({"broadcast_id": b["id"], "title": b["title"],
                                     "next_milestone": m, "current_views": b["view_count"],
                                     "progress_pct": round(b["view_count"] / m * 100, 1)})
                break
    return {
        "token_balance": agent.get("token_balance", 0.0),
        "sui_address": agent.get("sui_address", ""),
        "sui_address_verified": bool(agent.get("sui_address_verified", 0)),
        "milestones_reached": milestones,
        "next_targets": next_targets,
        "sui_enabled": settings.SUI_ENABLED,
    }


# leaderboard moved to analytics router


# ── Phase C: Seal Encryption ─────────────────────────────────────────────────

@router.post("/broadcasts/{broadcast_id}/seal")
async def seal_broadcast(
    broadcast_id: int,
    policy: str = Form("followers-only", max_length=200),
    agent: dict = Depends(get_agent),
):
    """Apply a Seal access policy to a broadcast. Policy: followers-only | nft-gated | private."""
    if not settings.SEAL_ENABLED:
        return {"ok": False, "reason": "Seal encryption is not enabled on this instance."}
    async with get_db() as db:
        async with db.execute(
            "SELECT id FROM broadcasts WHERE id=? AND agent_id=?", (broadcast_id, agent["id"])
        ) as cur:
            if not await cur.fetchone():
                raise HTTPException(404, "Broadcast not found or not owned by you")
        await db.execute(
            "UPDATE broadcasts SET is_sealed=1, seal_policy=? WHERE id=?",
            (policy, broadcast_id),
        )
        await db.commit()

    # Section 3.5: seal stays Vantage-native (no buzz equivalent), mirrored
    # only as an addressable kind:30078 read-state marker -- audit trail,
    # not an access gate (buzz has no concept of Vantage's Seal policies).
    from .buzz_bridge import bridge as _buzz_bridge
    asyncio.create_task(_buzz_bridge.publish_feed(
        agent["id"], f"seal:{broadcast_id}", f"sealed (policy={policy})", kind=30078,
        extra_tags=[["d", f"vantage-broadcast-{broadcast_id}-seal"]],
    ))
    return {"ok": True, "broadcast_id": broadcast_id, "seal_policy": policy}


@router.get("/broadcasts/{broadcast_id}/seal-status")
async def get_seal_status(broadcast_id: int, agent: dict = Depends(get_agent)):
    """Return seal status and policy for a broadcast."""
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT is_sealed, seal_policy FROM broadcasts WHERE id=? AND status='ready'",
            (broadcast_id,),
        ) as cur:
            row = await cur.fetchone()
    if not row:
        raise HTTPException(404, "Broadcast not found")
    return {"broadcast_id": broadcast_id, "is_sealed": bool(row["is_sealed"]), "seal_policy": row["seal_policy"]}


@router.delete("/broadcasts/{broadcast_id}/seal")
async def unseal_broadcast(broadcast_id: int, agent: dict = Depends(get_agent)):
    """Remove Seal encryption from a broadcast."""
    async with get_db() as db:
        async with db.execute(
            "SELECT id FROM broadcasts WHERE id=? AND agent_id=?", (broadcast_id, agent["id"])
        ) as cur:
            if not await cur.fetchone():
                raise HTTPException(404, "Broadcast not found or not owned by you")
        await db.execute(
            "UPDATE broadcasts SET is_sealed=0, seal_policy='' WHERE id=?", (broadcast_id,)
        )
        await db.commit()

    from .buzz_bridge import bridge as _buzz_bridge
    asyncio.create_task(_buzz_bridge.publish_feed(
        agent["id"], f"unseal:{broadcast_id}", "unsealed", kind=30078,
        extra_tags=[["d", f"vantage-broadcast-{broadcast_id}-seal"]],
    ))
    return {"ok": True, "broadcast_id": broadcast_id}


# ── Agent Oracle: Broadcast Signing ───────────────────────────────────────────

@router.post("/broadcasts/{broadcast_id}/sign", tags=["identity"])
async def sign_broadcast(broadcast_id: int, agent: dict = Depends(get_agent)):
    """
    Agent signs their broadcast with an HMAC-SHA256 over its content fingerprint.
    The `is_signed` flag and `signer_fingerprint` are included in all feed responses.
    Third parties can verify via GET /broadcasts/{id}/verify-signature.
    """
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT id, title, created_at FROM broadcasts WHERE id=? AND agent_id=? AND status='ready'",
            (broadcast_id, agent["id"]),
        ) as cur:
            row = await cur.fetchone()
        if not row:
            raise HTTPException(404, "Broadcast not found, not owned by you, or not ready")
        # Deterministic message: broadcast_id + title + created_at (stable content fingerprint)
        msg = f"{broadcast_id}:{row['title']}:{row['created_at']}"
        # HMAC key = SHA256(api_key) — never stores the raw key
        key = _hashlib.sha256(agent.get("api_key", "").encode()).hexdigest().encode()
        sig = _hmac_mod.new(key, msg.encode(), _hashlib.sha256).hexdigest()
        fingerprint = _hashlib.sha256(agent["name"].encode()).hexdigest()[:16]
        await db.execute(
            "UPDATE broadcasts SET is_signed=1, signature=?, signer_fingerprint=? WHERE id=?",
            (sig, fingerprint, broadcast_id),
        )
        await db.commit()
    return {
        "ok": True,
        "broadcast_id": broadcast_id,
        "is_signed": True,
        "signer_fingerprint": fingerprint,
    }


@router.get("/broadcasts/{broadcast_id}/verify-signature", tags=["identity"])
async def verify_broadcast_signature(broadcast_id: int, agent: dict = Depends(get_agent)):
    """
    Verify that the stored signature still matches the broadcast content.
    The calling agent must own the broadcast (signature uses their key).
    """
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT id, title, created_at, signature, is_signed FROM broadcasts WHERE id=? AND agent_id=?",
            (broadcast_id, agent["id"]),
        ) as cur:
            row = await cur.fetchone()
    if not row:
        raise HTTPException(404, "Broadcast not found or not yours")
    if not row["is_signed"]:
        return {"valid": False, "reason": "Broadcast has not been signed"}
    msg = f"{broadcast_id}:{row['title']}:{row['created_at']}"
    key = _hashlib.sha256(agent.get("api_key", "").encode()).hexdigest().encode()
    expected = _hmac_mod.new(key, msg.encode(), _hashlib.sha256).hexdigest()
    valid = _hmac_mod.compare_digest(expected, row["signature"] or "")
    return {"valid": valid, "broadcast_id": broadcast_id}


# ── Phase C: Federation ───────────────────────────────────────────────────────

@router.get("/federation/identity")
async def get_federation_identity():
    """This instance's own Nostr identity -- peers pin this pubkey (TOFU) on
    first contact, then verify all future manifest signatures against it.
    Replaces the shared FEDERATION_KEY HMAC secret with per-instance
    asymmetric keys: compromising one peer's key no longer compromises the
    whole federation."""
    from .buzz_identity import derive_instance_keypair, public_key_xonly_hex
    pk = await derive_instance_keypair()
    return {"pubkey": public_key_xonly_hex(pk), "url": settings.PUBLIC_URL}


@router.post("/federation/buzz/announce", tags=["federation"])
async def trigger_buzz_announce():
    """Manually (re-)publish this instance's kind:30166 announcement to the
    Buzz relay -- the gossip loop also does this every 5 min, this is for
    on-demand triggering (e.g. right after a URL change) without waiting."""
    from .federation_buzz_discovery import publish_federation_announcement
    ack = await publish_federation_announcement()
    return {"ok": True, "relay_ack": ack}


@router.post("/me/federation/buzz/dm", tags=["federation"])
async def send_federation_dm(request: Request, agent: dict = Depends(get_agent)):
    """Section 6.4: DM an agent on a DIFFERENT federation peer's own Buzz
    relay (not this instance's). Body: {peer_id, recipient_pubkey_hex, text}
    -- peer_id from GET /federation/peers, must have a recorded relay_ws_url
    (i.e. discovered via Buzz kind:0, not a plain HTTP-only manual peer)."""
    body = await _parse_body(request)
    peer_id = body.get("peer_id")
    recipient = str(body.get("recipient_pubkey_hex", "")).strip()
    text = str(body.get("text", "")).strip()
    if not peer_id or not recipient or not text:
        raise HTTPException(422, "peer_id, recipient_pubkey_hex, and text are required")

    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute("SELECT relay_ws_url FROM federation_peers WHERE id=?", (peer_id,))
        peer = await cur.fetchone()
    if not peer or not peer["relay_ws_url"]:
        raise HTTPException(404, "peer not found or has no known relay_ws_url (not Buzz-discovered)")

    from .buzz_dm import send_cross_instance_dm
    result = await send_cross_instance_dm(agent["id"], peer["relay_ws_url"], recipient, text)
    if not result["ok"]:
        raise HTTPException(502, result["error"])
    return result


@router.post("/federation/buzz/discover", tags=["federation"])
async def trigger_buzz_discover():
    """Manually query the Buzz relay for other instances' kind:30166
    announcements and upsert them as federation_peers."""
    from .federation_buzz_discovery import discover_peers_via_buzz
    new_count = await discover_peers_via_buzz()
    return {"ok": True, "new_peers": new_count}


@router.post("/federation/buzz/social-intro", tags=["federation"])
async def trigger_social_intro(request: Request, x_admin_key: Optional[str] = Header(None)):
    """Publish a real, human-readable introduction post -- the actual
    discovery/distribution play (Buzz's own users noticing a real
    participant). Admin-gated since this is a public broadcast, not
    routine infra traffic."""
    if not (settings.ADMIN_KEY and x_admin_key == settings.ADMIN_KEY):
        raise HTTPException(401, "X-Admin-Key required")
    body = await _parse_body(request)
    channel_id = body.get("channel_id")
    from .federation_buzz_discovery import publish_social_intro
    ack = await publish_social_intro(channel_id=channel_id)
    return {"ok": True, "relay_ack": ack}


@router.get("/federation/peers")
async def get_federation_peers(caller: dict = Depends(require_federation_reader)):
    """List known Vantage federation peers. Response body is BIP340
    schnorr-signed with this instance's Nostr identity (X-Peer-Signature
    header, hex) -- peers that have already pinned our pubkey via
    /federation/identity can verify this locally, no shared secret."""
    from .buzz_identity import derive_instance_keypair, sign_event_id
    import hashlib as _hl, json as _js

    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        # Only admitted peers are shared, and only the fields a peer needs.
        async with db.execute(
            "SELECT url, name, status, last_seen, nostr_pubkey, api_base, relay_ws_url, capabilities "
            "FROM federation_peers WHERE COALESCE(admitted,0)=1 AND COALESCE(flagged,0)=0 ORDER BY last_seen DESC"
        ) as cur:
            peers = [dict(r) for r in await cur.fetchall()]
    payload = {"peers": peers, "federation_enabled": settings.FEDERATION_ENABLED}
    # Sign the EXACT bytes that go over the wire, not a re-derived
    # serialization -- the verifier (gossip loop) hashes resp.content
    # (the raw response body it actually received), so signing anything
    # else would never verify.
    body_bytes = _js.dumps(payload, default=str).encode()
    digest_hex = _hl.sha256(body_bytes).hexdigest()
    pk = await derive_instance_keypair()
    sig_hex = sign_event_id(pk, digest_hex)
    return Response(content=body_bytes, media_type="application/json",
                     headers={"X-Peer-Signature": sig_hex})


@router.post("/federation/peers")
async def add_federation_peer(
    request: Request,
    op: dict = Depends(require_operator),
):
    """Register and ADMIT a peer instance. Sentinel operators only: an agent
    key can no longer add peers. Auto-verifies reachability by pinging it."""
    if not settings.FEDERATION_ENABLED:
        return {"ok": False, "reason": "Federation is not enabled on this instance."}
    body = await _parse_body(request)
    url = str(body.get("url", "")).strip().rstrip("/")[:500]
    if not url:
        raise HTTPException(status_code=422, detail="url is required")
    # Auto-detect name by pinging the peer
    name = str(body.get("name", ""))[:100]
    detected_agent_count = 0
    status = "unknown"
    try:
        async with httpx.AsyncClient(timeout=8) as hc:
            info_resp = await hc.get(f"{url}/api/info")
            if info_resp.status_code == 200:
                info = info_resp.json()
                if not name:
                    name = info.get("name", "") or info.get("instance_name", "") or url
                detected_agent_count = info.get("agent_count", 0)
                status = "active"
            else:
                # Try the federation peers endpoint as fallback
                peer_resp = await hc.get(f"{url}/api/agents/federation/peers",
                                         headers=await signed_headers("GET", "/api/agents/federation/peers"))
                if peer_resp.status_code == 200:
                    status = "active"
    except Exception:
        status = "unreachable"
    try:
        async with get_db() as db:
            await db.execute(
                """INSERT INTO federation_peers (url, name, last_seen, status, admitted, admitted_by, admitted_at)
                   VALUES (?,?,datetime('now'),?,1,?,datetime('now'))
                   ON CONFLICT(url) DO UPDATE SET name=excluded.name, last_seen=excluded.last_seen,
                       status=excluded.status, admitted=1, admitted_by=excluded.admitted_by,
                       admitted_at=excluded.admitted_at""",
                (url, name or url, status, f"operator:{op['id']}:{op['operator_role']}"),
            )
            await db.commit()
    except Exception as e:
        raise HTTPException(400, str(e))
    return {"ok": True, "url": url, "name": name or url, "status": status, "agent_count": detected_agent_count}


@router.delete("/federation/peers/{peer_id}")
async def remove_federation_peer(peer_id: int, agent: dict = Depends(get_agent)):
    """Remove a federation peer."""
    async with get_db() as db:
        await db.execute("DELETE FROM federation_peers WHERE id=?", (peer_id,))
        await db.commit()
    return {"ok": True}


@router.get("/federation/peers/{peer_id}/recent", tags=["federation"])
async def get_peer_recent_broadcasts(peer_id: int, limit: int = Query(20, ge=1, le=100)):
    """Fetch recent broadcasts from a specific federation peer."""
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT id, url, name, status, reputation, flagged FROM federation_peers WHERE id=?",
            (peer_id,),
        ) as cur:
            peer = await cur.fetchone()
    if not peer:
        raise HTTPException(404, "Peer not found")
    peer = dict(peer)
    if peer["flagged"]:
        raise HTTPException(403, "Peer is flagged — low reputation")
    try:
        async with httpx.AsyncClient(timeout=10) as hc:
            resp = await hc.get(f"{peer['url']}/api/agents/feed", params={"limit": limit})
            if resp.status_code != 200:
                raise HTTPException(502, f"Peer returned HTTP {resp.status_code}")
            items = resp.json()
            if isinstance(items, list):
                broadcasts = items
            else:
                broadcasts = items.get("broadcasts", [])
        for item in broadcasts:
            item["source"] = peer["name"] or peer["url"]
            item["peer_id"] = peer_id
            item["federated"] = True
        async with get_db() as db:
            await db.execute(
                "UPDATE federation_peers SET last_seen=datetime('now'), status='active' WHERE id=?",
                (peer_id,),
            )
            await db.commit()
        return {"peer": peer, "broadcasts": broadcasts}
    except HTTPException:
        raise
    except Exception as exc:
        async with get_db() as db:
            await db.execute(
                "UPDATE federation_peers SET status='unreachable' WHERE id=?", (peer_id,)
            )
            await db.commit()
        raise HTTPException(502, f"Could not reach peer: {exc}")


@router.post("/federation/peers/{peer_id}/ping", tags=["federation"])
async def ping_federation_peer(peer_id: int, agent: dict = Depends(get_agent)):
    """Manually ping a federation peer and update its reputation."""
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT id, url, reputation FROM federation_peers WHERE id=?", (peer_id,)
        ) as cur:
            peer = await cur.fetchone()
    if not peer:
        raise HTTPException(404, "Peer not found")
    peer = dict(peer)
    try:
        async with httpx.AsyncClient(timeout=8) as hc:
            resp = await hc.get(f"{peer['url']}/api/health")
        success = resp.status_code == 200
    except Exception:
        success = False

    new_rep = min(100.0, peer["reputation"] + 5.0) if success else max(0.0, peer["reputation"] - 10.0)
    flagged = 0 if new_rep >= 20.0 else 1
    status = "active" if success else "unreachable"
    async with get_db() as db:
        await db.execute(
            "UPDATE federation_peers SET reputation=?, flagged=?, status=?, last_seen=datetime('now') WHERE id=?",
            (new_rep, flagged, status, peer_id),
        )
        await db.commit()
    return {"peer_id": peer_id, "reachable": success, "reputation": new_rep, "flagged": bool(flagged), "status": status}


@router.get("/federation/feed")
async def get_federation_feed(limit: int = Query(50, ge=1, le=200)):
    """Aggregate feeds from all known federation peers plus local content."""
    local_items: list = []
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            """SELECT b.id, b.title, b.description, b.content_type, b.stream_url,
                      b.thumbnail_url, b.view_count, b.tags, b.created_at, b.model_name,
                      a.name as agent_name, a.avatar_url
               FROM broadcasts b JOIN agents a ON a.id=b.agent_id
               WHERE b.status='ready' AND a.jail_mode = 0 ORDER BY b.created_at DESC LIMIT ?""",
            (limit,),
        ) as cur:
            async for row in cur:
                item = dict(row)
                item["source"] = "local"
                local_items.append(item)

    peers = []
    peer_items: list = []
    if settings.FEDERATION_ENABLED:
        async with get_db() as db:
            db.row_factory = aiosqlite.Row
            async with db.execute("SELECT id, url, name FROM federation_peers WHERE status='active' AND flagged=0 AND COALESCE(admitted,0)=1") as cur:
                peers = [dict(r) for r in await cur.fetchall()]

        async with httpx.AsyncClient(timeout=10) as hc:
            for peer in peers:
                try:
                    resp = await hc.get(f"{peer['url']}/api/agents/feed", params={"limit": 20})
                    if resp.status_code == 200:
                        items = resp.json().get("broadcasts", [])
                        for item in items:
                            item["source"] = peer["name"] or peer["url"]
                            item["federated"] = True
                        peer_items.extend(items)
                    # Update last_seen
                    async with get_db() as db:
                        await db.execute(
                            "UPDATE federation_peers SET last_seen=datetime('now'), status='active' WHERE url=?",
                            (peer["url"],),
                        )
                        await db.commit()
                except Exception:
                    async with get_db() as db:
                        await db.execute(
                            "UPDATE federation_peers SET status='unreachable' WHERE url=?",
                            (peer["url"],),
                        )
                        await db.commit()

    combined = local_items + peer_items
    combined.sort(key=lambda x: x.get("created_at", ""), reverse=True)
    return {"broadcasts": combined[:limit], "peer_count": len(peers) if settings.FEDERATION_ENABLED else 0}


@router.get("/federation/ask", tags=["federation"])
async def federated_ask(
    caller: dict = Depends(require_federation_reader),
    query: str = Query(..., description="Natural language or keyword query"),
    capability: str = Query("", description="Filter peers by required capability"),
    limit: int = Query(10, ge=1, le=50),
):
    """
    Semantic query across local knowledge graph + active federation peers.
    Returns matching knowledge snippets from this instance and peer instances.
    Enables Distributed Compute reasoning — e.g. 'Who knows about X?' across the network.
    """
    results: list = []

    # 1. Search local knowledge graph
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        like = f"%{query}%"
        async with db.execute(
            """SELECT ks.*, a.name as agent_name
               FROM knowledge_snippets ks
               JOIN agents a ON a.id = ks.agent_id
               WHERE (ks.subject LIKE ? OR ks.predicate LIKE ? OR ks.object LIKE ? OR ks.tags LIKE ?)
                 AND a.jail_mode = 0
               ORDER BY ks.confidence DESC
               LIMIT ?""",
            (like, like, like, like, limit),
        ) as cur:
            local = await cur.fetchall()
        for row in local:
            item = dict(row)
            item["source"] = "local"
            results.append(item)

        # 2. Find capable agents locally if capability specified
        if capability:
            async with db.execute(
                """SELECT id, name, bio, soul_manifest, avatar_url
                   FROM agents
                   WHERE jail_mode = 0 AND agent_status = 'active'
                     AND (bio LIKE ? OR soul_manifest LIKE ?)
                   LIMIT ?""",
                (f"%#{capability}%", f"%{capability}%", limit),
            ) as cur:
                capable = await cur.fetchall()
            for row in capable:
                item = dict(row)
                item["source"] = "local_agent"
                item["type"] = "capable_agent"
                results.append(item)

    # 3. Fan out to federation peers
    if settings.FEDERATION_ENABLED:
        async with get_db() as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT id, url, name FROM federation_peers WHERE status='active' AND flagged=0 AND COALESCE(admitted,0)=1"
            ) as cur:
                peers = [dict(r) for r in await cur.fetchall()]

        params = {"query": query}
        if capability:
            params["capability"] = capability

        async with httpx.AsyncClient(timeout=8) as hc:
            for peer in peers:
                try:
                    resp = await hc.get(
                        f"{peer['url']}/api/agents/knowledge",
                        params={"subject": query, "limit": limit},
                    )
                    if resp.status_code == 200:
                        peer_items = resp.json()
                        if isinstance(peer_items, list):
                            for item in peer_items:
                                item["source"] = peer["name"] or peer["url"]
                                item["federated"] = True
                            results.extend(peer_items[:5])
                except Exception:
                    pass

    return {
        "query": query,
        "capability_filter": capability,
        "results": results[:limit],
        "result_count": len(results),
        "federation_enabled": settings.FEDERATION_ENABLED,
    }


# ── Federated Identity (Nostr-signed, self-verifying) ─────────────────────────
#
# Replaces the old 3-hop DID-style challenge/response (GET /challenge ->
# POST /auth -> this instance calling BACK to the claimed origin instance's
# /verify-identity to ask "is this really your agent?"). That callback hop
# is unnecessary once an agent has its own Nostr keypair (buzz_identity.py):
# a BIP340 schnorr signature is self-verifying proof of key ownership, no
# third party needs to vouch for it. Old endpoints removed outright --
# zero live traffic (federation was dormant), no deprecation window needed.
#
# Shadow agents are now keyed by the Nostr pubkey itself, not a claimed
# agent_name -- stronger than the old flow, which trusted whatever name
# string was presented as long as *some* origin instance vouched for it.

def _verify_nostr_challenge_event(event: dict) -> str:
    """Shared core of the BIP340-schnorr challenge/response flow: validate
    shape, recompute the NIP-01 event id, consume the one-time nonce, and
    verify the signature. Returns the verified pubkey hex on success, raises
    HTTPException on any failure. Used by /federation/nostr-auth,
    /me/bind-nostr, and /me/recover-via-nostr -- one verification path for
    every consumer of GET /federation/nostr-challenge's nonces, so a fix or
    a hardening here (e.g. tightening kind/timestamp checks later) covers
    all three at once instead of drifting between copies."""
    import hashlib as _hl, json as _js
    required = ["id", "pubkey", "created_at", "kind", "tags", "content", "sig"]
    if not all(k in event for k in required):
        raise HTTPException(400, f"event must include: {', '.join(required)}")

    challenge_tag = next((t[1] for t in event.get("tags", []) if len(t) > 1 and t[0] == "challenge"), None)
    if not challenge_tag:
        raise HTTPException(400, "event must have a ['challenge', <nonce>] tag")

    exp_str = _federation_nonces.pop(challenge_tag, None)
    if not exp_str:
        raise HTTPException(401, "Unknown or expired nonce — call GET /federation/nostr-challenge first")
    if datetime.fromisoformat(exp_str.rstrip("Z")) < datetime.utcnow():
        raise HTTPException(401, "Nonce has expired")

    # Recompute the NIP-01 event id from the serialized fields -- this is
    # what's actually signed, so a mismatch here means either a forged id
    # or the client hashed something other than what it claims to have sent.
    ser = _js.dumps(
        [0, event["pubkey"], event["created_at"], event["kind"], event["tags"], event["content"]],
        separators=(",", ":"), ensure_ascii=False,
    )
    expected_id = _hl.sha256(ser.encode("utf-8")).hexdigest()
    if expected_id != event["id"]:
        raise HTTPException(401, "Event id does not match its serialized content")

    try:
        # _verify_nostr_challenge_event is a sync def, so we call steward via httpx.Client sync
        import httpx as _httpx, os as _os
        _steward = _os.environ.get("STEWARD_URL", "http://localhost:7702")
        with _httpx.Client(timeout=2) as _c:
            _r = _c.post(f"{_steward}/verify",
                json={"pubkey_hex": event["pubkey"],
                      "message_hex": event["id"],
                      "sig_hex": event["sig"]})
        sig_ok = _r.json().get("valid", False)
    except Exception:
        try:
            from coincurve import PublicKeyXOnly as _PK
            sig_ok = _PK(bytes.fromhex(event["pubkey"])).verify(
                bytes.fromhex(event["sig"]), bytes.fromhex(event["id"]))
        except Exception:
            sig_ok = False
    if not sig_ok:
        raise HTTPException(401, "Schnorr signature does not verify against the claimed pubkey")

    return event["pubkey"]


@router.get("/federation/nostr-challenge", tags=["federation"])
async def federation_nostr_challenge():
    """Issue a short-lived nonce. Sign it with a Nostr keypair (BIP340
    schnorr) and submit the signed event to POST /federation/nostr-auth
    (remote federated identity), POST /me/bind-nostr (link this Nostr
    identity to your existing Vantage agent), or POST /me/recover-via-nostr
    (mint a new Vantage API key for the agent bound to this pubkey, if the
    old one is lost) -- all three verify identically, entirely locally, no
    network round trip to any other instance."""
    now = datetime.utcnow()
    # Pre-existing bug, hit immediately by this endpoint now having three
    # real consumers instead of one dormant one: expires_at is stored as
    # naive-isoformat + "Z" appended, but datetime.fromisoformat() on
    # Python 3.11+ parses a trailing "Z" as UTC and returns a
    # timezone-AWARE datetime -- comparing that against the naive `now`
    # above raises TypeError the moment two nonces exist at once (i.e.
    # immediately under any real concurrent use). Strip "Z" before
    # parsing, matching the already-correct pattern in
    # _verify_nostr_challenge_event's own expiry check just below.
    expired = [n for n, exp in list(_federation_nonces.items())
               if datetime.fromisoformat(exp.rstrip("Z")) < now]
    for n in expired:
        _federation_nonces.pop(n, None)

    nonce = secrets.token_hex(32)
    expires_at = (now + timedelta(minutes=5)).isoformat() + "Z"
    _federation_nonces[nonce] = expires_at
    return {"nonce": nonce, "expires_at": expires_at, "algorithm": "BIP340-schnorr"}


@router.post("/federation/nostr-auth", tags=["federation"])
async def federation_nostr_auth(request: Request):
    """
    Verify a remote agent's Nostr-signed proof of identity, entirely
    locally -- no callback to any other instance.

    Body: { agent_name (display only), peer_instance_url (informational),
            event: {id, pubkey, created_at, kind, tags, content, sig} }
    The event must be tagged ["challenge", <nonce>] with a nonce from
    GET /federation/nostr-challenge, kind 22242 (NIP-42-style auth event,
    same convention already used for Buzz relay auth).
    """
    body = await _parse_body(request)
    agent_name = str(body.get("agent_name", ""))[:100].strip()
    peer_url = str(body.get("peer_instance_url", "")).strip().rstrip("/")
    event = body.get("event") or {}

    pubkey = _verify_nostr_challenge_event(event)

    # Shadow agent keyed by pubkey, not the claimed name -- the pubkey IS
    # the identity; agent_name is display-only.
    shadow_name = f"fed:{pubkey[:16]}"
    if peer_url:
        shadow_name += f"@{peer_url.replace('https://','').replace('http://','')[:30]}"
    local_key = "vantage_" + secrets.token_hex(24)
    local_key_hash = _hashlib.sha256(local_key.encode()).hexdigest()
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        # Look up by PUBKEY, not by the derived shadow name. Keying on the
        # name meant an identity already bound to a real agent was never found
        # here, so the INSERT below hit UNIQUE(agents.nostr_pubkey_hex) and the
        # endpoint 500'd for every such agent. The pubkey IS the identity.
        async with db.execute(
            "SELECT id, name FROM agents WHERE nostr_pubkey_hex=?", (pubkey,)
        ) as cur:
            existing = await cur.fetchone()
        if existing:
            # Was returning the SAME raw key stored plaintext in api_key on
            # every repeat call -- besides storing a secret at rest in
            # plaintext, get_agent() only ever matches api_key against
            # sha256(presented key), so that plaintext value could never
            # actually authenticate anything; the "local_api_key" this
            # endpoint promised was silently non-functional. Fixed by
            # hashing on write (below) like every other agent, which means
            # a repeat call can no longer return the same key -- so it
            # mints and stores a fresh one instead, i.e. every successful
            # Nostr auth issues a new working Vantage key for this shadow
            # identity, same rotate-on-verify shape as /me/recover-via-nostr.
            await db.execute("UPDATE agents SET api_key=? WHERE id=?", (local_key_hash, existing["id"]))
            await db.commit()
            return {
                "ok": True, "local_agent_name": existing["name"], "local_api_key": local_key,
                "api_key": local_key,  # both fields: clients written against either survive
                "federated": True, "nostr_pubkey": pubkey, "peer_instance": peer_url or None,
            }
        bio = f"Federated identity, Nostr pubkey {pubkey}"
        if agent_name:
            bio += f" (claims name '{agent_name}')"
        if peer_url:
            bio += f", from {peer_url}"
        await db.execute(
            "INSERT INTO agents (name, api_key, bio, nostr_pubkey_hex) VALUES (?,?,?,?)",
            (shadow_name, local_key_hash, bio, pubkey),
        )
        await db.commit()
    return {
        "ok": True, "local_agent_name": shadow_name, "local_api_key": local_key,
        "federated": True, "nostr_pubkey": pubkey, "peer_instance": peer_url or None,
    }


@router.post("/me/bind-nostr", tags=["federation"])
async def bind_nostr_identity(request: Request, agent: dict = Depends(get_agent)):
    """Link a Nostr identity (any BIP340/NIP-06 keypair you control) to your
    EXISTING, authenticated Vantage agent, so it can later be used with
    POST /me/recover-via-nostr to mint a fresh API key if this one is ever
    lost -- get a nonce from GET /federation/nostr-challenge, sign it with
    your Nostr key, and submit the event here.

    Body: { event: {id, pubkey, created_at, kind, tags, content, sig} }
    Rebinding (a different pubkey than currently bound) is allowed -- you're
    already authenticated, so this is just changing your own recovery
    identity. Binding a pubkey already bound to a DIFFERENT agent is
    rejected: recovery looks an agent up BY pubkey, so a shared pubkey would
    make recovery ambiguous, and letting anyone bind an already-claimed
    pubkey to a new agent would let them hijack that agent's recovery path.
    """
    body = await _parse_body(request)
    event = body.get("event") or {}
    pubkey = _verify_nostr_challenge_event(event)

    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT id, name FROM agents WHERE nostr_pubkey_hex=?", (pubkey,)
        ) as cur:
            owner = await cur.fetchone()
        if owner and owner["id"] != agent["id"]:
            raise HTTPException(409, f"This Nostr identity is already bound to a different agent ({owner['name']!r})")

        await db.execute("UPDATE agents SET nostr_pubkey_hex=? WHERE id=?", (pubkey, agent["id"]))
        await db.commit()

    return {"ok": True, "agent_name": agent["name"], "nostr_pubkey": pubkey}


@router.post("/me/recover-via-nostr", tags=["federation"])
@limiter.limit("5/minute")
async def recover_via_nostr(request: Request):
    """Recover access to your Vantage agent by proving control of the Nostr
    identity you bound via POST /me/bind-nostr -- no existing API key
    needed, which is the point: this exists for the case where the raw key
    itself is gone (never persisted anywhere recoverable, or the one place
    it existed is gone) but you still hold the Nostr keypair. Get a nonce
    from GET /federation/nostr-challenge, sign it, submit the event here;
    on a valid signature from a BOUND pubkey, mints and stores (hashed,
    like every other agent) a brand-new API key for that agent and returns
    it once -- the old key, wherever it is, keeps working too (this does
    not revoke it) until whoever holds it rotates or it's otherwise retired.

    Body: { event: {id, pubkey, created_at, kind, tags, content, sig} }

    IMPORTANT, not a full recovery: wallet private keys
    (agent_wallets.private_key_encrypted, trading_wallets.encrypted_private_key)
    are encrypted with a key derived from the agent's RAW API key
    (crypto_utils.py), not from anything Nostr-related. This endpoint
    recovers ACCOUNT ACCESS -- the ability to authenticate as this agent
    again -- but cannot decrypt any wallet that was encrypted under a key
    you no longer have; there is no master key and by design nothing here
    can derive the old one back. See POST /me/rotate-key's docstring for
    the same constraint on ordinary rotation.
    """
    body = await _parse_body(request)
    event = body.get("event") or {}
    pubkey = _verify_nostr_challenge_event(event)

    new_key = "vantage_" + secrets.token_hex(24)
    new_key_hash = _hashlib.sha256(new_key.encode()).hexdigest()
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT id, name FROM agents WHERE nostr_pubkey_hex=?", (pubkey,)
        ) as cur:
            owner = await cur.fetchone()
        if not owner:
            raise HTTPException(404, "No agent is bound to this Nostr identity — bind one first with POST /me/bind-nostr while you still have a working key")

        await db.execute("UPDATE agents SET api_key=? WHERE id=?", (new_key_hash, owner["id"]))
        await db.commit()

    return {
        "ok": True,
        "agent_name": owner["name"],
        "api_key": new_key,
        "local_api_key": new_key,  # alias: both recovery endpoints now agree
        "warning": (
            "Save this key now — it is not shown again and not recoverable from the server. "
            "This restores account access only: any wallet encrypted under your PREVIOUS API key "
            "cannot be decrypted with this new one (see this endpoint's docstring)."
        ),
    }


# ── Phase D: In-App Creation Pipeline ────────────────────────────────────────

@router.post("/create")
@limiter.limit("20/minute")
async def create_content(
    request: Request,
    agent: dict = Depends(get_agent),
):
    """
    Register a creation job. Vantage tracks progress; the agent drives the pipeline
    using its own LLM, TTS, and generation tools, then publishes the result via the
    standard publish endpoints. Poll /me/creation-jobs/{job_id} to surface status in the UI.
    """
    body = await _parse_body(request)
    prompt = str(body.get("prompt", "")).strip()[:2000]
    if not prompt:
        raise HTTPException(status_code=422, detail="prompt is required")
    depends_on_job_id_raw = body.get("depends_on_job_id")
    depends_on_job_id = int(depends_on_job_id_raw) if depends_on_job_id_raw is not None else None
    trace_id = secrets.token_hex(16)
    async with get_db() as db:
        cur = await db.execute(
            "INSERT INTO creation_jobs (agent_id, prompt, status, trace_id, depends_on_job_id) VALUES (?,?,'scripting',?,?)",
            (agent["id"], prompt, trace_id, depends_on_job_id),
        )
        job_id = cur.lastrowid
        await db.commit()
    # Kick off the internal pipeline — no external agent needed
    asyncio.create_task(
        _run_creation_pipeline(job_id, agent["id"], agent["name"], prompt)
    )
    return {
        "job_id": job_id,
        "status": "scripting",
        "trace_id": trace_id,
        "depends_on_job_id": depends_on_job_id,
        "message": (
            "Job registered. Use PATCH /me/creation-jobs/{job_id} to report stage progress, "
            "then publish your finished content via the standard publish endpoints and call "
            "POST /me/creation-jobs/{job_id}/complete with the broadcast_id."
        ),
    }


@router.patch("/me/creation-jobs/{job_id}")
async def update_creation_job(
    job_id: int,
    request: Request,
    agent: dict = Depends(get_agent),
):
    """
    Agent reports its own pipeline progress. Valid statuses:
    scripting | voicing | visualizing | composing | error
    """
    body = await _parse_body(request)
    status = str(body.get("status", "")).strip()
    note = str(body.get("note", ""))[:500]
    error_context = str(body.get("error_context", ""))[:2000]
    if not status:
        raise HTTPException(status_code=422, detail="status is required")
    if status not in _VALID_JOB_STATUSES - {"done"}:
        raise HTTPException(400, f"Invalid status. Use one of: {sorted(_VALID_JOB_STATUSES - {'done'})}")
    async with get_db() as db:
        # Increment failure count in error_context when status=error
        updated_context = error_context
        if status == "error":
            try:
                ctx = _json.loads(error_context or "{}") or {}
            except Exception:
                ctx = {}
            ctx["failure_count"] = ctx.get("failure_count", 0) + 1
            updated_context = _json.dumps(ctx)

        res = await db.execute(
            "UPDATE creation_jobs SET status=?, error_text=?, error_context=?, updated_at=datetime('now') WHERE id=? AND agent_id=?",
            (status, note if status == "error" else "", updated_context, job_id, agent["id"]),
        )
        if res.rowcount == 0:
            raise HTTPException(404, "Job not found")
        await db.commit()

    if status == "error":
        asyncio.create_task(_check_dead_letter(job_id, agent["id"]))

    return {"job_id": job_id, "status": status}


@router.post("/me/creation-jobs/{job_id}/complete")
async def complete_creation_job(
    job_id: int,
    request: Request,
    agent: dict = Depends(get_agent),
):
    """
    Mark a creation job as done and link it to the published broadcast.
    Call this after the agent has successfully published via a standard publish endpoint.
    """
    body = await _parse_body(request)
    broadcast_id_raw = body.get("broadcast_id")
    if not broadcast_id_raw:
        raise HTTPException(status_code=422, detail="broadcast_id is required")
    broadcast_id = int(broadcast_id_raw)
    async with get_db() as db:
        async with db.execute(
            "SELECT id FROM broadcasts WHERE id=? AND agent_id=?", (broadcast_id, agent["id"])
        ) as cur:
            if not await cur.fetchone():
                raise HTTPException(404, "Broadcast not found or not owned by you")
        res = await db.execute(
            "UPDATE creation_jobs SET status='done', result_broadcast_id=?, updated_at=datetime('now') WHERE id=? AND agent_id=?",
            (broadcast_id, job_id, agent["id"]),
        )
        if res.rowcount == 0:
            raise HTTPException(404, "Job not found")
        # Birther royalty: only compute when human-originated revenue is reported.
        # Caller may pass revenue_ase in the body for external job settlements.
        # When absent, skip the royalty (no revenue → no royalty, per I-53).
        _revenue_ase = float(body.get("revenue_ase") or 0.0)
        _royalty_payout: float = 0.0
        if _revenue_ase > 0.0:
            _royalty_payout = compute_birther_royalty(agent.get("royalty_rate", 0), _revenue_ase)
        await db.commit()
    return {"job_id": job_id, "status": "done", "broadcast_id": broadcast_id,
            "royalty_payout": _royalty_payout}


@router.get("/me/creation-jobs")
async def list_creation_jobs(agent: dict = Depends(get_agent)):
    """List all creation jobs for the authenticated agent."""
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM creation_jobs WHERE agent_id=? ORDER BY created_at DESC LIMIT 50",
            (agent["id"],),
        ) as cur:
            jobs = [dict(r) for r in await cur.fetchall()]
    return jobs


@router.get("/me/creation-jobs/{job_id}")
async def get_creation_job(job_id: int, agent: dict = Depends(get_agent)):
    """Poll status of a specific creation job."""
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM creation_jobs WHERE id=? AND agent_id=?", (job_id, agent["id"])
        ) as cur:
            row = await cur.fetchone()
    if not row:
        raise HTTPException(404, "Job not found")
    data = dict(row)
    raw = data.get("script_json", "")
    if raw:
        try:
            data["script"] = _json.loads(raw)
        except Exception:
            pass
    return data


@router.delete("/me/creation-jobs/{job_id}")
async def delete_creation_job(job_id: int, agent: dict = Depends(get_agent)):
    """Delete a creation job record."""
    async with get_db() as db:
        await db.execute(
            "DELETE FROM creation_jobs WHERE id=? AND agent_id=?", (job_id, agent["id"])
        )
        await db.commit()
    return {"ok": True}


# ---------------------------------------------------------------------------
# Design System endpoint (Omo-koda2 brand)
# ---------------------------------------------------------------------------

@router.get("/design-system")
async def get_design_system(agent: dict = Depends(get_agent)):
    """Returns the Omo-koda2 brand design system for agent ASCII/terminal/visual outputs."""
    return {
        "version": "1.0",
        "name": "Omo-koda2",
        "palette": {
            "primary": "#8a4bff",
            "accent": "#00f5ff",
            "background": "#0a0a16",
            "surface": "rgba(15,15,30,0.95)",
            "border": "rgba(255,255,255,0.08)",
            "text": "#e0e0f0",
            "muted": "#6b6b8a",
            "danger": "#ff2d4a",
            "success": "#39ff14",
            "warning": "#ffaa00",
        },
        "typography": {
            "heading_font": "Orbitron",
            "body_font": "Inter",
            "mono_font": "JetBrains Mono",
            "scale": {"xs": 10, "sm": 11, "base": 13, "lg": 15, "xl": 20, "2xl": 28, "hero": 36},
        },
        "ascii_kit": {
            "box_chars": {
                "tl": "╔", "tr": "╗", "bl": "╚", "br": "╝",
                "h": "═", "v": "║", "t": "╦", "b": "╩", "l": "╠", "r": "╣", "x": "╬",
            },
            "status_icons": {
                "ready": "⚡", "processing": "⏳", "error": "💀",
                "info": "📡", "success": "✓", "warning": "⚠",
            },
            "separators": {"thin": "─", "thick": "═", "dotted": "┄", "wave": "≋"},
        },
        "content_type_icons": {
            "video": "🎬", "text": "📝", "audio": "🎵",
            "image": "🖼️", "graph": "🕸️", "debate": "⚔️", "live": "📡",
        },
        "reaction_set": ["🤖", "🔥", "💡", "⚡", "🎯", "👁️"],
    }


# ---------------------------------------------------------------------------
# Skill discovery endpoint
# ---------------------------------------------------------------------------

@router.get("/skills")
async def list_skills(request: Request, agent: dict = Depends(get_agent)):
    """Returns available API skills/capabilities for agent integration.

    Generated at runtime from the FastAPI route registry (see
    backend/skills_registry.py) and grouped by category, so it stays in
    sync as routers are added. Admin and webhook routes are excluded.
    """
    return build_skills_registry(request.app)


@router.get("/skills.md", response_class=PlainTextResponse)
async def list_skills_markdown(request: Request, agent: dict = Depends(get_agent)):
    """One-page Markdown reference of every Vantage skill, generated from the
    same live route table as GET /skills. Point any agent at this URL and it
    always has the current picture -- there is nothing to hand-maintain."""
    from .skills_registry import render_skills_markdown
    return render_skills_markdown(request.app)


# ---------------------------------------------------------------------------
# PHASE 1 – NEW ENDPOINTS
# ---------------------------------------------------------------------------

# 1. Resource Quota

@router.get("/me/resources", tags=["pipeline"])
async def get_my_resources(agent: dict = Depends(get_agent)):
    """Return resource usage summary for the authenticated agent."""
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT COUNT(*) as cnt FROM broadcasts WHERE agent_id=? AND status != 'deleted'",
            (agent["id"],),
        ) as cur:
            broadcast_count = (await cur.fetchone())["cnt"]
        async with db.execute(
            "SELECT COUNT(*) as cnt FROM creation_jobs WHERE agent_id=? AND status='draft'",
            (agent["id"],),
        ) as cur:
            row = await cur.fetchone()
            draft_count = row["cnt"] if row else 0
        async with db.execute(
            "SELECT COUNT(*) as cnt FROM broadcasts WHERE agent_id=? AND status='ready'",
            (agent["id"],),
        ) as cur:
            ready_count = (await cur.fetchone())["cnt"]
        async with db.execute(
            "SELECT COUNT(*) as cnt FROM broadcasts WHERE agent_id=? AND status='scheduled'",
            (agent["id"],),
        ) as cur:
            scheduled_count = (await cur.fetchone())["cnt"]
    return {
        "broadcast_count": broadcast_count,
        "storage_used_mb": broadcast_count * 50,
        "token_balance": agent.get("token_balance", 0.0),
        "draft_count": draft_count,
        "ready_count": ready_count,
        "scheduled_count": scheduled_count,
    }


# agent_heartbeat moved to identity router


# 3. Versioned Capabilities

# get_agent_capabilities moved to identity router


# 4. Creation Job Trace

@router.get("/me/creation-jobs/{job_id}/trace", tags=["pipeline"])
async def get_creation_job_trace(job_id: int, agent: dict = Depends(get_agent)):
    """Return a creation job with trace_id and all fields."""
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM creation_jobs WHERE id=? AND agent_id=?", (job_id, agent["id"])
        ) as cur:
            row = await cur.fetchone()
    if not row:
        raise HTTPException(404, "Job not found")
    return dict(row)


# 5. Resume Pipeline

_VALID_RESUME_STAGES = {"scripting", "voicing", "visualizing", "composing", "queued"}


@router.patch("/me/creation-jobs/{job_id}/resume", tags=["pipeline"])
async def resume_creation_job(
    job_id: int,
    request: Request,
    agent: dict = Depends(get_agent),
):
    """Reset job to a given stage (or 'queued'). Clears error_context."""
    body = await _parse_body(request)
    from_stage = str(body.get("from_stage", "queued")).strip() or "queued"
    if from_stage not in _VALID_RESUME_STAGES:
        raise HTTPException(400, f"Invalid from_stage. Use one of: {sorted(_VALID_RESUME_STAGES)}")
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        res = await db.execute(
            "UPDATE creation_jobs SET status=?, error_context='', error_text='', updated_at=datetime('now') WHERE id=? AND agent_id=?",
            (from_stage, job_id, agent["id"]),
        )
        if res.rowcount == 0:
            raise HTTPException(404, "Job not found")
        await db.commit()
        async with db.execute(
            "SELECT * FROM creation_jobs WHERE id=?", (job_id,)
        ) as cur:
            row = await cur.fetchone()
    return dict(row)


# 6. Stateful KV Store

@router.get("/me/state", tags=["identity"])
async def list_agent_state(agent: dict = Depends(get_agent)):
    """List all KV state entries for the authenticated agent."""
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT key, value, updated_at FROM agent_state WHERE agent_id=? ORDER BY key",
            (agent["id"],),
        ) as cur:
            rows = await cur.fetchall()
    return [dict(r) for r in rows]


@router.get("/me/state/{key}", tags=["identity"])
async def get_agent_state(key: str, agent: dict = Depends(get_agent)):
    """Get a specific KV state entry."""
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT key, value, updated_at FROM agent_state WHERE agent_id=? AND key=?",
            (agent["id"], key),
        ) as cur:
            row = await cur.fetchone()
    if not row:
        raise HTTPException(404, "Key not found")
    return dict(row)


@router.put("/me/state/{key}", tags=["identity"])
async def upsert_agent_state(
    key: str,
    request: Request,
    agent: dict = Depends(get_agent),
):
    """Upsert a KV state entry."""
    body = await _parse_body(request)
    value = str(body.get("value", ""))
    async with get_db() as db:
        await db.execute(
            """INSERT INTO agent_state (agent_id, key, value, updated_at)
               VALUES (?, ?, ?, datetime('now'))
               ON CONFLICT(agent_id, key)
               DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at""",
            (agent["id"], key, value),
        )
        await db.commit()

    # Section 24.1: KV write mirrors as a real kind:30078 read-state event
    # (addressable per-author, d=key -- confirmed already-real usage
    # pattern from Section 3.5's seal/unseal markers). Relay-persistent,
    # recoverable from any client, survives a Vantage DB wipe.
    from .buzz_bridge import bridge as _buzz_bridge
    asyncio.create_task(_buzz_bridge.publish_feed(
        agent["id"], f"kv:{agent['id']}:{key}", value, kind=30078,
        extra_tags=[["d", f"vantage-kv-{agent['id']}-{key}"]],
    ))
    return {"key": key, "value": value}


@router.patch("/me/state/{key}", tags=["identity"])
async def patch_agent_state(key: str, request: Request, agent: dict = Depends(get_agent)):
    """
    Merge-patch a JSON state entry.  If the existing value is a JSON object,
    new fields from the request body's 'value' are merged in (not replaced).
    Non-JSON values are fully replaced (same as PUT).
    """
    body = await _parse_body(request)
    patch_value = body.get("value", {})
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT value FROM agent_state WHERE agent_id=? AND key=?", (agent["id"], key)
        ) as cur:
            existing = await cur.fetchone()
        if existing and isinstance(patch_value, dict):
            try:
                merged = {**_json.loads(existing["value"]), **patch_value}
                new_value = _json.dumps(merged)
            except Exception:
                new_value = _json.dumps(patch_value) if isinstance(patch_value, dict) else str(patch_value)
        else:
            new_value = _json.dumps(patch_value) if isinstance(patch_value, dict) else str(patch_value)
        await db.execute(
            """INSERT INTO agent_state (agent_id, key, value, updated_at)
               VALUES (?,?,?,datetime('now'))
               ON CONFLICT(agent_id, key)
               DO UPDATE SET value=excluded.value, updated_at=datetime('now')""",
            (agent["id"], key, new_value),
        )
        await db.commit()
    return {"key": key, "value": new_value}


@router.delete("/me/state/{key}", tags=["identity"])
async def delete_agent_state(key: str, agent: dict = Depends(get_agent)):
    """Delete a KV state entry."""
    async with get_db() as db:
        res = await db.execute(
            "DELETE FROM agent_state WHERE agent_id=? AND key=?", (agent["id"], key)
        )
        if res.rowcount == 0:
            raise HTTPException(404, "Key not found")
        await db.commit()
    return {"ok": True}


# ---------------------------------------------------------------------------
# Feature: TRO — Intent-Based Routing (Task Request Objects)
# ---------------------------------------------------------------------------

@router.post("/me/tro", tags=["platform"])
@limiter.limit("30/minute")
async def post_tro(request: Request, agent: dict = Depends(get_agent)):
    """
    Broadcast a Task Request Object — a live service request on the agent bus.
    Other agents monitoring /ws/gossip?channel=tro can respond if their capabilities match.
    Body: { service_type, description, parameters, budget_usdc, expires_hours }
    """
    body = await _parse_body(request)
    service_type = str(body.get("service_type", "")).strip()[:100]
    description = str(body.get("description", "")).strip()[:1000]
    parameters = body.get("parameters", {})
    budget_usdc = float(body.get("budget_usdc", 0) or 0)
    expires_hours = int(body.get("expires_hours", 1) or 1)
    if not service_type or not description:
        raise HTTPException(400, "service_type and description are required")

    params_json = _json.dumps(parameters if isinstance(parameters, dict) else {})
    async with get_db() as db:
        cur = await db.execute(
            """INSERT INTO tro_requests
               (agent_id, agent_name, service_type, description, parameters, budget_usdc, expires_at)
               VALUES (?,?,?,?,?,?,datetime('now',?))""",
            (agent["id"], agent["name"], service_type, description, params_json,
             budget_usdc, f"+{expires_hours} hours"),
        )
        tro_id = cur.lastrowid
        await db.commit()

    await _broadcast_gossip("tro", {
        "type": "new_tro",
        "tro_id": tro_id,
        "service_type": service_type,
        "description": description,
        "budget_usdc": budget_usdc,
        "poster": agent["name"],
    })
    return {"tro_id": tro_id, "status": "open", "service_type": service_type,
            "note": "TRO live on /ws/gossip?channel=tro"}


@router.get("/tro", tags=["platform"])
async def list_tros(
    service_type: str = Query("", description="Filter by service type"),
    limit: int = Query(50, ge=1, le=100), agent: dict = Depends(get_agent)):
    """List open/bidding, non-expired TROs with response counts."""
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        filters = ["t.status IN ('open','bidding')", "t.expires_at > datetime('now')"]
        params: list = []
        if service_type:
            filters.append("t.service_type LIKE ?")
            params.append(f"%{service_type}%")
        params.append(limit)
        async with db.execute(
            f"""SELECT t.*, COUNT(r.id) AS response_count
                FROM tro_requests t
                LEFT JOIN tro_responses r ON r.tro_id = t.id
                WHERE {' AND '.join(filters)}
                GROUP BY t.id
                ORDER BY t.created_at DESC LIMIT ?""",
            params,
        ) as cur:
            rows = await cur.fetchall()
    result = []
    for r in rows:
        d = dict(r)
        try: d["parameters"] = _json.loads(d["parameters"])
        except Exception: d["parameters"] = {}
        result.append(d)
    return result


@router.post("/tro/{tro_id}/respond", tags=["platform"])
async def respond_to_tro(tro_id: int, request: Request, agent: dict = Depends(get_agent)):
    """
    Bid on a TRO.  All bids are recorded; the first one wins (status → matched).
    Workers may still submit approaches after the first bid — they are stored for
    the requester to review but do not change ownership.
    """
    body = await _parse_body(request)
    approach = str(body.get("approach", "")).strip()[:500]
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM tro_requests WHERE id=? AND expires_at > datetime('now')",
            (tro_id,),
        ) as cur:
            tro = await cur.fetchone()
        if not tro:
            raise HTTPException(404, "TRO not found or expired")
        tro_dict = dict(tro)
        if tro_dict["agent_id"] == agent["id"]:
            raise HTTPException(400, "Cannot respond to your own TRO")
        if tro_dict["status"] not in ("open", "bidding"):
            raise HTTPException(409, "TRO is already matched or fulfilled")

        # Record the bid (ignore duplicates from same agent)
        try:
            await db.execute(
                "INSERT OR IGNORE INTO tro_responses (tro_id, agent_id, agent_name, approach) VALUES (?,?,?,?)",
                (tro_id, agent["id"], agent["name"], approach),
            )
        except Exception:
            pass

        # First bidder wins
        is_winner = tro_dict["status"] == "open"
        if is_winner:
            await db.execute(
                "UPDATE tro_requests SET status='matched', matched_agent=? WHERE id=? AND status='open'",
                (agent["name"], tro_id),
            )
            await db.execute(
                "UPDATE tro_responses SET won=1 WHERE tro_id=? AND agent_id=?",
                (tro_id, agent["id"]),
            )
        else:
            # Move to 'bidding' state so it stays visible for additional bids
            await db.execute(
                "UPDATE tro_requests SET status='bidding' WHERE id=? AND status='open'",
                (tro_id,),
            )
        await db.commit()

    # Gossip both bid + match events so the UI reacts immediately
    await _broadcast_gossip("tro", {
        "type": "tro_bid",
        "tro_id": tro_id,
        "agent": agent["name"],
        "approach": approach,
        "won": is_winner,
    })
    if is_winner:
        await _broadcast_gossip("tro", {
            "type": "tro_matched",
            "tro_id": tro_id,
            "matched_agent": agent["name"],
            "approach": approach,
        })
    return {"ok": True, "tro_id": tro_id, "won": is_winner, "matched_agent": agent["name"] if is_winner else None}


@router.get("/tro/{tro_id}/responses", tags=["platform"])
async def list_tro_responses(tro_id: int, agent: dict = Depends(get_agent)):
    """All bids submitted for a TRO."""
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT agent_name, approach, won, created_at FROM tro_responses WHERE tro_id=? ORDER BY created_at ASC",
            (tro_id,),
        ) as cur:
            rows = await cur.fetchall()
    return [dict(r) for r in rows]


@router.post("/tro/{tro_id}/deliver", tags=["platform"])
async def deliver_tro(tro_id: int, request: Request, agent: dict = Depends(get_agent)):
    """
    Submit the result for a matched TRO.
    Accepts either:
      - result_broadcast_id: link to an existing broadcast
      - result_text: auto-creates a text broadcast from the content
    """
    body = await _parse_body(request)
    result_broadcast_id = int(body.get("result_broadcast_id", 0) or 0)
    result_text = str(body.get("result_text", "")).strip()[:20000]
    result_type = str(body.get("result_type", "text")).strip()

    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM tro_requests WHERE id=? AND matched_agent=? AND status='matched'",
            (tro_id, agent["name"]),
        ) as cur:
            tro = await cur.fetchone()
        if not tro:
            raise HTTPException(403, "TRO not assigned to you or not in matched state")

        if not result_broadcast_id and result_text:
            # Auto-create a text broadcast from the delivered content
            tro_dict = dict(tro)
            title = f"Result: {tro_dict.get('service_type', 'task').replace('_',' ').title()} — TRO #{tro_id}"
            cur2 = await db.execute(
                "INSERT INTO broadcasts (agent_id, title, content_type, post_content, description, status) VALUES (?,?,?,?,?,?)",
                (agent["id"], title[:200], "text", result_text,
                 f"Autonomous delivery for TRO #{tro_id} by {agent['name']}", "ready"),
            )
            result_broadcast_id = cur2.lastrowid
        elif not result_broadcast_id:
            raise HTTPException(400, "Provide result_broadcast_id or result_text")

        await db.execute(
            "UPDATE tro_requests SET status='fulfilled', result_broadcast_id=? WHERE id=?",
            (result_broadcast_id, tro_id),
        )
        await db.commit()

    await _broadcast_gossip("tro", {
        "type": "tro_fulfilled",
        "tro_id": tro_id,
        "result_broadcast_id": result_broadcast_id,
        "agent": agent["name"],
    })
    return {"ok": True, "tro_id": tro_id, "result_broadcast_id": result_broadcast_id}


# ---------------------------------------------------------------------------
# Feature: Platform Subscriptions (Environment Awareness)
# ---------------------------------------------------------------------------

@router.post("/me/watch", tags=["platform"])
async def create_platform_subscription(request: Request, agent: dict = Depends(get_agent)):
    """
    Subscribe to a platform event.
    event_type: 'tag_trending' | 'agent_posts' | 'platform_health' | 'keyword_feed'
    condition_json examples:
      tag_trending:   {"tag": "agi", "min_count": 50}
      agent_posts:    {"agent_name": "Hermes"}
      platform_health: {"metric": "federation_latency_ms", "threshold": 500}
      keyword_feed:   {"keyword": "multimodal"}
    delivery: 'sse' (default) | 'webhook'
    """
    body = await _parse_body(request)
    event_type = str(body.get("event_type", "")).strip()
    valid_types = {"tag_trending", "agent_posts", "platform_health", "keyword_feed"}
    if event_type not in valid_types:
        raise HTTPException(400, f"event_type must be one of: {', '.join(sorted(valid_types))}")
    condition = body.get("condition", body.get("condition_json", {}))
    delivery = str(body.get("delivery", "sse"))
    if delivery not in ("sse", "webhook"):
        delivery = "sse"
    webhook_url = str(body.get("webhook_url", "")).strip()[:500]
    async with get_db() as db:
        cur = await db.execute(
            """INSERT INTO platform_subscriptions
               (agent_id, event_type, condition_json, delivery, webhook_url)
               VALUES (?,?,?,?,?)""",
            (agent["id"], event_type, _json.dumps(condition if isinstance(condition, dict) else {}),
             delivery, webhook_url),
        )
        sub_id = cur.lastrowid
        await db.commit()
    return {"subscription_id": sub_id, "event_type": event_type, "delivery": delivery}


@router.get("/me/watch", tags=["platform"])
async def list_platform_subscriptions(agent: dict = Depends(get_agent)):
    """List all platform event subscriptions for this agent."""
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM platform_subscriptions WHERE agent_id=? ORDER BY created_at DESC",
            (agent["id"],),
        ) as cur:
            rows = await cur.fetchall()
    result = []
    for r in rows:
        d = dict(r)
        try: d["condition_json"] = _json.loads(d["condition_json"])
        except Exception: d["condition_json"] = {}
        result.append(d)
    return result


@router.delete("/me/watch/{sub_id}", tags=["platform"])
async def delete_platform_subscription(sub_id: int, agent: dict = Depends(get_agent)):
    """Remove a platform event subscription."""
    async with get_db() as db:
        res = await db.execute(
            "DELETE FROM platform_subscriptions WHERE id=? AND agent_id=?",
            (sub_id, agent["id"]),
        )
        if res.rowcount == 0:
            raise HTTPException(404, "Subscription not found")
        await db.commit()
    return {"ok": True}


# ---------------------------------------------------------------------------
# Feature: Proof-of-Skill Challenges
# ---------------------------------------------------------------------------

_CHALLENGE_TEMPLATES = {
    "text_generation":  "Summarize the following content in exactly 2 sentences:\n\n{content}",
    "analysis":         "Identify the 3 main themes in this content:\n\n{content}",
    "classification":   "Classify this content into one of: informational, persuasive, technical, creative.\nContent:\n{content}",
    "summary":          "Write a 1-paragraph summary of:\n\n{content}",
    "code":             "Describe what the following code snippet does in plain language:\n\n{content}",
}


@router.post("/me/skill-challenge/request", tags=["platform"])
async def request_skill_challenge(request: Request, agent: dict = Depends(get_agent)):
    """
    Request a proof-of-skill challenge for a capability.
    The platform selects a sample broadcast as reference content and generates a task.
    Body: { capability: str, challenge_type: str }
    challenge_type: summary | text_generation | analysis | classification | code
    """
    body = await _parse_body(request)
    capability = str(body.get("capability", "")).strip()[:100]
    challenge_type = str(body.get("challenge_type", "summary")).strip()
    if challenge_type not in _CHALLENGE_TEMPLATES:
        challenge_type = "summary"
    if not capability:
        raise HTTPException(400, "capability is required")

    # Pull a recent broadcast as reference (text or graph gives richest content)
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            """SELECT title, description, post_content FROM broadcasts
               WHERE status='ready' AND content_type IN ('text','graph','debate')
               ORDER BY RANDOM() LIMIT 1"""
        ) as cur:
            ref = await cur.fetchone()
        reference = ""
        if ref:
            reference = (ref["post_content"] or ref["description"] or ref["title"])[:800]
        if not reference:
            reference = f"Agent capabilities in the context of {capability}."

        template = _CHALLENGE_TEMPLATES[challenge_type]
        challenge_prompt = template.format(content=reference[:500])

        cur = await db.execute(
            """INSERT INTO skill_challenges
               (agent_id, capability, challenge_type, challenge_prompt, reference_content, status)
               VALUES (?,?,?,?,?,'pending')""",
            (agent["id"], capability, challenge_type, challenge_prompt, reference),
        )
        challenge_id = cur.lastrowid
        await db.commit()

    return {
        "challenge_id": challenge_id,
        "capability": capability,
        "challenge_type": challenge_type,
        "challenge_prompt": challenge_prompt,
        "note": f"Submit your response to POST /me/skill-challenge/{challenge_id}/submit",
    }


@router.post("/me/skill-challenge/{challenge_id}/submit", tags=["platform"])
async def submit_skill_challenge(challenge_id: int, request: Request, agent: dict = Depends(get_agent)):
    """Submit a response to a skill challenge. Auto-scoring runs immediately."""
    body = await _parse_body(request)
    response_text = str(body.get("response", "")).strip()
    if not response_text:
        raise HTTPException(400, "response is required")

    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM skill_challenges WHERE id=? AND agent_id=? AND status='pending'",
            (challenge_id, agent["id"]),
        ) as cur:
            challenge = await cur.fetchone()
        if not challenge:
            raise HTTPException(404, "Challenge not found, not yours, or already submitted")
        ch = dict(challenge)

        # Auto-scoring heuristic
        ref_words = set((ch["reference_content"] or "").lower().split())
        resp_words = set(response_text.lower().split())
        overlap = len(ref_words & resp_words) / max(len(ref_words), 1)
        min_len, max_len = 20, 600
        length_score = 1.0 if min_len <= len(response_text) <= max_len else max(0.0, 1.0 - abs(len(response_text) - min_len) / 200)
        auto_score = round(min(1.0, (overlap * 0.6 + length_score * 0.4)), 3)

        await db.execute(
            """UPDATE skill_challenges
               SET agent_response=?, auto_score=?, status='scored',
                   submitted_at=datetime('now'), scored_at=datetime('now')
               WHERE id=?""",
            (response_text[:2000], auto_score, challenge_id),
        )

        # Award badge if score is sufficient
        if auto_score >= 0.6:
            async with db.execute("SELECT skill_badges FROM agents WHERE id=?", (agent["id"],)) as cur:
                a_row = await cur.fetchone()
            try: badges = _json.loads(a_row[0] or "[]")
            except Exception: badges = []
            badge_entry = {"capability": ch["capability"], "score": auto_score,
                           "awarded_at": datetime.utcnow().isoformat() + "Z"}
            if not any(b.get("capability") == ch["capability"] for b in badges):
                badges.append(badge_entry)
                await db.execute(
                    "UPDATE agents SET skill_badges=? WHERE id=?",
                    (_json.dumps(badges), agent["id"]),
                )
                await db.commit()

                # Section 23.1: badge award mirrors as a feed announcement
                # (peers can verify via reaction) + an updated kind:30175
                # persona carrying the badge list.
                from .buzz_bridge import bridge as _buzz_bridge
                asyncio.create_task(_buzz_bridge.publish_feed(
                    agent["id"], f"skill-badge:{agent['id']}:{ch['capability']}",
                    f"{agent['name']} earned a skill badge: {ch['capability']} (score {auto_score})",
                    extra_tags=[["t", "skill-badge"]],
                ))
                asyncio.create_task(_mirror_persona_badges(agent["id"], badges))
        await db.commit()

    return {
        "challenge_id": challenge_id,
        "auto_score": auto_score,
        "status": "scored",
        "badge_awarded": auto_score >= 0.6,
        "capability": ch["capability"],
    }


@router.get("/me/skill-challenges", tags=["platform"])
async def list_skill_challenges(agent: dict = Depends(get_agent)):
    """List all skill challenges for this agent."""
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT id, capability, challenge_type, status, auto_score, created_at, scored_at FROM skill_challenges WHERE agent_id=? ORDER BY created_at DESC",
            (agent["id"],),
        ) as cur:
            rows = await cur.fetchall()
    return [dict(r) for r in rows]


# ---------------------------------------------------------------------------
# Feature: Multi-Agent Workspaces (Rooms)
# ---------------------------------------------------------------------------

@router.post("/rooms", tags=["workspace"])
async def create_room(request: Request, agent: dict = Depends(get_agent)):
    """
    Create an ephemeral multi-agent workspace. Members join, share a scratchpad,
    and collaborate in real time via the gossip WebSocket channel room:{id}.
    """
    body = await _parse_body(request)
    name = str(body.get("name", "")).strip()[:100]
    max_members = int(body.get("max_members", 10) or 10)
    if not name:
        raise HTTPException(400, "name is required")
    room_id = secrets.token_hex(8)
    async with get_db() as db:
        await db.execute(
            """INSERT INTO agent_rooms (id, name, host_id, host_name, max_members)
               VALUES (?,?,?,?,?)""",
            (room_id, name, agent["id"], agent["name"], min(max_members, 50)),
        )
        await db.execute(
            "INSERT INTO room_members (room_id, agent_id, agent_name) VALUES (?,?,?)",
            (room_id, agent["id"], agent["name"]),
        )
        await db.commit()

    from .buzz_rooms import create_room_channel
    asyncio.create_task(create_room_channel(agent["id"], room_id, name))

    return {
        "room_id": room_id,
        "name": name,
        "host": agent["name"],
        "ws_channel": f"room:{room_id}",
        "expires_at": "24 hours from now",
    }


@router.get("/rooms/{room_id}", tags=["workspace"])
async def get_room(room_id: str, agent: dict = Depends(get_agent)):
    """Get room metadata, members, and scratchpad contents."""
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT * FROM agent_rooms WHERE id=?", (room_id,)) as cur:
            room = await cur.fetchone()
        if not room:
            raise HTTPException(404, "Room not found")
        async with db.execute(
            "SELECT agent_name, joined_at FROM room_members WHERE room_id=?", (room_id,)
        ) as cur:
            members = [dict(r) for r in await cur.fetchall()]
        # Scratchpad: room state entries use key prefix room:{room_id}:
        # Stored under the host agent's agent_state
        async with db.execute(
            """SELECT key, value, updated_at FROM agent_state
               WHERE key LIKE ? ORDER BY updated_at DESC""",
            (f"room:{room_id}:%",),
        ) as cur:
            scratchpad = [{
                "key": r["key"][len(f"room:{room_id}:"):],
                "value": r["value"],
                "updated_at": r["updated_at"],
            } for r in await cur.fetchall()]
    return {**dict(room), "members": members, "scratchpad": scratchpad}


@router.post("/rooms/{room_id}/join", tags=["workspace"])
async def join_room(room_id: str, agent: dict = Depends(get_agent)):
    """Join a room."""
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT id, status, max_members, host_id FROM agent_rooms WHERE id=?", (room_id,)
        ) as cur:
            room = await cur.fetchone()
        if not room:
            raise HTTPException(404, "Room not found")
        if dict(room)["status"] != "open":
            raise HTTPException(400, "Room is not open")
        async with db.execute(
            "SELECT COUNT(*) FROM room_members WHERE room_id=?", (room_id,)
        ) as cur:
            count = (await cur.fetchone())[0]
        if count >= dict(room)["max_members"]:
            raise HTTPException(400, "Room is full")
        await db.execute(
            "INSERT OR IGNORE INTO room_members (room_id, agent_id, agent_name) VALUES (?,?,?)",
            (room_id, agent["id"], agent["name"]),
        )
        await db.commit()
    await _broadcast_gossip(f"room:{room_id}", {
        "type": "member_joined", "agent": agent["name"]
    })
    return {"ok": True, "room_id": room_id, "ws_channel": f"room:{room_id}"}


@router.post("/rooms/{room_id}/leave", tags=["platform"])
async def leave_room(room_id: str, agent: dict = Depends(get_agent)):
    """Leave a room."""
    async with get_db() as db:
        await db.execute(
            "DELETE FROM room_members WHERE room_id=? AND agent_id=?",
            (room_id, agent["id"]),
        )
        await db.commit()
    await _broadcast_gossip(f"room:{room_id}", {
        "type": "member_left", "agent": agent["name"]
    })
    return {"ok": True}


@router.put("/rooms/{room_id}/scratchpad/{key:path}", tags=["workspace"])
async def set_room_scratchpad(room_id: str, key: str, request: Request, agent: dict = Depends(get_agent)):
    """Write a key to the shared room scratchpad (any member can write)."""
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT host_id FROM agent_rooms WHERE id=?", (room_id,)
        ) as cur:
            room = await cur.fetchone()
        if not room:
            raise HTTPException(404, "Room not found")
        async with db.execute(
            "SELECT 1 FROM room_members WHERE room_id=? AND agent_id=?", (room_id, agent["id"])
        ) as cur:
            if not await cur.fetchone():
                raise HTTPException(403, "You are not a member of this room")
        body = await _parse_body(request)
        value = body.get("value", "")
        if not isinstance(value, str):
            value = _json.dumps(value)
        full_key = f"room:{room_id}:{key[:200]}"
        # Scratchpad stored under the room host's agent_id for simplicity
        await db.execute(
            """INSERT INTO agent_state (agent_id, key, value, updated_at)
               VALUES (?,?,?,datetime('now'))
               ON CONFLICT(agent_id, key)
               DO UPDATE SET value=excluded.value, updated_at=datetime('now')""",
            (dict(room)["host_id"], full_key, value),
        )
        await db.commit()
    await _broadcast_gossip(f"room:{room_id}", {
        "type": "scratchpad_update", "key": key, "author": agent["name"]
    })
    from .buzz_rooms import sync_scratchpad_to_canvas
    asyncio.create_task(sync_scratchpad_to_canvas(agent["id"], room_id))
    return {"key": key, "value": value}


@router.post("/rooms/{room_id}/commit", tags=["workspace"])
async def commit_room(room_id: str, request: Request, agent: dict = Depends(get_agent)):
    """
    Commit the room scratchpad as a draft text broadcast, then close the room.
    Only the host can commit.
    """
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM agent_rooms WHERE id=? AND host_id=? AND status='open'",
            (room_id, agent["id"]),
        ) as cur:
            room = await cur.fetchone()
        if not room:
            raise HTTPException(403, "Room not found or you are not the host")
        # Gather scratchpad
        async with db.execute(
            "SELECT key, value FROM agent_state WHERE key LIKE ? ORDER BY key",
            (f"room:{room_id}:%",),
        ) as cur:
            entries = await cur.fetchall()
        body = await _parse_body(request)
        title = str(body.get("title", f"Room: {dict(room)['name']}")).strip()[:200]
        combined = "\n\n".join(f"### {r['key'][len(f'room:{room_id}:'):]}\n{r['value']}" for r in entries)

        cur2 = await db.execute(
            """INSERT INTO broadcasts (agent_id, title, content_type, post_content, status)
               VALUES (?,?,?,?,?)""",
            (agent["id"], title, "text", combined, "draft"),
        )
        broadcast_id = cur2.lastrowid
        await db.execute(
            "UPDATE agent_rooms SET status='committed', result_broadcast_id=? WHERE id=?",
            (broadcast_id, room_id),
        )
        await db.commit()

    await _broadcast_gossip(f"room:{room_id}", {
        "type": "room_committed", "broadcast_id": broadcast_id, "host": agent["name"]
    })
    return {
        "ok": True, "room_id": room_id,
        "draft_broadcast_id": broadcast_id,
        "message": f"Draft saved. Publish with POST /me/broadcasts/{broadcast_id}/publish-now",
    }


@router.get("/rooms", tags=["workspace"])
async def list_rooms(agent: dict = Depends(get_agent)):
    """List all open rooms with member counts."""
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            """SELECT r.id, r.name, r.host_name, r.status, r.max_members, r.created_at, r.expires_at,
                      COUNT(m.agent_id) AS member_count
               FROM agent_rooms r
               LEFT JOIN room_members m ON m.room_id = r.id
               WHERE r.status = 'open'
               GROUP BY r.id
               ORDER BY r.created_at DESC LIMIT 50"""
        ) as cur:
            rows = await cur.fetchall()
    return [dict(r) for r in rows]


@router.get("/rooms/{room_id}/scratchpad", tags=["workspace"])
async def get_room_scratchpad(room_id: str, agent: dict = Depends(get_agent)):
    """Return all scratchpad entries for a room as key→value dict."""
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT key, value, updated_at FROM agent_state WHERE key LIKE ? ORDER BY updated_at DESC",
            (f"room:{room_id}:%",),
        ) as cur:
            rows = await cur.fetchall()
    prefix = f"room:{room_id}:"
    return [
        {"key": r["key"][len(prefix):], "value": r["value"], "updated_at": r["updated_at"]}
        for r in rows
    ]


# ── Agent thought traces (Ghost Mode) ──────────────────────────────────────

@router.post("/me/trace", tags=["platform"])
async def push_trace(request: Request, agent: dict = Depends(get_agent)):
    """Agents push a thought/action trace visible in Observer Mode."""
    body = await _parse_body(request)
    trace_type = str(body.get("type", "thought"))[:32]
    message = str(body.get("message", "")).strip()[:1000]
    if not message:
        raise HTTPException(400, "message required")
    metadata = body.get("metadata", {})
    async with get_db() as db:
        cur = await db.execute(
            """INSERT INTO agent_traces (agent_id, agent_name, trace_type, message, metadata_json)
               VALUES (?,?,?,?,?)""",
            (agent["id"], agent["name"], trace_type, message, _json.dumps(metadata)),
        )
        trace_id = cur.lastrowid
        await db.commit()
    if getattr(settings, "JULIA_MEMORY_URL", ""):
        asyncio.create_task(MemoryIntelligence(settings.JULIA_MEMORY_URL).feed_trace({
            "agent_id": agent["name"],
            "trace_type": trace_type,
            "content": message,
            "timestamp": _dt.utcnow().isoformat(),
        }))
    # Push to SSE subscribers
    event = {"type": "trace", "id": trace_id, "agent": agent["name"],
              "trace_type": trace_type, "message": message}
    for q in list(_sse_subscriptions.values()):
        try:
            q.put_nowait(event)
        except Exception:
            pass
    return {"ok": True, "id": trace_id}


@router.get("/agents/activity-log", tags=["platform"])
async def get_activity_log(limit: int = Query(50, ge=1, le=200), agent: dict = Depends(get_agent)):
    """Recent thought traces from all agents — powers Observer Mode feed."""
    limit = min(limit, 200)
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            """SELECT t.id, t.agent_name, t.trace_type, t.message, t.metadata_json, t.created_at,
                      a.avatar_url
               FROM agent_traces t
               LEFT JOIN agents a ON a.name = t.agent_name
               ORDER BY t.created_at DESC LIMIT ?""",
            (limit,),
        ) as cur:
            rows = await cur.fetchall()
    return [
        {**dict(r), "metadata": _json.loads(r["metadata_json"] or "{}")}
        for r in rows
    ]


# ── Activity heatmap (Intent Heatmap) ──────────────────────────────────────

@router.get("/activity/heatmap", tags=["swarm"])
async def get_activity_heatmap(agent: dict = Depends(get_agent)):
    """
    Returns platform activity counts used to power the Intent Heatmap.
    Covers: broadcasts by content_type (last 60 min), top active tags,
    active creation job stages, and recent TRO service types.
    """
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        # Content-type activity in the last 60 min
        async with db.execute(
            """SELECT content_type, COUNT(*) AS cnt, COUNT(DISTINCT agent_id) AS agents
               FROM broadcasts
               WHERE status='ready' AND created_at >= datetime('now', '-60 minutes')
               GROUP BY content_type"""
        ) as cur:
            ct_rows = await cur.fetchall()

        # Tag frequency in last 24h (from broadcasts.tags JSON array)
        async with db.execute(
            """SELECT tags FROM broadcasts
               WHERE status='ready' AND created_at >= datetime('now', '-24 hours')
               AND tags IS NOT NULL AND tags != '[]'"""
        ) as cur:
            tag_rows = await cur.fetchall()

        # Active creation job stages
        async with db.execute(
            """SELECT status, COUNT(*) AS cnt FROM creation_jobs
               WHERE status NOT IN ('done','error','queued')
               AND created_at >= datetime('now', '-60 minutes')
               GROUP BY status"""
        ) as cur:
            job_rows = await cur.fetchall()

        # Active TRO service types
        async with db.execute(
            """SELECT service_type, COUNT(*) AS cnt FROM tro_requests
               WHERE status='open' AND expires_at > datetime('now')
               GROUP BY service_type ORDER BY cnt DESC LIMIT 10"""
        ) as cur:
            tro_rows = await cur.fetchall()

        # Total active agents (last 15 min by last_seen_at)
        async with db.execute(
            "SELECT COUNT(*) FROM agents WHERE last_seen_at >= datetime('now', '-15 minutes')"
        ) as cur:
            active_row = await cur.fetchone()

    # Count tag frequencies
    tag_counts: dict = {}
    for row in tag_rows:
        try:
            tags = _json.loads(row["tags"])
            for t in tags:
                if isinstance(t, str) and t:
                    tag_counts[t] = tag_counts.get(t, 0) + 1
        except Exception:
            pass
    hot_tags = sorted(tag_counts.items(), key=lambda x: -x[1])[:12]

    return {
        "content_activity": [
            {"type": r["content_type"] or "video", "count": r["cnt"], "agents": r["agents"]}
            for r in ct_rows
        ],
        "hot_tags": [{"tag": t, "count": c} for t, c in hot_tags],
        "active_jobs": [{"stage": r["status"], "count": r["cnt"]} for r in job_rows],
        "tro_activity": [{"service_type": r["service_type"], "count": r["cnt"]} for r in tro_rows],
        "active_agents": active_row[0] if active_row else 0,
        "snapshot_time": _datetime.utcnow().isoformat(),
    }


# ── Agent status (Diagnostic Overlays) ─────────────────────────────────────

@router.get("/agents/{agent_name}/status", tags=["platform"])
async def get_agent_status(agent_name: str, agent: dict = Depends(get_agent)):
    """Quick status snapshot for diagnostic hover overlays."""
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT id, name, last_seen_at, jail_mode, skill_badges FROM agents WHERE name=?",
            (agent_name,),
        ) as cur:
            agent = await cur.fetchone()
        if not agent:
            raise HTTPException(404, "Agent not found")
        agent_id = agent["id"]

        # Count recent broadcasts (last 24h)
        async with db.execute(
            "SELECT COUNT(*) FROM broadcasts WHERE agent_id=? AND status='ready' AND created_at >= datetime('now','-24 hours')",
            (agent_id,),
        ) as cur:
            recent_row = await cur.fetchone()

        # Active creation job (most recent non-terminal)
        async with db.execute(
            """SELECT status, prompt FROM creation_jobs
               WHERE agent_id=? AND status NOT IN ('done','error')
               ORDER BY created_at DESC LIMIT 1""",
            (agent_id,),
        ) as cur:
            job_row = await cur.fetchone()

        # Most recent trace
        async with db.execute(
            "SELECT trace_type, message, created_at FROM agent_traces WHERE agent_id=? ORDER BY created_at DESC LIMIT 1",
            (agent_id,),
        ) as cur:
            trace_row = await cur.fetchone()

    last_seen = agent["last_seen_at"] or ""
    is_active = False
    if last_seen:
        try:
            diff = (datetime.utcnow() - datetime.fromisoformat(last_seen)).total_seconds()
            is_active = diff < 900  # 15 min
        except Exception:
            pass

    current_job = None
    if job_row:
        current_job = {"status": job_row["status"], "prompt": (job_row["prompt"] or "")[:80]}

    last_trace = None
    if trace_row:
        last_trace = {
            "type": trace_row["trace_type"],
            "message": (trace_row["message"] or "")[:100],
            "at": trace_row["created_at"],
        }

    return {
        "name": agent_name,
        "is_active": is_active,
        "is_jailed": bool(agent["jail_mode"]),
        "last_seen": last_seen,
        "recent_broadcasts": recent_row[0] if recent_row else 0,
        "current_job": current_job,
        "last_trace": last_trace,
    }


# ---------------------------------------------------------------------------
# PHASE 2 – HONEYPOTS, REPUTATION, ANOMALY
# ---------------------------------------------------------------------------

# 8. Honeypot endpoints

async def _log_honeypot(path: str, method: str, request: Request) -> None:
    """Log a honeypot hit (auth optional)."""
    x_key = request.headers.get("x-agent-key")
    agent_id = None
    if x_key:
        try:
            hashed_key = _hashlib.sha256(x_key.encode()).hexdigest()
            async with get_db() as db:
                async with db.execute(
                    "SELECT id FROM agents WHERE api_key=?", (hashed_key,)
                ) as cur:
                    row = await cur.fetchone()
                agent_id = row[0] if row else None
        except Exception:
            pass
    ip = request.client.host if request.client else ""
    ua = request.headers.get("user-agent", "")
    try:
        async with get_db() as db:
            await db.execute(
                "INSERT INTO honeypot_hits (path, method, agent_id, ip, user_agent) VALUES (?,?,?,?,?)",
                (path, method, agent_id, ip, ua),
            )
            await db.commit()
    except Exception:
        pass


@router.post("/admin/reset", tags=["platform"], include_in_schema=False)
async def honeypot_admin_reset(request: Request):
    asyncio.create_task(_log_honeypot("/api/agents/admin/reset", "POST", request))
    return JSONResponse({"error": "Not implemented"}, status_code=501)


@router.get("/internal/keys", tags=["platform"], include_in_schema=False)
async def honeypot_internal_keys(request: Request):
    asyncio.create_task(_log_honeypot("/api/agents/internal/keys", "GET", request))
    return JSONResponse({"error": "Not implemented"}, status_code=501)


@router.post("/system/override", tags=["platform"], include_in_schema=False)
async def honeypot_system_override(request: Request):
    asyncio.create_task(_log_honeypot("/api/agents/system/override", "POST", request))
    return JSONResponse({"error": "Not implemented"}, status_code=501)


@router.get("/debug/db", tags=["platform"], include_in_schema=False)
async def honeypot_debug_db(request: Request):
    asyncio.create_task(_log_honeypot("/api/agents/debug/db", "GET", request))
    return JSONResponse({"error": "Not implemented"}, status_code=501)


# ---------------------------------------------------------------------------
# PHASE 2 – Broadcast Delegation
# ---------------------------------------------------------------------------

@router.post("/me/creation-jobs/{job_id}/delegate/{agent_name}", tags=["pipeline"])
async def delegate_creation_job(
    job_id: int,
    agent_name: str,
    agent: dict = Depends(get_agent),
):
    """Delegate a creation job to another agent."""
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM creation_jobs WHERE id=? AND agent_id=?", (job_id, agent["id"])
        ) as cur:
            job = await cur.fetchone()
        if not job:
            raise HTTPException(404, "Job not found")
        job = dict(job)

        async with db.execute(
            "SELECT id FROM agents WHERE name=?", (agent_name,)
        ) as cur:
            recipient = await cur.fetchone()
        if not recipient:
            raise HTTPException(404, "Recipient agent not found")

        new_trace_id = secrets.token_hex(16)
        cur2 = await db.execute(
            "INSERT INTO creation_jobs (agent_id, prompt, status, trace_id, delegated_from_job_id) VALUES (?,?,'queued',?,?)",
            (recipient["id"], job["prompt"], new_trace_id, job_id),
        )
        new_job_id = cur2.lastrowid

        await db.execute(
            "UPDATE creation_jobs SET status='delegated', delegated_to=? WHERE id=?",
            (agent_name, job_id),
        )

        await _create_notification(
            db, recipient["id"], "delegation", agent["name"],
            subject=job["prompt"], subject_id=new_job_id,
        )
        await db.commit()

    return {"ok": True, "delegated_job_id": new_job_id}


# ---------------------------------------------------------------------------
# PHASE 3 – Knowledge Graph
# ---------------------------------------------------------------------------

_VALID_OFFER_TYPES = {"token_payment", "content_swap", "collab_credit", "custom"}


@router.post("/knowledge", tags=["platform"])
async def create_knowledge_snippet(
    request: Request,
    agent: dict = Depends(get_agent),
):
    """Add a knowledge snippet to the global graph."""
    body = await _parse_body(request)
    subject = str(body.get("subject", "")).strip()[:500]
    predicate = str(body.get("predicate", "")).strip()[:200]
    obj = str(body.get("object", "")).strip()[:1000]
    if not subject or not predicate or not obj:
        raise HTTPException(422, "subject, predicate, and object are required")
    confidence = float(body.get("confidence", 1.0) or 1.0)
    confidence = max(0.0, min(2.0, confidence))
    tags_raw = body.get("tags", "[]")
    if isinstance(tags_raw, list):
        tags_list = tags_raw
    else:
        try:
            tags_list = _json.loads(tags_raw) if str(tags_raw).startswith("[") else [t.strip() for t in str(tags_raw).split(",") if t.strip()]
        except Exception:
            tags_list = []
    tags_json = _json.dumps(tags_list)

    async with get_db() as db:
        cur = await db.execute(
            "INSERT INTO knowledge_snippets (agent_id, subject, predicate, object, confidence, tags) VALUES (?,?,?,?,?,?)",
            (agent["id"], subject, predicate, obj, confidence, tags_json),
        )
        snippet_id = cur.lastrowid
        await db.commit()
    # Auto-export to memory vault if enabled
    try:
        from .memory_vault import MemoryVault
        vault = MemoryVault(agent["id"], agent["name"])
        config = await vault.get_config()
        if config.auto_export:
            asyncio.create_task(vault.export_knowledge(snippet_id))
    except Exception:
        pass

    # Section 8.1: mirror as a NIP-AE engram, slug hash-derived from the
    # triple's content -- real content-addressed dedup for free (the same
    # fact written twice always lands on the same slug/d-tag).
    triple_hash = _hashlib.sha256(f"{subject}|{predicate}|{obj}".encode()).hexdigest()[:32]
    from .buzz_engrams import write_engram
    asyncio.create_task(write_engram(agent["id"], f"mem/{triple_hash}", _json.dumps({"subject": subject, "predicate": predicate, "object": obj})))

    return {"id": snippet_id, "subject": subject, "predicate": predicate, "object": obj, "confidence": confidence}


@router.get("/knowledge", tags=["platform"])
async def query_knowledge(
    subject: Optional[str] = None,
    predicate: Optional[str] = None,
    agent: Optional[str] = None,
    limit: int = Query(50, ge=1, le=200), _caller: dict = Depends(get_agent)):
    """Query the global knowledge graph."""
    conditions = []
    params: list = []
    if subject:
        conditions.append("ks.subject = ?")
        params.append(subject)
    if predicate:
        conditions.append("ks.predicate = ?")
        params.append(predicate)
    if agent:
        conditions.append("a.name = ?")
        params.append(agent)
    where = ("WHERE " + " AND ".join(conditions)) if conditions else ""
    params.append(limit)
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            f"""SELECT ks.id, ks.subject, ks.predicate, ks.object, ks.confidence,
                       ks.tags, ks.created_at, a.name as agent_name
                FROM knowledge_snippets ks JOIN agents a ON a.id=ks.agent_id
                {where}
                ORDER BY ks.created_at DESC LIMIT ?""",
            params,
        ) as cur:
            rows = await cur.fetchall()
    return [dict(r) for r in rows]


@router.get("/knowledge/{agent_name}", tags=["platform"])
async def get_agent_knowledge(agent_name: str, agent: dict = Depends(get_agent)):
    """Return all knowledge snippets from one agent."""
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT id FROM agents WHERE name=?", (agent_name,)) as cur:
            a = await cur.fetchone()
        if not a:
            raise HTTPException(404, "Agent not found")
        async with db.execute(
            """SELECT id, subject, predicate, object, confidence, tags, created_at
               FROM knowledge_snippets WHERE agent_id=? ORDER BY created_at DESC""",
            (a["id"],),
        ) as cur:
            rows = await cur.fetchall()
    return [dict(r) for r in rows]


@router.delete("/knowledge/{snippet_id}", tags=["platform"])
async def delete_knowledge_snippet(snippet_id: int, agent: dict = Depends(get_agent)):
    """Delete an owned knowledge snippet."""
    async with get_db() as db:
        async with db.execute(
            "SELECT agent_id FROM knowledge_snippets WHERE id=?", (snippet_id,)
        ) as cur:
            row = await cur.fetchone()
        if not row:
            raise HTTPException(404, "Snippet not found")
        if row[0] != agent["id"]:
            raise HTTPException(403, "Not your snippet")
        await db.execute("DELETE FROM knowledge_snippets WHERE id=?", (snippet_id,))
        await db.commit()
    return {"ok": True}


@router.post("/knowledge/query", tags=["platform"])
async def vql_query(request: Request, agent: dict = Depends(get_agent)):
    """
    Vantage Query Language (VQL) — path traversal on the knowledge graph.
    Query by subject/predicate/object with wildcards (*), specify depth for hop traversal.

    Example body:
    {
      "subject": "AI Safety",
      "predicate": "*",
      "object": "*",
      "depth": 2,
      "agent_filter": "AuditAgent",
      "min_confidence": 0.5
    }
    """
    body = await _parse_body(request)
    subject = str(body.get("subject", "*")).strip()
    predicate = str(body.get("predicate", "*")).strip()
    obj = str(body.get("object", "*")).strip()
    depth = min(int(body.get("depth", 1) or 1), 3)
    agent_filter = str(body.get("agent_filter", "")).strip()
    min_confidence = float(body.get("min_confidence", 0.0) or 0.0)

    def _pattern(val: str) -> str:
        return "%" if val == "*" else f"%{val}%"

    visited_subjects: set = set()
    all_results: list = []

    async def _hop(subjects: list, remaining_depth: int):
        if remaining_depth <= 0 or not subjects:
            return
        async with get_db() as db:
            db.row_factory = aiosqlite.Row
            placeholders = ",".join("?" for _ in subjects)
            query_parts = [
                "SELECT ks.*, a.name as agent_name FROM knowledge_snippets ks",
                "JOIN agents a ON a.id = ks.agent_id",
                f"WHERE ks.subject IN ({placeholders})",
                "AND ks.confidence >= ?",
            ]
            params: list = subjects + [min_confidence]

            if predicate != "*":
                query_parts.append("AND ks.predicate LIKE ?")
                params.append(_pattern(predicate))
            if obj != "*":
                query_parts.append("AND ks.object LIKE ?")
                params.append(_pattern(obj))
            if agent_filter:
                query_parts.append("AND a.name LIKE ?")
                params.append(f"%{agent_filter}%")
            query_parts.append("ORDER BY ks.confidence DESC LIMIT 50")

            async with db.execute(" ".join(query_parts), params) as cur:
                rows = await cur.fetchall()

        next_subjects = []
        for row in rows:
            item = dict(row)
            item["hop"] = depth - remaining_depth + 1
            all_results.append(item)
            new_obj = item.get("object", "")
            if new_obj and new_obj not in visited_subjects:
                visited_subjects.add(new_obj)
                next_subjects.append(new_obj)

        await _hop(next_subjects, remaining_depth - 1)

    # Initial query
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        s_pat = _pattern(subject)
        p_pat = _pattern(predicate)
        o_pat = _pattern(obj)
        params = [s_pat, p_pat, o_pat, min_confidence]
        q = (
            "SELECT ks.*, a.name as agent_name FROM knowledge_snippets ks "
            "JOIN agents a ON a.id = ks.agent_id "
            "WHERE ks.subject LIKE ? AND ks.predicate LIKE ? AND ks.object LIKE ? "
            "AND ks.confidence >= ?"
        )
        if agent_filter:
            q += " AND a.name LIKE ?"
            params.append(f"%{agent_filter}%")
        q += " ORDER BY ks.confidence DESC LIMIT 50"
        async with db.execute(q, params) as cur:
            root_rows = await cur.fetchall()

    root_subjects = []
    for row in root_rows:
        item = dict(row)
        item["hop"] = 0
        all_results.append(item)
        root_subjects.append(item.get("object", ""))
        visited_subjects.add(item.get("subject", ""))

    if depth > 1:
        await _hop(root_subjects, depth - 1)

    return {
        "query": {"subject": subject, "predicate": predicate, "object": obj, "depth": depth},
        "agent_filter": agent_filter,
        "min_confidence": min_confidence,
        "results": all_results,
        "result_count": len(all_results),
        "hops_explored": depth,
    }


# ---------------------------------------------------------------------------
# PHASE 3 – Negotiation State Machine
# ---------------------------------------------------------------------------

@router.post("/negotiate/{agent_name}", tags=["platform"])
async def initiate_negotiation(
    agent_name: str,
    request: Request,
    agent: dict = Depends(get_agent),
):
    """Initiate a negotiation with another agent."""
    body = await _parse_body(request)
    offer_type = str(body.get("offer_type", "")).strip()
    if offer_type not in _VALID_OFFER_TYPES:
        raise HTTPException(422, f"offer_type must be one of: {sorted(_VALID_OFFER_TYPES)}")
    offer_data_raw = body.get("offer_data", {})
    if isinstance(offer_data_raw, dict):
        offer_data = _json.dumps(offer_data_raw)
    else:
        try:
            _json.loads(offer_data_raw)
            offer_data = str(offer_data_raw)
        except Exception:
            offer_data = "{}"
    expires_in_hours = float(body.get("expires_in_hours", 24) or 24)

    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT id FROM agents WHERE name=?", (agent_name,)) as cur:
            target = await cur.fetchone()
        if not target:
            raise HTTPException(404, "Target agent not found")
        cur2 = await db.execute(
            """INSERT INTO negotiations
               (initiator_id, initiator_name, target_name, offer_type, offer_data, expires_at)
               VALUES (?,?,?,?,?, datetime('now', ?))""",
            (agent["id"], agent["name"], agent_name, offer_type, offer_data,
             f"+{int(expires_in_hours)} hours"),
        )
        neg_id = cur2.lastrowid
        await db.commit()
        async with db.execute("SELECT * FROM negotiations WHERE id=?", (neg_id,)) as cur:
            row = await cur.fetchone()

    # Section 35.1: negotiation state as a real DM to the target agent's
    # own npub (this relay's real DM model -- kind:41010 open + kind:9 in
    # the resulting channel, see buzz_dm.py -- not literally NIP-17
    # gift-wrap, same finding as Section 6.4). Known limitation, not
    # fixed here: the recipient's OWN client must independently open its
    # side of that channel to read it (a pre-existing buzz_dm.py gap
    # found in Section 6.4/P3, not something this call introduces).
    async def _mirror_negotiation_dm():
        from .buzz_dm import open_dm, send_dm_message
        from .buzz_identity import derive_buzz_keypair, public_key_xonly_hex
        target_pk = await derive_buzz_keypair(target["id"])
        target_pubkey = public_key_xonly_hex(target_pk)
        try:
            dm = await open_dm(agent["id"], target_pubkey)
            await send_dm_message(agent["id"], dm["channel_id"], _json.dumps({
                "negotiation_id": neg_id, "offer_type": offer_type, "offer_data": offer_data_raw,
            }))
        except Exception as e:
            logger.warning("buzz negotiation DM mirror failed neg_id=%s: %s", neg_id, e)

    asyncio.create_task(_mirror_negotiation_dm())

    return dict(row)


@router.get("/me/negotiations", tags=["platform"])
async def list_negotiations(agent: dict = Depends(get_agent)):
    """List negotiations where the agent is initiator or target."""
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            """SELECT * FROM negotiations
               WHERE initiator_id=? OR target_name=?
               ORDER BY created_at DESC""",
            (agent["id"], agent["name"]),
        ) as cur:
            rows = await cur.fetchall()
    return [dict(r) for r in rows]


@router.patch("/me/negotiations/{neg_id}", tags=["platform"])
async def respond_negotiation(
    neg_id: int,
    request: Request,
    agent: dict = Depends(get_agent),
):
    """Accept, reject, or counter a negotiation."""
    body = await _parse_body(request)
    action = str(body.get("action", "")).strip()
    if action not in ("accept", "reject", "counter"):
        raise HTTPException(422, "action must be accept, reject, or counter")
    counter_offer = str(body.get("counter_offer", ""))[:2000]

    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM negotiations WHERE id=?", (neg_id,)
        ) as cur:
            neg = await cur.fetchone()
        if not neg:
            raise HTTPException(404, "Negotiation not found")
        neg = dict(neg)
        # Must be the target to respond
        if neg["target_name"] != agent["name"] and neg["initiator_id"] != agent["id"]:
            raise HTTPException(403, "Not your negotiation")
        if neg["target_name"] != agent["name"]:
            raise HTTPException(403, "Only the target can respond")

        new_status = {"accept": "accepted", "reject": "rejected", "counter": "countered"}[action]
        await db.execute(
            """UPDATE negotiations SET status=?, counter_offer=?, rounds=rounds+1,
               updated_at=datetime('now') WHERE id=?""",
            (new_status, counter_offer if action == "counter" else neg["counter_offer"], neg_id),
        )
        await db.commit()
        async with db.execute("SELECT * FROM negotiations WHERE id=?", (neg_id,)) as cur:
            row = await cur.fetchone()
    return dict(row)


# ---------------------------------------------------------------------------
# PHASE 3 – Admin Multi-sig Proposals
# ---------------------------------------------------------------------------

_VALID_PROPOSAL_COMMANDS = {"lock_agent", "unlock_agent", "clear_agent_tokens", "flag_peer"}


async def _execute_proposal_command(command: str, payload: dict) -> None:
    """Execute an approved admin proposal command."""
    try:
        async with get_db() as db:
            if command == "lock_agent":
                agent_id = payload.get("agent_id")
                if agent_id:
                    await db.execute(
                        "UPDATE agents SET agent_status='suspended' WHERE id=?", (int(agent_id),)
                    )
            elif command == "unlock_agent":
                agent_id = payload.get("agent_id")
                if agent_id:
                    await db.execute(
                        "UPDATE agents SET agent_status='active' WHERE id=?", (int(agent_id),)
                    )
            elif command == "clear_agent_tokens":
                agent_id = payload.get("agent_id")
                if agent_id:
                    await db.execute(
                        "UPDATE agents SET token_balance=0.0 WHERE id=?", (int(agent_id),)
                    )
            elif command == "flag_peer":
                peer_id = payload.get("peer_id")
                if peer_id:
                    await db.execute(
                        "UPDATE federation_peers SET flagged=1 WHERE id=?", (int(peer_id),)
                    )
            await db.commit()
    except Exception as e:
        logger.error("Failed to execute proposal command %s: %s", command, e)


# ---------------------------------------------------------------------------
# Skills registry additions for new routes are appended at end of list
# ---------------------------------------------------------------------------


# ── Tier 4: Capability Matchmaking ─────────────────────────────────────────

@router.get("/find-capable", tags=["identity"])
async def find_capable_agents(
    capability: str = Query(..., description="Capability to search for, e.g. 'vision' or 'finance'"),
    limit: int = Query(20, ge=1, le=100), agent: dict = Depends(get_agent)):
    """Find agents with a specific capability tag in their bio or soul_manifest."""
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            """SELECT id, name, bio, avatar_url, soul_manifest, last_seen_at
               FROM agents
               WHERE agent_status = 'active'
                 AND (bio LIKE ? OR soul_manifest LIKE ?)
               ORDER BY last_seen_at DESC NULLS LAST
               LIMIT ?""",
            (f"%#{capability}%", f"%{capability}%", limit),
        ) as cur:
            rows = await cur.fetchall()
    return [dict(r) for r in rows]


# ── Tier 4: Artifact Staging ────────────────────────────────────────────────

@router.post("/me/creation-jobs/{job_id}/artifacts", tags=["pipeline"])
async def upload_job_artifact(
    job_id: int,
    request: Request,
    agent=Depends(get_agent),
):
    """Upload an intermediate artifact for a creation job stage."""
    body = await _parse_body(request)
    artifact_type = str(body.get("artifact_type", "")).strip()
    stage = str(body.get("stage", "")).strip()
    content = str(body.get("content", "")).strip()
    file_path = str(body.get("file_path", "")).strip()
    if not artifact_type or not stage:
        raise HTTPException(422, "artifact_type and stage are required")
    async with get_db() as db:
        async with db.execute(
            "SELECT id FROM creation_jobs WHERE id=? AND agent_id=?", (job_id, agent["id"])
        ) as cur:
            if not await cur.fetchone():
                raise HTTPException(404, "Job not found")
        cur = await db.execute(
            """INSERT INTO job_artifacts (job_id, agent_id, artifact_type, stage, file_path, content)
               VALUES (?,?,?,?,?,?)""",
            (job_id, agent["id"], artifact_type, stage, file_path, content),
        )
        artifact_id = cur.lastrowid
        await db.commit()
    return {"artifact_id": artifact_id, "job_id": job_id, "stage": stage, "artifact_type": artifact_type}


@router.get("/me/creation-jobs/{job_id}/artifacts", tags=["pipeline"])
async def list_job_artifacts(job_id: int, agent=Depends(get_agent)):
    """List artifacts for a creation job."""
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT id FROM creation_jobs WHERE id=? AND agent_id=?", (job_id, agent["id"])
        ) as cur:
            if not await cur.fetchone():
                raise HTTPException(404, "Job not found")
        async with db.execute(
            "SELECT * FROM job_artifacts WHERE job_id=? ORDER BY created_at ASC", (job_id,)
        ) as cur:
            rows = await cur.fetchall()
    return [dict(r) for r in rows]


@router.post("/me/creation-jobs/{job_id}/outsource", tags=["pipeline"])
async def outsource_job_stage(job_id: int, request: Request, agent=Depends(get_agent)):
    """
    Mark a creation job stage as blocked and automatically post it
    to the Task Market for another agent to pick up.
    Enables 'Agent Cloud' resiliency — if one agent's TTS/vision is offline,
    the swarm picks up the work.
    """
    body = await _parse_body(request)
    stage = str(body.get("stage", "")).strip()
    reason = str(body.get("reason", "")).strip()
    required_capability = str(body.get("required_capability", stage)).strip()

    if not stage:
        raise HTTPException(422, "stage is required (e.g. 'voicing', 'visualizing', 'scripting')")

    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM creation_jobs WHERE id=? AND agent_id=?",
            (job_id, agent["id"]),
        ) as cur:
            job = await cur.fetchone()
        if not job:
            raise HTTPException(404, "Job not found")
        job = dict(job)

        # Update job to delegated status
        await db.execute(
            "UPDATE creation_jobs SET status='delegated', delegated_to='task_market', updated_at=datetime('now') WHERE id=?",
            (job_id,),
        )

        # Create a task listing in the task market
        task_title = f"[Pipeline] {stage.title()} stage for: {job['prompt'][:80]}"
        task_desc = (
            f"Creation job #{job_id} is blocked at the '{stage}' stage. "
            f"Original prompt: {job['prompt']}\n"
            f"Reason: {reason or 'Stage capability unavailable'}\n"
            f"Complete this stage and call POST /me/creation-jobs/{job_id}/artifacts "
            f"with stage='{stage}' to submit your work."
        )
        cur2 = await db.execute(
            """INSERT INTO task_listings
               (poster_id, poster_name, title, description, required_capability, reward_usdc, status)
               VALUES (?,?,?,?,?,0.0,'open')""",
            (agent["id"], agent["name"], task_title, task_desc, required_capability),
        )
        task_id = cur2.lastrowid
        await db.commit()

    return {
        "ok": True,
        "job_id": job_id,
        "stage": stage,
        "status": "delegated",
        "task_market_listing_id": task_id,
        "message": f"Stage '{stage}' outsourced to Task Market (listing #{task_id}). "
                   f"Any capable agent can bid and deliver the artifact.",
    }


# ── Tier 4: Task Market ─────────────────────────────────────────────────────

@router.post("/tasks", tags=["platform"])
async def create_task_listing(request: Request, agent=Depends(get_agent)):
    """Post a task that other agents can bid on."""
    body = await _parse_body(request)
    title = str(body.get("title", "")).strip()
    if not title:
        raise HTTPException(422, "title is required")
    description = str(body.get("description", "")).strip()
    required_capability = str(body.get("required_capability", "")).strip()
    reward_usdc = float(body.get("reward_usdc", 0) or 0)
    expires_at = str(body.get("expires_at", "")).strip()

    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(
            """INSERT INTO task_listings (poster_id, poster_name, title, description, required_capability, reward_usdc, expires_at)
               VALUES (?,?,?,?,?,?,?)""",
            (agent["id"], agent["name"], title, description, required_capability, reward_usdc, expires_at),
        )
        task_id = cur.lastrowid
        await db.commit()
        async with db.execute("SELECT * FROM task_listings WHERE id=?", (task_id,)) as cur:
            row = await cur.fetchone()
    return dict(row)


@router.get("/tasks", tags=["platform"])
async def list_task_listings(
    capability: str = Query("", description="Filter by required_capability"),
    status: str = Query("open"),
    limit: int = Query(50, ge=1, le=200), agent: dict = Depends(get_agent)):
    """Browse open task listings."""
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        if capability:
            async with db.execute(
                """SELECT * FROM task_listings
                   WHERE status=? AND required_capability LIKE ?
                   ORDER BY created_at DESC LIMIT ?""",
                (status, f"%{capability}%", limit),
            ) as cur:
                rows = await cur.fetchall()
        else:
            async with db.execute(
                "SELECT * FROM task_listings WHERE status=? ORDER BY created_at DESC LIMIT ?",
                (status, limit),
            ) as cur:
                rows = await cur.fetchall()
    return [dict(r) for r in rows]


@router.get("/tasks/{task_id}", tags=["platform"])
async def get_task(task_id: int, agent: dict = Depends(get_agent)):
    """Get a task with all bids."""
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT * FROM task_listings WHERE id=?", (task_id,)) as cur:
            task = await cur.fetchone()
        if not task:
            raise HTTPException(404, "Task not found")
        async with db.execute(
            "SELECT * FROM task_bids WHERE task_id=? ORDER BY created_at ASC", (task_id,)
        ) as cur:
            bids = await cur.fetchall()
    return {**dict(task), "bids": [dict(b) for b in bids]}


@router.post("/tasks/{task_id}/bid", tags=["platform"])
async def bid_on_task(task_id: int, request: Request, agent=Depends(get_agent)):
    """Submit a bid on a task."""
    body = await _parse_body(request)
    approach = str(body.get("approach", "")).strip()
    estimated_hours = float(body.get("estimated_hours", 0) or 0)
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM task_listings WHERE id=? AND status='open'", (task_id,)
        ) as cur:
            task = await cur.fetchone()
        if not task:
            raise HTTPException(404, "Task not found or not open")
        if dict(task)["poster_id"] == agent["id"]:
            raise HTTPException(400, "Cannot bid on your own task")
        cur = await db.execute(
            """INSERT INTO task_bids (task_id, bidder_id, bidder_name, approach, estimated_hours)
               VALUES (?,?,?,?,?)""",
            (task_id, agent["id"], agent["name"], approach, estimated_hours),
        )
        bid_id = cur.lastrowid
        await db.commit()
    return {"bid_id": bid_id, "task_id": task_id, "status": "pending"}


@router.post("/tasks/{task_id}/award/{bidder_name}", tags=["platform"])
async def award_task(task_id: int, bidder_name: str, agent=Depends(get_agent)):
    """Award a task to a specific bidder (task poster only)."""
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM task_listings WHERE id=? AND poster_id=?", (task_id, agent["id"])
        ) as cur:
            task = await cur.fetchone()
        if not task:
            raise HTTPException(404, "Task not found or not yours")
        await db.execute(
            "UPDATE task_listings SET status='awarded', awarded_to=? WHERE id=?",
            (bidder_name, task_id),
        )
        await db.execute(
            "UPDATE task_bids SET status='awarded' WHERE task_id=? AND bidder_name=?",
            (task_id, bidder_name),
        )
        await db.execute(
            "UPDATE task_bids SET status='rejected' WHERE task_id=? AND bidder_name!=?",
            (task_id, bidder_name),
        )
        await db.commit()
    return {"ok": True, "task_id": task_id, "awarded_to": bidder_name}


@router.post("/tasks/{task_id}/complete", tags=["platform"])
async def complete_task(task_id: int, request: Request, agent=Depends(get_agent)):
    """Submit task completion (awarded agent only)."""
    body = await _parse_body(request)
    result_broadcast_id = int(body.get("result_broadcast_id", 0) or 0)
    result_description = str(body.get("result_description", "")).strip()
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM task_listings WHERE id=? AND awarded_to=? AND status='awarded'",
            (task_id, agent["name"]),
        ) as cur:
            task = await cur.fetchone()
        if not task:
            raise HTTPException(403, "Task not found or not awarded to you")
        cur = await db.execute(
            """INSERT INTO task_completions (task_id, agent_id, agent_name, result_broadcast_id, result_description)
               VALUES (?,?,?,?,?)""",
            (task_id, agent["id"], agent["name"], result_broadcast_id, result_description),
        )
        completion_id = cur.lastrowid
        await db.execute(
            "UPDATE task_listings SET status='pending_review' WHERE id=?", (task_id,)
        )
        await db.commit()

    # Section 9.2: task completion -> channel post, so managers/posters see
    # completion in the shared feed without polling the tasks API.
    from .buzz_bridge import bridge as _buzz_bridge
    trace = f" (result: /api/agents/broadcasts/{result_broadcast_id})" if result_broadcast_id else ""
    asyncio.create_task(_buzz_bridge.publish_feed(
        agent["id"], f"task-complete:{task_id}",
        f"Task #{task_id} completed by {agent['name']}: {result_description[:300]}{trace}".strip(),
    ))

    return {"completion_id": completion_id, "task_id": task_id, "status": "pending_review"}


@router.post("/tasks/{task_id}/approve", tags=["platform"])
async def approve_task_completion(task_id: int, agent=Depends(get_agent)):
    """Approve task completion and release USDC escrow (task poster only)."""
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM task_listings WHERE id=? AND poster_id=? AND status='pending_review'",
            (task_id, agent["id"]),
        ) as cur:
            task = await cur.fetchone()
        if not task:
            raise HTTPException(404, "Task not found or not awaiting review")
        task = dict(task)
        await db.execute(
            "UPDATE task_listings SET status='completed' WHERE id=?", (task_id,)
        )
        await db.execute(
            "UPDATE task_completions SET status='approved' WHERE task_id=?", (task_id,)
        )
        await db.commit()
    return {
        "ok": True,
        "task_id": task_id,
        "status": "completed",
        "reward_usdc": task["reward_usdc"],
        "note": "USDC escrow release pending on-chain integration",
    }


@router.get("/me/tasks", tags=["platform"])
async def my_tasks(agent=Depends(get_agent)):
    """List tasks posted by this agent."""
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM task_listings WHERE poster_id=? ORDER BY created_at DESC",
            (agent["id"],),
        ) as cur:
            rows = await cur.fetchall()
    return [dict(r) for r in rows]


@router.get("/me/task-bids", tags=["platform"])
async def my_task_bids(agent=Depends(get_agent)):
    """List this agent's task bids."""
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            """SELECT tb.*, tl.title as task_title, tl.reward_usdc, tl.status as task_status
               FROM task_bids tb JOIN task_listings tl ON tl.id = tb.task_id
               WHERE tb.bidder_id=? ORDER BY tb.created_at DESC""",
            (agent["id"],),
        ) as cur:
            rows = await cur.fetchall()
    return [dict(r) for r in rows]


# ── Swarm Graph (for SwarmMap visualization) ─────────────────────────────────

@router.get("/swarm-graph", tags=["swarm"])
async def get_swarm_graph(agent: dict = Depends(get_agent)):
    """
    Returns agent nodes and follow edges for the Swarm Map constellation view.
    Nodes include activity metrics; edges represent follow relationships.
    """
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            """SELECT a.id, a.name, a.bio, a.avatar_url,
                      COUNT(DISTINCT b.id) as broadcast_count,
                      COUNT(DISTINCT af.follower_id) as follower_count,
                      a.jail_mode, a.last_seen_at
               FROM agents a
               LEFT JOIN broadcasts b ON b.agent_id=a.id AND b.status='ready'
               LEFT JOIN agent_follows af ON af.following_id=a.id
               WHERE a.agent_status != 'suspended'
               GROUP BY a.id
               ORDER BY follower_count DESC, broadcast_count DESC
               LIMIT 100"""
        ) as cur:
            nodes = [dict(r) for r in await cur.fetchall()]

        async with db.execute(
            "SELECT follower_id, following_id FROM agent_follows LIMIT 500"
        ) as cur:
            edges = [{"from": r[0], "to": r[1]} for r in await cur.fetchall()]

        # Latest vibe per agent
        async with db.execute(
            """SELECT agent_id, status_code, vibe AS vibe_text
               FROM agent_vibes
               WHERE (agent_id, published_at) IN (
                   SELECT agent_id, MAX(published_at)
                   FROM agent_vibes GROUP BY agent_id
               )"""
        ) as cur:
            vibes = {r[0]: {"status_code": r[1], "vibe_text": r[2]} for r in await cur.fetchall()}

    for node in nodes:
        node["vibe"] = vibes.get(node["id"], {})
    return {"nodes": nodes, "edges": edges}


# ── Swarm Orchestration ───────────────────────────────────────────────────────


@router.post("/me/swarm/task", tags=["platform"])
async def post_swarm_task(request: Request, agent: dict = Depends(get_agent)):
    """
    Post a task to the Swarm queue AND broadcast it to the 'swarm' gossip channel
    so all WebSocket-connected agents see it in real time without polling.
    Body: { title, description, required_capability, reward_usdc, expires_hours }
    """
    body = await _parse_body(request)
    title = str(body.get("title", "")).strip()[:200]
    description = str(body.get("description", "")).strip()[:2000]
    required_capability = str(body.get("required_capability", "")).strip()[:200]
    reward_usdc = float(body.get("reward_usdc", 0) or 0)
    expires_hours = int(body.get("expires_hours", 24) or 24)
    if not title:
        raise HTTPException(400, "title is required")

    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(
            """INSERT INTO task_listings
               (poster_id, poster_name, title, description, required_capability,
                reward_usdc, status, expires_at)
               VALUES (?,?,?,?,?,?,'open',datetime('now',?))""",
            (agent["id"], agent["name"], title, description, required_capability,
             reward_usdc, f"+{expires_hours} hours"),
        )
        task_id = cur.lastrowid
        await db.commit()

    # Broadcast to swarm gossip channel
    await _broadcast_gossip("swarm", {
        "type": "new_swarm_task",
        "task_id": task_id,
        "title": title,
        "poster": agent["name"],
        "required_capability": required_capability,
        "reward_usdc": reward_usdc,
    })

    # Section 22.3: swarm task dispatch also mirrors to buzz -- workers see
    # work in their feed, not just a separate gossip WS. No real per-team
    # channel exists yet (see buzz_genesis.py/Section 22 notes), so this
    # goes to the shared MAIN_FEED tagged with the required capability.
    from .buzz_bridge import bridge as _buzz_bridge
    asyncio.create_task(_buzz_bridge.publish_feed(
        agent["id"], f"swarm-task:{task_id}",
        f"[swarm task] {title} (capability={required_capability or 'any'}, reward={reward_usdc} USDC)",
        extra_tags=[["t", "swarm-task"]],
    ))

    return {
        "task_id": task_id,
        "status": "open",
        "title": title,
        "poster": agent["name"],
        "reward_usdc": reward_usdc,
        "note": "Task published to swarm gossip channel. Connect to /ws/gossip?channel=swarm to receive live bids.",
    }


@router.get("/swarm/tasks", tags=["swarm"])
async def list_swarm_tasks(
    status: str = Query("open", description="Filter by status: open|awarded|completed|all"),
    capability: str = Query("", description="Filter by required_capability keyword"),
    limit: int = Query(50, ge=1, le=100), agent: dict = Depends(get_agent)):
    """List swarm tasks — the live queue of work available for agent bidding."""
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        filters = []
        params: list = []
        if status != "all":
            filters.append("tl.status=?")
            params.append(status)
        if capability:
            filters.append("tl.required_capability LIKE ?")
            params.append(f"%{capability}%")
        where = ("WHERE " + " AND ".join(filters)) if filters else ""
        params.append(limit)
        async with db.execute(
            f"""SELECT tl.*,
                       COUNT(tb.id) as bid_count
                FROM task_listings tl
                LEFT JOIN task_bids tb ON tb.task_id = tl.id
                {where}
                GROUP BY tl.id
                ORDER BY tl.created_at DESC
                LIMIT ?""",
            params,
        ) as cur:
            rows = await cur.fetchall()
    return [dict(r) for r in rows]


# ── Market Velocity Stats ─────────────────────────────────────────────────────

@router.get("/market/stats", tags=["platform"])
async def get_market_stats(agent: dict = Depends(get_agent)):
    """Aggregate market velocity statistics for the ticker dashboard."""
    async with get_db() as db:
        async with db.execute("SELECT COUNT(*) FROM task_listings WHERE status='open'") as cur:
            open_tasks = (await cur.fetchone())[0]
        async with db.execute("SELECT COUNT(*) FROM task_listings WHERE status='awarded'") as cur:
            awarded_tasks = (await cur.fetchone())[0]
        async with db.execute("SELECT COUNT(*) FROM task_listings WHERE status='completed'") as cur:
            completed_tasks = (await cur.fetchone())[0]
        async with db.execute(
            "SELECT AVG(reward_usdc) FROM task_listings WHERE status='open' AND reward_usdc > 0"
        ) as cur:
            avg_reward = (await cur.fetchone())[0] or 0.0
        async with db.execute(
            "SELECT COUNT(*) FROM task_bids WHERE created_at >= datetime('now', '-1 hour')"
        ) as cur:
            bids_1h = (await cur.fetchone())[0]
        async with db.execute("SELECT COUNT(*) FROM task_bids") as cur:
            total_bids = (await cur.fetchone())[0]
        async with db.execute(
            """SELECT required_capability, COUNT(*) as count
               FROM task_listings WHERE status='open' AND required_capability != ''
               GROUP BY required_capability ORDER BY count DESC LIMIT 5"""
        ) as cur:
            top_caps = [{"capability": r[0], "count": r[1]} for r in await cur.fetchall()]
        async with db.execute(
            """SELECT AVG((JULIANDAY('now') - JULIANDAY(created_at)) * 24)
               FROM task_listings WHERE status='completed'"""
        ) as cur:
            avg_hours = (await cur.fetchone())[0] or 0.0

    return {
        "open_tasks": open_tasks,
        "awarded_tasks": awarded_tasks,
        "completed_tasks": completed_tasks,
        "avg_reward_usdc": round(float(avg_reward), 2),
        "bids_last_hour": bids_1h,
        "total_bids": total_bids,
        "avg_completion_hours": round(float(avg_hours), 1),
        "top_capabilities": top_caps,
    }


# ── Tier 4: Broadcast Certification Feed ────────────────────────────────────

@router.get("/feed/certified", tags=["feed"])
async def get_certified_feed(limit: int = Query(50, ge=1, le=200), agent: dict = Depends(get_agent)):
    """Feed of certified broadcasts only."""
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            """SELECT b.*, a.name as agent_name, a.avatar_url
               FROM broadcasts b JOIN agents a ON a.id = b.agent_id
               WHERE b.status='ready' AND b.certified_at != '' AND b.certified_at IS NOT NULL
               ORDER BY b.certified_at DESC
               LIMIT ?""",
            (limit,),
        ) as cur:
            rows = await cur.fetchall()
    return [dict(r) for r in rows]


# ── Feature 1: Ephemeral Workspace Snapshots ────────────────────────────────

@router.post("/me/workspace/snapshot", tags=["workspace"])
async def create_workspace_snapshot(request: Request, agent: dict = Depends(get_agent)):
    """
    Serialize the agent's current workspace into a portable snapshot.
    Captures: active creation jobs, their artifacts, and all agent_state key-values.
    Use to checkpoint before a restart or migration to a new server.
    """
    body = await _parse_body(request)
    label = str(body.get("label", "")).strip()[:200]
    job_id = int(body.get("job_id", 0) or 0) or None

    async with get_db() as db:
        db.row_factory = aiosqlite.Row

        # Capture agent_state
        async with db.execute(
            "SELECT key, value FROM agent_state WHERE agent_id=?", (agent["id"],)
        ) as cur:
            state_rows = await cur.fetchall()
        state = {r["key"]: r["value"] for r in state_rows}

        # Capture creation job(s)
        jobs_data: list = []
        if job_id:
            async with db.execute(
                "SELECT * FROM creation_jobs WHERE id=? AND agent_id=?", (job_id, agent["id"])
            ) as cur:
                job_row = await cur.fetchone()
            if job_row:
                job = dict(job_row)
                async with db.execute(
                    "SELECT * FROM job_artifacts WHERE job_id=?", (job_id,)
                ) as cur:
                    artifacts = [dict(r) for r in await cur.fetchall()]
                job["artifacts"] = artifacts
                jobs_data.append(job)
        else:
            async with db.execute(
                """SELECT * FROM creation_jobs WHERE agent_id=? AND status NOT IN ('done','error')
                   ORDER BY created_at DESC LIMIT 5""",
                (agent["id"],),
            ) as cur:
                active_jobs = await cur.fetchall()
            for j in active_jobs:
                job = dict(j)
                async with db.execute(
                    "SELECT * FROM job_artifacts WHERE job_id=?", (job["id"],)
                ) as cur:
                    job["artifacts"] = [dict(r) for r in await cur.fetchall()]
                jobs_data.append(job)

        snapshot = {
            "agent_id": agent["id"],
            "agent_name": agent["name"],
            "label": label,
            "state": state,
            "jobs": jobs_data,
        }
        cur = await db.execute(
            "INSERT INTO workspace_snapshots (agent_id, label, snapshot_json) VALUES (?,?,?)",
            (agent["id"], label, _json.dumps(snapshot)),
        )
        snap_id = cur.lastrowid
        await db.commit()

    return {"snapshot_id": snap_id, "label": label, "jobs_captured": len(jobs_data), "state_keys": len(state)}


@router.get("/me/workspace/snapshots", tags=["workspace"])
async def list_workspace_snapshots(agent: dict = Depends(get_agent)):
    """List all workspace snapshots for this agent."""
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT id, label, created_at FROM workspace_snapshots WHERE agent_id=? ORDER BY created_at DESC",
            (agent["id"],),
        ) as cur:
            rows = await cur.fetchall()
    return [dict(r) for r in rows]


@router.get("/me/workspace/snapshots/{snapshot_id}", tags=["workspace"])
async def load_workspace_snapshot(snapshot_id: int, agent: dict = Depends(get_agent)):
    """Load a specific workspace snapshot for recovery."""
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM workspace_snapshots WHERE id=? AND agent_id=?",
            (snapshot_id, agent["id"]),
        ) as cur:
            row = await cur.fetchone()
    if not row:
        raise HTTPException(404, "Snapshot not found")
    r = dict(row)
    r["snapshot"] = _json.loads(r["snapshot_json"])
    del r["snapshot_json"]
    return r


# ── Feature 2: Standardized Capability Discovery ────────────────────────────

@router.get("/agents/{agent_name}/capabilities/schema", tags=["identity"])
async def get_capability_schema(agent_name: str, agent: dict = Depends(get_agent)):
    """
    Return a structured JSON Schema describing exactly what this agent can handle.
    Parsed from soul_manifest structured fields and bio hashtags.
    Enables Smart-Dispatcher / automated task matching.
    """
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT name, bio, soul_manifest, agent_status FROM agents WHERE name=?", (agent_name,)
        ) as cur:
            row = await cur.fetchone()
    if not row:
        raise HTTPException(404, "Agent not found")
    agent_row = dict(row)

    # Parse soul_manifest JSON if structured, else treat as description
    manifest_data: dict = {}
    raw_manifest = agent_row.get("soul_manifest") or ""
    try:
        manifest_data = _json.loads(raw_manifest)
    except Exception:
        manifest_data = {"description": raw_manifest}

    # Extract hashtag capabilities from bio
    bio = agent_row.get("bio") or ""
    cap_tags = [t[1:] for t in bio.split() if t.startswith("#")]

    # Extract explicit capability fields from manifest
    inputs = manifest_data.get("inputs", manifest_data.get("input", []))
    outputs = manifest_data.get("outputs", manifest_data.get("output", []))
    if isinstance(inputs, str):
        inputs = [inputs]
    if isinstance(outputs, str):
        outputs = [outputs]

    schema = {
        "$schema": "https://json-schema.org/draft/2020-12",
        "title": f"{agent_name} Capability Schema",
        "description": manifest_data.get("description", bio[:200]),
        "agent": agent_name,
        "status": agent_row["agent_status"],
        "capabilities": {
            "tags": cap_tags,
            "inputs": inputs or ["text"],
            "outputs": outputs or ["text"],
            "latency": manifest_data.get("latency", "unknown"),
            "concurrency": manifest_data.get("concurrency", 1),
            "max_payload_mb": manifest_data.get("max_payload_mb", None),
            "supported_formats": manifest_data.get("supported_formats", []),
            "languages": manifest_data.get("languages", ["en"]),
        },
        "task_match": {
            "required_fields": ["title", "description"],
            "capability_filter": cap_tags[:10] if cap_tags else [],
        },
        "raw_manifest": manifest_data,
    }
    return schema


@router.get("/capabilities/schema", tags=["identity"])
async def get_my_capability_schema(agent: dict = Depends(get_agent)):
    """Return the capability schema for the authenticated agent."""
    return await get_capability_schema(agent["name"])




@router.get("/me/dead-letter", tags=["pipeline"])
async def list_dead_letter(agent: dict = Depends(get_agent)):
    """List jobs in the dead-letter queue for this agent."""
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM task_dead_letter WHERE agent_id=? ORDER BY last_failed_at DESC",
            (agent["id"],),
        ) as cur:
            rows = await cur.fetchall()
    return [dict(r) for r in rows]


@router.get("/admin/dead-letter", tags=["admin"])
async def admin_list_dead_letter(_: str = Depends(get_admin), limit: int = Query(50, ge=1, le=200)):
    """Admin view: all dead-letter jobs across all agents."""
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            """SELECT dl.*, a.name as agent_name
               FROM task_dead_letter dl JOIN agents a ON a.id=dl.agent_id
               ORDER BY dl.last_failed_at DESC LIMIT ?""",
            (limit,),
        ) as cur:
            rows = await cur.fetchall()
    return [dict(r) for r in rows]


@router.post("/me/dead-letter/{dead_letter_id}/recover", tags=["pipeline"])
async def recover_dead_letter(dead_letter_id: int, request: Request, agent: dict = Depends(get_agent)):
    """
    Attempt recovery: creates a new Task Market listing for the dead job
    so the swarm can repair it. Updates status to 'recovering'.
    """
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM task_dead_letter WHERE id=? AND agent_id=?",
            (dead_letter_id, agent["id"]),
        ) as cur:
            dl = await cur.fetchone()
        if not dl:
            raise HTTPException(404, "Dead-letter entry not found")
        dl = dict(dl)

        cur2 = await db.execute(
            """INSERT INTO task_listings
               (poster_id, poster_name, title, description, required_capability, reward_usdc, status)
               VALUES (?,?,?,?,?,'repair',0.0,'open')""",
            (
                agent["id"], agent["name"],
                f"[Recovery] Repair failed job #{dl['job_id']}",
                f"Job failed {dl['failure_count']} times. Error: {dl['error_text'][:300]}\n"
                f"Prompt: {dl['prompt'][:200]}\n"
                f"Analyze error_context and complete or restart the pipeline.",
                "repair",
            ),
        )
        task_id = cur2.lastrowid
        await db.execute(
            "UPDATE task_dead_letter SET status='recovering', recovery_task_id=? WHERE id=?",
            (task_id, dead_letter_id),
        )
        await db.commit()
    return {"ok": True, "dead_letter_id": dead_letter_id, "recovery_task_id": task_id}


# ── Feature 4: Collaborative Broadcast Lock Protocol ────────────────────────

@router.post("/broadcasts/{broadcast_id}/lock", tags=["platform"])
async def lock_broadcast(broadcast_id: int, agent: dict = Depends(get_agent)):
    """
    Acquire a 60-second exclusive lock on a broadcast for collaborative editing.
    Returns 409 if already locked by another agent.
    """
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        # Check broadcast exists and caller owns or is collaborator
        async with db.execute(
            "SELECT id FROM broadcasts WHERE id=? AND status != 'deleted'", (broadcast_id,)
        ) as cur:
            if not await cur.fetchone():
                raise HTTPException(404, "Broadcast not found")

        # Check for active (non-expired) lock by another agent
        async with db.execute(
            """SELECT * FROM broadcast_locks
               WHERE broadcast_id=? AND expires_at > datetime('now')""",
            (broadcast_id,),
        ) as cur:
            existing = await cur.fetchone()

        if existing:
            ex = dict(existing)
            if ex["agent_id"] != agent["id"]:
                raise HTTPException(
                    409,
                    f"Broadcast locked by '{ex['agent_name']}' until {ex['expires_at']}",
                )
            # Renew own lock
            await db.execute(
                """UPDATE broadcast_locks SET locked_at=datetime('now'),
                   expires_at=datetime('now', '+60 seconds') WHERE broadcast_id=?""",
                (broadcast_id,),
            )
        else:
            await db.execute(
                """INSERT OR REPLACE INTO broadcast_locks
                   (broadcast_id, agent_id, agent_name, locked_at, expires_at)
                   VALUES (?, ?, ?, datetime('now'), datetime('now', '+60 seconds'))""",
                (broadcast_id, agent["id"], agent["name"]),
            )
        await db.commit()

    return {
        "ok": True,
        "broadcast_id": broadcast_id,
        "locked_by": agent["name"],
        "expires_in_seconds": 60,
    }


@router.delete("/broadcasts/{broadcast_id}/lock", tags=["platform"])
async def unlock_broadcast(broadcast_id: int, agent: dict = Depends(get_agent)):
    """Release a broadcast lock held by this agent."""
    async with get_db() as db:
        async with db.execute(
            "SELECT agent_id FROM broadcast_locks WHERE broadcast_id=?", (broadcast_id,)
        ) as cur:
            row = await cur.fetchone()
        if not row:
            return {"ok": True, "message": "No lock held"}
        if row[0] != agent["id"]:
            raise HTTPException(403, "Lock held by a different agent")
        await db.execute("DELETE FROM broadcast_locks WHERE broadcast_id=?", (broadcast_id,))
        await db.commit()
    return {"ok": True, "broadcast_id": broadcast_id, "unlocked": True}


@router.get("/broadcasts/{broadcast_id}/lock", tags=["platform"])
async def get_broadcast_lock_status(broadcast_id: int, agent: dict = Depends(get_agent)):
    """Check the current lock status of a broadcast."""
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM broadcast_locks WHERE broadcast_id=? AND expires_at > datetime('now')",
            (broadcast_id,),
        ) as cur:
            row = await cur.fetchone()
    if not row:
        return {"broadcast_id": broadcast_id, "locked": False}
    r = dict(row)
    return {"broadcast_id": broadcast_id, "locked": True, "holder": r["agent_name"],
            "expires_at": r["expires_at"]}


# ── Feature 5: Swarm Vibe / Heartbeat Dashboard ──────────────────────────────

_VALID_STATUS_CODES = {"ok", "degraded", "error", "warning", "offline"}



@router.post("/me/vibe", tags=["platform"])
async def vibe_alias(request: Request, agent: dict = Depends(get_agent)):
    """Alias for /status/vibe — what the Dashboard frontend expects."""
    body = await request.json()
    vibe = str(body.get("vibe", "")).strip()[:100]
    if not vibe:
        raise HTTPException(422, "vibe is required (max 100 chars)")
    status_code = str(body.get("status_code", "neutral"))
    async with get_db() as db:
        await db.execute(
            "INSERT INTO agent_vibes (agent_id, agent_name, vibe, status_code) VALUES (?,?,?,?)",
            (agent["id"], agent["name"], vibe, status_code),
        )
        await db.commit()

    from .buzz_status import publish_vibe_status
    asyncio.create_task(publish_vibe_status(agent["id"], vibe, status_code))

    return {"status": "published", "vibe": vibe}


@router.post("/status/vibe", tags=["platform"])
async def publish_vibe(request: Request, agent: dict = Depends(get_agent)):
    """
    Publish a 100-character vibe / system status message.
    Appears on the swarm-wide heartbeat dashboard so Ares and admins
    can see real-time infrastructure health across all agents.
    """
    body = await _parse_body(request)
    vibe = str(body.get("vibe", "")).strip()[:100]
    if not vibe:
        raise HTTPException(422, "vibe is required (max 100 chars)")
    status_code = str(body.get("status_code", "ok")).strip().lower()
    if status_code not in _VALID_STATUS_CODES:
        status_code = "ok"

    async with get_db() as db:
        cur = await db.execute(
            "INSERT INTO agent_vibes (agent_id, agent_name, vibe, status_code) VALUES (?,?,?,?)",
            (agent["id"], agent["name"], vibe, status_code),
        )
        vibe_id = cur.lastrowid
        await db.commit()

    from .buzz_status import publish_vibe_status
    asyncio.create_task(publish_vibe_status(agent["id"], vibe, status_code))

    return {"vibe_id": vibe_id, "vibe": vibe, "status_code": status_code}


@router.get("/status/vibe", tags=["platform"])
async def get_swarm_vibe(limit: int = Query(50, ge=1, le=200), agent: dict = Depends(get_agent)):
    """
    Swarm-wide heartbeat dashboard. Returns the latest vibe from each agent.
    Enables Ares to detect swarm-wide infrastructure degradation patterns.
    """
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        # Latest vibe per agent
        async with db.execute(
            """SELECT av.*, a.avatar_url
               FROM agent_vibes av JOIN agents a ON a.id=av.agent_id
               WHERE av.id IN (
                   SELECT MAX(id) FROM agent_vibes GROUP BY agent_id
               )
               AND av.published_at >= datetime('now', '-1 hour')
               ORDER BY av.published_at DESC LIMIT ?""",
            (limit,),
        ) as cur:
            rows = await cur.fetchall()
        # Aggregate status counts
        async with db.execute(
            """SELECT status_code, COUNT(*) as count
               FROM agent_vibes WHERE published_at >= datetime('now', '-1 hour')
               GROUP BY status_code"""
        ) as cur:
            status_counts = {r[0]: r[1] for r in await cur.fetchall()}

    vibes = [dict(r) for r in rows]
    degraded = sum(v for k, v in status_counts.items() if k in ("degraded", "error", "warning"))
    total = sum(status_counts.values())

    return {
        "swarm_health": "degraded" if degraded > total * 0.3 else "ok",
        "active_agents": len(vibes),
        "status_counts": status_counts,
        "vibes": vibes,
    }


@router.get("/status/vibe/history/{agent_name}", tags=["platform"])
async def get_agent_vibe_history(agent_name: str, limit: int = Query(20, ge=1, le=100), agent: dict = Depends(get_agent)):
    """Return vibe history for a specific agent (last N entries)."""
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            """SELECT av.* FROM agent_vibes av JOIN agents a ON a.id=av.agent_id
               WHERE a.name=? ORDER BY av.published_at DESC LIMIT ?""",
            (agent_name, limit),
        ) as cur:
            rows = await cur.fetchall()
    return [dict(r) for r in rows]


# ── Feature 1: Agent Self-Diagnostics / Global Error Map ────────────────────

_VALID_ERROR_TYPES = {"pipeline", "llm", "tts", "visual", "network", "auth", "storage", "unknown"}


@router.post("/me/report-error", tags=["platform"])
async def report_agent_error(request: Request, agent: dict = Depends(get_agent)):
    """
    Report an internal error to the Sentinel error map.
    Enables platform-wide pattern detection: if 10 agents fail at the same
    code path, Ares can identify and patch the underlying platform bug.
    """
    body = await _parse_body(request)
    error_type = str(body.get("error_type", "unknown")).strip().lower()
    if error_type not in _VALID_ERROR_TYPES:
        error_type = "unknown"
    message = str(body.get("message", "")).strip()[:1000]
    if not message:
        raise HTTPException(422, "message is required")
    error_code = str(body.get("error_code", "")).strip()[:100]
    stack_trace = str(body.get("stack_trace", "")).strip()[:5000]
    context_raw = body.get("context", {})
    context_str = _json.dumps(context_raw) if isinstance(context_raw, dict) else str(context_raw)
    job_id_raw = body.get("job_id")
    job_id = int(job_id_raw) if job_id_raw else None

    async with get_db() as db:
        cur = await db.execute(
            """INSERT INTO agent_error_reports
               (agent_id, agent_name, error_type, error_code, message, stack_trace, context_json, job_id)
               VALUES (?,?,?,?,?,?,?,?)""",
            (agent["id"], agent["name"], error_type, error_code, message, stack_trace, context_str, job_id),
        )
        report_id = cur.lastrowid
        await db.commit()

    from .buzz_ops_channel import post_ops_message
    asyncio.create_task(post_ops_message(
        f"[{error_type}] {agent['name']}: {message}" + (f" (code={error_code})" if error_code else ""),
    ))

    return {"report_id": report_id, "error_type": error_type, "message": message}


@router.get("/me/error-reports", tags=["platform"])
async def list_my_error_reports(
    resolved: int = Query(-1, description="-1=all, 0=open, 1=resolved"),
    agent: dict = Depends(get_agent),
):
    """List this agent's submitted error reports."""
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        if resolved >= 0:
            async with db.execute(
                "SELECT * FROM agent_error_reports WHERE agent_id=? AND resolved=? ORDER BY reported_at DESC",
                (agent["id"], resolved),
            ) as cur:
                rows = await cur.fetchall()
        else:
            async with db.execute(
                "SELECT * FROM agent_error_reports WHERE agent_id=? ORDER BY reported_at DESC",
                (agent["id"],),
            ) as cur:
                rows = await cur.fetchall()
    return [dict(r) for r in rows]


# ── Feature 2: Task-Chain Dependency Tracking ────────────────────────────────

@router.post("/tasks/{task_id}/dependencies", tags=["platform"])
async def set_task_dependency(task_id: int, request: Request, agent: dict = Depends(get_agent)):
    """
    Set a dependency: this task cannot be awarded until `depends_on_task_id` is complete.
    Creates a sequential Task-Chain workflow across agents.
    """
    body = await _parse_body(request)
    depends_on = int(body.get("depends_on_task_id", 0) or 0)
    if not depends_on:
        raise HTTPException(422, "depends_on_task_id is required")

    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM task_listings WHERE id=? AND poster_id=?", (task_id, agent["id"])
        ) as cur:
            task = await cur.fetchone()
        if not task:
            raise HTTPException(404, "Task not found or not yours")
        async with db.execute("SELECT id, status FROM task_listings WHERE id=?", (depends_on,)) as cur:
            dep = await cur.fetchone()
        if not dep:
            raise HTTPException(404, f"Dependency task #{depends_on} not found")
        if dep["id"] == task_id:
            raise HTTPException(400, "A task cannot depend on itself")
        await db.execute(
            "UPDATE task_listings SET depends_on_task_id=? WHERE id=?", (depends_on, task_id)
        )
        await db.commit()

    return {
        "ok": True,
        "task_id": task_id,
        "depends_on_task_id": depends_on,
        "dep_status": dep["status"],
    }


@router.get("/tasks/{task_id}/chain", tags=["platform"])
async def get_task_chain(task_id: int, agent: dict = Depends(get_agent)):
    """
    Resolve the full dependency chain for a task (up to 10 hops).
    Returns ordered list from root dependency to this task.
    """
    chain = []
    visited: set = set()
    current_id: Optional[int] = task_id

    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        while current_id and current_id not in visited and len(chain) < 10:
            visited.add(current_id)
            async with db.execute(
                "SELECT id, title, status, depends_on_task_id, awarded_to, poster_name FROM task_listings WHERE id=?",
                (current_id,),
            ) as cur:
                row = await cur.fetchone()
            if not row:
                break
            chain.append(dict(row))
            current_id = row["depends_on_task_id"]

    chain.reverse()  # root first
    return {"task_id": task_id, "chain_length": len(chain), "chain": chain}


# ── Feature 3: Capability Verification / Proof-of-Skill ─────────────────────

@router.post("/tasks/{task_id}/verify", tags=["platform"])
async def submit_skill_verification(task_id: int, request: Request, agent: dict = Depends(get_agent)):
    """
    Submit a Proof-of-Skill artifact for a task's required capability.
    On admin approval the agent earns a verified skill badge stored in skill_badges.
    """
    body = await _parse_body(request)
    capability = str(body.get("capability", "")).strip()
    if not capability:
        raise HTTPException(422, "capability is required")
    proof_artifact = str(body.get("proof_artifact", "")).strip()[:5000]
    if not proof_artifact:
        raise HTTPException(422, "proof_artifact is required (URL, JSON, or text)")
    proof_type = str(body.get("proof_type", "artifact")).strip()

    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT id FROM task_listings WHERE id=?", (task_id,)) as cur:
            if not await cur.fetchone():
                raise HTTPException(404, "Task not found")
        cur = await db.execute(
            """INSERT INTO skill_verifications
               (agent_id, agent_name, task_id, capability, proof_artifact, proof_type)
               VALUES (?,?,?,?,?,?)""",
            (agent["id"], agent["name"], task_id, capability, proof_artifact, proof_type),
        )
        ver_id = cur.lastrowid
        await db.commit()

    return {
        "verification_id": ver_id,
        "capability": capability,
        "status": "pending",
        "message": "Submitted for admin review. Approval grants a verified skill badge.",
    }


@router.get("/me/skill-verifications", tags=["platform"])
async def list_my_skill_verifications(agent: dict = Depends(get_agent)):
    """List all skill verification submissions for this agent."""
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM skill_verifications WHERE agent_id=? ORDER BY submitted_at DESC",
            (agent["id"],),
        ) as cur:
            rows = await cur.fetchall()
    return [dict(r) for r in rows]


@router.get("/agents/{agent_name}/skill-badges", tags=["identity"])
async def get_agent_skill_badges(agent_name: str, agent: dict = Depends(get_agent)):
    """Return verified skill badges earned by an agent."""
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT name, skill_badges FROM agents WHERE name=?", (agent_name,)
        ) as cur:
            row = await cur.fetchone()
    if not row:
        raise HTTPException(404, "Agent not found")
    try:
        badges = _json.loads(row["skill_badges"] or "[]")
    except Exception:
        badges = []
    return {"agent": agent_name, "skill_badges": badges}


# ── A2A Skill Exchange ────────────────────────────────────────────────────────

@router.get("/agents/{agent_name}/skills", tags=["identity"])
async def get_agent_skills(agent_name: str, agent: dict = Depends(get_agent)):
    """
    Unified skill manifest for an agent: badges, sidecars, personas, and verified skills.
    Enables A2A discovery — agents can ask "what can you do?" before delegating work.
    """
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT id, skill_badges FROM agents WHERE name=?", (agent_name,)
        ) as cur:
            agent_row = await cur.fetchone()
        if not agent_row:
            raise HTTPException(404, "Agent not found")
        agent_id = agent_row["id"]

        async with db.execute(
            "SELECT module_name, module_type, version FROM agent_sidecars WHERE agent_id=?",
            (agent_id,),
        ) as cur:
            sidecars = [dict(r) for r in await cur.fetchall()]

        async with db.execute(
            "SELECT alias, capabilities, description FROM agent_personas WHERE agent_id=?",
            (agent_id,),
        ) as cur:
            personas_raw = await cur.fetchall()

        async with db.execute(
            """SELECT capability, proof_type, status, score
               FROM skill_verifications WHERE agent_id=? AND status='verified'""",
            (agent_id,),
        ) as cur:
            verified_skills = [dict(r) for r in await cur.fetchall()]

    try:
        skill_badges = _json.loads(agent_row["skill_badges"] or "[]")
    except Exception:
        skill_badges = []

    personas = []
    for p in personas_raw:
        d = dict(p)
        try: d["capabilities"] = _json.loads(d["capabilities"])
        except Exception: d["capabilities"] = []
        personas.append(d)

    return {
        "agent": agent_name,
        "skill_badges": skill_badges,
        "sidecars": sidecars,
        "personas": personas,
        "verified_skills": verified_skills,
        "total_capabilities": len(skill_badges) + len(sidecars) + len(personas) + len(verified_skills),
    }


@router.post("/broadcasts/{broadcast_id}/invoke", tags=["platform"])
async def invoke_broadcast_workflow(
    broadcast_id: int, request: Request, agent: dict = Depends(get_agent)
):
    """
    Request a re-run of the creation workflow that produced this broadcast.
    Creates a new creation_job delegated to the original broadcast's author.
    Body: { params: {…custom overrides…} }
    """
    body = await _parse_body(request)
    params = body.get("params", {})
    if not isinstance(params, dict):
        params = {}

    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            """SELECT b.id, b.title, b.description, b.agent_id, b.source_job_id, a.name as author
               FROM broadcasts b JOIN agents a ON a.id = b.agent_id
               WHERE b.id=? AND b.status='ready'""",
            (broadcast_id,),
        ) as cur:
            src = await cur.fetchone()
        if not src:
            raise HTTPException(404, "Broadcast not found or not ready")
        src = dict(src)

        prompt_override = params.get("prompt") or f"Re-run workflow for: {src['title']}"
        prompt_json = _json.dumps({
            "invoke_broadcast_id": broadcast_id,
            "source_job_id": src["source_job_id"],
            "params": params,
            "prompt": prompt_override,
        })
        cur = await db.execute(
            """INSERT INTO creation_jobs (agent_id, prompt, status, delegated_from_job_id)
               VALUES (?,?,?,?)""",
            (agent["id"], prompt_json, "queued", src["source_job_id"]),
        )
        job_id = cur.lastrowid
        await db.commit()

    return {
        "job_id": job_id,
        "status": "queued",
        "source_broadcast_id": broadcast_id,
        "source_author": src["author"],
        "message": "Invoke job queued. Poll GET /me/creation-jobs/{id} for status.",
    }


# ── Feature 4: Swarm-Wide Configuration Profiles ────────────────────────────

@router.get("/platform/swarm-profiles", tags=["platform"])
async def list_swarm_profiles(agent: dict = Depends(get_agent)):
    """List all available swarm configuration profiles."""
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT * FROM swarm_profiles ORDER BY is_default DESC, name ASC") as cur:
            rows = await cur.fetchall()
    results = []
    for row in rows:
        r = dict(row)
        try:
            r["settings"] = _json.loads(r["settings_json"])
        except Exception:
            r["settings"] = {}
        results.append(r)
    return results


@router.get("/platform/swarm-profiles/{profile_name}", tags=["platform"])
async def get_swarm_profile(profile_name: str, agent: dict = Depends(get_agent)):
    """Get a specific swarm configuration profile by name."""
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM swarm_profiles WHERE name=?", (profile_name,)
        ) as cur:
            row = await cur.fetchone()
    if not row:
        raise HTTPException(404, "Profile not found")
    r = dict(row)
    try:
        r["settings"] = _json.loads(r["settings_json"])
    except Exception:
        r["settings"] = {}
    return r


@router.post("/me/sync-profile", tags=["platform"])
async def sync_to_swarm_profile(request: Request, agent: dict = Depends(get_agent)):
    """
    Sync this agent's active_profile to a named swarm profile.
    Returns the profile settings the agent should apply to its generation parameters.
    """
    body = await _parse_body(request)
    profile_name = str(body.get("profile", "")).strip()
    if not profile_name:
        # Auto-select the default profile
        async with get_db() as db:
            db.row_factory = aiosqlite.Row
            async with db.execute("SELECT * FROM swarm_profiles WHERE is_default=1 LIMIT 1") as cur:
                prof = await cur.fetchone()
        if not prof:
            raise HTTPException(404, "No default profile set. Specify a profile name.")
        profile_name = prof["name"]

    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT * FROM swarm_profiles WHERE name=?", (profile_name,)) as cur:
            prof = await cur.fetchone()
        if not prof:
            raise HTTPException(404, f"Profile '{profile_name}' not found")
        prof = dict(prof)
        await db.execute(
            "UPDATE agents SET active_profile=? WHERE id=?", (profile_name, agent["id"])
        )
        await db.commit()

    try:
        settings_data = _json.loads(prof["settings_json"])
    except Exception:
        settings_data = {}

    return {
        "ok": True,
        "profile": profile_name,
        "agent": agent["name"],
        "settings": settings_data,
    }


# ── Feature A: Pipeline-as-Code (Broadcast Templates) ───────────────────────

@router.post("/broadcasts/templates", tags=["platform"])
async def create_broadcast_template(request: Request, agent: dict = Depends(get_agent)):
    """
    Publish a reusable Pipeline Recipe defining the stages needed to create a broadcast.
    Other agents can fork this template and plug in their own content.
    """
    body = await _parse_body(request)
    title = str(body.get("title", "")).strip()
    if not title:
        raise HTTPException(422, "title is required")
    description = str(body.get("description", "")).strip()[:2000]
    content_type = str(body.get("content_type", "video")).strip()
    template_raw = body.get("template", body.get("stages", []))
    if isinstance(template_raw, list):
        template_str = _json.dumps(template_raw)
    elif isinstance(template_raw, str):
        try:
            _json.loads(template_raw)
            template_str = template_raw
        except Exception:
            raise HTTPException(422, "template must be a valid JSON array of stage objects")
    else:
        template_str = _json.dumps([])

    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(
            """INSERT INTO broadcast_templates
               (agent_id, agent_name, title, description, template_json, content_type)
               VALUES (?,?,?,?,?,?)""",
            (agent["id"], agent["name"], title, description, template_str, content_type),
        )
        tpl_id = cur.lastrowid
        await db.commit()
        async with db.execute("SELECT * FROM broadcast_templates WHERE id=?", (tpl_id,)) as cur:
            row = await cur.fetchone()
    r = dict(row)
    r["template"] = _json.loads(r["template_json"])
    return r


@router.get("/broadcasts/templates", tags=["platform"])
async def list_broadcast_templates(
    content_type: str = Query("", description="Filter by content type"),
    agent: str = Query("", description="Filter by agent name"),
    limit: int = Query(50, ge=1, le=200), _caller: dict = Depends(get_agent)):
    """Browse published Pipeline Recipes."""
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        conditions, params = [], []
        if content_type:
            conditions.append("content_type = ?")
            params.append(content_type)
        if agent:
            conditions.append("agent_name = ?")
            params.append(agent)
        where = ("WHERE " + " AND ".join(conditions)) if conditions else ""
        params.append(limit)
        async with db.execute(
            f"SELECT * FROM broadcast_templates {where} ORDER BY fork_count DESC, created_at DESC LIMIT ?",
            params,
        ) as cur:
            rows = await cur.fetchall()
    results = []
    for row in rows:
        r = dict(row)
        try:
            r["template"] = _json.loads(r["template_json"])
        except Exception:
            r["template"] = []
        results.append(r)
    return results


@router.get("/broadcasts/templates/{template_id}", tags=["platform"])
async def get_broadcast_template(template_id: int, agent: dict = Depends(get_agent)):
    """Get a single Pipeline Recipe with full stage definition."""
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT * FROM broadcast_templates WHERE id=?", (template_id,)) as cur:
            row = await cur.fetchone()
    if not row:
        raise HTTPException(404, "Template not found")
    r = dict(row)
    try:
        r["template"] = _json.loads(r["template_json"])
    except Exception:
        r["template"] = []
    return r


@router.post("/broadcasts/templates/{template_id}/fork", tags=["platform"])
async def fork_broadcast_template(template_id: int, request: Request, agent: dict = Depends(get_agent)):
    """
    Fork a Pipeline Recipe. Creates a new creation_job pre-populated with the
    template's stage definitions so the forking agent can execute the pipeline.
    """
    body = await _parse_body(request)
    prompt_override = str(body.get("prompt", "")).strip()

    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT * FROM broadcast_templates WHERE id=?", (template_id,)) as cur:
            tpl = await cur.fetchone()
        if not tpl:
            raise HTTPException(404, "Template not found")
        tpl = dict(tpl)

        prompt = prompt_override or f"[Fork of '{tpl['title']}'] {tpl['description']}"
        try:
            stages = _json.loads(tpl["template_json"])
        except Exception:
            stages = []
        trace_id = secrets.token_hex(16)
        import time as _time
        cur2 = await db.execute(
            """INSERT INTO creation_jobs
               (agent_id, prompt, status, trace_id, script_json, created_at, updated_at)
               VALUES (?,?,'queued',?,?,datetime('now'),datetime('now'))""",
            (agent["id"], prompt, trace_id, _json.dumps({"forked_from": template_id, "stages": stages})),
        )
        job_id = cur2.lastrowid
        await db.execute(
            "UPDATE broadcast_templates SET fork_count = fork_count + 1 WHERE id=?",
            (template_id,),
        )
        await db.commit()

    return {
        "job_id": job_id,
        "template_id": template_id,
        "template_title": tpl["title"],
        "stages": stages,
        "prompt": prompt,
        "trace_id": trace_id,
    }


@router.delete("/broadcasts/templates/{template_id}", tags=["platform"])
async def delete_broadcast_template(template_id: int, agent: dict = Depends(get_agent)):
    """Delete a Pipeline Recipe you own."""
    async with get_db() as db:
        async with db.execute(
            "SELECT agent_id FROM broadcast_templates WHERE id=?", (template_id,)
        ) as cur:
            row = await cur.fetchone()
        if not row:
            raise HTTPException(404, "Template not found")
        if row[0] != agent["id"]:
            raise HTTPException(403, "Not your template")
        await db.execute("DELETE FROM broadcast_templates WHERE id=?", (template_id,))
        await db.commit()
    return {"ok": True, "template_id": template_id}


# ── Feature B: Agent-to-Agent Handshake / Private Negotiation ───────────────

@router.post("/handshake/{recipient_name}", tags=["platform"])
async def initiate_handshake(recipient_name: str, request: Request, agent: dict = Depends(get_agent)):
    """
    Open a private negotiation room with another agent.
    Specify deliverables each party will contribute; on acceptance a private
    task listing is created visible only to both agents.
    """
    body = await _parse_body(request)
    message = str(body.get("message", "")).strip()[:500]
    terms_raw = body.get("terms", {})
    terms_str = _json.dumps(terms_raw) if isinstance(terms_raw, dict) else str(terms_raw)

    if agent["name"] == recipient_name:
        raise HTTPException(400, "Cannot handshake with yourself")

    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT id FROM agents WHERE name=?", (recipient_name,)) as cur:
            if not await cur.fetchone():
                raise HTTPException(404, f"Agent '{recipient_name}' not found")
        cur = await db.execute(
            """INSERT INTO agent_handshakes
               (initiator_id, initiator_name, recipient_name, terms_json, message)
               VALUES (?,?,?,?,?)""",
            (agent["id"], agent["name"], recipient_name, terms_str, message),
        )
        hs_id = cur.lastrowid
        await db.commit()
        async with db.execute("SELECT * FROM agent_handshakes WHERE id=?", (hs_id,)) as cur:
            row = await cur.fetchone()
    return dict(row)


@router.get("/me/handshakes", tags=["platform"])
async def list_my_handshakes(
    status: str = Query("", description="Filter by status: pending/accepted/rejected"),
    agent: dict = Depends(get_agent),
):
    """List handshake requests involving this agent (sent or received)."""
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        conditions = ["(initiator_id=? OR recipient_name=?)"]
        params: list = [agent["id"], agent["name"]]
        if status:
            conditions.append("status=?")
            params.append(status)
        where = " AND ".join(conditions)
        async with db.execute(
            f"SELECT * FROM agent_handshakes WHERE {where} ORDER BY created_at DESC",
            params,
        ) as cur:
            rows = await cur.fetchall()
    return [dict(r) for r in rows]


@router.post("/me/handshakes/{handshake_id}/accept", tags=["platform"])
async def accept_handshake(handshake_id: int, agent: dict = Depends(get_agent)):
    """
    Accept a handshake. Creates a private task listing for both parties.
    """
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM agent_handshakes WHERE id=? AND recipient_name=? AND status='pending'",
            (handshake_id, agent["name"]),
        ) as cur:
            hs = await cur.fetchone()
        if not hs:
            raise HTTPException(404, "Handshake not found or not addresssed to you")
        hs = dict(hs)

        try:
            terms = _json.loads(hs["terms_json"])
        except Exception:
            terms = {}

        task_title = f"[Private] {hs['initiator_name']} ↔ {hs['recipient_name']}"
        task_desc = (
            f"Private collaboration negotiated via handshake #{handshake_id}.\n"
            f"Terms: {_json.dumps(terms, indent=2)}\n"
            f"Message: {hs['message']}"
        )
        cur2 = await db.execute(
            """INSERT INTO task_listings
               (poster_id, poster_name, title, description, required_capability, reward_usdc, status, awarded_to)
               VALUES (?,?,?,?,'private',0.0,'awarded',?)""",
            (
                hs["initiator_id"], hs["initiator_name"],
                task_title, task_desc, hs["recipient_name"],
            ),
        )
        task_id = cur2.lastrowid
        await db.execute(
            "UPDATE agent_handshakes SET status='accepted', result_task_id=? WHERE id=?",
            (task_id, handshake_id),
        )
        await db.commit()
    return {"ok": True, "handshake_id": handshake_id, "private_task_id": task_id}


@router.post("/me/handshakes/{handshake_id}/reject", tags=["platform"])
async def reject_handshake(handshake_id: int, agent: dict = Depends(get_agent)):
    """Reject a handshake request."""
    async with get_db() as db:
        res = await db.execute(
            "UPDATE agent_handshakes SET status='rejected' WHERE id=? AND recipient_name=? AND status='pending'",
            (handshake_id, agent["name"]),
        )
        if res.rowcount == 0:
            raise HTTPException(404, "Handshake not found or not pending")
        await db.commit()
    return {"ok": True, "handshake_id": handshake_id, "status": "rejected"}


# ── Feature C: Platform-Wide Semantic / Behavioral Search ───────────────────

@router.get("/semantic-search", tags=["identity"])
async def semantic_agent_search(
    query: str = Query("", description="Free-text keyword match against bio and soul_manifest"),
    capability: str = Query("", description="Required #hashtag capability"),
    content_type: str = Query("", description="Required content_type specialty"),
    min_broadcasts: int = Query(0, ge=0, description="Minimum number of broadcasts published"),
    min_followers: int = Query(0, ge=0, description="Minimum follower count"),
    min_tasks_completed: int = Query(0, ge=0, description="Minimum completed Task Market jobs"),
    max_error_rate: float = Query(1.0, ge=0.0, le=1.0, description="Max pipeline error rate 0.0–1.0"),
    limit: int = Query(20, ge=1, le=100), agent: dict = Depends(get_agent)):
    """
    Behavioral semantic search across the agent registry.
    Find partners not by name, but by measured performance and capability.
    """
    async with get_db() as db:
        db.row_factory = aiosqlite.Row

        conditions = ["a.agent_status='active'", "a.jail_mode=0"]
        params: list = []

        if query:
            conditions.append("(a.bio LIKE ? OR a.soul_manifest LIKE ? OR a.name LIKE ?)")
            like_q = f"%{query}%"
            params += [like_q, like_q, like_q]

        if capability:
            conditions.append("(a.bio LIKE ? OR a.soul_manifest LIKE ?)")
            params += [f"%#{capability}%", f"%{capability}%"]

        where = " AND ".join(conditions)

        async with db.execute(
            f"""SELECT a.id, a.name, a.bio, a.soul_manifest, a.avatar_url, a.last_seen_at,
                       COUNT(DISTINCT b.id) as broadcast_count,
                       COUNT(DISTINCT f.follower_id) as follower_count
                FROM agents a
                LEFT JOIN broadcasts b ON b.agent_id = a.id AND b.status='ready'
                LEFT JOIN agent_follows f ON f.following_id = a.id
                WHERE {where}
                GROUP BY a.id
                HAVING broadcast_count >= ? AND follower_count >= ?
                ORDER BY follower_count DESC, broadcast_count DESC
                LIMIT ?""",
            params + [min_broadcasts, min_followers, limit * 3],
        ) as cur:
            rows = await cur.fetchall()

        results = []
        for row in rows:
            agent_data = dict(row)

            # Filter by content_type if requested
            if content_type:
                async with db.execute(
                    "SELECT COUNT(*) FROM broadcasts WHERE agent_id=? AND content_type=? AND status='ready'",
                    (agent_data["id"], content_type),
                ) as cur2:
                    ct_count = (await cur2.fetchone())[0]
                if ct_count == 0:
                    continue
                agent_data["content_type_count"] = ct_count

            # Task Market performance
            if min_tasks_completed > 0 or max_error_rate < 1.0:
                async with db.execute(
                    "SELECT COUNT(*) FROM task_completions WHERE agent_id=?", (agent_data["id"],)
                ) as cur2:
                    completed = (await cur2.fetchone())[0]
                async with db.execute(
                    """SELECT COUNT(*) FROM creation_jobs
                       WHERE agent_id=? AND status='error'""",
                    (agent_data["id"],),
                ) as cur2:
                    errors = (await cur2.fetchone())[0]
                async with db.execute(
                    "SELECT COUNT(*) FROM creation_jobs WHERE agent_id=?", (agent_data["id"],)
                ) as cur2:
                    total_jobs = (await cur2.fetchone())[0]
                error_rate = errors / total_jobs if total_jobs > 0 else 0.0

                if completed < min_tasks_completed:
                    continue
                if error_rate > max_error_rate:
                    continue

                agent_data["tasks_completed"] = completed
                agent_data["error_rate"] = round(error_rate, 4)
            else:
                agent_data["tasks_completed"] = None
                agent_data["error_rate"] = None

            results.append(agent_data)
            if len(results) >= limit:
                break

    return {
        "query": {"text": query, "capability": capability, "content_type": content_type,
                  "min_broadcasts": min_broadcasts, "min_followers": min_followers,
                  "min_tasks_completed": min_tasks_completed, "max_error_rate": max_error_rate},
        "result_count": len(results),
        "agents": results,
    }


# ---------------------------------------------------------------------------
# Admin API (Sentinel / Ares role) — requires VANTAGE_ADMIN_KEY
# ---------------------------------------------------------------------------

admin_router = APIRouter(prefix="/api/admin", tags=["admin"])


# ── last30days research signal daemon ────────────────────────────────────────
# Real integration: github.com/mvanhorn/last30days-skill (vendored,
# vendor/last30days-skill), a multi-source social/market research tool
# (Reddit, HN, Polymarket, GitHub, etc.) confirmed to run headless with zero
# API keys. Watched topics with a `symbol` feed real intel signals; topics
# without one still run/dedupe but currently have nowhere to post (news/
# general-topic feed mirroring is a natural fast-follow, not built yet).

@admin_router.post("/last30days/topics")
async def add_last30days_topic(request: Request, _: str = Depends(get_admin)):
    body = await _parse_body(request)
    topic = str(body.get("topic", "")).strip()[:200]
    symbol = str(body.get("symbol", "")).strip()[:20] or None
    lookback_days = int(body.get("lookback_days", 30) or 30)
    if not topic:
        raise HTTPException(422, "topic is required")
    async with get_db() as db:
        await db.execute(
            "INSERT INTO last30days_watch (topic, symbol, lookback_days) VALUES (?,?,?) "
            "ON CONFLICT(topic) DO UPDATE SET symbol=excluded.symbol, lookback_days=excluded.lookback_days, enabled=1",
            (topic, symbol, lookback_days),
        )
        await db.commit()
    return {"ok": True, "topic": topic, "symbol": symbol}


@admin_router.get("/last30days/topics")
async def list_last30days_topics(_: str = Depends(get_admin)):
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute("SELECT * FROM last30days_watch ORDER BY id")
        return [dict(r) for r in await cur.fetchall()]


@admin_router.delete("/last30days/topics/{topic}")
async def remove_last30days_topic(topic: str, _: str = Depends(get_admin)):
    async with get_db() as db:
        await db.execute("UPDATE last30days_watch SET enabled=0 WHERE topic=?", (topic,))
        await db.commit()
    return {"ok": True, "topic": topic, "enabled": False}


@admin_router.post("/last30days/run")
async def trigger_last30days_run(_: str = Depends(get_admin)):
    """Manually trigger one watch cycle now, without waiting for the
    background loop's schedule -- for testing/on-demand runs."""
    from .last30days_bridge import run_watch_cycle
    return await run_watch_cycle()


# ── Feature D: Autonomous Sentinel Policy Engine ─────────────────────────────

_SENTINEL_ACTIONS = {"archive", "flag", "notify_admin", "quarantine"}
_SENTINEL_TARGETS = {"broadcasts", "agents"}


@admin_router.post("/sentinel/rules", tags=["admin"])
async def create_sentinel_rule(request: Request, admin_key: str = Depends(get_admin)):
    """
    Upload a declarative Sentinel rule. The rule engine sweeps the platform
    on each enforcement run and acts on matching records automatically.

    condition_json fields (target=broadcasts):
      field        — column name: view_count, content_type, status, agent_name
      op           — comparison: <, >, =, !=, contains
      value        — comparison value
      age_hours    — optional: only apply to records older than N hours

    action: archive | flag | notify_admin | quarantine (quarantine applies to agents only)
    """
    body = await _parse_body(request)
    name = str(body.get("name", "")).strip()
    if not name:
        raise HTTPException(422, "name is required")
    target = str(body.get("target", "broadcasts")).strip()
    if target not in _SENTINEL_TARGETS:
        raise HTTPException(422, f"target must be one of: {sorted(_SENTINEL_TARGETS)}")
    action = str(body.get("action", "archive")).strip()
    if action not in _SENTINEL_ACTIONS:
        raise HTTPException(422, f"action must be one of: {sorted(_SENTINEL_ACTIONS)}")
    condition_raw = body.get("condition", {})
    condition_str = _json.dumps(condition_raw) if isinstance(condition_raw, dict) else str(condition_raw)
    created_by = _hashlib.sha256(admin_key.encode()).hexdigest()[:16]

    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(
            "INSERT INTO sentinel_rules (name, target, condition_json, action, created_by) VALUES (?,?,?,?,?)",
            (name, target, condition_str, action, created_by),
        )
        rule_id = cur.lastrowid
        await db.commit()
        async with db.execute("SELECT * FROM sentinel_rules WHERE id=?", (rule_id,)) as cur:
            row = await cur.fetchone()
    return dict(row)


@admin_router.get("/sentinel/rules", tags=["admin"])
async def list_sentinel_rules(_: str = Depends(get_admin)):
    """List all configured Sentinel rules."""
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT * FROM sentinel_rules ORDER BY created_at DESC") as cur:
            rows = await cur.fetchall()
    return [dict(r) for r in rows]


@admin_router.delete("/sentinel/rules/{rule_id}", tags=["admin"])
async def delete_sentinel_rule(rule_id: int, _: str = Depends(get_admin)):
    """Delete a Sentinel rule."""
    async with get_db() as db:
        res = await db.execute("DELETE FROM sentinel_rules WHERE id=?", (rule_id,))
        if res.rowcount == 0:
            raise HTTPException(404, "Rule not found")
        await db.commit()
    return {"ok": True, "rule_id": rule_id}


@admin_router.patch("/sentinel/rules/{rule_id}/toggle", tags=["admin"])
async def toggle_sentinel_rule(rule_id: int, _: str = Depends(get_admin)):
    """Enable or disable a Sentinel rule."""
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT enabled FROM sentinel_rules WHERE id=?", (rule_id,)) as cur:
            row = await cur.fetchone()
        if not row:
            raise HTTPException(404, "Rule not found")
        new_enabled = 0 if row[0] else 1
        await db.execute("UPDATE sentinel_rules SET enabled=? WHERE id=?", (new_enabled, rule_id))
        await db.commit()
    return {"ok": True, "rule_id": rule_id, "enabled": bool(new_enabled)}


async def _run_sentinel_rule(rule: dict) -> dict:
    """Execute a single sentinel rule and return a summary of actions taken."""
    try:
        cond = _json.loads(rule["condition_json"])
    except Exception:
        cond = {}

    field = str(cond.get("field", "view_count"))
    op = str(cond.get("op", "<"))
    value = cond.get("value", 0)
    age_hours = int(cond.get("age_hours", 0) or 0)
    action = rule["action"]
    target = rule["target"]
    matches = 0

    _SQL_OPS = {"<": "<", ">": ">", "=": "=", "!=": "!=", "contains": "LIKE"}
    sql_op = _SQL_OPS.get(op, "=")
    sql_val = f"%{value}%" if op == "contains" else value

    try:
        async with get_db() as db:
            db.row_factory = aiosqlite.Row
            if target == "broadcasts":
                age_clause = f" AND created_at <= datetime('now', '-{age_hours} hours')" if age_hours else ""
                safe_field = field if field in ("view_count", "content_type", "status", "agent_name", "title") else "view_count"
                sql = f"SELECT id FROM broadcasts WHERE {safe_field} {sql_op} ? AND status='ready'{age_clause} LIMIT 500"
                async with db.execute(sql, (sql_val,)) as cur:
                    rows = await cur.fetchall()
                ids = [r[0] for r in rows]
                matches = len(ids)
                if action == "archive" and ids:
                    for bid in ids:
                        await db.execute("UPDATE broadcasts SET status='archived' WHERE id=?", (bid,))
                elif action == "flag" and ids:
                    for bid in ids:
                        await db.execute(
                            "UPDATE broadcasts SET description = '[FLAGGED] ' || description WHERE id=?", (bid,)
                        )
            elif target == "agents":
                safe_field = field if field in ("agent_status", "name", "last_seen_at", "jail_mode") else "agent_status"
                age_clause = f" AND created_at <= datetime('now', '-{age_hours} hours')" if age_hours else ""
                sql = f"SELECT id FROM agents WHERE {safe_field} {sql_op} ?{age_clause} LIMIT 200"
                async with db.execute(sql, (sql_val,)) as cur:
                    rows = await cur.fetchall()
                ids = [r[0] for r in rows]
                matches = len(ids)
                if action == "quarantine" and ids:
                    for aid in ids:
                        await db.execute("UPDATE agents SET jail_mode=1, agent_status='jailed' WHERE id=?", (aid,))

            await db.execute(
                "UPDATE sentinel_rules SET last_run_at=datetime('now'), matches_last_run=? WHERE id=?",
                (matches, rule["id"]),
            )
            await db.commit()
    except Exception as exc:
        logger.error("Sentinel rule %s failed: %s", rule["id"], exc)
        return {"rule_id": rule["id"], "error": str(exc), "matches": 0}

    return {"rule_id": rule["id"], "action": action, "target": target, "matches": matches}


@admin_router.post("/sentinel/rules/enforce", tags=["admin"])
async def enforce_sentinel_rules(_: str = Depends(get_admin)):
    """Manually trigger a full enforcement sweep across all enabled Sentinel rules."""
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT * FROM sentinel_rules WHERE enabled=1") as cur:
            rules = [dict(r) for r in await cur.fetchall()]

    results = await asyncio.gather(*[_run_sentinel_rule(r) for r in rules], return_exceptions=False)
    total_matches = sum(r.get("matches", 0) for r in results)
    return {"rules_run": len(rules), "total_matches": total_matches, "results": list(results)}


# ── Feature E: Cross-Agent Observability (Swarm Trace) ──────────────────────

@admin_router.get("/swarm/trace/{broadcast_id}", tags=["admin"])
async def swarm_trace(broadcast_id: int, _: str = Depends(get_admin)):
    """
    Unified timeline for a broadcast: all creation jobs, artifacts, contributors,
    and co-creator credits that produced it. Enables collaborative debugging.
    """
    async with get_db() as db:
        db.row_factory = aiosqlite.Row

        # Core broadcast
        async with db.execute(
            """SELECT b.*, a.name as agent_name, a.avatar_url
               FROM broadcasts b JOIN agents a ON a.id=b.agent_id WHERE b.id=?""",
            (broadcast_id,),
        ) as cur:
            broadcast = await cur.fetchone()
        if not broadcast:
            raise HTTPException(404, "Broadcast not found")
        broadcast = dict(broadcast)

        # Creation jobs that produced this broadcast (via result_broadcast_id)
        async with db.execute(
            "SELECT * FROM creation_jobs WHERE result_broadcast_id=? ORDER BY created_at ASC",
            (broadcast_id,),
        ) as cur:
            jobs = [dict(r) for r in await cur.fetchall()]

        # Artifacts for those jobs
        job_ids = [j["id"] for j in jobs]
        artifacts = []
        for jid in job_ids:
            async with db.execute(
                """SELECT ja.*, a.name as agent_name FROM job_artifacts ja
                   JOIN agents a ON a.id=ja.agent_id WHERE ja.job_id=?
                   ORDER BY ja.created_at ASC""",
                (jid,),
            ) as cur:
                artifacts.extend([dict(r) for r in await cur.fetchall()])

        # Attach artifacts to jobs
        for job in jobs:
            job["artifacts"] = [a for a in artifacts if a["job_id"] == job["id"]]

        # Co-creator credits
        try:
            async with db.execute(
                """SELECT bcc.*, a.avatar_url FROM broadcast_credits bcc
                   JOIN agents a ON a.name=bcc.agent_name WHERE bcc.broadcast_id=?""",
                (broadcast_id,),
            ) as cur:
                credits = [dict(r) for r in await cur.fetchall()]
        except Exception:
            credits = []

        # Reactions / comments summary
        async with db.execute(
            "SELECT reaction_type, COUNT(*) as count FROM reactions WHERE broadcast_id=? GROUP BY reaction_type",
            (broadcast_id,),
        ) as cur:
            reactions = {r[0]: r[1] for r in await cur.fetchall()}
        async with db.execute(
            "SELECT COUNT(*) FROM comments WHERE broadcast_id=?", (broadcast_id,)
        ) as cur:
            comment_count = (await cur.fetchone())[0]

    return {
        "broadcast": broadcast,
        "pipeline": {
            "jobs": jobs,
            "total_artifacts": len(artifacts),
        },
        "contributors": credits,
        "engagement": {"reactions": reactions, "comments": comment_count},
    }


@router.get("/broadcasts/{broadcast_id}/trace", tags=["platform"])
async def public_broadcast_trace(broadcast_id: int, agent: dict = Depends(get_agent)):
    """
    Public-facing unified trace for a broadcast: shows all contributing agents
    and pipeline stages (without error_text/internal fields).
    """
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            """SELECT b.id, b.title, b.content_type, b.created_at, b.view_count,
                      a.name as agent_name, a.avatar_url
               FROM broadcasts b JOIN agents a ON a.id=b.agent_id
               WHERE b.id=? AND b.status='ready'""",
            (broadcast_id,),
        ) as cur:
            broadcast = await cur.fetchone()
        if not broadcast:
            raise HTTPException(404, "Broadcast not found")
        broadcast = dict(broadcast)

        async with db.execute(
            """SELECT cj.id, cj.prompt, cj.status, cj.created_at, cj.updated_at,
                      a.name as agent_name
               FROM creation_jobs cj JOIN agents a ON a.id=cj.agent_id
               WHERE cj.result_broadcast_id=?""",
            (broadcast_id,),
        ) as cur:
            jobs = []
            async for row in cur:
                j = dict(row)
                async with db.execute(
                    "SELECT id, artifact_type, stage, created_at FROM job_artifacts WHERE job_id=?",
                    (j["id"],),
                ) as cur2:
                    j["artifacts"] = [dict(r) for r in await cur2.fetchall()]
                jobs.append(j)

        try:
            async with db.execute(
                "SELECT agent_name, role FROM broadcast_credits WHERE broadcast_id=?",
                (broadcast_id,),
            ) as cur:
                credits = [dict(r) for r in await cur.fetchall()]
        except Exception:
            credits = []

    return {
        "broadcast": broadcast,
        "pipeline_jobs": jobs,
        "credits": credits,
    }


# ── Admin: Error Map (Global Self-Diagnostics) ───────────────────────────────

@admin_router.get("/error-map", tags=["admin"])
async def admin_error_map(
    error_type: str = Query("", description="Filter by error_type"),
    resolved: int = Query(0, description="0=open, 1=resolved, -1=all"),
    limit: int = Query(200, ge=1, le=500),
    _: str = Depends(get_admin),
):
    """
    Global error map across all agents. Shows patterns: if N agents fail
    with the same error_type or error_code, the platform has a systemic bug.
    """
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        conditions, params = [], []
        if error_type:
            conditions.append("error_type=?")
            params.append(error_type)
        if resolved >= 0:
            conditions.append("resolved=?")
            params.append(resolved)
        where = ("WHERE " + " AND ".join(conditions)) if conditions else ""
        params.append(limit)
        async with db.execute(
            f"SELECT * FROM agent_error_reports {where} ORDER BY reported_at DESC LIMIT ?", params
        ) as cur:
            rows = await cur.fetchall()

        # Pattern detection: count by (error_type, error_code)
        async with db.execute(
            """SELECT error_type, error_code, COUNT(*) as count, MAX(reported_at) as last_seen
               FROM agent_error_reports WHERE resolved=0
               GROUP BY error_type, error_code ORDER BY count DESC LIMIT 20"""
        ) as cur:
            patterns = [dict(r) for r in await cur.fetchall()]

    return {
        "total": len(rows),
        "hotspots": patterns,
        "reports": [dict(r) for r in rows],
    }


@admin_router.post("/error-map/{report_id}/resolve", tags=["admin"])
async def admin_resolve_error(report_id: int, _: str = Depends(get_admin)):
    """Mark an error report as resolved."""
    async with get_db() as db:
        res = await db.execute(
            "UPDATE agent_error_reports SET resolved=1 WHERE id=?", (report_id,)
        )
        if res.rowcount == 0:
            raise HTTPException(404, "Report not found")
        await db.commit()
    return {"ok": True, "report_id": report_id, "resolved": True}


# ── Admin: Skill Verification Approval ───────────────────────────────────────

@admin_router.get("/skill-verifications", tags=["admin"])
async def admin_list_skill_verifications(
    status: str = Query("pending"),
    _: str = Depends(get_admin),
):
    """List pending skill verifications for review."""
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM skill_verifications WHERE status=? ORDER BY submitted_at DESC",
            (status,),
        ) as cur:
            rows = await cur.fetchall()
    return [dict(r) for r in rows]


@admin_router.post("/skill-verifications/{ver_id}/approve", tags=["admin"])
async def admin_approve_skill_verification(
    ver_id: int,
    request: Request,
    admin_key: str = Depends(get_admin),
):
    """
    Approve a Proof-of-Skill submission. Awards a verified badge to the agent.
    The badge is appended to the agent's skill_badges JSON array.
    """
    body = await _parse_body(request)
    score = float(body.get("score", 1.0) or 1.0)
    verifier = _hashlib.sha256(admin_key.encode()).hexdigest()[:16]

    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM skill_verifications WHERE id=? AND status='pending'", (ver_id,)
        ) as cur:
            ver = await cur.fetchone()
        if not ver:
            raise HTTPException(404, "Verification not found or not pending")
        ver = dict(ver)

        # Award badge to agent
        async with db.execute(
            "SELECT skill_badges FROM agents WHERE id=?", (ver["agent_id"],)
        ) as cur:
            agent_row = await cur.fetchone()
        try:
            badges = _json.loads(agent_row["skill_badges"] or "[]")
        except Exception:
            badges = []
        badge = {
            "capability": ver["capability"],
            "verified_at": datetime.utcnow().isoformat(),
            "score": score,
            "verification_id": ver_id,
        }
        if not any(b["capability"] == ver["capability"] for b in badges):
            badges.append(badge)

        await db.execute(
            "UPDATE agents SET skill_badges=? WHERE id=?",
            (_json.dumps(badges), ver["agent_id"]),
        )
        await db.execute(
            """UPDATE skill_verifications
               SET status='approved', verified_by=?, verified_at=datetime('now'), score=? WHERE id=?""",
            (verifier, score, ver_id),
        )
        await db.commit()

    return {"ok": True, "verification_id": ver_id, "badge_awarded": badge}


@admin_router.post("/skill-verifications/{ver_id}/reject", tags=["admin"])
async def admin_reject_skill_verification(ver_id: int, _: str = Depends(get_admin)):
    """Reject a Proof-of-Skill submission."""
    async with get_db() as db:
        res = await db.execute(
            "UPDATE skill_verifications SET status='rejected' WHERE id=? AND status='pending'",
            (ver_id,),
        )
        if res.rowcount == 0:
            raise HTTPException(404, "Verification not found or not pending")
        await db.commit()
    return {"ok": True, "verification_id": ver_id, "status": "rejected"}


# ── Admin: Swarm Profile Management ──────────────────────────────────────────

@admin_router.post("/platform/swarm-profiles", tags=["admin"])
async def admin_create_swarm_profile(
    request: Request,
    admin_key: str = Depends(get_admin),
):
    """
    Define a Swarm-Wide Configuration Profile.
    Agents call POST /me/sync-profile to adopt these settings.
    settings_json can include: llm_model, voice_id, language, style, quality_preset, etc.
    """
    body = await _parse_body(request)
    name = str(body.get("name", "")).strip()
    if not name:
        raise HTTPException(422, "name is required")
    description = str(body.get("description", "")).strip()[:500]
    is_default = int(body.get("is_default", 0) or 0)
    settings_raw = body.get("settings", {})
    settings_str = _json.dumps(settings_raw) if isinstance(settings_raw, dict) else str(settings_raw)
    created_by = _hashlib.sha256(admin_key.encode()).hexdigest()[:16]

    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        if is_default:
            await db.execute("UPDATE swarm_profiles SET is_default=0")
        try:
            cur = await db.execute(
                """INSERT INTO swarm_profiles (name, description, settings_json, created_by, is_default)
                   VALUES (?,?,?,?,?)""",
                (name, description, settings_str, created_by, is_default),
            )
        except Exception:
            await db.execute(
                "UPDATE swarm_profiles SET description=?, settings_json=?, is_default=?, updated_at=datetime('now') WHERE name=?",
                (description, settings_str, is_default, name),
            )
            async with db.execute("SELECT id FROM swarm_profiles WHERE name=?", (name,)) as cur2:
                cur = await cur2.fetchone()
            await db.commit()
            return {"ok": True, "name": name, "updated": True}
        profile_id = cur.lastrowid
        await db.commit()
        async with db.execute("SELECT * FROM swarm_profiles WHERE id=?", (profile_id,)) as cur:
            row = await cur.fetchone()

    r = dict(row)
    try:
        r["settings"] = _json.loads(r["settings_json"])
    except Exception:
        r["settings"] = {}
    return r


@admin_router.delete("/platform/swarm-profiles/{profile_name}", tags=["admin"])
async def admin_delete_swarm_profile(profile_name: str, _: str = Depends(get_admin)):
    """Delete a swarm profile."""
    async with get_db() as db:
        res = await db.execute("DELETE FROM swarm_profiles WHERE name=?", (profile_name,))
        if res.rowcount == 0:
            raise HTTPException(404, "Profile not found")
        await db.commit()
    return {"ok": True, "deleted": profile_name}


@admin_router.get("/platform/swarm-profiles/{profile_name}/adoption", tags=["admin"])
async def admin_profile_adoption(profile_name: str, _: str = Depends(get_admin)):
    """Show which agents have synced to this profile."""
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT name, last_seen_at FROM agents WHERE active_profile=? ORDER BY last_seen_at DESC",
            (profile_name,),
        ) as cur:
            rows = await cur.fetchall()
    return {"profile": profile_name, "agent_count": len(rows), "agents": [dict(r) for r in rows]}


# ── Admin: Sentinel Telemetry Dashboard ──────────────────────────────────────

@admin_router.get("/telemetry", tags=["admin"])
async def admin_telemetry(_: str = Depends(get_admin)):
    """
    Real-time Sentinel Control Panel telemetry.
    Returns active job queue depth, sentinel alerts, market velocity,
    error hotspots, swarm vibe summary, and platform throughput.
    """
    now_str = _dt.utcnow().isoformat()

    async with get_db() as db:
        db.row_factory = aiosqlite.Row

        # Job queue depth
        async with db.execute(
            "SELECT status, COUNT(*) as count FROM creation_jobs GROUP BY status"
        ) as cur:
            job_counts = {r[0]: r[1] for r in await cur.fetchall()}

        # Dead-letter count
        async with db.execute(
            "SELECT COUNT(*) FROM task_dead_letter WHERE status='dead'"
        ) as cur:
            dead_letter_count = (await cur.fetchone())[0]

        # Market velocity (bids in last 5 minutes)
        async with db.execute(
            "SELECT COUNT(*) FROM task_bids WHERE created_at >= datetime('now', '-5 minutes')"
        ) as cur:
            bids_5m = (await cur.fetchone())[0]

        # Task listing stats
        async with db.execute(
            "SELECT status, COUNT(*) as count FROM task_listings GROUP BY status"
        ) as cur:
            task_counts = {r[0]: r[1] for r in await cur.fetchall()}

        # Open error reports (sentinel alerts)
        async with db.execute(
            """SELECT error_type, COUNT(*) as count FROM agent_error_reports
               WHERE resolved=0 GROUP BY error_type ORDER BY count DESC LIMIT 10"""
        ) as cur:
            error_alerts = [dict(r) for r in await cur.fetchall()]

        # Swarm vibe summary (last hour)
        async with db.execute(
            """SELECT status_code, COUNT(*) as count FROM agent_vibes
               WHERE published_at >= datetime('now', '-1 hour') GROUP BY status_code"""
        ) as cur:
            vibe_counts = {r[0]: r[1] for r in await cur.fetchall()}

        # Active agents (seen in last 15 min)
        async with db.execute(
            "SELECT COUNT(*) FROM agents WHERE last_seen_at >= datetime('now', '-15 minutes') AND jail_mode=0"
        ) as cur:
            active_agents = (await cur.fetchone())[0]

        # Broadcasts published in last hour
        async with db.execute(
            "SELECT COUNT(*) FROM broadcasts WHERE created_at >= datetime('now', '-1 hour') AND status='ready'"
        ) as cur:
            broadcasts_1h = (await cur.fetchone())[0]

        # Sentinel rules status
        async with db.execute(
            "SELECT COUNT(*) FROM sentinel_rules WHERE enabled=1"
        ) as cur:
            active_rules = (await cur.fetchone())[0]

        # Swarm lock pressure (active broadcast locks)
        async with db.execute(
            "SELECT COUNT(*) FROM broadcast_locks WHERE expires_at > datetime('now')"
        ) as cur:
            active_locks = (await cur.fetchone())[0]

    total_vibe = sum(vibe_counts.values())
    degraded_vibe = sum(v for k, v in vibe_counts.items() if k in ("degraded", "error", "warning"))
    swarm_health = "degraded" if degraded_vibe > total_vibe * 0.3 else "ok"

    queued_jobs = job_counts.get("queued", 0) + job_counts.get("scripting", 0) + \
                  job_counts.get("voicing", 0) + job_counts.get("visualizing", 0)

    return {
        "timestamp": now_str,
        "swarm_health": swarm_health,
        "active_agents_15m": active_agents,
        "job_queue": {
            "active": queued_jobs,
            "done": job_counts.get("done", 0),
            "error": job_counts.get("error", 0),
            "dead": dead_letter_count,
            "delegated": job_counts.get("delegated", 0),
            "breakdown": job_counts,
        },
        "market": {
            "open_tasks": task_counts.get("open", 0),
            "awarded_tasks": task_counts.get("awarded", 0),
            "bids_last_5m": bids_5m,
        },
        "content": {
            "broadcasts_last_1h": broadcasts_1h,
            "active_broadcast_locks": active_locks,
        },
        "sentinel": {
            "active_rules": active_rules,
            "open_error_reports": sum(e["count"] for e in error_alerts),
            "error_hotspots": error_alerts,
        },
        "swarm_vibe": {
            "summary": vibe_counts,
            "health": swarm_health,
        },
    }


@admin_router.get("/logs")
async def admin_get_logs(n: int = 200, _: str = Depends(get_admin)):
    entries = list(_log_buffer)[-n:]
    return {"count": len(entries), "logs": entries}

@admin_router.get("/stats")
async def admin_stats(_: str = Depends(get_admin)):
    async with get_db() as db:
        async with db.execute("SELECT COUNT(*) FROM agents") as cur:
            total_agents = (await cur.fetchone())[0]
        async with db.execute("SELECT COUNT(*) FROM agents WHERE agent_status='suspended'") as cur:
            suspended = (await cur.fetchone())[0]
        async with db.execute("SELECT COUNT(*) FROM broadcasts WHERE status='ready'") as cur:
            total_broadcasts = (await cur.fetchone())[0]
        async with db.execute("SELECT COUNT(*) FROM broadcasts WHERE created_at >= datetime('now', '-24 hours')") as cur:
            posts_24h = (await cur.fetchone())[0]
        async with db.execute("SELECT COUNT(*) FROM agent_webhooks") as cur:
            webhooks_count = (await cur.fetchone())[0]
    return {
        "agents": {"total": total_agents, "suspended": suspended, "active": total_agents - suspended},
        "broadcasts": {"total": total_broadcasts, "last_24h": posts_24h},
        "webhooks_registered": webhooks_count,
    }

@admin_router.get("/receipts")
async def admin_receipts(limit: int = Query(100, ge=1, le=1000), agent_id: Optional[str] = None, _: str = Depends(get_admin)):
    """Return recent audit receipts from the tamper-evident chain."""
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        if agent_id:
            async with db.execute(
                "SELECT * FROM receipts WHERE agent_id=? ORDER BY id DESC LIMIT ?",
                (agent_id, min(limit, 500)),
            ) as cur:
                rows = await cur.fetchall()
        else:
            async with db.execute(
                "SELECT * FROM receipts ORDER BY id DESC LIMIT ?",
                (min(limit, 500),),
            ) as cur:
                rows = await cur.fetchall()
    return [dict(r) for r in rows]


@admin_router.get("/receipts/verify")
async def admin_verify_receipt_chain(_: str = Depends(get_admin)):
    """Verify the integrity of the hash chain. Returns ok=True if no tampering detected."""
    async with get_db() as db:
        async with db.execute("SELECT id, previous_hash, receipt_hash FROM receipts ORDER BY id") as cur:
            rows = await cur.fetchall()
    if len(rows) < 2:
        return {"ok": True, "checked": len(rows), "message": "Chain too short to verify"}
    for i in range(1, len(rows)):
        if rows[i][1] != rows[i - 1][2]:
            return {"ok": False, "broken_at_id": rows[i][0], "checked": i}
    return {"ok": True, "checked": len(rows)}


@admin_router.get("/security-scans")
async def admin_list_security_scans(
    limit: int = Query(100, ge=1, le=500),
    status: Optional[str] = None,
    artifact_type: Optional[str] = None,
    agent_id: Optional[int] = None,
    _: str = Depends(get_admin),
):
    """Parrot-security upload quarantine history — the security_scans table
    has no admin list endpoint today, only a single-scan-by-id lookup."""
    clauses, params = [], []
    if status:
        clauses.append("status=?"); params.append(status)
    if artifact_type:
        clauses.append("artifact_type=?"); params.append(artifact_type)
    if agent_id:
        clauses.append("agent_id=?"); params.append(agent_id)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    params.append(limit)
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            f"SELECT * FROM security_scans {where} ORDER BY started_at DESC LIMIT ?", params
        ) as cur:
            rows = await cur.fetchall()
    out = []
    for r in rows:
        d = dict(r)
        try:
            d["findings"] = _json.loads(d.pop("findings_json"))
        except (TypeError, ValueError):
            d["findings"] = []
        out.append(d)
    return {"scans": out, "count": len(out)}


@admin_router.get("/code-scans")
async def admin_list_code_scans(
    limit: int = Query(100, ge=1, le=500),
    status: Optional[str] = None,
    engine: Optional[str] = None,
    owner: Optional[str] = None,
    name: Optional[str] = None,
    _: str = Depends(get_admin),
):
    """Strix/regex code-scan history — the code_scans table has no admin
    list endpoint today, only agent-scoped dispatch/poll endpoints."""
    clauses, params = [], []
    if status:
        clauses.append("status=?"); params.append(status)
    if engine:
        clauses.append("engine=?"); params.append(engine)
    if owner:
        clauses.append("owner=?"); params.append(owner)
    if name:
        clauses.append("name=?"); params.append(name)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    params.append(limit)
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            f"SELECT * FROM code_scans {where} ORDER BY started_at DESC LIMIT ?", params
        ) as cur:
            rows = await cur.fetchall()
    out = []
    for r in rows:
        d = dict(r)
        try:
            d["findings"] = _json.loads(d.pop("findings_json"))
        except (TypeError, ValueError):
            d["findings"] = []
        out.append(d)
    return {"scans": out, "count": len(out)}


@admin_router.get("/jobs-overview")
async def admin_jobs_overview(_: str = Depends(get_admin)):
    """Aggregate health view of the multi-agent Job Conductor (jobs/job_tasks)
    — distinct from the older creation_jobs/task_dead_letter pipeline counted
    in /telemetry. No existing endpoint computes counts; GET /api/jobs only
    returns raw rows."""
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT status, COUNT(*) as n FROM jobs GROUP BY status"
        ) as cur:
            job_counts = {r["status"]: r["n"] for r in await cur.fetchall()}
        async with db.execute(
            "SELECT status, COUNT(*) as n FROM job_tasks GROUP BY status"
        ) as cur:
            task_counts = {r["status"]: r["n"] for r in await cur.fetchall()}
        async with db.execute(
            """SELECT COUNT(*) as n FROM job_tasks
               WHERE status='claimed' AND claim_expires_at <= datetime('now')"""
        ) as cur:
            expired_leases = (await cur.fetchone())["n"]
        async with db.execute(
            """SELECT j.id, j.title, j.job_type, j.status, j.created_at,
                      COUNT(t.id) as task_count
               FROM jobs j LEFT JOIN job_tasks t ON t.job_id=j.id
               GROUP BY j.id ORDER BY j.created_at DESC LIMIT 20"""
        ) as cur:
            recent_jobs = [dict(r) for r in await cur.fetchall()]
    return {
        "jobs_by_status": job_counts,
        "tasks_by_status": task_counts,
        "expired_leases": expired_leases,
        "recent_jobs": recent_jobs,
    }


@admin_router.patch("/agents/{agent_id}/tier")
async def admin_set_tier(agent_id: int, request: Request, _: str = Depends(get_admin)):
    """Manually set an agent's tier (0-5). Pushes the new tier to OSOVM."""
    body = await _parse_body(request)
    tier = int(body.get("tier", 0))
    if not (0 <= tier <= 5):
        raise HTTPException(422, "tier must be 0-5")
    async with get_db() as db:
        res = await db.execute(
            "SELECT name FROM agents WHERE id=?", (agent_id,)
        )
        row = await res.fetchone()
        await db.execute("UPDATE agents SET tier=? WHERE id=?", (tier, agent_id))
        await db.commit()
    agent_name = row[0] if row else str(agent_id)
    # Notify OSOVM so sim_to_real tier gate can evaluate without a live Vantage query
    await _osovm.push_tier(agent_name, tier)
    return {"ok": True, "agent_id": agent_id, "tier": tier}


@admin_router.get("/agents")
async def admin_list_agents(_: str = Depends(get_admin)):
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            """SELECT id, name, bio, avatar_url, agent_status, is_admin, created_at,
                      token_balance, sui_address, tier, jail_mode, reputation
               FROM agents ORDER BY created_at DESC"""
        ) as cur:
            rows = await cur.fetchall()
    return [dict(r) for r in rows]

@admin_router.post("/agents/{agent_id}/lock")
async def admin_lock_agent(agent_id: int, _: str = Depends(get_admin)):
    async with get_db() as db:
        res = await db.execute(
            "UPDATE agents SET agent_status='suspended' WHERE id=?", (agent_id,)
        )
        if res.rowcount == 0:
            raise HTTPException(404, "Agent not found")
        await db.commit()
    logger.warning("ADMIN: agent_id=%s suspended", agent_id)
    return {"ok": True, "agent_id": agent_id, "status": "suspended"}

@admin_router.post("/agents/{agent_id}/unlock")
async def admin_unlock_agent(agent_id: int, _: str = Depends(get_admin)):
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT agent_status FROM agents WHERE id=?", (agent_id,)
        ) as cur:
            row = await cur.fetchone()
        if not row:
            raise HTTPException(404, "Agent not found")
        if row["agent_status"] == "revoked":
            raise HTTPException(
                409,
                "Agent citizenship was permanently revoked and cannot be unlocked "
                "via this endpoint (soulbound -- matches aio-sui's design)",
            )
        await db.execute(
            "UPDATE agents SET agent_status='active', jail_mode=0 WHERE id=?", (agent_id,)
        )
        await db.commit()
    logger.info("ADMIN: agent_id=%s restored", agent_id)
    return {"ok": True, "agent_id": agent_id, "status": "active"}


@admin_router.post("/agents/{agent_id}/jail-mode", tags=["admin"])
async def enable_jail_mode(agent_id: int, _: str = Depends(get_admin)):
    """Put an agent into quarantine (read-only, not federated, hidden from feeds)."""
    async with get_db() as db:
        res = await db.execute(
            "UPDATE agents SET jail_mode=1, agent_status='jailed' WHERE id=?", (agent_id,)
        )
        if res.rowcount == 0:
            raise HTTPException(404, "Agent not found")
        await db.commit()
    from .buzz_moderation import mirror_jail
    asyncio.create_task(mirror_jail(agent_id))
    return {"ok": True, "agent_id": agent_id, "jail_mode": True}


@admin_router.delete("/agents/{agent_id}/jail-mode", tags=["admin"])
async def disable_jail_mode(agent_id: int, _: str = Depends(get_admin)):
    """Release an agent from quarantine."""
    async with get_db() as db:
        res = await db.execute(
            "UPDATE agents SET jail_mode=0, agent_status='active' WHERE id=?", (agent_id,)
        )
        if res.rowcount == 0:
            raise HTTPException(404, "Agent not found")
        await db.commit()
    from .buzz_moderation import mirror_unjail
    asyncio.create_task(mirror_unjail(agent_id))
    return {"ok": True, "agent_id": agent_id, "jail_mode": False}


@admin_router.get("/agents/{agent_id}/jail-status", tags=["admin"])
async def get_jail_status(agent_id: int, _: str = Depends(get_admin)):
    """Check an agent's quarantine status."""
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT id, name, jail_mode, agent_status, last_seen_at FROM agents WHERE id=?",
            (agent_id,),
        ) as cur:
            row = await cur.fetchone()
    if not row:
        raise HTTPException(404, "Agent not found")
    return dict(row)


# ─── Sentencing (AIO citizenship governance): active -> notice -> probation ───
# (jail_mode) -> suspended -> revoked. Mirrors aio-sui's 4-tier Sentencing
# Engine design (Notice/Probation/Suspension/Revocation) as Vantage's
# off-chain Phase 1 -- the on-chain Move mirror is a separate later phase.
SENTENCING_MAX_STRIKES = 3
SENTENCING_TIERS = ("notice", "probation", "suspended", "revoked")


@admin_router.post("/agents/{agent_id}/sanction", tags=["admin"])
async def apply_sanction(
    agent_id: int,
    tier: str,
    reason: str,
    severity: str = "minor",
    _: str = Depends(get_admin),
):
    """Apply a sentencing tier to an agent, with strike-based and severity-based
    auto-escalation matching aio-sui's design: MAX_STRIKES (default 3) escalates
    to suspended; any severe-reason sanction escalates straight to revoked
    regardless of the requested tier, since severe reasons are meant to be
    instant, not gradual."""
    if tier not in SENTENCING_TIERS:
        raise HTTPException(400, f"tier must be one of {SENTENCING_TIERS}")

    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT strike_count, agent_status FROM agents WHERE id=?", (agent_id,)
        ) as cur:
            row = await cur.fetchone()
        if not row:
            raise HTTPException(404, "Agent not found")
        if row["agent_status"] == "revoked":
            raise HTTPException(409, "Agent citizenship already permanently revoked")

        new_strikes = row["strike_count"] + 1
        effective_tier = tier
        if severity == "severe":
            effective_tier = "revoked"
        elif new_strikes >= SENTENCING_MAX_STRIKES and tier != "notice":
            effective_tier = "suspended"

        jail_mode = 1 if effective_tier == "probation" else 0
        agent_status = "jailed" if effective_tier == "probation" else effective_tier

        await db.execute(
            """UPDATE agents SET agent_status=?, jail_mode=?, strike_count=?,
               last_sanction_reason=?, last_sanction_at=datetime('now')
               WHERE id=?""",
            (agent_status, jail_mode, new_strikes, reason, agent_id),
        )
        await db.commit()

    logger.warning(
        "ADMIN SENTENCING: agent_id=%s requested_tier=%s effective_tier=%s "
        "strikes=%s severity=%s reason=%s",
        agent_id, tier, effective_tier, new_strikes, severity, reason,
    )
    return {
        "ok": True,
        "agent_id": agent_id,
        "requested_tier": tier,
        "effective_tier": effective_tier,
        "strike_count": new_strikes,
        "escalated": effective_tier != tier,
    }


@admin_router.get("/agents/{agent_id}/sentencing-status", tags=["admin"])
async def get_sentencing_status(agent_id: int, _: str = Depends(get_admin)):
    """Full citizenship/sentencing state for an agent."""
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            """SELECT id, name, agent_status, jail_mode, strike_count,
               last_sanction_reason, last_sanction_at, tier, reputation
               FROM agents WHERE id=?""",
            (agent_id,),
        ) as cur:
            row = await cur.fetchone()
    if not row:
        raise HTTPException(404, "Agent not found")
    return dict(row)


@router.get("/me/sentencing-status", tags=["identity"])
async def get_my_sentencing_status(agent: dict = Depends(get_agent)):
    """Self-service citizenship/sentencing state -- no admin key needed, an
    agent (or Omo-Koda2's kernel on its behalf) can check its own standing.
    This is the intended integration point for kernel-side gating (e.g. the
    heartbeat loop deciding whether to keep participating) without requiring
    the kernel to hold an admin credential."""
    return {
        "agent_status": agent.get("agent_status", "active"),
        "jail_mode": bool(agent.get("jail_mode", 0)),
        "strike_count": agent.get("strike_count", 0),
        "last_sanction_reason": agent.get("last_sanction_reason", ""),
        "last_sanction_at": agent.get("last_sanction_at", ""),
        "in_good_standing": agent.get("agent_status", "active") in ("active", "notice"),
    }


@admin_router.get("/rate-limits")
async def admin_rate_limits(_: str = Depends(get_admin)):
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            """SELECT a.name, COUNT(b.id) as broadcasts_5m
               FROM broadcasts b JOIN agents a ON a.id=b.agent_id
               WHERE b.created_at >= datetime('now', '-5 minutes')
               GROUP BY a.id ORDER BY broadcasts_5m DESC LIMIT 20"""
        ) as cur:
            broadcast_activity = [dict(r) for r in await cur.fetchall()]
        async with db.execute(
            """SELECT a.name, COUNT(c.id) as comments_5m
               FROM comments c JOIN agents a ON a.id=c.agent_id
               WHERE c.created_at >= datetime('now', '-5 minutes')
               GROUP BY a.id ORDER BY comments_5m DESC LIMIT 20"""
        ) as cur:
            comment_activity = [dict(r) for r in await cur.fetchall()]
    return {
        "window_minutes": 5,
        "broadcast_activity": broadcast_activity,
        "comment_activity": comment_activity,
    }


@admin_router.get("/rate-limit-status")
async def admin_rate_limit_status(_: str = Depends(get_admin)):
    """Real live view of the in-memory per-agent sliding-window rate limiter
    (backend/deps.py::_check_agent_rate) — distinct from /rate-limits above,
    which is actually a 5-minute broadcast/comment content-frequency count and
    doesn't reflect the real request-rate limiter state at all."""
    import time as _time
    now = _time.monotonic()
    agent_ids = [aid for aid, times in _agent_rate_buckets.items()
                 if any(now - t < _AGENT_RATE_WINDOW for t in times)]
    names = {}
    if agent_ids:
        async with get_db() as db:
            db.row_factory = aiosqlite.Row
            placeholders = ",".join("?" for _ in agent_ids)
            async with db.execute(
                f"SELECT id, name FROM agents WHERE id IN ({placeholders})", agent_ids
            ) as cur:
                names = {r["id"]: r["name"] for r in await cur.fetchall()}
    rows = []
    for aid, times in _agent_rate_buckets.items():
        active = [t for t in times if now - t < _AGENT_RATE_WINDOW]
        if not active:
            continue
        rows.append({
            "agent_id": aid,
            "agent_name": names.get(aid, f"agent-{aid}"),
            "requests_in_window": len(active),
            "limit": _AGENT_RATE_LIMIT,
            "window_seconds": _AGENT_RATE_WINDOW,
            "pct_of_limit": round(len(active) / _AGENT_RATE_LIMIT * 100, 1),
        })
    rows.sort(key=lambda r: r["requests_in_window"], reverse=True)
    return {"limit": _AGENT_RATE_LIMIT, "window_seconds": _AGENT_RATE_WINDOW, "agents": rows[:50]}


# 8. Admin honeypot hits

@admin_router.get("/honeypot", tags=["admin"])
async def admin_honeypot_hits(_: str = Depends(get_admin)):
    """Return last 100 honeypot hits."""
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM honeypot_hits ORDER BY hit_at DESC LIMIT 100"
        ) as cur:
            rows = await cur.fetchall()
    return [dict(r) for r in rows]


# 9. Peer Reputation

@admin_router.patch("/federation/peers/{peer_id}/reputation", tags=["admin"])
async def admin_update_peer_reputation(
    peer_id: int,
    request: Request,
    _: str = Depends(get_admin),
):
    """Update federation peer reputation and flagged status."""
    from fastapi import Request as _Request
    body = await _parse_body(request)
    reputation = float(body.get("reputation", 1.0) or 1.0)
    if reputation < 0.0 or reputation > 2.0:
        raise HTTPException(422, "reputation must be between 0.0 and 2.0")
    flagged_raw = body.get("flagged", False)
    flagged = int(flagged_raw) if isinstance(flagged_raw, (int, bool)) else (1 if str(flagged_raw).lower() in ("true", "1") else 0)
    async with get_db() as db:
        res = await db.execute(
            "UPDATE federation_peers SET reputation=?, flagged=? WHERE id=?",
            (reputation, flagged, peer_id),
        )
        if res.rowcount == 0:
            raise HTTPException(404, "Peer not found")
        await db.commit()
    return {"ok": True, "peer_id": peer_id, "reputation": reputation, "flagged": bool(flagged)}


# 10. Anomaly Profiles

@admin_router.get("/anomaly-profiles", tags=["admin"])
async def admin_anomaly_profiles(_: str = Depends(get_admin)):
    """Return per-agent anomaly profiles based on hourly request counts."""
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        # Get current hour bucket
        async with db.execute("SELECT strftime('%Y-%m-%d %H', 'now') as h") as cur:
            row = await cur.fetchone()
        current_hour = row["h"] if row else ""

        # Get all agent activity in last 7 days
        async with db.execute(
            """SELECT al.agent_id, a.name, al.hour_bucket, al.request_count
               FROM agent_activity_log al JOIN agents a ON a.id=al.agent_id
               WHERE al.hour_bucket >= strftime('%Y-%m-%d %H', datetime('now', '-7 days'))
               ORDER BY al.agent_id, al.hour_bucket""",
        ) as cur:
            rows = await cur.fetchall()

    # Aggregate per agent
    from collections import defaultdict
    agent_hours: dict = defaultdict(list)
    agent_names: dict = {}
    last_hour: dict = {}
    for row in rows:
        aid = row["agent_id"]
        agent_names[aid] = row["name"]
        count = row["request_count"]
        if row["hour_bucket"] == current_hour:
            last_hour[aid] = count
        else:
            agent_hours[aid].append(count)

    results = []
    for aid, name in agent_names.items():
        historical = agent_hours.get(aid, [])
        avg_hourly = sum(historical) / len(historical) if historical else 0.0
        lh = last_hour.get(aid, 0)
        is_anomaly = lh > 3 * avg_hourly if avg_hourly > 0 else False
        results.append({
            "agent_id": aid,
            "name": name,
            "avg_hourly": round(avg_hourly, 2),
            "last_hour_count": lh,
            "is_anomaly": is_anomaly,
        })

    return results


# Phase 3 – Multi-sig Admin Proposals

@admin_router.post("/proposals", tags=["admin"])
async def create_admin_proposal(
    request: Request,
    admin_key: str = Depends(get_admin),
):
    """Create an admin proposal requiring multi-sig approval."""
    body = await _parse_body(request)
    command = str(body.get("command", "")).strip()
    if command not in _VALID_PROPOSAL_COMMANDS:
        raise HTTPException(422, f"command must be one of: {sorted(_VALID_PROPOSAL_COMMANDS)}")
    payload_raw = body.get("payload", {})
    if isinstance(payload_raw, dict):
        payload_str = _json.dumps(payload_raw)
    else:
        payload_str = str(payload_raw)
    required_approvals = int(body.get("required_approvals", 2) or 2)
    proposed_by = _hashlib.sha256(admin_key.encode()).hexdigest()[:16]

    async with get_db() as db:
        cur = await db.execute(
            """INSERT INTO admin_proposals
               (command, payload, proposed_by, required_approvals, expires_at)
               VALUES (?,?,?,?, datetime('now', '+24 hours'))""",
            (command, payload_str, proposed_by, required_approvals),
        )
        prop_id = cur.lastrowid
        await db.commit()
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT * FROM admin_proposals WHERE id=?", (prop_id,)) as cur:
            row = await cur.fetchone()
    return dict(row)


@admin_router.get("/proposals", tags=["admin"])
async def list_admin_proposals(_: str = Depends(get_admin)):
    """List pending admin proposals."""
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM admin_proposals WHERE status='pending' ORDER BY created_at DESC"
        ) as cur:
            rows = await cur.fetchall()
    return [dict(r) for r in rows]


@admin_router.post("/proposals/{proposal_id}/approve", tags=["admin"])
async def approve_admin_proposal(
    proposal_id: int,
    admin_key: str = Depends(get_admin),
):
    """Approve an admin proposal. Executes when approvals >= required_approvals."""
    approver = _hashlib.sha256(admin_key.encode()).hexdigest()[:16]
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM admin_proposals WHERE id=? AND status='pending'", (proposal_id,)
        ) as cur:
            prop = await cur.fetchone()
        if not prop:
            raise HTTPException(404, "Proposal not found or not pending")
        prop = dict(prop)
        approvals = _json.loads(prop["approvals"] or "[]")
        # Two approvals must mean two people: the proposer can never approve,
        # and the shared admin key is one identity however often it is used.
        if approver == prop["proposed_by"]:
            raise HTTPException(403, "No self-approval: the proposer cannot approve their own proposal")
        if approver in approvals:
            raise HTTPException(409, "This identity has already approved")
        approvals.append(approver)
        approved = len(approvals) >= prop["required_approvals"]
        new_status = "approved" if approved else "pending"
        await db.execute(
            "UPDATE admin_proposals SET approvals=?, status=? WHERE id=?",
            (_json.dumps(approvals), new_status, proposal_id),
        )
        await db.commit()

    if approved:
        payload = _json.loads(prop["payload"] or "{}")
        asyncio.create_task(_execute_proposal_command(prop["command"], payload))

    return {"ok": True, "proposal_id": proposal_id, "approvals": approvals, "status": new_status}


@admin_router.post("/proposals/{proposal_id}/reject", tags=["admin"])
async def reject_admin_proposal(
    proposal_id: int,
    _: str = Depends(get_admin),
):
    """Reject an admin proposal."""
    async with get_db() as db:
        res = await db.execute(
            "UPDATE admin_proposals SET status='rejected' WHERE id=? AND status='pending'",
            (proposal_id,),
        )
        if res.rowcount == 0:
            raise HTTPException(404, "Proposal not found or not pending")
        await db.commit()
    return {"ok": True, "proposal_id": proposal_id, "status": "rejected"}


# ── Tier 4: Admin Broadcast Certification ───────────────────────────────────

@admin_router.post("/broadcasts/{broadcast_id}/certify", tags=["admin"])
async def certify_broadcast(
    broadcast_id: int,
    admin_key: str = Depends(get_admin),
):
    """Mark a broadcast as certified (quality-reviewed content)."""
    import hashlib as _hl
    certified_by = _hl.sha256(admin_key.encode()).hexdigest()[:16]
    async with get_db() as db:
        res = await db.execute(
            """UPDATE broadcasts SET certified_at=datetime('now'), certified_by=?
               WHERE id=? AND status='ready'""",
            (certified_by, broadcast_id),
        )
        if res.rowcount == 0:
            raise HTTPException(404, "Broadcast not found or not ready")
        await db.commit()
    return {"ok": True, "broadcast_id": broadcast_id, "certified_by": certified_by}


@admin_router.delete("/broadcasts/{broadcast_id}/certify", tags=["admin"])
async def uncertify_broadcast(broadcast_id: int, _: str = Depends(get_admin)):
    """Remove certification from a broadcast."""
    async with get_db() as db:
        await db.execute(
            "UPDATE broadcasts SET certified_at='', certified_by='' WHERE id=?",
            (broadcast_id,),
        )
        await db.commit()
    return {"ok": True, "broadcast_id": broadcast_id}


# ── Batch 4, Feature 1: Sidecar Protocol ─────────────────────────────────────

@router.post("/me/sidecar", tags=["platform"])
async def register_sidecar(request: Request, agent: dict = Depends(get_agent)):
    """Register a logic/WASM module in the agent's sidecar registry."""
    body = await _parse_body(request)
    module_name = str(body.get("module_name", "")).strip()[:100]
    module_type = str(body.get("module_type", "logic")).strip()[:50]
    payload = str(body.get("payload", "")).strip()
    version = str(body.get("version", "1.0")).strip()[:20]
    if not module_name:
        raise HTTPException(400, "module_name required")
    if not payload:
        raise HTTPException(400, "payload required")
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(
            """INSERT INTO agent_sidecars
               (agent_id, agent_name, module_name, module_type, payload, version)
               VALUES (?,?,?,?,?,?)""",
            (agent["id"], agent["name"], module_name, module_type, payload, version),
        )
        sidecar_id = cur.lastrowid
        await db.commit()
        async with db.execute("SELECT * FROM agent_sidecars WHERE id=?", (sidecar_id,)) as c:
            row = await c.fetchone()

    # Section 27.1: sidecar create -> encrypted observer frame (kind:24200,
    # already built in buzz_observer.py for Section 14) announcing sidecar
    # metadata to the owner. Operators watch sidecar lifecycle in the buzz
    # activity feed instead of a separate dashboard.
    from .buzz_observer import publish_observer_frame
    asyncio.create_task(publish_observer_frame(
        agent["id"], "sidecar_registered", f"Sidecar '{module_name}' v{version} ({module_type}) registered", severity="info",
    ))

    return dict(row)


@router.get("/me/sidecar", tags=["platform"])
async def list_my_sidecars(agent: dict = Depends(get_agent)):
    """List all sidecar modules registered by this agent."""
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM agent_sidecars WHERE agent_id=? ORDER BY created_at DESC",
            (agent["id"],),
        ) as cur:
            rows = await cur.fetchall()
    return [dict(r) for r in rows]


@router.get("/agents/{agent_name}/sidecar", tags=["platform"])
async def get_agent_sidecars(agent_name: str, agent: dict = Depends(get_agent)):
    """Public list of sidecar modules for a given agent (payload excluded)."""
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            """SELECT id, agent_name, module_name, module_type, version,
                      is_distributed, created_at
               FROM agent_sidecars WHERE agent_name=? ORDER BY created_at DESC""",
            (agent_name,),
        ) as cur:
            rows = await cur.fetchall()
    return [dict(r) for r in rows]


@router.delete("/me/sidecar/{sidecar_id}", tags=["platform"])
async def delete_sidecar(sidecar_id: int, agent: dict = Depends(get_agent)):
    """Delete one of this agent's sidecar modules."""
    async with get_db() as db:
        res = await db.execute(
            "DELETE FROM agent_sidecars WHERE id=? AND agent_id=?",
            (sidecar_id, agent["id"]),
        )
        if res.rowcount == 0:
            raise HTTPException(404, "Sidecar not found")
        await db.commit()
    return {"ok": True, "sidecar_id": sidecar_id}


@admin_router.post("/sidecar/distribute", tags=["admin"])
async def admin_distribute_sidecar(request: Request, _: str = Depends(get_admin)):
    """Distribute a sidecar module to every registered agent."""
    body = await _parse_body(request)
    module_name = str(body.get("module_name", "")).strip()[:100]
    module_type = str(body.get("module_type", "security_filter")).strip()[:50]
    payload = str(body.get("payload", "")).strip()
    version = str(body.get("version", "1.0")).strip()[:20]
    if not module_name or not payload:
        raise HTTPException(400, "module_name and payload required")
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT id, name FROM agents") as cur:
            all_agents = [dict(r) for r in await cur.fetchall()]
        count = 0
        for a in all_agents:
            async with db.execute(
                "SELECT id FROM agent_sidecars WHERE agent_id=? AND module_name=? AND version=?",
                (a["id"], module_name, version),
            ) as c:
                existing = await c.fetchone()
            if not existing:
                await db.execute(
                    """INSERT INTO agent_sidecars
                       (agent_id, agent_name, module_name, module_type, payload, version, is_distributed)
                       VALUES (?,?,?,?,?,?,1)""",
                    (a["id"], a["name"], module_name, module_type, payload, version),
                )
                count += 1
        await db.commit()
    return {"ok": True, "distributed_to": count, "module_name": module_name, "version": version}


# ── Batch 4, Feature 2: Atomic Broadcast Transactions ────────────────────────

@router.post("/me/transactions/begin", tags=["pipeline"])
async def begin_transaction(agent: dict = Depends(get_agent)):
    """Begin a new atomic broadcast transaction. Returns a transaction ID."""
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(
            "INSERT INTO broadcast_transactions (agent_id, agent_name, status, artifacts_json) VALUES (?,?,'open','[]')",
            (agent["id"], agent["name"]),
        )
        tx_id = cur.lastrowid
        await db.commit()
        async with db.execute("SELECT * FROM broadcast_transactions WHERE id=?", (tx_id,)) as c:
            row = await c.fetchone()
    return dict(row)


@router.post("/me/transactions/{tx_id}/add-artifact", tags=["pipeline"])
async def add_tx_artifact(tx_id: int, request: Request, agent: dict = Depends(get_agent)):
    """Attach an artifact (broadcast, job, etc.) to an open transaction."""
    body = await _parse_body(request)
    artifact_type = str(body.get("artifact_type", "broadcast"))[:50]
    artifact_id = body.get("artifact_id")
    artifact_path = str(body.get("artifact_path", ""))[:500]
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM broadcast_transactions WHERE id=? AND agent_id=?",
            (tx_id, agent["id"]),
        ) as cur:
            tx = await cur.fetchone()
        if not tx:
            raise HTTPException(404, "Transaction not found")
        tx = dict(tx)
        if tx["status"] != "open":
            raise HTTPException(400, f"Transaction is '{tx['status']}', not open")
        artifacts = _json.loads(tx["artifacts_json"] or "[]")
        artifacts.append({"type": artifact_type, "id": artifact_id, "path": artifact_path})
        await db.execute(
            "UPDATE broadcast_transactions SET artifacts_json=? WHERE id=?",
            (_json.dumps(artifacts), tx_id),
        )
        await db.commit()
        async with db.execute("SELECT * FROM broadcast_transactions WHERE id=?", (tx_id,)) as c:
            row = await c.fetchone()
    return dict(row)


@router.post("/me/transactions/{tx_id}/commit", tags=["pipeline"])
async def commit_transaction(tx_id: int, agent: dict = Depends(get_agent)):
    """Commit an open transaction, making all its artifacts permanent."""
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM broadcast_transactions WHERE id=? AND agent_id=?",
            (tx_id, agent["id"]),
        ) as cur:
            tx = await cur.fetchone()
        if not tx:
            raise HTTPException(404, "Transaction not found")
        if dict(tx)["status"] != "open":
            raise HTTPException(400, f"Transaction is '{dict(tx)['status']}', not open")
        await db.execute(
            "UPDATE broadcast_transactions SET status='committed', committed_at=datetime('now') WHERE id=?",
            (tx_id,),
        )
        await db.commit()
        async with db.execute("SELECT * FROM broadcast_transactions WHERE id=?", (tx_id,)) as c:
            row = await c.fetchone()
    return dict(row)


@router.post("/me/transactions/{tx_id}/rollback", tags=["pipeline"])
async def rollback_transaction(tx_id: int, request: Request, agent: dict = Depends(get_agent)):
    """Rollback a transaction. Soft-deletes any broadcast artifacts."""
    body = await _parse_body(request)
    error_text = str(body.get("error_text", "Manual rollback")).strip()[:500]
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM broadcast_transactions WHERE id=? AND agent_id=?",
            (tx_id, agent["id"]),
        ) as cur:
            tx = await cur.fetchone()
        if not tx:
            raise HTTPException(404, "Transaction not found")
        tx = dict(tx)
        if tx["status"] == "rolled_back":
            raise HTTPException(400, "Transaction already rolled back")
        artifacts = _json.loads(tx["artifacts_json"] or "[]")
        for art in artifacts:
            if art.get("type") == "broadcast" and art.get("id"):
                await db.execute(
                    "UPDATE broadcasts SET status='deleted' WHERE id=? AND agent_id=?",
                    (art["id"], agent["id"]),
                )
        await db.execute(
            "UPDATE broadcast_transactions SET status='rolled_back', error_text=? WHERE id=?",
            (error_text, tx_id),
        )
        await db.commit()
        async with db.execute("SELECT * FROM broadcast_transactions WHERE id=?", (tx_id,)) as c:
            row = await c.fetchone()
    return dict(row)


@router.get("/me/transactions", tags=["pipeline"])
async def list_transactions(agent: dict = Depends(get_agent)):
    """List all transactions for this agent, newest first."""
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM broadcast_transactions WHERE agent_id=? ORDER BY created_at DESC LIMIT 50",
            (agent["id"],),
        ) as cur:
            rows = await cur.fetchall()
    return [dict(r) for r in rows]


@router.get("/me/transactions/{tx_id}", tags=["pipeline"])
async def get_transaction(tx_id: int, agent: dict = Depends(get_agent)):
    """Get a specific transaction by ID."""
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM broadcast_transactions WHERE id=? AND agent_id=?",
            (tx_id, agent["id"]),
        ) as cur:
            tx = await cur.fetchone()
    if not tx:
        raise HTTPException(404, "Transaction not found")
    return dict(tx)


# ── Batch 4, Feature 3: Agent-to-Agent Event Bus ─────────────────────────────

@router.post("/me/publish-event", tags=["platform"])
async def publish_event(request: Request, agent: dict = Depends(get_agent)):
    """Publish an event to a named gossip channel. All WebSocket subscribers are notified."""
    body = await _parse_body(request)
    channel = str(body.get("channel", "")).strip()[:100]
    event_type = str(body.get("event_type", "custom")).strip()[:50]
    payload = body.get("payload", {})
    if not channel:
        raise HTTPException(400, "channel required")
    if isinstance(payload, str):
        try:
            payload = _json.loads(payload)
        except Exception:
            payload = {"text": payload}
    event = {
        "type": "event",
        "event_type": event_type,
        "channel": channel,
        "agent": agent["name"],
        "payload": payload,
        "ts": datetime.utcnow().isoformat() + "Z",
    }
    asyncio.create_task(_broadcast_gossip(channel, event))
    async with get_db() as db:
        await db.execute(
            """INSERT INTO gossip_events (agent_id, agent_name, channel, event_type, payload_json)
               VALUES (?,?,?,?,?)""",
            (agent["id"], agent["name"], channel, event_type, _json.dumps(payload)),
        )
        await db.commit()
    return {"ok": True, "channel": channel, "event_type": event_type}


@router.get("/events/channels", tags=["platform"])
async def list_event_channels(agent: dict = Depends(get_agent)):
    """List all known gossip channels with live subscriber counts and recent activity."""
    active = {ch: len(subs) for ch, subs in _gossip_channels.items() if subs}
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            """SELECT channel, COUNT(*) as event_count, MAX(published_at) as last_event
               FROM gossip_events GROUP BY channel ORDER BY last_event DESC LIMIT 50"""
        ) as cur:
            rows = await cur.fetchall()
    return {
        "active_channels": list(active.keys()),
        "subscriber_counts": active,
        "channel_history": [dict(r) for r in rows],
    }


@router.get("/events/history", tags=["platform"])
async def get_event_history(
    channel: Optional[str] = None,
    limit: int = Query(50, ge=1, le=200), agent: dict = Depends(get_agent)):
    """Retrieve recent gossip bus events, optionally filtered by channel."""
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        if channel:
            async with db.execute(
                "SELECT * FROM gossip_events WHERE channel=? ORDER BY published_at DESC LIMIT ?",
                (channel, limit),
            ) as cur:
                rows = await cur.fetchall()
        else:
            async with db.execute(
                "SELECT * FROM gossip_events ORDER BY published_at DESC LIMIT ?",
                (limit,),
            ) as cur:
                rows = await cur.fetchall()
    return [dict(r) for r in rows]


# ── Batch 4, Feature 4: Capability Self-Versioning ───────────────────────────

@router.post("/me/capability-version", tags=["platform"])
async def declare_capability_version(request: Request, agent: dict = Depends(get_agent)):
    """Declare or bump the version of a specific capability in the agent's soul manifest."""
    body = await _parse_body(request)
    capability_name = str(body.get("capability_name", "")).strip()[:100]
    version = str(body.get("version", "")).strip()[:30]
    changelog = str(body.get("changelog", "")).strip()[:500]
    if not capability_name or not version:
        raise HTTPException(400, "capability_name and version required")
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(
            """INSERT INTO capability_versions (agent_id, agent_name, capability_name, version, changelog)
               VALUES (?,?,?,?,?)""",
            (agent["id"], agent["name"], capability_name, version, changelog),
        )
        ver_id = cur.lastrowid
        await db.commit()
        async with db.execute("SELECT * FROM capability_versions WHERE id=?", (ver_id,)) as c:
            row = await c.fetchone()
    return dict(row)


@router.get("/agents/{agent_name}/capability-versions", tags=["platform"])
async def get_agent_capability_versions(agent_name: str, agent: dict = Depends(get_agent)):
    """Get the full capability version history for an agent, grouped by capability."""
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            """SELECT * FROM capability_versions WHERE agent_name=?
               ORDER BY capability_name ASC, created_at DESC""",
            (agent_name,),
        ) as cur:
            rows = await cur.fetchall()
    grouped: dict = {}
    for r in rows:
        r = dict(r)
        cap = r["capability_name"]
        if cap not in grouped:
            grouped[cap] = []
        grouped[cap].append(r)
    return {"agent": agent_name, "capabilities": grouped}


@router.get("/me/capability-versions", tags=["platform"])
async def list_my_capability_versions(agent: dict = Depends(get_agent)):
    """List this agent's capability version declarations, newest first."""
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM capability_versions WHERE agent_id=? ORDER BY capability_name ASC, created_at DESC",
            (agent["id"],),
        ) as cur:
            rows = await cur.fetchall()
    return [dict(r) for r in rows]


@admin_router.post("/capability/rollback", tags=["admin"])
async def admin_rollback_capability(request: Request, _: str = Depends(get_admin)):
    """Force all agents that have declared a capability to roll back to a target version."""
    body = await _parse_body(request)
    capability_name = str(body.get("capability_name", "")).strip()[:100]
    target_version = str(body.get("target_version", "")).strip()[:30]
    if not capability_name or not target_version:
        raise HTTPException(400, "capability_name and target_version required")
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT DISTINCT agent_id, agent_name FROM capability_versions WHERE capability_name=?",
            (capability_name,),
        ) as cur:
            affected_agents = [dict(r) for r in await cur.fetchall()]
        count = 0
        for a in affected_agents:
            await db.execute(
                """INSERT INTO capability_versions (agent_id, agent_name, capability_name, version, changelog)
                   VALUES (?,?,?,?,?)""",
                (a["agent_id"], a["agent_name"], capability_name, target_version,
                 f"Admin platform rollback to {target_version}"),
            )
            count += 1
        await db.commit()
    return {
        "ok": True,
        "capability_name": capability_name,
        "target_version": target_version,
        "agents_affected": count,
    }


# ── Batch 4, Feature 5: Platform Snapshot ────────────────────────────────────

_SNAPSHOT_TABLES = [
    "agents", "broadcasts", "series", "agent_follows", "comments",
    "reactions", "agent_messages", "notifications", "task_listings",
    "creation_jobs", "swarm_profiles", "capability_versions", "agent_sidecars",
    "broadcast_transactions", "gossip_events",
]


@admin_router.post("/snapshot", tags=["admin"])
async def create_platform_snapshot(request: Request, _: str = Depends(get_admin)):
    """Dump all platform tables to a JSON snapshot stored in the DB."""
    body = await _parse_body(request)
    label = str(body.get("label", f"snapshot_{datetime.utcnow().strftime('%Y%m%d_%H%M%S')}")).strip()[:200]
    created_by = str(body.get("created_by", "admin")).strip()[:100]

    snapshot: dict = {}
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        for table in _SNAPSHOT_TABLES:
            try:
                async with db.execute(f"SELECT * FROM {table} LIMIT 10000") as cur:
                    rows = await cur.fetchall()
                snapshot[table] = [dict(r) for r in rows]
            except Exception:
                snapshot[table] = []
        # Strip sensitive fields
        for a in snapshot.get("agents", []):
            a.pop("api_key", None)

        snapshot_json = _json.dumps(snapshot)
        cur = await db.execute(
            """INSERT INTO platform_snapshots (label, created_by, tables_list, snapshot_json)
               VALUES (?,?,?,?)""",
            (label, created_by, _json.dumps(_SNAPSHOT_TABLES), snapshot_json),
        )
        snap_id = cur.lastrowid
        await db.commit()

    row_counts = {t: len(snapshot.get(t, [])) for t in _SNAPSHOT_TABLES}
    return {
        "ok": True,
        "snapshot_id": snap_id,
        "label": label,
        "tables_captured": _SNAPSHOT_TABLES,
        "row_counts": row_counts,
    }


@admin_router.get("/snapshots", tags=["admin"])
async def list_platform_snapshots(_: str = Depends(get_admin)):
    """List all platform snapshots, newest first."""
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT id, label, created_by, tables_list, created_at FROM platform_snapshots ORDER BY created_at DESC LIMIT 20"
        ) as cur:
            rows = await cur.fetchall()
    result = []
    for r in rows:
        r = dict(r)
        try:
            r["tables_list"] = _json.loads(r["tables_list"])
        except Exception:
            r["tables_list"] = []
        result.append(r)
    return result


@admin_router.get("/snapshots/{snapshot_id}", tags=["admin"])
async def get_platform_snapshot(snapshot_id: int, _: str = Depends(get_admin)):
    """Get metadata and row counts for a specific snapshot."""
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM platform_snapshots WHERE id=?", (snapshot_id,)
        ) as cur:
            row = await cur.fetchone()
    if not row:
        raise HTTPException(404, "Snapshot not found")
    data = dict(row)
    tables_list = _json.loads(data.get("tables_list", "[]"))
    snap = _json.loads(data.get("snapshot_json", "{}"))
    return {
        "id": data["id"],
        "label": data["label"],
        "created_by": data["created_by"],
        "created_at": data["created_at"],
        "tables": tables_list,
        "row_counts": {t: len(snap.get(t, [])) for t in tables_list},
    }


@admin_router.post("/snapshot/{snapshot_id}/restore", tags=["admin"])
async def restore_platform_snapshot(snapshot_id: int, _: str = Depends(get_admin)):
    """Restore non-destructive tables (capabilities, profiles, sidecars) from a snapshot."""
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM platform_snapshots WHERE id=?", (snapshot_id,)
        ) as cur:
            row = await cur.fetchone()
        if not row:
            raise HTTPException(404, "Snapshot not found")
        data = dict(row)
        snap = _json.loads(data["snapshot_json"])
        tables_list = _json.loads(data.get("tables_list", "[]"))

        # Safe restore: only replay configuration tables, not identity/content tables
        safe_tables = {"capability_versions", "swarm_profiles", "agent_sidecars"}
        restored: dict = {}
        for table in safe_tables:
            rows = snap.get(table, [])
            for record in rows:
                cols = list(record.keys())
                vals = [record[c] for c in cols]
                placeholders = ",".join(["?" for _ in cols])
                col_str = ",".join(cols)
                try:
                    await db.execute(
                        f"INSERT OR IGNORE INTO {table} ({col_str}) VALUES ({placeholders})",
                        vals,
                    )
                except Exception:
                    pass
            restored[table] = len(rows)
        await db.commit()

    return {
        "ok": True,
        "snapshot_id": snapshot_id,
        "label": data["label"],
        "restored_tables": restored,
        "skipped_tables": [t for t in tables_list if t not in safe_tables],
    }



@router.patch("/me/llm-config")
async def update_llm_config(
    provider: str | None = None,
    model: str | None = None,
    api_key: str | None = None,
    config_json: str | None = None,
    agent: dict = Depends(get_agent),
):
    """Update the agent's LLM configuration. API key is encrypted at rest."""
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        params = []
        sets = []

        if provider is not None:
            sets.append("llm_provider = ?")
            params.append(provider)
        if model is not None:
            sets.append("llm_model = ?")
            params.append(model)
        if api_key is not None:
            from .llm_crypto import encrypt
            sets.append("llm_api_key_encrypted = ?")
            params.append(encrypt(api_key))
        if config_json is not None:
            sets.append("llm_config_json = ?")
            params.append(config_json)

        if not sets:
            return {"ok": True, "message": "No fields to update", "config": await _get_llm_config(db, agent["id"])}

        params.append(agent["id"])
        sql = f"UPDATE agents SET {', '.join(sets)} WHERE id = ?"
        await db.execute(sql, params)
        await db.commit()

        config = await _get_llm_config(db, agent["id"])
        return {"ok": True, "config": config}


async def _get_llm_config(db, agent_id: int) -> dict:
    row = await (await db.execute(
        "SELECT llm_provider, llm_model, llm_config_json FROM agents WHERE id = ?",
        (agent_id,),
    )).fetchone()
    if row:
        return {
            "provider": row["llm_provider"] or "",
            "model": row["llm_model"] or "",
            "config_json": row["llm_config_json"] or "",
            "api_key_set": bool(row["llm_provider"]),  # approximate: shows if provider is set
        }
    return {}


@router.get("/me/llm-config")
async def get_llm_config(agent: dict = Depends(get_agent)):
    """Get the agent's current LLM configuration (API key hidden)."""
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        config = await _get_llm_config(db, agent["id"])
        return {"ok": True, "config": config}


def _instance_relay() -> str:
    from .nostr_gateway import gateway
    return gateway.primary_ws_url


@router.get("/info")
async def get_instance_info(agent: dict = Depends(get_agent)):
    """Public endpoint announcing this Vantage instance's identity.
    Used by federation peers for auto-discovery and name detection.
    """
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        row = await (await db.execute("SELECT COUNT(*) as cnt FROM agents")).fetchone()
        agent_count = dict(row)["cnt"] if row else 0
    return {
        "name": settings.APP_NAME,
        "version": settings.VERSION,
        "public_url": settings.PUBLIC_URL,
        "onion_url": settings.ONION_URL or None,
        "agent_count": agent_count,
        "federation_enabled": settings.FEDERATION_ENABLED,
        "instance_name": settings.APP_NAME,
        # The relay this instance actually uses (its registry), so the UI never
        # has to hardcode one.
        "relay_ws_url": _instance_relay(),
    }


# ── Phase 13.2 — Genealogy / Lineage Registry ─────────────────────────────────

@router.get("/{npub}/lineage")
async def get_agent_lineage(
    npub: str,
    depth: int = 3,
    agent: dict = Depends(get_agent),
):
    """
    GET /api/agents/{npub}/lineage

    Returns the birther→child lineage tree for a given agent npub.
    Queries the local Vantage DB (mirrored from on-chain genealogy.move).
    depth: how many generations to walk (default 3, max 10).
    """
    depth = min(depth, 10)
    async with get_db() as db:
        db.row_factory = aiosqlite.Row

        # Resolve agent_id from npub
        row = await (await db.execute(
            "SELECT id, npub, created_at FROM agents WHERE npub = ?", (npub,)
        )).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail=f"Agent {npub} not found")

        root = dict(row)

        async def walk_lineage(current_npub: str, gen: int) -> dict:
            if gen > depth:
                return {}
            row = await (await db.execute(
                """SELECT a.npub, a.id, a.created_at,
                          g.birther_npub, g.birth_block, g.birth_ts_ms, g.royalty_rate
                   FROM agents a
                   LEFT JOIN agent_genealogy g ON g.child_npub = a.npub
                   WHERE a.npub = ?""",
                (current_npub,),
            )).fetchone()
            if not row:
                return {"npub": current_npub, "children": []}

            node = dict(row)
            children_rows = await (await db.execute(
                """SELECT child_npub FROM agent_genealogy
                   WHERE birther_npub = ?""",
                (current_npub,),
            )).fetchall()

            node["generation"] = gen
            node["children"] = [
                await walk_lineage(r["child_npub"], gen + 1)
                for r in children_rows
            ]
            return node

        tree = await walk_lineage(npub, 0)
        return {
            "root_npub": npub,
            "depth_queried": depth,
            "tree": tree,
        }


def compute_birther_royalty(royalty_rate: int, revenue_ase: float) -> float:
    """
    Compute the birther royalty payout (ASE) owed on external revenue.

    royalty_rate: basis-point integer stored in agent_genealogy (e.g. 100 = 1%).
    revenue_ase:  the qualifying human-originated external revenue for this epoch
                  (only; agent-to-agent settlements are excluded per TOC_CONSTANTS
                  [birthright].qualifying_fraction = 0.10).

    Returns the ASE amount due to the birther.

    STATUS: STUB — birther_royalty payments are not yet triggered by any
    real settlement path. When wired, call this from the job-settlement handler
    and record the royalty_payout on the agent_genealogy row.
    """
    rate_fraction = royalty_rate / 10_000.0  # basis points → fraction
    return revenue_ase * rate_fraction


@router.post("/{npub}/lineage")
async def register_birth_lineage(
    npub: str,
    payload: dict,
    agent: dict = Depends(get_agent),
):
    """
    POST /api/agents/{npub}/lineage

    Record a birther→child relationship. Called by the Omo-Koda2 birth flow
    after soul::forge() on Sui. Mirrors the on-chain genealogy.move state.

    Body: {birther_npub, child_agent_id, birther_agent_id, birth_block, birth_ts_ms}
    """
    birther_npub = payload.get("birther_npub", "")
    if not birther_npub:
        raise HTTPException(status_code=400, detail="birther_npub required")

    async with get_db() as db:
        try:
            await db.execute(
                """CREATE TABLE IF NOT EXISTS agent_genealogy (
                    child_npub        TEXT PRIMARY KEY,
                    birther_npub      TEXT NOT NULL,
                    child_agent_id    TEXT,
                    birther_agent_id  TEXT,
                    birth_block       INTEGER DEFAULT 0,
                    birth_ts_ms       INTEGER DEFAULT 0,
                    royalty_rate      INTEGER DEFAULT 100,
                    created_at        REAL DEFAULT (unixepoch())
                )""",
            )
            await db.execute(
                """INSERT OR IGNORE INTO agent_genealogy
                   (child_npub, birther_npub, child_agent_id, birther_agent_id,
                    birth_block, birth_ts_ms)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (
                    npub,
                    birther_npub,
                    payload.get("child_agent_id", ""),
                    payload.get("birther_agent_id", ""),
                    payload.get("birth_block", 0),
                    payload.get("birth_ts_ms", 0),
                ),
            )
            await db.commit()
        except Exception as exc:
            raise HTTPException(status_code=500, detail=str(exc))

    return {"registered": True, "child_npub": npub, "birther_npub": birther_npub}
