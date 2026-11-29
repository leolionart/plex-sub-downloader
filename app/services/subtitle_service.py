"""
Subtitle service - orchestrates subtitle search và upload workflow.
"""

import asyncio
import json
from pathlib import Path
from threading import RLock
from typing import Any, cast
from datetime import datetime

from plexapi.video import Video

from app.clients.plex_client import PlexClient, PlexClientError, UnsupportedMediaTypeError
from app.clients.subsource_client import SubsourceClientError, LANGUAGE_MAP
from app.clients.subtitle_provider_manager import SubtitleProviderManager
from app.clients.telegram_client import TelegramClient
from app.clients.cache_client import CacheClient
from app.clients.openai_translation_client import OpenAITranslationClient, TranslationClientError
from app.clients.subtitle_match_validator_client import SubtitleMatchValidatorClient
from app.clients.sync_client import SyncClientError
from app.clients.audio_sync_client import AudioSyncClient
from app.clients.subsource_client import SubsourceClient
from app.models.runtime_config import RuntimeConfig
from app.services.stats_store import StatsStore
from app.models.webhook import MediaMetadata
from app.models.subtitle import SubtitleSearchParams, SubtitleResult
from app.models.settings import ServiceConfig, SubtitleSettings
from app.utils.logger import get_logger, RequestContextLogger
from app.utils.ttl_cache import TTLCache

logger = get_logger(__name__)

# Languages to try as source for AI translation when EN not available.
_FALLBACK_SOURCE_LANGS = ["ko", "ja", "zh", "fr", "es", "de", "pt", "ru", "it", "ar"]

VIETNAMESE_DIACRITICS = set(
    "àáảãạăằắẳẵặâầấẩẫậèéẻẽẹêềếểễệìíỉĩịòóỏõọôồốổỗộơờớởỡợùúủũụưừứửữựỳýỷỹỵđ"
    "ÀÁẢÃẠĂẰẮẲẴẶÂẦẤẨẪẬÈÉẺẼẸÊỀẾỂỄỆÌÍỈĨỊÒÓỎÕỌÔỒỐỔỖỘƠỜỚỞỠỢÙÚỦŨỤƯỪỨỬỮỰỲÝỶỸỴĐ"
)


def has_vietnamese_diacritics(text: str, min_count: int = 5) -> bool:
    """Return True if text contains at least min_count Vietnamese diacritic characters."""
    count = sum(1 for ch in text if ch in VIETNAMESE_DIACRITICS)
    return count >= min_count


class SubtitleServiceError(Exception):
    """Base exception for subtitle service errors."""

    pass


class SubtitleService:
    """
    Core service để xử lý subtitle workflow.

    Workflow:
    1. Receive webhook → extract ratingKey
    2. Fetch video metadata từ Plex
    3. Check nếu đã có subtitle → skip (based on settings)
    4. Search subtitle trên Subsource
    5. Download subtitle
    6. Upload subtitle lên Plex
    """

    def __init__(
        self, runtime_config: RuntimeConfig, service_config: ServiceConfig | None = None
    ) -> None:
        """Initialize service with clients and runtime config."""
        self.runtime_config = runtime_config

        from app.config import settings as infra_settings

        self.plex_client = PlexClient(runtime_config, mock_mode=infra_settings.mock_mode)
        self.subtitle_provider_manager = SubtitleProviderManager(runtime_config)
        self.telegram_client = TelegramClient(runtime_config)
        self.cache_client = CacheClient(runtime_config)
        self.translation_client = OpenAITranslationClient(runtime_config)
        self.match_validator_client = SubtitleMatchValidatorClient(runtime_config)
        self.audio_sync_client = AudioSyncClient(runtime_config)

        self.temp_dir = Path(runtime_config.temp_dir)
        self.temp_dir.mkdir(parents=True, exist_ok=True)

        # Runtime configuration/state
        self.config = service_config or ServiceConfig(
            subtitle_settings=runtime_config.subtitle_settings
        )

        # Persistent stats store (survives restarts)
        self.stats = StatsStore()

        # Translation history (persisted to JSON)
        self._history_path = Path("data") / "translation_history.json"
        self._history_lock = RLock()
        self._translation_history: list[dict] = self._load_history()

        # Sync history (persisted to JSON)
        self._sync_history_path = Path("data") / "sync_history.json"
        self._sync_history_lock = RLock()
        self._sync_history: list[dict] = self._load_sync_history()
        self._character_matrix_cache = TTLCache(default_ttl=7200.0, maxsize=100)

    async def close(self) -> None:
        """Cleanup resources."""
        await self.subtitle_provider_manager.close()
        await self.telegram_client.close()
        await self.cache_client.close()
        await self.translation_client.close()
        await self.match_validator_client.close()

    def get_config(self) -> ServiceConfig:
        """Return the current service configuration."""
        return self.config

    def get_translation_skip_rating_keys(self) -> list[str]:
        """Return persisted media keys excluded from AI translation."""
        return list(self.config.subtitle_settings.translation_skip_rating_keys)

    def set_translation_skip(self, rating_key: str, skipped: bool) -> list[str]:
        """Persist one media key's AI-translation exclusion state."""
        rk = str(rating_key)
        current = set(self.config.subtitle_settings.translation_skip_rating_keys)
        if skipped:
            current.add(rk)
        else:
            current.discard(rk)
        updated = self.config.subtitle_settings.model_copy(
            update={"translation_skip_rating_keys": sorted(current, key=str)}
        )
        self.update_settings(updated)
        self.plex_client.clear_all_caches()
        return list(updated.translation_skip_rating_keys)

    def is_translation_skipped(self, rating_key: str) -> bool:
        return str(rating_key) in set(self.config.subtitle_settings.translation_skip_rating_keys)

    def _apply_translation_skip_to_item(self, item: dict[str, Any]) -> dict[str, Any]:
        item = dict(item)
        skipped = self.is_translation_skipped(str(item.get("rating_key", "")))
        item["translation_skipped"] = skipped
        if skipped:
            item["can_translate"] = False
        return item

    # ── Bỏ qua tìm sub chủ động ─────────────────────────────
    @staticmethod
    def _media_lineage_keys(video: Any) -> set[str]:
        """ratingKey của media + season/show cha (để bỏ qua show/season áp dụng cho mọi tập)."""
        keys = set()
        for attr in ("ratingKey", "parentRatingKey", "grandparentRatingKey"):
            value = getattr(video, attr, None)
            if value not in (None, ""):
                keys.add(str(value))
        return keys

    def get_ignored_media(self) -> dict[str, dict[str, Any]]:
        return dict(self.config.subtitle_settings.ignored_media)

    def is_media_ignored(self, rating_key: str | None = None, video: Any = None) -> bool:
        ignored = self.config.subtitle_settings.ignored_media
        if not ignored:
            return False
        keys = self._media_lineage_keys(video) if video is not None else set()
        if rating_key is not None:
            keys.add(str(rating_key))
        return any(k in ignored for k in keys)

    def set_media_ignored(self, items: list[dict[str, Any]], ignored: bool) -> dict[str, dict[str, Any]]:
        """Thêm/bỏ media khỏi danh sách bỏ qua. items: [{rating_key, title?, type?, year?, section_key?}]."""
        current = dict(self.config.subtitle_settings.ignored_media)
        for item in items:
            rk = str(item.get("rating_key") or "").strip()
            if not rk:
                continue
            if ignored:
                current[rk] = {
                    "title": str(item.get("title") or "")[:300],
                    "type": str(item.get("type") or "")[:20],
                    "year": item.get("year") if isinstance(item.get("year"), int) else None,
                    "section_key": str(item.get("section_key") or "") or None,
                }
            else:
                current.pop(rk, None)
        updated = self.config.subtitle_settings.model_copy(update={"ignored_media": current})
        self.update_settings(updated)
        self.plex_client.clear_all_caches()
        return dict(current)

    def _native_language_skip_reason(self, video: Any) -> str | None:
        """Lý do bỏ qua nếu media đã có audio cùng ngôn ngữ đích (phim bản ngữ / lồng tiếng)."""
        if not self.config.subtitle_settings.skip_native_language:
            return None
        lang = self.runtime_config.default_language or "vi"
        if self.plex_client.has_audio_language(video, lang):
            return f"Audio already in target language ({lang}) and skip_native_language=True"
        return None

    def update_settings(self, new_settings: SubtitleSettings) -> None:
        """Update subtitle settings from the Web UI or persistent skip controls."""
        self.config.subtitle_settings = new_settings
        self.runtime_config.subtitle_settings = new_settings
        logger.info("Subtitle settings updated", extra={"settings": new_settings.model_dump()})
    def update_runtime_config(self, new_runtime: RuntimeConfig) -> None:
        """Hot-reload runtime config and refresh clients."""
        self.runtime_config = new_runtime
        self.config.subtitle_settings = new_runtime.subtitle_settings

        # Re-init clients with new credentials
        from app.config import settings as infra_settings

        self.plex_client = PlexClient(new_runtime, mock_mode=infra_settings.mock_mode)
        self.subtitle_provider_manager = SubtitleProviderManager(new_runtime)
        self.telegram_client = TelegramClient(new_runtime)
        self.cache_client = CacheClient(new_runtime)
        self.translation_client = OpenAITranslationClient(new_runtime)
        self.match_validator_client = SubtitleMatchValidatorClient(new_runtime)
        self.audio_sync_client = AudioSyncClient(new_runtime)

        # Ensure temp dir exists
        self.temp_dir = Path(new_runtime.temp_dir)
        self.temp_dir.mkdir(parents=True, exist_ok=True)

        logger.info("Runtime config hot-reloaded")

    async def process_webhook(
        self,
        rating_key: str,
        event: str = "library.new",
        request_id: str | None = None,
    ) -> dict[str, str]:
        """
        Process webhook event và handle subtitle workflow.

        Args:
            rating_key: Plex ratingKey
            event: Webhook event type
            request_id: Request ID cho logging

        Returns:
            Dict với status và message

        Raises:
            SubtitleServiceError: Nếu workflow fail
        """
        log = RequestContextLogger(logger, request_id)
        log.info("▶ Processing webhook", rating_key=rating_key, event=event)

        # Check settings xem có nên process event này không
        if not self.config.subtitle_settings.should_download_on_event(event):
            log.info(f"⏭ Event {event} disabled in settings - skipping")
            return {
                "status": "skipped",
                "message": f"Auto-download disabled for event: {event}",
            }

        title_label = "Unknown"

        try:
            # Step 1: Fetch video từ Plex
            log.info("[Step 1/7] Fetching video from Plex", rating_key=rating_key)
            video = await asyncio.to_thread(
                self.plex_client.get_video,
                rating_key,
            )
            title_label = video.title
            log.info(f"[Step 1/7] ✓ Fetched: {video.title}", type=video.type)

            # Step 2: Extract metadata
            log.info("[Step 2/7] Extracting metadata")
            metadata = await asyncio.to_thread(
                self.plex_client.extract_metadata,
                video,
            )
            title_label = str(metadata)
            log.info(f"[Step 2/7] ✓ Metadata: {metadata}")

            # Step 3: Check existing subtitles với improved logic
            log.info("[Step 3/7] Checking existing subtitles")
            sub_details = await asyncio.to_thread(
                self.plex_client.get_subtitle_details,
                video,
                self.runtime_config.default_language,
            )
            should_download, reason = await self._should_download_subtitle(
                video, metadata, sub_details, log, event=event
            )
            if not should_download:
                log.info(f"[Step 3/7] ⏭ Skipping: {reason}", title=metadata.title)
                self.stats.increment("total_skipped")
                return {
                    "status": "skipped",
                    "message": reason,
                }
            log.info(f"[Step 3/7] ✓ Download needed: {reason}")

            # Upgrade check: đã có sub target, chỉ tìm bản tốt hơn để thay.
            # Chạy im lặng — chỉ báo Telegram khi thực sự thay được sub mới.
            is_upgrade_check = bool(
                sub_details["has_subtitle"]
                and self.config.subtitle_settings.skip_if_has_subtitle
            )

            # Notify: new media detected (chỉ khi chưa có sub)
            if not is_upgrade_check:
                await self.telegram_client.notify_processing_started(
                    title=str(metadata),
                    language=self.runtime_config.default_language,
                )

            # Step 4: Search subtitle
            log.info(f"[Step 4/7] Searching {self.runtime_config.default_language} subtitle")
            subtitles = await self._find_subtitles(
                metadata,
                log,
                video_filename=self._get_video_filename(video),
            )
            if not subtitles:
                if is_upgrade_check:
                    log.info(
                        f"[Step 4/7] ⏭ No replacement candidate found — keeping existing subtitle for: {metadata.title}"
                    )
                    return {
                        "status": "skipped",
                        "message": "No better subtitle found; existing subtitle kept",
                    }

                log.warning(
                    f"[Step 4/7] ✗ No {self.runtime_config.default_language} subtitle found for: {metadata.title}"
                )

                # Try proactive translation (if enabled) or translation fallback
                ss = self.config.subtitle_settings
                should_translate = ss.translation_enabled or ss.auto_translate_if_no_vi
                if should_translate:
                    mode = "proactive" if ss.auto_translate_if_no_vi else "fallback"
                    log.info(f"[Step 4/7] Attempting {mode} translation (en → vi)")
                    translation_result = await self._try_translation_fallback(
                        metadata,
                        video,
                        sub_details,
                        log,
                    )
                    if translation_result:
                        return translation_result

                # Send Telegram notification
                await self.telegram_client.notify_subtitle_not_found(
                    title=str(metadata),
                    language=self.runtime_config.default_language,
                    rating_key=rating_key,
                )

                log.warning(f"▶ Workflow finished: no subtitle found for {metadata.title}")
                return {
                    "status": "not_found",
                    "message": "No subtitle found",
                }

            # Step 5: Quality threshold check on best match
            subtitle = subtitles[0]
            log.info(
                f"[Step 4/7] ✓ Found {len(subtitles)} subtitle(s). Best: {subtitle.name}",
                score=subtitle.priority_score,
            )

            # Step 5a: Compare quality with existing subtitle if replace mode is enabled
            if sub_details["has_subtitle"] and self.config.subtitle_settings.replace_existing:
                existing_quality = self._detect_existing_quality(sub_details["subtitle_info"])
                new_quality = subtitle.quality_type  # 'retail', 'translated', 'ai', 'unknown'

                quality_ranking = {
                    "retail": 3,
                    "translated": 2,
                    "ai": 1,
                    "unknown": 0,
                }

                existing_rank = quality_ranking.get(existing_quality, 0)
                new_rank = quality_ranking.get(new_quality, 0)

                log.info(
                    f"[Step 5/7] Comparing quality for replace: existing={existing_quality} (rank {existing_rank}) vs new={new_quality} (rank {new_rank})"
                )

                if new_rank <= existing_rank:
                    log.info(
                        f"[Step 5/7] ⏭ Skipping replacement: new quality ({new_quality}) is not better than existing ({existing_quality})"
                    )
                    return {
                        "status": "skipped",
                        "message": f"Existing subtitle has equal or better quality ({existing_quality} >= {new_quality})",
                    }

            # Notify: subtitle found
            await self.telegram_client.notify_subtitle_found(
                title=str(metadata),
                subtitle_name=subtitle.name,
                language=self.runtime_config.default_language,
                quality=subtitle.quality_type,
                total_results=len(subtitles),
                rating_key=rating_key,
                subtitle_id=f"{subtitle.provider}:{subtitle.id}",
            )

            log.info("[Step 5/7] Checking quality threshold")
            if not self._meets_quality_threshold(subtitle):
                log.info(
                    "[Step 5/7] ✗ Quality below threshold",
                    quality=subtitle.quality_type,
                    threshold=self.config.subtitle_settings.min_quality_threshold,
                )
                return {
                    "status": "quality_too_low",
                    "message": f"Subtitle quality ({subtitle.quality_type}) below threshold",
                }
            log.info(f"[Step 5/7] ✓ Quality OK: {subtitle.quality_type}")

            # Step 6: Download subtitle (try each candidate on failure)
            subtitle_path = None
            for i, candidate in enumerate(subtitles):
                if not self._meets_quality_threshold(candidate):
                    continue
                try:
                    log.info(
                        f"[Step 6/7] Downloading subtitle ({i+1}/{len(subtitles)}): {candidate.name}"
                    )
                    subtitle_path = await self._download_subtitle(
                        candidate,
                        metadata,
                        log,
                        video_filename=self._get_video_filename(video),
                    )
                    subtitle = candidate
                    log.info(f"[Step 6/7] ✓ Downloaded to: {subtitle_path}")
                    break
                except Exception as e:
                    log.warning(f"[Step 6/7] Download failed for '{candidate.name}': {e}")
                    if i < len(subtitles) - 1:
                        log.info("[Step 6/7] Trying next subtitle...")
                    continue

            if not subtitle_path:
                log.error("[Step 6/7] ✗ All subtitle downloads failed")
                return {
                    "status": "download_failed",
                    "message": "All subtitle download attempts failed",
                }

            # Sync before any upload: unavailable or unreliable audio must not
            # replace an existing subtitle with an unverified candidate.
            sync_result = None
            if self.config.subtitle_settings.auto_sync_timing:
                sync_result = await self._try_sync_timing(video, metadata, subtitle_path, log)
                if sync_result is None:
                    return {"status": "sync_failed", "message": "Audio sync unavailable or unreliable; no subtitle uploaded"}
            else:
                await self._upload_to_plex(video, subtitle_path, log)

            # Update persistent stats
            self.stats.increment("total_downloads")

            # Send Telegram notification
            await self.telegram_client.notify_subtitle_downloaded(
                title=str(metadata),
                subtitle_name=subtitle.name,
                language=self.runtime_config.default_language,
                quality=subtitle.quality_type,
                rating_key=rating_key,
            )

            result_msg = f"Uploaded subtitle: {subtitle.name}"
            if sync_result:
                result_msg += f" (timing synced: {sync_result['anchors_found']} anchors)"

            log.info(f"▶ Workflow completed successfully for: {metadata.title}")
            return {
                "status": "success",
                "message": result_msg,
            }

        except UnsupportedMediaTypeError as e:
            log.info(f"⏭ Ignoring unsupported media type for '{title_label}': {e}")
            return {
                "status": "ignored",
                "message": str(e),
            }
        except PlexClientError as e:
            log.error(f"✗ Plex error while processing '{title_label}': {e}")
            await self.telegram_client.notify_error(
                title=title_label,
                error_message=str(e),
                rating_key=rating_key,
            )
            raise SubtitleServiceError(f"Plex error: {e}") from e
        except SubsourceClientError as e:
            log.error(f"✗ Subsource error while processing '{title_label}': {e}")
            await self.telegram_client.notify_error(
                title=title_label,
                error_message=str(e),
                rating_key=rating_key,
            )
            raise SubtitleServiceError(f"Subsource error: {e}") from e
        except SubtitleServiceError:
            raise
        except Exception as e:
            log.error(f"✗ Unexpected error while processing '{title_label}': {e}")
            await self.telegram_client.notify_error(
                title=title_label,
                error_message=str(e),
                rating_key=rating_key,
            )
            raise SubtitleServiceError(f"Workflow failed: {e}") from e
        finally:
            # Cleanup temp files
            self._cleanup_temp_files(rating_key)

    async def _should_download_subtitle(
        self,
        video: Video,
        metadata: MediaMetadata,
        sub_details: dict,
        log: RequestContextLogger,
        event: str = "library.new",
    ) -> tuple[bool, str]:
        """
        Quyết định có nên download subtitle không dựa trên settings và existing subs.

        Returns:
            (should_download: bool, reason: str)
        """
        runtime_settings = self.config.subtitle_settings

        # Check 0: người dùng chủ động bỏ qua, hoặc phim nói sẵn ngôn ngữ đích
        if self.is_media_ignored(video=video):
            return False, "Media is in the ignore list (bỏ qua tìm sub)"
        native_reason = self._native_language_skip_reason(video)
        if native_reason:
            return False, native_reason

        # Check 1: Đã có subtitle và setting là skip.
        # replace_existing chỉ cho phép "upgrade check" khi có khả năng tìm được
        # bản tốt hơn — không search lại mỗi lần user bấm play.
        if sub_details["has_subtitle"] and runtime_settings.skip_if_has_subtitle:
            count = sub_details["subtitle_count"]
            if not runtime_settings.replace_existing:
                return (
                    False,
                    f"Already has {count} subtitle(s) and skip_if_has_subtitle=True",
                )
            if event != "library.new":
                return (
                    False,
                    f"Already has {count} subtitle(s); replace check only runs on library.new (event={event})",
                )
            existing_quality = self._detect_existing_quality(sub_details["subtitle_info"])
            if existing_quality == "retail":
                return (
                    False,
                    f"Already has {count} subtitle(s) with best quality (retail)",
                )

        # Check 2: Có forced subtitle và setting là skip forced
        if runtime_settings.skip_forced_subtitles:
            for sub_info in sub_details["subtitle_info"]:
                if sub_info.get("forced"):
                    return False, "Has forced subtitle and skip_forced_subtitles=True"

        # Check 3: Có embedded subtitle (image-based hoặc text-based trong container)
        # Embedded subs không thể replace bằng external .srt upload → bỏ qua.
        # Lưu ý: sub_details đã filter theo default_language ("vi"), nên chỉ skip
        # khi CHÍNH ngôn ngữ target có embedded stream — không bao giờ skip vì EN sub.
        if runtime_settings.skip_if_embedded:
            for sub_info in sub_details["subtitle_info"]:
                if sub_info.get("is_embedded"):
                    codec = sub_info.get("codec", "unknown")
                    log.info(
                        f"[Step 3/7] Found embedded {self.runtime_config.default_language} sub (codec={codec}) — skipping"
                    )
                    return False, "Has embedded subtitle and skip_if_embedded=True"

        # Check 4: Replace mode - chỉ download nếu có subtitle mới tốt hơn
        if sub_details["has_subtitle"] and runtime_settings.replace_existing:
            log.info(
                "Replace mode enabled - will check quality comparison after finding candidates"
            )

        return True, "All checks passed"

    def _detect_existing_quality(self, subtitle_info: list[dict]) -> str:
        """Detect the highest quality among existing subtitle streams."""
        best_quality = "unknown"
        quality_ranking = {
            "retail": 3,
            "translated": 2,
            "ai": 1,
            "unknown": 0,
        }

        for sub in subtitle_info:
            title = (sub.get("title") or "").lower()

            # Default quality based on title keywords or other markers
            q = "unknown"
            if sub.get("is_embedded") and not sub.get("is_image_based"):
                q = "retail"
            elif any(k in title for k in ("retail", "official", "web-dl", "bluray", "hdtv")):
                q = "retail"
            elif any(k in title for k in ("ai", "gpt", "gemini", "claude")):
                q = "ai"
            elif any(k in title for k in ("translated", "dịch", "openai", "fallback")):
                q = "translated"
            else:
                # If it's a text subtitle from opensubtitles/subdl/subsource, it might be retail or translated
                if not sub.get("is_embedded"):
                    q = "translated"

            if quality_ranking.get(q, 0) > quality_ranking.get(best_quality, 0):
                best_quality = q

        return best_quality

    @staticmethod
    def _get_video_filename(video: Video) -> str | None:
        """Best-effort extract filename from Plex media parts for subtitle matching."""
        try:
            if video.media and video.media[0].parts:
                return Path(video.media[0].parts[0].file).name
        except Exception:
            return None
        return None

    def _meets_quality_threshold(self, subtitle: SubtitleResult) -> bool:
        """
        Check xem subtitle có đáp ứng quality threshold không.

        Args:
            subtitle: SubtitleResult to check

        Returns:
            True nếu đạt threshold
        """
        threshold = self.config.subtitle_settings.min_quality_threshold

        if threshold == "any":
            return True

        quality_ranking = {
            "retail": 3,
            "translated": 2,
            "ai": 1,
            "unknown": 0,
        }

        threshold_ranking = {
            "retail": 3,
            "translated": 2,
        }

        subtitle_rank = quality_ranking.get(subtitle.quality_type, 0)
        threshold_rank = threshold_ranking.get(threshold, 0)

        return subtitle_rank >= threshold_rank

    async def _find_subtitles(
        self,
        metadata: MediaMetadata,
        log: RequestContextLogger,
        language: str | None = None,
        video_filename: str | None = None,
    ) -> list[SubtitleResult]:
        """
        Search subtitles với cache support, trả về danh sách đã sorted.

        Args:
            metadata: MediaMetadata
            log: Logger instance
            language: Override language (default: runtime default_language)
            video_filename: Video filename for similarity matching (optional)

        Returns:
            List of SubtitleResult sorted by priority (best first)
        """
        lang = language or self.runtime_config.default_language

        search_params = SubtitleSearchParams(
            language=lang,
            title=metadata.search_title,
            year=metadata.year,
            imdb_id=metadata.imdb_id,
            tmdb_id=metadata.tmdb_id,
            season=metadata.season_number,
            episode=metadata.episode_number,
            video_filename=video_filename,
        )

        cache_scope = self.subtitle_provider_manager.cache_scope
        log.info(
            f"Searching subtitles: lang={search_params.language}, title={search_params.title}, "
            f"imdb={search_params.imdb_id}, providers={cache_scope or 'none'}"
        )

        # Try cache first
        cached_results = await self.cache_client.get_search_results(
            search_params,
            scope=cache_scope,
        )
        if cached_results:
            cached_providers = sorted({r.provider for r in cached_results})
            log.info(
                f"Cache hit: {len(cached_results)} subtitle(s)",
                providers=cached_providers,
                cache_scope=cache_scope,
            )
            return await self._validate_subtitle_matches(search_params, cached_results, log)

        log.info("Cache miss — querying subtitle providers")
        # Search via API — errors treated as "not found" so fallback can kick in
        try:
            results = await self.subtitle_provider_manager.search_subtitles(search_params)
            providers = sorted({r.provider for r in results})
            log.info(f"Subtitle providers returned {len(results)} result(s)", providers=providers)
        except Exception as e:
            log.error(f"Subtitle provider search error: {e}")
            results = []

        results = await self._validate_subtitle_matches(search_params, results, log)

        # Cache results
        if results:
            await self.cache_client.set_search_results(
                search_params,
                results,
                scope=cache_scope,
            )

        if not results:
            log.warning(f"No subtitle found for lang={lang}")

        return results

    async def _find_best_subtitle(
        self,
        metadata: MediaMetadata,
        log: RequestContextLogger,
    ) -> SubtitleResult | None:
        """Convenience wrapper: trả về best match hoặc None."""
        results = await self._find_subtitles(metadata, log)
        if not results:
            return None

        best = results[0]
        log.info(
            f"Best match: {best.name}",
            quality=best.quality_type,
            score=best.priority_score,
        )
        return best

    def get_subtitle_provider_status(self) -> dict[str, Any]:
        """Return subtitle provider status for API/UI diagnostics."""
        return {
            "enabled": self.subtitle_provider_manager.provider_names,
            "cache_scope": self.subtitle_provider_manager.cache_scope,
            "providers": self.subtitle_provider_manager.provider_status(),
        }

    @staticmethod
    def _subtitle_result_payload(result: SubtitleResult) -> dict[str, Any]:
        """Serialize subtitle result for public API responses."""
        return {
            "id": result.id,
            "provider": result.provider,
            "provider_id": f"{result.provider}:{result.id}",
            "name": result.name,
            "language": result.language,
            "quality": result.quality_type,
            "downloads": result.downloads,
            "rating": result.rating,
            "score": result.priority_score,
            "release_info": result.release_info,
            "season": result.season,
            "episode": result.episode,
            "match_validation": result.match_validation,
            "match_confidence": result.match_confidence,
            "match_reason": result.match_reason,
        }

    async def search_subtitles_for_media(
        self,
        rating_key: str,
        log: RequestContextLogger,
        language: str | None = None,
        use_cache: bool = True,
    ) -> dict[str, Any]:
        """Search configured providers for a Plex media item."""
        video = await asyncio.to_thread(self.plex_client.get_video, rating_key)
        metadata = await asyncio.to_thread(self.plex_client.extract_metadata, video)
        video_filename = self._get_video_filename(video)
        lang = language or self.runtime_config.default_language

        params = SubtitleSearchParams(
            language=lang,
            title=metadata.search_title,
            year=metadata.year,
            imdb_id=metadata.imdb_id,
            tmdb_id=metadata.tmdb_id,
            season=metadata.season_number,
            episode=metadata.episode_number,
            video_filename=video_filename,
        )
        results = await self._search_subtitles_by_params(params, log, use_cache=use_cache)

        return {
            "rating_key": rating_key,
            "title": str(metadata),
            "media_type": metadata.media_type,
            "language": lang,
            "query": params.model_dump(),
            "provider_status": self.get_subtitle_provider_status(),
            "provider_counts": self._provider_counts(results),
            "candidates": [self._subtitle_result_payload(result) for result in results],
        }

    async def download_subtitle_for_media(
        self,
        rating_key: str,
        log: RequestContextLogger,
        language: str | None = None,
        subtitle_id: str | None = None,
        use_cache: bool = True,
        search_override: SubtitleSearchParams | None = None,
    ) -> dict[str, Any] | None:
        """Search and download a subtitle file for API clients without uploading it."""
        video = await asyncio.to_thread(self.plex_client.get_video, rating_key)
        metadata = await asyncio.to_thread(self.plex_client.extract_metadata, video)
        video_filename = self._get_video_filename(video)
        lang = language or self.runtime_config.default_language

        params = self._search_params_for_media(
            metadata,
            language=lang,
            video_filename=video_filename,
            search_override=search_override,
        )
        results = await self._search_subtitles_by_params(params, log, use_cache=use_cache)
        if subtitle_id:
            selected = next((r for r in results if self._subtitle_id_matches(r, subtitle_id)), None)
            results = [selected] if selected else []
        if not results:
            return None

        download_metadata = metadata.model_copy(update={"rating_key": f"{rating_key}_api_download"})
        dest_dir = self.temp_dir / download_metadata.rating_key
        dest_dir.mkdir(parents=True, exist_ok=True)
        downloaded = await self._download_first_available(
            results,
            download_metadata,
            log,
            video_filename=video_filename,
        )
        if not downloaded:
            return None

        subtitle, path = downloaded
        return {
            "path": path,
            "cleanup_dir": dest_dir,
            "subtitle": self._subtitle_result_payload(subtitle),
            "title": str(metadata),
            "language": lang,
        }

    @staticmethod
    def _provider_counts(results: list[SubtitleResult]) -> dict[str, int]:
        counts: dict[str, int] = {}
        for result in results:
            counts[result.provider] = counts.get(result.provider, 0) + 1
        return counts

    @staticmethod
    def _search_params_for_media(
        metadata: MediaMetadata,
        *,
        language: str,
        video_filename: str | None = None,
        search_override: SubtitleSearchParams | None = None,
    ) -> SubtitleSearchParams:
        """
        Build provider search params for a Plex item.

        `rating_key` still identifies the Plex target for upload/download, while
        `search_override` can deliberately relax provider search metadata. This
        is useful for short show titles where IMDb/year based provider search is
        too narrow but explicit title/season/episode search returns the right
        candidates.
        """
        if search_override:
            return SubtitleSearchParams(
                language=search_override.language or language,
                title=search_override.title or metadata.search_title,
                year=search_override.year,
                imdb_id=search_override.imdb_id,
                tmdb_id=search_override.tmdb_id,
                season=search_override.season or metadata.season_number,
                episode=search_override.episode or metadata.episode_number,
                video_filename=search_override.video_filename or video_filename,
            )

        return SubtitleSearchParams(
            language=language,
            title=metadata.search_title,
            year=metadata.year,
            imdb_id=metadata.imdb_id,
            tmdb_id=metadata.tmdb_id,
            season=metadata.season_number,
            episode=metadata.episode_number,
            video_filename=video_filename,
        )

    async def _download_subtitle(
        self,
        subtitle: SubtitleResult,
        metadata: MediaMetadata,
        log: RequestContextLogger,
        video_filename: str | None = None,
    ) -> Path:
        """
        Download subtitle vào temp directory.

        Args:
            subtitle: SubtitleResult
            metadata: MediaMetadata (for naming)
            log: Logger instance

        Returns:
            Path to downloaded .srt file
        """
        # Create subdirectory cho rating_key
        dest_dir = self.temp_dir / metadata.rating_key
        dest_dir.mkdir(parents=True, exist_ok=True)

        log.info(
            f"Downloading subtitle via {subtitle.provider}",
            url=str(subtitle.download_url),
            provider=subtitle.provider,
            subtitle_id=subtitle.id,
        )

        subtitle_path = await self.subtitle_provider_manager.download_subtitle(
            subtitle,
            dest_dir,
            expected_season=metadata.season_number,
            expected_episode=metadata.episode_number,
            video_filename=video_filename,
        )

        log.info(f"✓ Downloaded to: {subtitle_path}")
        return subtitle_path

    async def _upload_to_plex(
        self,
        video: Video,
        subtitle_path: Path,
        log: RequestContextLogger,
        force_replace: bool = False,
    ) -> None:
        """
        Upload subtitle file lên Plex.
        Nếu replace_existing=True hoặc force_replace=True, xóa subtitle cũ cùng language
        trước khi upload.

        Args:
            video: Plex Video object
            subtitle_path: Path to .srt file
            log: Logger instance
            force_replace: Always remove external subtitle cùng language trước khi upload
        """
        language = self.runtime_config.default_language

        # Manual actions can force replacement even when auto replace is off.
        if force_replace or self.config.subtitle_settings.replace_existing:
            removed = await asyncio.to_thread(
                self.plex_client.remove_external_subtitles,
                video,
                language,
            )
            if removed:
                log.info(f"Removed {removed} existing {language} subtitle(s) before upload")
                self._invalidate_media_cache(video)
        log.info("Uploading subtitle to Plex", path=str(subtitle_path))

        success = await asyncio.to_thread(
            self.plex_client.upload_subtitle,
            video,
            subtitle_path,
            language,
        )

        if not success:
            raise SubtitleServiceError("Upload to Plex failed")
        log.info("✓ Uploaded subtitle to Plex")
        self._invalidate_media_cache(video)

    def _invalidate_media_cache(self, video: Video) -> None:
        """Invalidate plex client caches for a video and its parent section/show."""
        try:
            rk = getattr(video, "ratingKey", None)
            if rk is not None:
                self.plex_client.invalidate_item_cache(str(rk))
            gp_rk = getattr(video, "grandparentRatingKey", None)
            if gp_rk is not None:
                self.plex_client.invalidate_item_cache(str(gp_rk))
            sec_id = getattr(video, "librarySectionID", None) or getattr(video, "sectionKey", None)
            if sec_id is not None and isinstance(sec_id, (str, int)):
                self.plex_client.invalidate_section_cache(str(sec_id))
            else:
                self.plex_client.invalidate_section_cache(None)
        except Exception as e:
            logger.warning(f"Failed to invalidate media cache: {e}")
    def _cleanup_temp_files(self, rating_key: str) -> None:
        """
        Clean up temporary subtitle files.

        Args:
            rating_key: Rating key (used as subdirectory name)
        """
        try:
            temp_subdir = self.temp_dir / rating_key
            if temp_subdir.exists():
                import shutil

                shutil.rmtree(temp_subdir)
                logger.debug(f"Cleaned up temp directory: {temp_subdir}")
        except Exception as e:
            logger.warning(f"Failed to cleanup temp files: {e}")

    # ── Sync Timing Methods ──────────────────────────────────────────────

    async def _upload_synced_subtitle(self, video: Video, path: Path, log: RequestContextLogger) -> None:
        """Add a validated sync result without deleting any existing subtitle."""
        success = await asyncio.to_thread(
            self.plex_client.upload_subtitle, video, path, self.runtime_config.default_language
        )
        if not success:
            raise SubtitleServiceError("Synced subtitle upload failed; existing subtitles preserved")
        self._invalidate_media_cache(video)
        log.info("[Sync] Uploaded audio-aligned subtitle; existing subtitles preserved")

    async def _try_sync_timing(
        self, video: Video, metadata: MediaMetadata, subtitle_path: Path,
        log: RequestContextLogger,
    ) -> dict | None:
        """Align the local candidate to audio before making any Plex changes."""
        import tempfile
        import shutil

        dest_dir = Path(tempfile.mkdtemp(prefix="audio_sync_", dir=self.temp_dir))
        try:
            output_path = dest_dir / f"synced.{self.runtime_config.default_language}.srt"
            sync_stats = await self.audio_sync_client.sync_subtitles(video, subtitle_path, output_path)
            await self._upload_synced_subtitle(video, output_path, log)
            self.stats.increment("total_syncs")
            self.add_sync_history_entry(
                rating_key=metadata.rating_key, title=str(metadata), status="success", source="auto",
                anchors_found=sync_stats["anchors_found"], avg_offset_ms=sync_stats["avg_offset_ms"],
                ref_lang="audio", ref_source="plex_audio", model=self.runtime_config.openai_model,
            )
            await self.telegram_client.notify_sync_completed(
                title=str(metadata), anchors=sync_stats["anchors_found"],
                avg_offset_ms=sync_stats["avg_offset_ms"], rating_key=metadata.rating_key,
            )
            return sync_stats
        except Exception as exc:
            log.warning(f"[Sync] Audio sync failed; no unverified upload: {exc}")
            self.add_sync_history_entry(
                rating_key=metadata.rating_key, title=str(metadata), status="failed", source="auto",
                ref_lang="audio", ref_source="plex_audio", model=self.runtime_config.openai_model, error=str(exc),
            )
            return None
        finally:
            shutil.rmtree(dest_dir, ignore_errors=True)

    async def preview_sync_for_media(
        self,
        rating_key: str,
    ) -> dict[str, Any]:
        """
        Preview sync: kiểm tra subtitle có sẵn trên Plex + Subsource.

        Returns:
            Dict với metadata, trạng thái chi tiết English/Vietnamese sub,
            danh sách candidates từ Subsource, và actions khả dụng.
        """
        log = RequestContextLogger(logger, rating_key[:8])

        video = await asyncio.to_thread(self.plex_client.get_video, rating_key)
        metadata = await asyncio.to_thread(self.plex_client.extract_metadata, video)
        lang = self.runtime_config.default_language

        dest_dir = self.temp_dir / f"{rating_key}_preview"
        dest_dir.mkdir(parents=True, exist_ok=True)

        try:
            # Lấy video filename cho similarity matching (Subsource)
            video_filename = None
            try:
                if video.media and video.media[0].parts:
                    video_filename = Path(video.media[0].parts[0].file).name
            except Exception:
                pass

            # --- Target subtitle (ngôn ngữ user chọn trong settings) ---
            # Kiểm tra target lang trên Plex ngay đầu tiên để biết trạng thái hiện tại.
            # Manual preview vẫn có thể tiếp tục tìm candidate thay thế trên Subsource.
            target_details = await asyncio.to_thread(
                self.plex_client.get_subtitle_details,
                video,
                lang,
            )
            vi_path = await asyncio.to_thread(
                self.plex_client.download_existing_subtitle,
                video,
                lang,
                dest_dir,
            )
            has_vi_text = vi_path is not None
            has_vi_on_plex = has_vi_text or bool(target_details.get("has_subtitle"))

            # --- Source subtitle (bất kỳ lang nào ≠ target, dùng cho sync/translate) ---
            # Ưu tiên: Plex trước (tất cả langs có sẵn, trừ target) → Subsource.
            source_status: dict[str, Any] = {"available": False, "source": None}
            source_lang = "en"
            source_candidates: list[dict] = []

            # 1) Tìm source sub trên Plex: lấy tất cả langs ≠ target
            plex_langs = await asyncio.to_thread(
                self.plex_client._get_existing_subtitle_languages,
                video,
            )
            source_langs_on_plex = [plex_lang for plex_lang in plex_langs if plex_lang != lang]
            # Ưu tiên EN nếu có, còn lại sort theo thứ tự alphabet
            source_langs_on_plex.sort(key=lambda plex_lang: (plex_lang != "en", plex_lang))

            for plex_lang in source_langs_on_plex:
                path = await asyncio.to_thread(
                    self.plex_client.download_existing_subtitle,
                    video,
                    plex_lang,
                    dest_dir,
                )
                if path:
                    source_lang = plex_lang
                    lang_name = LANGUAGE_MAP.get(plex_lang, plex_lang).title()
                    source_status["available"] = True
                    source_status["source"] = "plex"
                    source_status["detail"] = f"Plex (text-based, {lang_name})"
                    log.info(f"[Preview] Source sub on Plex: {plex_lang}")
                    break
                else:
                    # Sub exists but not downloadable (image-based/embedded)
                    details = await asyncio.to_thread(
                        self.plex_client.get_subtitle_details,
                        video,
                        plex_lang,
                    )
                    if details["has_subtitle"] and not source_status.get("detail"):
                        subs = details["subtitle_info"]
                        codecs = [s["codec"] for s in subs]
                        image_based = [s for s in subs if s.get("is_image_based")]
                        embedded = [s for s in subs if s.get("is_embedded")]
                        lang_name = LANGUAGE_MAP.get(plex_lang, plex_lang).title()
                        if image_based:
                            source_status["detail"] = (
                                f"Plex có {lang_name} sub dạng image ({', '.join(codecs)}) — không dùng được"
                            )
                        elif embedded:
                            source_status["detail"] = (
                                f"Plex có {lang_name} sub dạng embedded — không extract được"
                            )

            has_source_available = source_status["available"]

            # --- Target subtitle (Subsource fallback, chỉ khi chưa có trên Plex) ---
            vi_details = target_details  # Already fetched above

            vi_status: dict[str, Any] = {
                "available": has_vi_on_plex,
                "source": "plex" if has_vi_on_plex else None,
            }
            if vi_details["has_subtitle"] and not has_vi_text:
                subs = vi_details["subtitle_info"]
                embedded = [s for s in subs if s.get("is_embedded")]
                image_based = [s for s in subs if s.get("is_image_based")]
                codecs = [s["codec"] for s in subs]

                if image_based:
                    reason = f"dạng image-based ({', '.join(codecs)})"
                elif embedded:
                    reason = f"dạng embedded ({', '.join(codecs)}) — không extract được"
                else:
                    reason = f"không download được ({', '.join(codecs)})"

                lang_name = LANGUAGE_MAP.get(lang, lang).title()
                vi_status["detail"] = (
                    f"Plex có {vi_details['subtitle_count']} {lang_name} sub nhưng {reason}"
                )

            # 2) Tìm trên Subsource cho manual preview.
            # Dù target đã có trên Plex, vẫn trả về candidate thay thế để user chủ động chọn.
            vi_candidates: list[dict] = []
            source_search_order = ["en"] + [
                source_lang
                for source_lang in _FALLBACK_SOURCE_LANGS
                if source_lang != "en" and source_lang != lang
            ]
            langs_to_search = [lang]
            if not has_source_available:
                langs_to_search.extend(source_search_order)

            base_params = SubtitleSearchParams(
                language=lang,
                title=metadata.search_title,
                year=metadata.year,
                imdb_id=metadata.imdb_id,
                tmdb_id=metadata.tmdb_id,
                season=metadata.season_number,
                episode=metadata.episode_number,
                video_filename=video_filename,
            )

            try:
                multi_results = await self.subtitle_provider_manager.search_subtitles_multi_lang(
                    base_params,
                    langs_to_search,
                )
            except Exception as e:
                log.warning(f"[Preview] Subsource multi-lang search failed: {e}")
                multi_results = {}

            # Cache multi-lang provider results for fast subsequent manual operations
            cache_scope = self.subtitle_provider_manager.cache_scope
            for l_code, l_items in multi_results.items():
                if l_items:
                    l_params = base_params.model_copy(update={"language": l_code})
                    await self.cache_client.set_search_results(
                        l_params, l_items, scope=cache_scope
                    )

            # Kết quả target lang (VI)
            target_results = multi_results.get(lang, [])
            target_providers = sorted({r.provider for r in target_results})
            log.info(
                f"[Preview] Target provider results: {len(target_results)}",
                providers=target_providers,
            )
            vi_candidates = [
                {
                    "id": r.id,
                    "provider": r.provider,
                    "name": r.name,
                    "quality": r.quality_type,
                    "downloads": r.downloads,
                    "rating": r.rating,
                    "score": r.priority_score,
                }
                for r in target_results
            ]

            # Kết quả source lang (nếu chưa tìm được trên Plex)
            if not has_source_available:
                for fb_lang in source_search_order:
                    fb_results = multi_results.get(fb_lang, [])
                    if fb_results:
                        source_lang = fb_lang
                        lang_name = LANGUAGE_MAP.get(fb_lang, fb_lang).title()
                        source_candidates = [
                            {
                                "id": r.id,
                                "provider": r.provider,
                                "name": r.name,
                                "quality": r.quality_type,
                                "downloads": r.downloads,
                                "rating": r.rating,
                                "score": r.priority_score,
                            }
                            for r in fb_results
                        ]
                        source_status["available"] = True
                        has_source_available = True
                        source_providers = sorted({r.provider for r in fb_results})
                        source_status["source"] = "provider"
                        source_status["providers"] = source_providers
                        source_status["detail"] = (
                            f"Tìm được {len(source_candidates)} {lang_name} sub "
                            f"trên {', '.join(source_providers)}"
                        )
                        log.info(
                            f"[Preview] Source sub from providers: {fb_lang} ({len(source_candidates)})",
                            providers=source_providers,
                        )
                        break

                if not source_status["available"]:
                    existing_detail = source_status.get("detail")
                    if existing_detail:
                        source_status["detail"] = (
                            f"{existing_detail}; không có bản phù hợp từ provider đã bật"
                        )
                    else:
                        source_status["detail"] = (
                            "Không tìm thấy sub nguồn trên Plex hoặc provider đã bật"
                        )

            has_target_available = has_vi_on_plex or len(vi_candidates) > 0

            audio_status = self.audio_sync_client.availability(video)
            can_sync = audio_status["available"] and (has_vi_text or bool(vi_candidates))
            can_translate = has_source_available and self.translation_client.enabled and not has_vi_on_plex
            can_retranslate = has_source_available and self.translation_client.enabled
            can_improve = has_vi_text and self.translation_client.enabled

            return {
                "rating_key": rating_key,
                "title": str(metadata),
                "media_type": metadata.media_type,
                "source_status": source_status,
                "vi_status": vi_status,
                "has_source_on_plex": source_status["source"] == "plex",
                "has_source_available": has_source_available,
                "has_vi_on_plex": has_vi_on_plex,
                "has_vi_text_on_plex": has_vi_text,
                "has_vi_embedded_on_plex": bool(has_vi_on_plex and not has_vi_text),
                "source_candidates": source_candidates,
                "vi_candidates": vi_candidates,
                "subtitle_providers": self.subtitle_provider_manager.provider_status(),
                "can_sync": can_sync,
                "can_translate": can_translate,
                "can_retranslate": can_retranslate,
                "can_improve": can_improve,
                "source_lang": source_lang,
                "sync_enabled": audio_status["available"],
                "audio_status": audio_status,
            }

        finally:
            import shutil

            shutil.rmtree(dest_dir, ignore_errors=True)

    async def execute_sync_for_media(
        self,
        rating_key: str,
        subtitle_id: str | None = None,
        request_id: str | None = None,
        source_lang: str = "en",
    ) -> dict[str, Any]:
        """Align the selected target subtitle directly to Plex audio.

        source_lang remains an API input for translation/workspace compatibility;
        a subtitle reference is never accepted as evidence of audio timing.
        """
        log = RequestContextLogger(logger, request_id or rating_key[:8])

        log.info(
            f"[Sync] Manual sync requested for ratingKey: {rating_key} (source_lang={source_lang})"
        )

        # Get video from Plex
        video = await asyncio.to_thread(self.plex_client.get_video, rating_key)
        metadata = await asyncio.to_thread(self.plex_client.extract_metadata, video)
        log.info(f"[Sync] Media: {metadata}")
        video_filename = self._get_video_filename(video)

        import tempfile

        dest_dir = Path(tempfile.mkdtemp(prefix="audio_sync_", dir=self.temp_dir))

        try:
            audio_status = self.audio_sync_client.availability(video)
            if not audio_status["available"]:
                raise SyncClientError(audio_status["detail"])

            # Download Vietnamese subtitle: Plex first, provider fallback
            lang = self.runtime_config.default_language
            vi_path = None
            if not subtitle_id:
                vi_path = await asyncio.to_thread(
                    self.plex_client.download_existing_subtitle, video, lang, dest_dir,
                )
            vi_source = "plex"

            if not vi_path:
                log.info("[Sync] No Vietsub on Plex — searching subtitle providers...")
                vi_downloaded = await self._get_target_subtitle_from_providers(
                    metadata,
                    log,
                    dest_dir,
                    subtitle_id,
                    video_filename=video_filename,
                )
                if vi_downloaded:
                    vi_subtitle, vi_path = vi_downloaded
                    vi_source = vi_subtitle.provider

            if not vi_path:
                return {
                    "status": "error",
                    "message": f"No {lang} subtitle found on Plex or configured providers",
                }

            log.info(f"[Sync] Using Vietsub from {vi_source}: {vi_path.name}")

            # Perform sync
            output_path = dest_dir / f"synced.{lang}.srt"
            sync_stats = await self.audio_sync_client.sync_subtitles(video, vi_path, output_path)

            # Sync never deletes pre-existing subtitles, even with replace enabled.
            await self._upload_synced_subtitle(video, output_path, log)

            # Update persistent stats
            self.stats.increment("total_syncs")

            self.add_sync_history_entry(
                rating_key=rating_key,
                title=str(metadata),
                status="success",
                source="manual",
                anchors_found=sync_stats["anchors_found"],
                avg_offset_ms=sync_stats["avg_offset_ms"],
                ref_lang="audio",
                ref_source="plex_audio",
                model=self.runtime_config.openai_model,
            )

            await self.telegram_client.notify_sync_completed(
                title=str(metadata),
                anchors=sync_stats["anchors_found"],
                avg_offset_ms=sync_stats["avg_offset_ms"],
            )

            return {
                "status": "success",
                "message": f"Timing aligned to Plex audio ({sync_stats['avg_offset_ms']}ms, target: {vi_source})",
                "stats": sync_stats,
            }

        except SyncClientError as e:
            self.add_sync_history_entry(
                rating_key=rating_key,
                title=str(metadata),
                status="failed",
                source="manual",
                model=self.runtime_config.openai_model,
                error=str(e),
            )
            return {"status": "error", "message": str(e)}
        except PlexClientError as e:
            return {"status": "error", "message": f"Plex error: {e}"}
        finally:
            import shutil

            shutil.rmtree(dest_dir, ignore_errors=True)

    async def _get_target_subtitle_from_providers(
        self,
        metadata: MediaMetadata,
        log: RequestContextLogger,
        dest_dir: Path,
        subtitle_id: str | None = None,
        video_filename: str | None = None,
    ) -> tuple[SubtitleResult, Path] | None:
        """
        Tìm và download target subtitle từ các provider đã bật.

        Args:
            metadata: MediaMetadata
            log: Logger
            dest_dir: Thư mục lưu tạm
            subtitle_id: provider-qualified hoặc legacy raw subtitle ID (nếu user chọn từ UI)

        Returns:
            Tuple (subtitle, path) hoặc None
        """
        lang = self.runtime_config.default_language
        results = await self._find_subtitles(
            metadata,
            log,
            language=lang,
            video_filename=video_filename,
        )

        if not results:
            log.warning("[Sync] No target subtitle found from configured providers")
            return None

        # Nếu user chỉ định subtitle_id, tìm subtitle đó
        if subtitle_id:
            target = next((r for r in results if self._subtitle_id_matches(r, subtitle_id)), None)
            if target:
                results = [target]
            else:
                log.warning(f"[Sync] Requested subtitle ID {subtitle_id} not found")
                return None

        downloaded = await self._download_first_available(
            results,
            metadata,
            log,
            video_filename=video_filename,
        )
        if not downloaded:
            log.warning("[Sync] All provider subtitle downloads failed")
            return None

        subtitle, path = downloaded
        log.info(f"[Sync] Downloaded target subtitle from {subtitle.provider}: {subtitle.name}")
        return subtitle, path

    async def execute_manual_target_upload_for_media(
        self,
        rating_key: str,
        subtitle_id: str | None = None,
        request_id: str | None = None,
        use_cache: bool = True,
        search_override: SubtitleSearchParams | None = None,
    ) -> dict[str, Any]:
        """
        Chủ động tìm và upload target subtitle từ Subsource, bỏ qua skip rule của auto mode.

        Dùng cho trường hợp subtitle hiện có trên Plex sai episode hoặc user muốn thử bản khác.
        """
        log = RequestContextLogger(logger, request_id or rating_key[:8])
        lang = self.runtime_config.default_language

        log.info(f"[ManualUpload] Requested target subtitle upload for ratingKey: {rating_key}")

        video = await asyncio.to_thread(self.plex_client.get_video, rating_key)
        metadata = await asyncio.to_thread(self.plex_client.extract_metadata, video)
        video_filename = self._get_video_filename(video)
        search_params = self._search_params_for_media(
            metadata,
            language=lang,
            video_filename=video_filename,
            search_override=search_override,
        )

        dest_dir = self.temp_dir / f"{rating_key}_manual_upload"
        dest_dir.mkdir(parents=True, exist_ok=True)

        try:
            results = await self._search_subtitles_by_params(
                search_params,
                log,
                use_cache=use_cache,
            )
            if not results:
                return {
                    "status": "error",
                    "message": (
                        f"Không tìm thấy {search_params.language.upper()} subtitle phù hợp"
                    ),
                }

            selected_results = results
            if subtitle_id:
                selected = next(
                    (r for r in results if self._subtitle_id_matches(r, subtitle_id)), None
                )
                if not selected:
                    return {
                        "status": "error",
                        "message": f"Subtitle ID {subtitle_id} không còn nằm trong kết quả hiện tại",
                    }
                selected_results = [selected]

            downloaded = await self._download_first_available(
                selected_results,
                metadata,
                log,
                video_filename=video_filename,
            )
            if not downloaded:
                return {
                    "status": "error",
                    "message": f"Không tải được {search_params.language.upper()} subtitle đã chọn",
                }

            subtitle, subtitle_path = downloaded
            await self._upload_to_plex(video, subtitle_path, log, force_replace=True)

            self.stats.increment("total_downloads")

            await self.telegram_client.notify_subtitle_downloaded(
                title=str(metadata),
                subtitle_name=subtitle.name,
                language=lang,
                quality=subtitle.quality_type,
                rating_key=rating_key,
            )

            return {
                "status": "success",
                "message": f"Uploaded {lang.upper()} subtitle: {subtitle.name}",
                "subtitle": {
                    "id": subtitle.id,
                    "provider": subtitle.provider,
                    "name": subtitle.name,
                    "quality": subtitle.quality_type,
                    "downloads": subtitle.downloads,
                    "rating": subtitle.rating,
                },
            }
        finally:
            import shutil

            shutil.rmtree(dest_dir, ignore_errors=True)

    async def execute_translate_for_media(
        self,
        rating_key: str,
        request_id: str | None = None,
        from_lang: str = "en",
        use_cache: bool = True,
        source_subtitle_id: str | None = None,
        source_search_override: SubtitleSearchParams | None = None,
        pronoun_override: str | None = None,
    ) -> dict[str, Any]:

        """
        Chủ động dịch subtitle sang Vietnamese cho media item.

        Args:
            rating_key: Plex ratingKey
            request_id: Request ID for logging
            from_lang: Source language request từ UI (chỉ dùng cho observability)

        Returns:
            Dict với status và translation result
        """
        if self.is_translation_skipped(rating_key) or self.is_media_ignored(rating_key):
            return {"status": "skipped_translation", "message": "AI translation skipped for this media"}

        log = RequestContextLogger(logger, request_id or rating_key[:8])

        if not self.translation_client.enabled:
            return {"status": "error", "message": "Translation disabled — no OpenAI API key"}

        log.info(
            f"[Translate] Manual translation requested for ratingKey: {rating_key} (requested_from_lang={from_lang})"
        )

        video = await asyncio.to_thread(self.plex_client.get_video, rating_key)
        metadata = await asyncio.to_thread(self.plex_client.extract_metadata, video)

        resolved_source = await self._resolve_manual_translation_source(
            metadata=metadata,
            video=video,
            log=log,
            requested_from_lang=from_lang,
            source_subtitle_id=source_subtitle_id,
            source_search_override=source_search_override,
            use_cache=use_cache,
        )
        if not resolved_source:
            return {
                "status": "error",
                "message": "No suitable subtitle source found (Subsource target/EN and Plex fallback all failed)",
            }

        source_strategy = cast(str, resolved_source["source_strategy"])
        source_origin = cast(str, resolved_source["source_origin"])
        effective_from_lang = cast(str, resolved_source["effective_from_lang"])
        source_subtitle_path = cast(Path, resolved_source["source_subtitle_path"])
        used_final_fallback = source_strategy == "plex_source_fallback"

        log.info(
            f"[TranslatePath] strategy={source_strategy} origin={source_origin} "
            f"effective_from_lang={effective_from_lang}"
        )
        if used_final_fallback:
            log.warning("[TranslatePath] Using Plex subtitle fallback as last-resort source")

        result = await self._execute_translation(
            metadata=metadata,
            video=video,
            from_lang=effective_from_lang,
            to_lang=self.runtime_config.default_language,
            log=log,
            source_subtitle_path=source_subtitle_path,
            source_strategy=source_strategy,
            source_origin=source_origin,
            used_final_fallback=used_final_fallback,
            pronoun_override=pronoun_override,
        )

        if not result:
            return {"status": "error", "message": "Translation failed"}

        return result

    async def execute_improve_for_media(
        self,
        rating_key: str,
        request_id: str | None = None,
    ) -> dict[str, Any]:
        """
        Improve subtitle target hiện có trên Plex bằng AI (same-language refine).

        Args:
            rating_key: Plex ratingKey
            request_id: Request ID for logging

        Returns:
            Dict với status và improve result
        """
        log = RequestContextLogger(logger, request_id or rating_key[:8])

        if not self.translation_client.enabled:
            return {"status": "error", "message": "Translation disabled — no OpenAI API key"}

        video = await asyncio.to_thread(self.plex_client.get_video, rating_key)
        metadata = await asyncio.to_thread(self.plex_client.extract_metadata, video)
        target_lang = self.runtime_config.default_language

        dest_dir = self.temp_dir / f"{rating_key}_improve"
        dest_dir.mkdir(parents=True, exist_ok=True)

        try:
            source_subtitle_path = await asyncio.to_thread(
                self.plex_client.download_existing_subtitle,
                video,
                target_lang,
                dest_dir,
            )

            if not source_subtitle_path:
                return {
                    "status": "error",
                    "message": (
                        f"No text-based {target_lang.upper()} subtitle found on Plex to improve"
                    ),
                }

            result = await self._execute_translation(
                metadata=metadata,
                video=video,
                from_lang=target_lang,
                to_lang=target_lang,
                log=log,
                source_subtitle_path=source_subtitle_path,
                approval_type="improved",
                source_strategy="plex_target_improve",
                source_origin="plex",
                used_final_fallback=False,
            )

            if not result:
                return {"status": "error", "message": "Improve failed"}

            return result
        finally:
            import shutil

            shutil.rmtree(dest_dir, ignore_errors=True)

    async def _resolve_manual_translation_source(
        self,
        *,
        metadata: MediaMetadata,
        video: Video,
        log: RequestContextLogger,
        requested_from_lang: str = "en",
        source_subtitle_id: str | None = None,
        source_search_override: SubtitleSearchParams | None = None,
        use_cache: bool = True,
    ) -> dict[str, Any] | None:
        """
        Resolve source subtitle cho manual translation theo thứ tự cố định:
        1) Subsource target language
        2) Subsource English
        3) Plex subtitle fallback (EN trước, rồi ngôn ngữ khác != target)
        """
        target_lang = self.runtime_config.default_language
        video_filename = self._get_video_filename(video)

        # 0) Explicit provider source requested by API clients.
        if source_search_override or source_subtitle_id:
            effective_source_override = (
                source_search_override.model_copy(update={"language": requested_from_lang})
                if source_search_override
                else None
            )
            source_params = self._search_params_for_media(
                metadata,
                language=requested_from_lang,
                video_filename=video_filename,
                search_override=effective_source_override,
            )
            source_results = await self._search_subtitles_by_params(
                source_params,
                log,
                use_cache=use_cache,
            )
            if source_subtitle_id:
                selected = next(
                    (
                        result
                        for result in source_results
                        if self._subtitle_id_matches(result, source_subtitle_id)
                    ),
                    None,
                )
                if not selected and use_cache:
                    fresh_results = await self._search_subtitles_by_params(
                        source_params,
                        log,
                        use_cache=False,
                    )
                    selected = next(
                        (
                            result
                            for result in fresh_results
                            if self._subtitle_id_matches(result, source_subtitle_id)
                        ),
                        None,
                    )
                source_results = [selected] if selected else []

            if source_results:
                downloaded_source = await self._download_first_available(
                    source_results,
                    metadata,
                    log,
                    video_filename=video_filename,
                )
                if downloaded_source:
                    subtitle, subtitle_path = downloaded_source
                    log.info(
                        "[TranslatePath] Resolved from explicit provider source: "
                        f"{subtitle.provider}:{subtitle.id} {subtitle.name}"
                    )
                    return {
                        "source_subtitle_path": subtitle_path,
                        "effective_from_lang": source_params.language,
                        "source_strategy": "provider_explicit_translation",
                        "source_origin": subtitle.provider,
                    }
            log.info("[TranslatePath] Explicit provider source unavailable or download failed")

        # 1) Provider target language (only if caller specifically requested to improve/translate target_lang)
        if requested_from_lang == target_lang:
            target_results = await self._find_subtitles(
                metadata,
                log,
                language=target_lang,
                video_filename=video_filename,
            )
            if target_results:
                downloaded_target = await self._download_first_available(
                    target_results,
                    metadata,
                    log,
                    video_filename=video_filename,
                )
                if downloaded_target:
                    subtitle, subtitle_path = downloaded_target
                    log.info(
                        f"[TranslatePath] Resolved from provider target ({target_lang}): {subtitle.name}"
                    )
                    return {
                        "source_subtitle_path": subtitle_path,
                        "effective_from_lang": target_lang,
                        "source_strategy": "subsource_target_preferred",
                        "source_origin": "subsource",
                    }
            log.info(f"[TranslatePath] Provider target ({target_lang}) unavailable or download failed")

        # 2) Provider source language (requested_from_lang or English)
        search_lang = requested_from_lang if (requested_from_lang and requested_from_lang != target_lang) else "en"
        if target_lang != search_lang:
            en_params = SubtitleSearchParams(
                language=search_lang,
                title=metadata.search_title,
                year=metadata.year,
                imdb_id=metadata.imdb_id,
                tmdb_id=metadata.tmdb_id,
                season=metadata.season_number,
                episode=metadata.episode_number,
                video_filename=video_filename,
            )
            en_results = await self._search_subtitles_by_params(en_params, log)
            if en_results:
                downloaded_en = await self._download_first_available(
                    en_results,
                    metadata,
                    log,
                    video_filename=video_filename,
                )
                if downloaded_en:
                    subtitle, subtitle_path = downloaded_en
                    log.info(f"[TranslatePath] Resolved from provider {search_lang}: {subtitle.name}")
                    return {
                        "source_subtitle_path": subtitle_path,
                        "effective_from_lang": search_lang,
                        "source_strategy": "subsource_en_translation",
                        "source_origin": "subsource",
                    }
            log.info(f"[TranslatePath] Provider {search_lang} unavailable or download failed")

        # 3) Plex subtitle fallback (last-resort)
        dest_dir = self.temp_dir / metadata.rating_key
        dest_dir.mkdir(parents=True, exist_ok=True)

        plex_langs = await asyncio.to_thread(
            self.plex_client._get_existing_subtitle_languages, video
        )
        if not plex_langs:
            log.info("[TranslatePath] Plex fallback unavailable: no subtitle language on Plex")
            return None

        fallback_langs: list[str] = []
        if "en" in plex_langs and target_lang != "en":
            fallback_langs.append("en")
        fallback_langs.extend(
            sorted(lang for lang in plex_langs if lang not in {target_lang, "en"})
        )

        for lang in fallback_langs:
            plex_path = await asyncio.to_thread(
                self.plex_client.download_existing_subtitle,
                video,
                lang,
                dest_dir,
            )
            if plex_path:
                log.info(f"[TranslatePath] Resolved from Plex fallback language: {lang}")
                return {
                    "source_subtitle_path": plex_path,
                    "effective_from_lang": lang,
                    "source_strategy": "plex_source_fallback",
                    "source_origin": "plex",
                }

        log.info("[TranslatePath] Plex fallback failed: no downloadable text subtitle")
        return None

    async def _try_translation_fallback(
        self,
        metadata: MediaMetadata,
        video: Video,
        sub_details: dict,
        log: RequestContextLogger,
    ) -> dict[str, str] | None:
        """
        Fallback: Search English subtitle và translate sang Vietnamese.

        Args:
            metadata: MediaMetadata
            video: Plex Video object
            sub_details: Subtitle details dict
            log: Logger instance

        Returns:
            Dict với status nếu thành công, None nếu fail
        """
        ss = self.config.subtitle_settings
        can_translate = ss.translation_enabled or ss.auto_translate_if_no_vi
        if not can_translate:
            return None

        if not self.translation_client.enabled:
            log.warning("Translation requested but no OpenAI API key configured")
            return None

        # Check if we already have a Vietnamese subtitle that is translated or retail quality
        if sub_details["has_subtitle"] and ss.replace_existing:
            existing_quality = self._detect_existing_quality(sub_details["subtitle_info"])
            quality_ranking = {
                "retail": 3,
                "translated": 2,
                "ai": 1,
                "unknown": 0,
            }
            if quality_ranking.get(existing_quality, 0) >= 2:  # translated or better
                log.info(
                    f"[Step 4/7] ⏭ Skipping translation fallback: existing subtitle has equal or better quality ({existing_quality})"
                )
                return {
                    "status": "skipped",
                    "message": f"Existing subtitle has equal or better quality than translated ({existing_quality})",
                }

        log.info("Translation fallback: Searching English subtitle")

        # Lấy video filename để dùng cho similarity matching
        video_filename = None
        try:
            if video.media and video.media[0].parts:
                video_filename = Path(video.media[0].parts[0].file).name
                log.debug(f"Video filename for similarity: {video_filename}")
        except Exception:
            pass

        # Search English subtitle on Subsource (with filename similarity fallback)
        en_search_params = SubtitleSearchParams(
            language="en",
            title=metadata.search_title,
            year=metadata.year,
            imdb_id=metadata.imdb_id,
            tmdb_id=metadata.tmdb_id,
            season=metadata.season_number,
            episode=metadata.episode_number,
            video_filename=video_filename,
        )

        en_results = await self._search_subtitles_by_params(en_search_params, log)

        if en_results:
            log.info(f"Found {len(en_results)} English subtitle(s) on Subsource")
        else:
            log.warning("No English subtitle found on Subsource")
            return None

        log.info("Translation fallback ready, executing direct translation...")

        return await self._execute_translation(
            metadata=metadata,
            video=video,
            from_lang="en",
            to_lang=self.runtime_config.default_language,
            log=log,
            source_subtitle_path=None,
            approval_type="auto_approved",
        )

    async def _search_subtitles_by_params(
        self,
        params: SubtitleSearchParams,
        log: RequestContextLogger,
        use_cache: bool = True,
    ) -> list[SubtitleResult]:
        """
        Helper to search subtitles với custom params.

        Returns:
            List of SubtitleResult sorted by priority
        """
        # Try cache first
        cache_scope = self.subtitle_provider_manager.cache_scope
        cached_results = (
            await self.cache_client.get_search_results(params, scope=cache_scope)
            if use_cache
            else None
        )
        if cached_results:
            cached_providers = sorted({r.provider for r in cached_results})
            log.info(
                f"Cache hit: {len(cached_results)} subtitle(s)",
                providers=cached_providers,
                cache_scope=cache_scope,
            )
            return await self._validate_subtitle_matches(params, cached_results, log)

        try:
            results = await self.subtitle_provider_manager.search_subtitles(params)
        except Exception as e:
            log.warning(f"Subtitle provider search failed: {e} — treating as no results")
            results = []

        results = await self._validate_subtitle_matches(params, results, log)

        if results and use_cache:
            await self.cache_client.set_search_results(params, results, scope=cache_scope)

        return results

    async def _validate_subtitle_matches(
        self,
        params: SubtitleSearchParams,
        results: list[SubtitleResult],
        log: RequestContextLogger,
    ) -> list[SubtitleResult]:
        """Validate ambiguous candidates before they can be selected or cached."""
        if not results:
            return []

        trusted: list[SubtitleResult] = []
        ambiguous: list[SubtitleResult] = []
        rejected: list[SubtitleResult] = []

        for candidate in results:
            status, reason = self._deterministic_match_status(params, candidate)
            if status == "trusted":
                trusted.append(
                    candidate.model_copy(
                        update={
                            "match_validation": "trusted",
                            "match_confidence": 1.0,
                            "match_reason": reason,
                        }
                    )
                )
            elif status == "ambiguous":
                ambiguous.append(candidate)
            else:
                rejected.append(
                    candidate.model_copy(
                        update={
                            "match_validation": "rejected",
                            "match_confidence": 0.0,
                            "match_reason": reason,
                        }
                    )
                )

        if rejected:
            log.info(
                f"Rejected {len(rejected)} subtitle candidate(s) by deterministic metadata",
                rejected=[r.name for r in rejected[:5]],
            )

        accepted = trusted
        settings = self.config.subtitle_settings
        if ambiguous and settings.ai_validate_subtitle_matches:
            if not self.match_validator_client.enabled:
                log.warning(
                    f"Dropping {len(ambiguous)} ambiguous subtitle candidate(s): "
                    "AI validation enabled but OpenAI API key is not configured"
                )
            else:
                log.info(f"AI-validating {len(ambiguous)} ambiguous subtitle candidate(s)")
                try:
                    decisions = await self.match_validator_client.validate_candidates(
                        params,
                        ambiguous,
                    )
                    decisions_by_id = {decision.subtitle_id: decision for decision in decisions}
                    min_confidence = settings.ai_match_min_confidence
                    for candidate in ambiguous:
                        decision = decisions_by_id.get(candidate.id)
                        if decision and decision.is_match and decision.confidence >= min_confidence:
                            accepted.append(
                                candidate.model_copy(
                                    update={
                                        "match_validation": "ai_verified",
                                        "match_confidence": decision.confidence,
                                        "match_reason": decision.reason,
                                    }
                                )
                            )
                        else:
                            reason = decision.reason if decision else "AI returned no decision"
                            confidence = decision.confidence if decision else 0.0
                            log.info(
                                f"AI rejected subtitle candidate: {candidate.name}",
                                confidence=confidence,
                                reason=reason,
                            )
                except Exception as e:
                    log.warning(
                        f"AI subtitle match validation failed: {e}. "
                        f"Dropping {len(ambiguous)} ambiguous candidate(s)."
                    )
        elif ambiguous:
            accepted.extend(ambiguous)

        if len(accepted) != len(results):
            log.info(f"Subtitle match validation kept {len(accepted)}/{len(results)} candidate(s)")

        return self._sort_validated_subtitles(accepted, params)

    @staticmethod
    def _deterministic_match_status(
        params: SubtitleSearchParams,
        candidate: SubtitleResult,
    ) -> tuple[str, str]:
        """Return trusted/ambiguous/rejected based on explicit metadata only."""
        if params.season is None or params.episode is None:
            return "trusted", "No episode constraint in requested media"

        if candidate.season is not None and candidate.season != params.season:
            return "rejected", (
                f"Candidate season {candidate.season} != requested season {params.season}"
            )
        if candidate.episode is not None and candidate.episode != params.episode:
            return "rejected", (
                f"Candidate episode {candidate.episode} != requested episode {params.episode}"
            )

        if candidate.season == params.season and candidate.episode == params.episode:
            return "trusted", "Explicit season and episode match"

        if candidate.season == params.season and candidate.episode is None:
            return "ambiguous", "Season pack or missing episode"

        if candidate.season is None and candidate.episode is None:
            return "ambiguous", "Candidate has no explicit season/episode metadata"

        return "ambiguous", "Candidate has partial episode metadata"

    @staticmethod
    def _sort_validated_subtitles(
        results: list[SubtitleResult],
        params: SubtitleSearchParams,
    ) -> list[SubtitleResult]:
        def sort_key(result: SubtitleResult) -> tuple[float, int]:
            similarity = 0.0
            if params.video_filename:
                similarity = SubsourceClient._filename_similarity(
                    params.video_filename, result.name
                )
            return similarity, result.priority_score

        return sorted(results, key=sort_key, reverse=True)

    async def _download_first_available(
        self,
        subtitles: list[SubtitleResult],
        metadata: MediaMetadata,
        log: RequestContextLogger,
        video_filename: str | None = None,
    ) -> tuple[SubtitleResult, Path] | None:
        """
        Thử download lần lượt từng subtitle cho đến khi thành công.

        Returns:
            Tuple (subtitle, path) hoặc None nếu tất cả fail
        """
        for i, candidate in enumerate(subtitles):
            try:
                log.info(f"Downloading subtitle ({i+1}/{len(subtitles)}): {candidate.name}")
                path = await self._download_subtitle(
                    candidate,
                    metadata,
                    log,
                    video_filename=video_filename,
                )
                if candidate.language in ("vi", "vie"):
                    try:
                        sample = path.read_text(encoding="utf-8-sig", errors="ignore")[:50000]
                        if not has_vietnamese_diacritics(sample, min_count=5):
                            log.warning(
                                f"Downloaded subtitle '{candidate.name}' for language '{candidate.language}' has no Vietnamese diacritics; rejecting as mislabeled"
                            )
                            path.unlink(missing_ok=True)
                            if i < len(subtitles) - 1:
                                log.info("Trying next subtitle...")
                            continue
                    except Exception as verify_err:
                        log.warning(f"Failed to verify language content for '{candidate.name}': {verify_err}")
                return candidate, path
            except Exception as e:
                log.warning(f"Download failed for '{candidate.name}': {e}")
                if i < len(subtitles) - 1:
                    log.info("Trying next subtitle...")
                continue
        return None

    @staticmethod
    def _subtitle_id_matches(subtitle: SubtitleResult, requested_id: str) -> bool:
        """Accept legacy raw IDs and provider-qualified IDs from the UI."""
        return requested_id in {
            subtitle.id,
            f"{subtitle.provider}:{subtitle.id}",
        }

    def get_translation_stats(self) -> dict:
        """Get translation statistics (from persistent store)."""
        all_stats = self.stats.get_all()
        return {
            "total_translations": all_stats["total_translations"],
            "total_lines": all_stats["total_translation_lines"],
        }

    # ── Translation History ─────────────────────────────────────────────

    def _load_history(self) -> list[dict]:
        """Load translation history từ JSON file."""
        try:
            if self._history_path.exists():
                data = json.loads(self._history_path.read_text(encoding="utf-8"))
                if isinstance(data, list):
                    return data
        except (json.JSONDecodeError, OSError) as e:
            logger.warning(f"Failed to load translation history: {e}")
        return []

    def _save_history(self) -> None:
        """Persist translation history to JSON file."""
        try:
            self._history_path.parent.mkdir(parents=True, exist_ok=True)
            self._history_path.write_text(
                json.dumps(self._translation_history, indent=2, ensure_ascii=False),
                encoding="utf-8",
            )
        except OSError as e:
            logger.warning(f"Failed to save translation history: {e}")

    def add_history_entry(
        self,
        *,
        rating_key: str,
        title: str,
        from_lang: str,
        to_lang: str,
        status: str,
        lines_translated: int = 0,
        cost_usd: float = 0.0,
        model: str = "",
        source_strategy: str | None = None,
        source_origin: str | None = None,
        used_final_fallback: bool = False,
    ) -> None:
        """
        Ghi một entry vào translation history.

        Args:
            status: "approved" | "auto_approved" | "rejected"
        """
        entry = {
            "rating_key": rating_key,
            "title": title,
            "from_lang": from_lang,
            "to_lang": to_lang,
            "status": status,
            "lines_translated": lines_translated,
            "cost_usd": cost_usd,
            "model": model,
            "source_strategy": source_strategy,
            "source_origin": source_origin,
            "used_final_fallback": used_final_fallback,
            "timestamp": datetime.now().isoformat(),
        }
        with self._history_lock:
            self._translation_history.insert(0, entry)
            # Giới hạn 200 entries để tránh file quá lớn
            self._translation_history = self._translation_history[:200]
            self._save_history()
        logger.info(f"Translation history: [{status}] {title} ({from_lang}→{to_lang})")

    def get_translation_history(self, limit: int = 50) -> list[dict]:
        """Get translation history, mới nhất trước."""
        with self._history_lock:
            return self._translation_history[:limit]

    # ── Sync History ─────────────────────────────────────────────────

    def _load_sync_history(self) -> list[dict]:
        """Load sync history từ JSON file."""
        try:
            if self._sync_history_path.exists():
                data = json.loads(self._sync_history_path.read_text(encoding="utf-8"))
                if isinstance(data, list):
                    return data
        except (json.JSONDecodeError, OSError) as e:
            logger.warning(f"Failed to load sync history: {e}")
        return []

    def _save_sync_history(self) -> None:
        """Persist sync history to JSON file."""
        try:
            self._sync_history_path.parent.mkdir(parents=True, exist_ok=True)
            self._sync_history_path.write_text(
                json.dumps(self._sync_history, indent=2, ensure_ascii=False),
                encoding="utf-8",
            )
        except OSError as e:
            logger.warning(f"Failed to save sync history: {e}")

    def add_sync_history_entry(
        self,
        *,
        rating_key: str,
        title: str,
        status: str,
        source: str,
        anchors_found: int = 0,
        avg_offset_ms: int = 0,
        ref_lang: str = "",
        ref_source: str = "",
        model: str = "",
        error: str = "",
    ) -> None:
        """Ghi một entry vào sync history."""
        entry = {
            "rating_key": rating_key,
            "title": title,
            "status": status,
            "source": source,
            "anchors_found": anchors_found,
            "avg_offset_ms": avg_offset_ms,
            "ref_lang": ref_lang,
            "ref_source": ref_source,
            "model": model,
            "error": error,
            "timestamp": datetime.now().isoformat(),
        }
        with self._sync_history_lock:
            self._sync_history.insert(0, entry)
            self._sync_history = self._sync_history[:200]
            self._save_sync_history()
        logger.info(f"Sync history: [{status}] {title} ({source})")

    def get_sync_history(self, limit: int = 50) -> list[dict]:
        """Get sync history, mới nhất trước."""
        with self._sync_history_lock:
            return self._sync_history[:limit]

    def _get_logger(self, request_id: str) -> RequestContextLogger:
        """Create logger với request ID."""
        return RequestContextLogger(logger, request_id)

    async def _execute_translation(
        self,
        metadata: MediaMetadata,
        video: Video,
        from_lang: str,
        to_lang: str,
        log: RequestContextLogger,
        source_subtitle_path: Path | None = None,
        approval_type: str = "approved",
        source_strategy: str | None = None,
        source_origin: str | None = None,
        used_final_fallback: bool = False,
        pronoun_override: str | None = None,
    ) -> dict[str, str] | None:
        """
        Execute translation (called after approval).

        Args:
            metadata: MediaMetadata
            video: Plex Video object
            from_lang: Source language
            to_lang: Target language
            log: Logger instance
            source_subtitle_path: Pre-downloaded subtitle path (e.g. from Plex).
                                  If None, will search and download from Subsource.
            approval_type: "approved" (manual) or "auto_approved" (auto mode)

        Returns:
            Dict với status nếu thành công
        """
        if source_subtitle_path is None:
            # Search and download from Subsource
            search_params = SubtitleSearchParams(
                language=from_lang,
                title=metadata.search_title,
                year=metadata.year,
                imdb_id=metadata.imdb_id,
                tmdb_id=metadata.tmdb_id,
                season=metadata.season_number,
                episode=metadata.episode_number,
            )

            results = await self._search_subtitles_by_params(search_params, log)
            if not results:
                log.warning(f"No {from_lang} subtitle found for translation")
                return None

            downloaded = await self._download_first_available(results, metadata, log)
            if not downloaded:
                log.warning(f"All {from_lang} subtitle downloads failed")
                return None

            source_subtitle, source_subtitle_path = downloaded
            log.info(f"Using {from_lang} subtitle: {source_subtitle.name}")
        else:
            log.info(f"Using pre-downloaded subtitle: {source_subtitle_path}")

        # Notify translation started
        await self.telegram_client.notify_translation_started(
            title=str(metadata),
            from_lang=from_lang,
            to_lang=to_lang,
        )

        # Translate
        try:
            log.info(f"Translating {from_lang} subtitle to {to_lang}...")

            target_subtitle_path = (
                source_subtitle_path.parent / f"{source_subtitle_path.stem}.{to_lang}.srt"
            )

            concurrency = self.config.subtitle_settings.translation_batch_concurrency

            char_context = None
            if getattr(self.config.subtitle_settings, "enable_character_context", True):
                try:
                    char_context = await self.get_or_create_character_matrix(
                        rating_key=metadata.rating_key,
                        source_subtitle_path=source_subtitle_path,
                        pronoun_override=pronoun_override,
                        log=log,
                    )
                except Exception as e:
                    log.warning(f"Could not build character context: {e}")

            stats = await self.translation_client.translate_srt_file(
                srt_path=source_subtitle_path,
                output_path=target_subtitle_path,
                from_lang=from_lang,
                to_lang=to_lang,
                max_concurrent=concurrency,
                media_metadata=self._translation_metadata_payload(metadata, video),
                character_context=char_context,
                pronoun_override=pronoun_override,
            )
            log.info(f"✓ Translation completed: {stats['lines_translated']} lines")

            # Upload translated subtitle
            await self._upload_to_plex(video, target_subtitle_path, log, force_replace=True)

            # Notify success
            await self.telegram_client.notify_translation_completed(
                title=str(metadata),
                to_lang=to_lang,
                lines_translated=stats["lines_translated"],
                rating_key=metadata.rating_key,
            )

            # Update persistent stats
            self.stats.increment("total_downloads")
            self.stats.increment("total_translations")
            self.stats.increment("total_translation_lines", stats["lines_translated"])

            # Record translation history
            self.add_history_entry(
                rating_key=metadata.rating_key,
                title=str(metadata),
                from_lang=from_lang,
                to_lang=to_lang,
                status=approval_type,
                lines_translated=stats["lines_translated"],
                cost_usd=stats.get("cost_usd", 0.0),
                model=stats.get("model", ""),
                source_strategy=source_strategy,
                source_origin=source_origin,
                used_final_fallback=used_final_fallback,
            )

            return {
                "status": "success",
                "message": f"Translated subtitle uploaded ({stats['lines_translated']} lines)",
                "stats": stats,
            }

        except TranslationClientError as e:
            log.error(f"Translation failed: {e}")
            await self.telegram_client.notify_error(
                title=str(metadata),
                error_message=f"Translation failed: {e}",
                rating_key=metadata.rating_key,
            )
            return None

    async def get_or_create_character_matrix(
        self,
        rating_key: str,
        source_subtitle_path: Path | None = None,
        pronoun_override: str | None = None,
        log: RequestContextLogger | None = None,
    ) -> dict[str, Any]:
        """
        Get or generate Character Matrix for consistent Vietnamese pronouns.
        For TV episodes, automatically caches at the Show level.
        """
        if not self.translation_client.enabled:
            return {}

        media_ctx = await asyncio.to_thread(self.plex_client.get_media_characters_context, rating_key)
        parent_key = media_ctx.get("parent_rating_key") or rating_key

        cache_key = f"char_matrix_{parent_key}"
        if pronoun_override and pronoun_override.strip():
            cache_key += f"_{hash(pronoun_override.strip())}"

        cached = self._character_matrix_cache.get(cache_key)
        if cached:
            if log:
                log.info(f"[CharContext] Using cached Character Matrix for key {cache_key}")
            return cached

        sample_lines: list[str] = []
        if source_subtitle_path and source_subtitle_path.exists():
            try:
                entries = self.translation_client.parse_srt_file(source_subtitle_path)
                sample_lines = [e["text"] for e in entries[:80]]
            except Exception as e:
                if log:
                    log.warning(f"Could not parse sample lines from {source_subtitle_path}: {e}")

        if log:
            log.info(f"[CharContext] Generating Character Matrix for {media_ctx.get('title')}...")

        matrix = await self.translation_client.generate_character_matrix(
            media_context=media_ctx,
            sample_subtitles=sample_lines,
            pronoun_override=pronoun_override,
        )

        if matrix:
            self._character_matrix_cache.set(cache_key, matrix)

        return matrix
    @staticmethod
    def _translation_metadata_payload(
        metadata: MediaMetadata,
        video: Video | None = None,
    ) -> dict[str, Any]:
        """Metadata sent to AI translation for episode/movie context."""
        return {
            "rating_key": metadata.rating_key,
            "media_type": metadata.media_type,
            "title": metadata.title,
            "episode_summary": getattr(video, "summary", None) if video else None,
            "search_title": metadata.search_title,
            "show_title": metadata.show_title,
            "year": metadata.year,
            "imdb_id": metadata.imdb_id,
            "tmdb_id": metadata.tmdb_id,
            "season_number": metadata.season_number,
            "episode_number": metadata.episode_number,
        }

    def get_library_sections(self, use_cache: bool = True) -> list[dict]:
        """Fetch Plex library sections."""
        return self.plex_client.get_sections(use_cache=use_cache)

    def clear_plex_cache(self, rating_key: str | None = None, section_key: str | None = None) -> dict[str, Any]:
        """Invalidate specific item/section or clear all Plex caches."""
        if rating_key:
            self.plex_client.invalidate_item_cache(rating_key)
            return {"cleared": "item", "rating_key": str(rating_key)}
        if section_key:
            self.plex_client.invalidate_section_cache(section_key)
            return {"cleared": "section", "section_key": str(section_key)}
        self.plex_client.clear_all_caches()
        return {"cleared": "all"}

    def get_plex_cache_stats(self) -> dict[str, Any]:
        """Return Plex cache statistics."""
        return self.plex_client.get_cache_stats()
    def get_library_items(
        self,
        section_key: str,
        query: str | None = None,
        offset: int = 0,
        limit: int = 50,
        subtitle_filter: str = "missing_vi",
        sort: str | None = None,
        use_cache: bool = True,
        include_stats: bool = True,
    ) -> dict:
        ignored = self.config.subtitle_settings.ignored_media
        sk = str(section_key)

        if subtitle_filter == "ignored":
            # Liệt kê từ metadata đã lưu — không cần gọi Plex
            rows = [
                {
                    "rating_key": rk,
                    "title": meta.get("title") or f"#{rk}",
                    "year": meta.get("year"),
                    "type": meta.get("type") or "movie",
                    "thumb": True,
                    "summary": "",
                    "genres": [],
                    "has_vi": False,
                    "can_translate": False,
                    "ignored": True,
                }
                for rk, meta in ignored.items()
                if (meta or {}).get("section_key") == sk
            ]
            q = (query or "").strip().lower()
            if q:
                rows = [r for r in rows if q in r["title"].lower()]
            rows.sort(key=lambda r: r["title"].lower())
            base = self.plex_client.get_section_items(
                section_key=section_key, offset=0, limit=1, subtitle_filter="all", use_cache=True,
                exclude_audio_language=self._native_exclude_language(),
                include_stats=include_stats,
            )
            stats = dict(base.get("stats") or {})
            stats["ignored"] = len([1 for m in ignored.values() if (m or {}).get("section_key") == sk])
            if isinstance(stats.get("missing_vi"), int):
                stats["missing_vi"] = max(0, stats["missing_vi"] - stats["ignored"])
            return {**{k: v for k, v in base.items() if k not in ("items", "stats")},
                    "total_size": len(rows), "offset": 0, "limit": len(rows), "items": rows, "stats": stats}

        data = self.plex_client.get_section_items(
            section_key=section_key, query=query, offset=offset, limit=limit,
            subtitle_filter=subtitle_filter, sort=sort, use_cache=use_cache,
            exclude_audio_language=self._native_exclude_language(),
            include_stats=include_stats,
        )
        result = dict(data)
        items = []
        for item in data.get("items", []):
            item = self._apply_translation_skip_to_item(item)
            item["ignored"] = str(item.get("rating_key")) in ignored
            if item["ignored"]:
                item["can_translate"] = False
                # Các bộ lọc "cần xử lý" không hiện media đã bỏ qua
                if subtitle_filter in ("missing_vi", "can_translate"):
                    continue
            items.append(item)
        result["items"] = items
        if "stats" in result and result["stats"]:
            stats = dict(result["stats"])
            stats["can_translate"] = sum(1 for item in items if item.get("can_translate"))
            section_ignored = sum(1 for m in ignored.values() if (m or {}).get("section_key") == sk)
            stats["ignored"] = section_ignored
            if isinstance(stats.get("missing_vi"), int):
                stats["missing_vi"] = max(0, stats["missing_vi"] - section_ignored)
            result["stats"] = stats
        return result

    def get_library_section_stats(
        self,
        section_key: str,
        use_cache: bool = True,
    ) -> dict:
        """Fetch overall section statistics including ignored media."""
        ignored = self.config.subtitle_settings.ignored_media
        sk = str(section_key)
        stats = self.plex_client.get_section_stats(
            section_key=section_key,
            use_cache=use_cache,
            exclude_audio_language=self._native_exclude_language(),
        )
        stats = dict(stats or {})
        section_ignored = len([1 for m in ignored.values() if (m or {}).get("section_key") == sk])
        stats["ignored"] = section_ignored
        if isinstance(stats.get("missing_vi"), int):
            stats["missing_vi"] = max(0, stats["missing_vi"] - section_ignored)
        return stats

    def _native_exclude_language(self) -> str | None:
        if not self.config.subtitle_settings.skip_native_language:
            return None
        return self.runtime_config.default_language or "vi"

    def get_show_tree(self, rating_key: str, use_cache: bool = True) -> dict:
        target_lang = self.runtime_config.default_language or "vi"
        data = self.plex_client.get_show_tree(rating_key=rating_key, target_lang=target_lang, source_lang="en", use_cache=use_cache)
        result = dict(data)
        result["ignored"] = self.is_media_ignored(rating_key)
        result["seasons"] = []
        result["can_translate_count"] = 0
        for season in data.get("seasons", []):
            season_copy = dict(season)
            season_copy["episodes"] = [self._apply_translation_skip_to_item(ep) for ep in season.get("episodes", [])]
            result["can_translate_count"] += sum(1 for ep in season_copy["episodes"] if ep.get("can_translate"))
            result["seasons"].append(season_copy)
        return result

    def get_movie_details(self, rating_key: str, use_cache: bool = True) -> dict:
        target_lang = self.runtime_config.default_language or "vi"
        data = self.plex_client.get_movie_details(rating_key=rating_key, target_lang=target_lang, source_lang="en", use_cache=use_cache)
        result = self._apply_translation_skip_to_item(data)
        result["ignored"] = self.is_media_ignored(rating_key)
        if result["ignored"]:
            result["can_translate"] = False
        return result

    async def batch_upload_target(
        self,
        rating_keys: list[str],
        use_cache: bool = True,
    ) -> list[dict[str, Any]]:
        """Batch process finding and uploading target subtitles for multiple items."""
        results = []
        for rk in rating_keys:
            try:
                res = await self.execute_manual_target_upload_for_media(
                    rating_key=rk,
                    use_cache=use_cache,
                )
                results.append({"rating_key": rk, "success": True, "result": res})
            except Exception as e:
                logger.error(f"Batch upload failed for {rk}: {e}")
                results.append({"rating_key": rk, "success": False, "error": str(e)})
            await asyncio.sleep(1)
        return results

    async def batch_translate(
        self,
        rating_keys: list[str],
    ) -> list[dict[str, Any]]:
        """Batch translate multiple items from English to target language."""
        results = []
        for rk in rating_keys:
            try:
                res = await self.execute_translate_for_media(rating_key=rk)
                results.append({"rating_key": rk, "success": True, "result": res})
            except Exception as e:
                logger.error(f"Batch translation failed for {rk}: {e}")
                results.append({"rating_key": rk, "success": False, "error": str(e)})
            await asyncio.sleep(2)
        return results
