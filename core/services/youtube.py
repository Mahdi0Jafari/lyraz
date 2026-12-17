# core/services/youtube.py

import os
import re
import time
import shutil
import asyncio
import logging
import subprocess
import requests
import yt_dlp
from ytmusicapi import YTMusic
from core.config import Config
from core.services import request_log
from core.services.matching import PREVIEW_SECONDS, check as check_song, is_known

# ایمپورت‌های مربوط به Mutagen برای تزریق متادیتا در سطح باینری
from mutagen.mp3 import MP3
from mutagen.id3 import ID3, APIC, USLT, SYLT, TIT2, TPE1, error

logger = logging.getLogger(__name__)

# Compose DNS uses the service name `pot`. Lyraz_pot is only the local container_name.
_POT_BASE_URLS = [
    'http://pot:4416',
    'http://Lyraz_pot:4416',
    'http://172.17.0.1:4416',
    'http://127.0.0.1:4416',
]

class _ErrorLog:
    """yt-dlp hides errors with ignoreerrors; keep them so a block can be recognised."""
    def __init__(self):
        self.lines = []

    def debug(self, msg):
        pass

    info = warning = debug

    def error(self, msg):
        self.lines.append(str(msg))
        logger.warning(f"[yt-dlp] {str(msg)[:200]}")

    def has(self, text):
        return any(text in line for line in self.lines)


class YouTubeService:
    _blocked_until = 0

    def __init__(self, download_sub_dir="yt_cache"):
        # مسیر دانلود در پوشه instance
        self.download_dir = os.path.join(Config.INSTANCE_PATH, download_sub_dir)
        
        # ساخت پوشه اگر نباشد
        if not os.path.exists(self.download_dir):
            try:
                os.makedirs(self.download_dir)
            except OSError:
                pass
            
        self.yt = YTMusic()
        self.ffmpeg_path = shutil.which("ffmpeg") or "/usr/local/bin/ffmpeg" or "/opt/homebrew/bin/ffmpeg"

    def clean_artist_name(self, artist):
        """حذف پسوند متداول - Topic از کانال‌های اتوماتیک یوتیوب"""
        if not artist:
            return "Unknown Artist"
        artist = re.sub(r'\s*-\s*Topic$', '', artist, flags=re.IGNORECASE).strip()
        return artist if artist else "Unknown Artist"

    def search(self, query):
        try:
            res = self.yt.search(query, filter="songs", limit=16)
            if res:
                return res
        except Exception as e:
            logger.warning(f"YTMusic API Search Error for '{query}': {e}, falling back to yt-dlp...")

        # پلن پشتیبان با ساندکلاد (ضد فیلتر و بدون خطای 403)
        try:
            import yt_dlp
            ydl_opts = {
                'extract_flat': True,
                'quiet': True,
                'skip_download': True,
                'no_warnings': True,
                'socket_timeout': 5,
            }
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                info = ydl.extract_info(f"scsearch10:{query}", download=False)
                entries = info.get('entries', [])
                results = []
                for e in entries:
                    if e and e.get('id'):
                        results.append({
                            'videoId': f"sc_{e.get('id')}",
                            'title': e.get('title', 'Unknown Track'),
                            'artists': [{'name': e.get('uploader', 'Unknown Artist')}],
                            'duration_seconds': e.get('duration', 0),
                            'thumbnails': [{'url': e.get('thumbnail')}]
                        })
                if results:
                    return results
        except Exception as sc_err:
            logger.error(f"SoundCloud fallback search error for '{query}': {sc_err}")

        return []

    def find_best_match(self, query, title=None, artist=None, duration=None):
        """
        Find the id of the requested song. Every candidate must pass the shared
        song check, so a source with no real match hands over to the next one
        instead of returning whatever came first.
        """
        search_query = query or f"{artist or ''} {title or ''}".strip()
        if not is_known(title):
            # Free-text search: there is nothing to compare against, trust the ranking.
            results = self.search(search_query)
            return results[0].get('videoId') if results else None

        searches = (
            ('ytmusic', lambda: self._ytmusic_candidates(search_query, "songs")),
            ('ytmusic-video', lambda: self._ytmusic_candidates(search_query, "videos")),
            ('soundcloud', lambda: self._flat_candidates(f"scsearch10:{search_query}")),
            ('youtube', lambda: self._flat_candidates(f"ytsearch10:{search_query}")),
        )
        for source, run in searches:
            best = self.pick_candidates(run(), title, artist, duration)
            if best:
                score, cand = best[0]
                logger.info(f"🎯 Match from {source} (score {score}): {cand['title']} [{cand['id']}]")
                request_log.step(f"match {source}: {cand['title']} / {cand['artist']} {cand['duration']}s score={score}")
                return cand['id']
            request_log.step(f"match {source}: none")
        return None

    @staticmethod
    def pick_candidates(candidates, title, artist, duration):
        """Keep only candidates that are the requested song, best first."""
        kept = []
        for cand in candidates:
            ok, score, _ = check_song(title, artist, duration, cand['title'], cand['artist'], cand['duration'],
                                      credit=cand.get('credit', 'length'))
            if ok:
                kept.append((score, cand))
        return sorted(kept, key=lambda item: item[0], reverse=True)

    def _ytmusic_candidates(self, query, kind):
        try:
            found = self.yt.search(query, filter=kind, limit=12) or []
        except Exception as e:
            logger.warning(f"YTMusic {kind} search failed: {e}")
            return []
        return [{
            'id': row['videoId'],
            'url': f"https://www.youtube.com/watch?v={row['videoId']}",
            'title': row.get('title') or '',
            'artist': ', '.join(a.get('name') or '' for a in row.get('artists') or []),
            'duration': self._seconds(row.get('duration_seconds') or row.get('duration')),
            # "songs" come from the labels with real artist names; videos name the uploader.
            'credit': 'artist' if kind == 'songs' else 'length',
        } for row in found if row.get('videoId')]

    @staticmethod
    def _flat_candidates(search):
        """List yt-dlp search results without downloading anything."""
        opts = {'extract_flat': True, 'quiet': True, 'skip_download': True, 'no_warnings': True, 'socket_timeout': 8}
        if search.startswith('ytsearch') and getattr(Config, 'YOUTUBE_PROXY', None):
            opts['proxy'] = Config.YOUTUBE_PROXY
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                entries = (ydl.extract_info(search, download=False) or {}).get('entries') or []
        except Exception as e:
            logger.warning(f"Search failed [{search}]: {e}")
            return []
        soundcloud = search.startswith('scsearch')
        return [{
            'id': f"sc_{e['id']}" if soundcloud else e['id'],
            'url': f"https://api.soundcloud.com/tracks/{e['id']}" if soundcloud else f"https://www.youtube.com/watch?v={e['id']}",
            'title': e.get('title') or '',
            'artist': e.get('uploader') or e.get('channel') or '',
            'duration': int(e.get('duration') or 0),
        } for e in entries if e and e.get('id')]

    @staticmethod
    def _seconds(value):
        if isinstance(value, (int, float)):
            return int(value)
        total = 0
        try:
            for part in str(value or '').split(':'):
                total = total * 60 + int(part)
        except ValueError:
            return 0
        return total

    def _known_duration(self, video_id):
        """Length of the requested video, so a substitute can be compared with it."""
        try:
            return int(self.yt.get_song(video_id)['videoDetails']['lengthSeconds']) or None
        except Exception:
            return None

    def _substitutes(self, video_id, title, artist, duration):
        """Verified copies of the same song elsewhere, lazily, source by source."""
        if not is_known(title):
            return
        main_artist = re.split(r'[,&]', artist or '')[0].strip() if is_known(artist) else ''
        query = f"{main_artist} {title}".strip()
        seen = {video_id}
        # SoundCloud first: it has no datacenter bot wall.
        for run in (
            lambda: self._flat_candidates(f"scsearch10:{query}"),
            lambda: self._ytmusic_candidates(query, "songs"),
            lambda: self._ytmusic_candidates(query, "videos"),
            lambda: self._flat_candidates(f"ytsearch10:{query}"),
        ):
            for score, cand in self.pick_candidates(run(), title, artist, duration)[:3]:
                if cand['id'] not in seen:
                    seen.add(cand['id'])
                    yield cand

    def get_video_info(self, video_id):
        """
        دریافت مستقیم و دقیق مشخصات ویدیو/موزیک با استراتژی چندمرحله‌ای (oEmbed -> YTMusic -> yt_dlp)
        """
        if not video_id:
            return {'title': 'Unknown Track', 'artist': 'Unknown Artist', 'videoId': video_id}

        if video_id.startswith('sc_'):
            sc_id = video_id.replace('sc_', '')
            try:
                ydl_opts = {'quiet': True, 'no_warnings': True, 'socket_timeout': 5}
                with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                    info = ydl.extract_info(f"https://api.soundcloud.com/tracks/{sc_id}", download=False)
                    if info:
                        title = info.get('title', 'Unknown Track')
                        raw_artist = info.get('uploader') or info.get('channel') or 'Unknown Artist'
                        artist = self.clean_artist_name(raw_artist)
                        if ' - ' in title:
                            parts = title.split(' - ', 1)
                            if len(parts) == 2 and len(parts[0].strip()) > 0 and len(parts[1].strip()) > 0:
                                artist = parts[0].strip()
                                title = parts[1].strip()
                        return {'title': title, 'artist': artist, 'videoId': video_id}
            except Exception as sc_err:
                logger.error(f"SoundCloud get_video_info error for {video_id}: {sc_err}")
            return {'title': 'Track', 'artist': 'Unknown Artist', 'videoId': video_id}

        # ۱. استراتژی اول: استفاده از YouTube oEmbed (سریع‌ترین و ۱۰۰٪ بدون بلاک آی‌پی یا خطای بات)
        try:
            oembed_url = f"https://www.youtube.com/oembed?url=https://www.youtube.com/watch?v={video_id}&format=json"
            res = requests.get(oembed_url, timeout=5)
            if res.status_code == 200:
                data = res.json()
                title = data.get('title', 'Unknown Track')
                author = self.clean_artist_name(data.get('author_name', 'Unknown Artist'))
                
                # اگر نام ویدیو به صورت Artist - Title بود و نام کانال عمومی/تاپیک بود
                if ' - ' in title and (author in ['Unknown Artist', 'YouTube Track'] or 'topic' in author.lower() or 'records' in author.lower() or 'music' in author.lower()):
                    parts = title.split(' - ', 1)
                    if len(parts) == 2 and len(parts[0].strip()) > 0 and len(parts[1].strip()) > 0:
                        author = parts[0].strip()
                        title = parts[1].strip()
                        
                return {'title': title, 'artist': author, 'videoId': video_id}
        except Exception as e:
            logger.warning(f"YouTube oEmbed failed: {e}")

        # ۲. استراتژی دوم: YTMusic
        try:
            song = self.yt.get_song(video_id)
            if song and 'videoDetails' in song:
                details = song['videoDetails']
                title = details.get('title', 'Unknown Track')
                author = self.clean_artist_name(details.get('author', 'Unknown Artist'))
                return {'title': title, 'artist': author, 'videoId': video_id}
        except Exception as e:
            logger.warning(f"YT get_song info failed: {e}")

        # ۳. استراتژی سوم: yt_dlp
        try:
            ydl_opts = {
                'quiet': True,
                'no_warnings': True,
                'extract_flat': True,
                'socket_timeout': 5,
                'extractor_args': {
                    'youtube': {
                        'player_client': ['android', 'ios', 'mweb', 'web'],
                    },
                    'youtubepot-bgutilhttp': {
                        'base_url': list(_POT_BASE_URLS)
                    }
                }
            }
            if os.path.exists(Config.YT_COOKIES_PATH):
                ydl_opts['cookiefile'] = Config.YT_COOKIES_PATH
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                info = ydl.extract_info(f"https://www.youtube.com/watch?v={video_id}", download=False)
                if info:
                    title = info.get('title', 'Unknown Track')
                    raw_artist = info.get('artist') or info.get('uploader') or info.get('channel') or 'Unknown Artist'
                    artist = self.clean_artist_name(raw_artist)
                    if ' - ' in title and artist in ['Unknown Artist', info.get('uploader'), info.get('channel')]:
                        parts = title.split(' - ', 1)
                        artist = parts[0].strip()
                        title = parts[1].strip()
                    return {'title': title, 'artist': artist, 'videoId': video_id}
        except Exception as e:
            logger.error(f"yt_dlp get_video_info error: {e}")

        return {'title': 'YouTube Track', 'artist': 'Unknown Artist', 'videoId': video_id}

    @staticmethod
    def parse_lrc_to_sylt(lrc_text):
        """تبدیل متن استاندارد LRC به تاپل‌های میلی‌ثانیه‌ای فریم SYLT برای پلیرهای سامسونگ و اندروید"""
        if not lrc_text:
            return []
        regex = re.compile(r'^\[(\d{2}):(\d{2})(?:\.(\d{2,3}))?\](.*)$')
        sylt_entries = []
        for line in lrc_text.split('\n'):
            line_str = line.strip()
            m = regex.match(line_str)
            if m:
                mins = int(m.group(1))
                secs = int(m.group(2))
                ms_str = m.group(3) or '0'
                ms = int(ms_str) if len(ms_str) == 3 else int(ms_str) * 10
                timestamp_ms = (mins * 60 + secs) * 1000 + ms
                text = m.group(4).strip()
                if text:
                    sylt_entries.append((text, timestamp_ms))
        return sylt_entries

    def apply_metadata_to_file(self, file_path, metadata):
        """
        تزریق کاور، لیریک سینک‌شده (USLT + SYLT) و مشخصات دقیق بر اساس استاندارد ID3v2.3.
        سازگار کامل با Samsung Music، پلیرهای اندروید، iOS و وب‌پلیر.
        """
        if not metadata:
            return

        try:
            audio = MP3(file_path, ID3=ID3)
            
            # اگر فایل تگ ID3 نداشت، آن را بساز
            try:
                audio.add_tags()
            except error:
                pass  # تگ از قبل وجود دارد

            # ۱. اصلاح نام آهنگ و خواننده با انکودینگ استاندارد ID3v2.3 (UTF-16 با BOM)
            if metadata.get('title'):
                audio.tags.setall('TIT2', [TIT2(encoding=1, text=metadata['title'])])
            if metadata.get('artist'):
                audio.tags.setall('TPE1', [TPE1(encoding=1, text=metadata['artist'])])

            # ۲. تزریق کاور با کیفیت (APIC)
            if metadata.get('cover_bytes'):
                audio.tags.setall('APIC', [
                    APIC(
                        encoding=0,
                        mime='image/jpeg',
                        type=3,  # Front Cover
                        desc=u'Cover',
                        data=metadata['cover_bytes']
                    )
                ])

            # ۳. تزریق متن لیریک (همگام‌سازی دوگانه USLT و SYLT برای سامسونگ و پلیرهای آفلاین)
            if metadata.get('lyrics'):
                lrc_lyrics = metadata['lyrics']
                # فریم USLT با فرمت خام (LRC با تایم‌استمپ) همانند نسخه قبلی برای سازگاری با تلگرام و سایر پلیرها
                audio.tags.setall('USLT', [
                    USLT(
                        encoding=3,  # UTF-8 برای پشتیبانی کامل از فارسی
                        lang=u'eng',
                        desc=u'Lyrics',
                        text=lrc_lyrics
                    )
                ])

            # ذخیره با استاندارد قطعی ID3v2.3 (حیاتی برای Samsung Music)
            audio.save(v2_version=3)
            logger.info(f"[+] Metadata stitched successfully (ID3v2.3): {os.path.basename(file_path)}")
            
        except Exception as e:
            logger.error(f"[-] Mutagen Stitching Error: {e}")

    @staticmethod
    def strip_leading_silence(file_path):
        """
        تشخیص و برش سکوت طولانی ابتدای فایل (بیش از ۲.۵ ثانیه) ناشی از ریپ‌های غیراستاندارد ساندکلاد یا یوتیوب.
        با حفظ ۰.۲ ثانیه سکوت طبیعی قبل از اولین نت موسیقی برای جلوگیری از برش صدا.
        """
        try:
            if not file_path or not os.path.exists(file_path):
                return file_path

            detect_cmd = [
                'ffmpeg', '-i', file_path,
                '-af', 'silencedetect=noise=-45dB:d=2.0',
                '-f', 'null', '-'
            ]
            proc = subprocess.run(detect_cmd, capture_output=True, text=True, timeout=20)
            silence_start = None
            silence_end = None
            for line in proc.stderr.splitlines():
                if 'silence_start:' in line:
                    parts = line.split('silence_start:')
                    if len(parts) > 1:
                        try:
                            silence_start = float(parts[1].split()[0].strip())
                        except ValueError:
                            pass
                elif 'silence_end:' in line:
                    parts = line.split('silence_end:')
                    if len(parts) > 1:
                        val = parts[1].split('|')[0].strip()
                        try:
                            cur_end = float(val)
                            # فقط در صورتی سکوت ابتدایی محسوب می‌شود که از ابتدای فایل (ثانیه صفر) آغاز شده باشد
                            if silence_start is not None and silence_start <= 0.5:
                                silence_end = cur_end
                                break
                        except ValueError:
                            pass

            if silence_end and silence_end > 2.5:
                cut_point = max(0.0, silence_end - 0.2)
                trimmed_tmp = file_path + '.trimmed.mp3'
                trim_cmd = [
                    'ffmpeg', '-y', '-ss', f"{cut_point:.2f}",
                    '-i', file_path,
                    '-c:a', 'libmp3lame', '-b:a', '320k',
                    trimmed_tmp
                ]
                subprocess.run(trim_cmd, capture_output=True, timeout=40, check=True)
                if os.path.exists(trimmed_tmp) and os.path.getsize(trimmed_tmp) > 10000:
                    os.replace(trimmed_tmp, file_path)
                    logger.info(f"✂️ Successfully stripped {cut_point:.2f}s leading dead silence from {os.path.basename(file_path)}")
        except Exception as e:
            logger.debug(f"Silence stripping non-fatal warning: {e}")
        return file_path

    async def download(self, video_id, quality=None, metadata=None):
        target_quality = str(quality) if quality else str(Config.AUDIO_QUALITY)
        final_path = os.path.join(self.download_dir, f"{video_id}.mp3")

        # اگر فایل از قبل بود، فقط متادیتا را دوباره چک/تزریق کن و برگردان
        if os.path.exists(final_path):
            logger.info(f"[+] Cached: {final_path}")
            if metadata:
                self.apply_metadata_to_file(final_path, metadata)
            return final_path

        # ۱. آماده‌سازی منابع دانلود (لینک مستقیم یوتیوب / ساندکلاد -> جستجوهای پشتیبان)
        raw_artist = metadata.get('artist', '') if metadata else ''
        raw_title = metadata.get('title', '') if metadata else ''
        source_url = metadata.get('source_url', '') if metadata else ''
        expected_dur = None
        if metadata and metadata.get('duration'):
            try:
                expected_dur = int(float(metadata['duration']))
            except (ValueError, TypeError):
                expected_dur = None
        if video_id.startswith('sc_') and expected_dur and expected_dur <= PREVIEW_SECONDS:
            expected_dur = None  # SoundCloud states the length of the preview, not of the song

        clean_art = re.sub(r'\s*-\s*Topic$', '', raw_artist, flags=re.IGNORECASE).strip()

        if source_url and ('soundcloud.com' in source_url or video_id.startswith('sc_')):
            direct = source_url
        elif video_id.startswith('sc_'):
            direct = f"https://api.soundcloud.com/tracks/{video_id[3:]}"
        else:
            direct = f"https://www.youtube.com/watch?v={video_id}"

        logger.info(f"[*] Starting Multi-Source Download for [{video_id}] | Expected Dur: {expected_dur}s | Quality: {target_quality}kbps")

        async def sources():
            yield direct, None
            length = expected_dur
            if not length and not video_id.startswith('sc_'):
                length = await asyncio.to_thread(self._known_duration, video_id)
            found = self._substitutes(video_id, raw_title, clean_art, length)
            while True:
                cand = await asyncio.to_thread(next, found, None)
                if cand is None:
                    return
                yield cand['url'], cand

        async for source, cand in sources():
            on_youtube = 'youtube.com' in source
            # YouTube refuses this server's address as a whole: asking again for every
            # copy only keeps the listener waiting. Try it again after a while.
            if on_youtube and time.time() < YouTubeService._blocked_until:
                request_log.step(f"skipped {source}: YouTube blocks this server")
                continue
            errors = _ErrorLog()
            # Leftovers of a failed attempt must not be mistaken for this one.
            self.cleanup(video_id=video_id)
            output_template = os.path.join(self.download_dir, f"{video_id}.%(ext)s")
            ydl_opts = {
                # bestaudio first; fall back to progressive muxed streams (itag 18)
                # when YouTube's SABR experiment hides pure audio formats.
                # SoundCloud offers some songs only as 30 second previews: no file is better.
                'format': 'bestaudio[format_id!*=preview]/best[format_id!*=preview]',
                'outtmpl': output_template,
                'quiet': True,
                'no_warnings': True,
                'ignoreerrors': True,
                'logger': errors,
                'nocheckcertificate': True,
                'geo_bypass': True,
                'socket_timeout': 5,
                'retries': 2,
                'fragment_retries': 2,
                'concurrent_fragment_downloads': 8,
                'buffersize': 1024 * 1024,
                'http_chunk_size': 10485760,
                'extractor_args': {
                    'youtube': {
                        'player_client': ['tv_downgraded', 'web_embedded', 'mweb', 'web', 'android', 'ios'],
                    },
                    'youtubepot-bgutilhttp': {
                        'base_url': list(_POT_BASE_URLS)
                    }
                },
                'postprocessors': [
                    {
                        'key': 'FFmpegExtractAudio',
                        'preferredcodec': 'mp3',
                        'preferredquality': target_quality,
                    },
                    {'key': 'FFmpegMetadata', 'add_metadata': True},
                ],
                'postprocessor_args': {
                    'ffmpeg': ['-threads', '1', '-vn'],
                    'ExtractAudio': ['-threads', '1', '-vn']
                }
            }

            if getattr(Config, 'YOUTUBE_PROXY', None):
                ydl_opts['proxy'] = Config.YOUTUBE_PROXY

            if self.ffmpeg_path and os.path.exists(self.ffmpeg_path):
                ydl_opts['ffmpeg_location'] = self.ffmpeg_path

            # لود کردن کوکی‌ها برای سورس‌های وب در صورت وجود
            if os.path.exists(Config.YT_COOKIES_PATH) and 'youtube.com' in source:
                try:
                    if os.path.getsize(Config.YT_COOKIES_PATH) > 50:
                        ydl_opts['cookiefile'] = Config.YT_COOKIES_PATH
                except Exception: pass

            try:
                def run_dl(src=source, opts=ydl_opts):
                    with yt_dlp.YoutubeDL(opts) as ydl:
                        return ydl.extract_info(src, download=True)

                info = await asyncio.to_thread(run_dl)
                if info and os.path.exists(final_path):
                    # ✂️ حذف سکوت‌های زائد ابتدای فایل (Smart Silence Stripper)
                    self.strip_leading_silence(final_path)

                    # Previews and cut files: a substitute must be as long as its listing said. The requested
                    # link itself may differ from the album version, but not be a fragment of it.
                    actual = int(MP3(final_path).info.length)
                    stated = cand['duration'] if cand else None
                    if (stated and abs(actual - stated) > 20) or (expected_dur and actual < expected_dur * 0.5):
                        logger.warning(f"⚠️ [{source}] gave {actual}s instead of {stated or expected_dur}s. Rejected.")
                        request_log.step(f"download {source}: cut file {actual}s")
                        self.cleanup(video_id=video_id)
                        continue

                    request_log.step(f"download ok {source}" + (f" ({cand['title']} / {cand['artist']})" if cand else ""))
                    logger.info(f"[+] Successfully downloaded via [{source}]: {final_path}")
                    if metadata:
                        self.apply_metadata_to_file(final_path, metadata)
                    return final_path
                if on_youtube and errors.has('not a bot'):
                    YouTubeService._blocked_until = time.time() + 600
                request_log.step(f"download failed {source}")
            except Exception as e:
                logger.warning(f"[-] Source failed [{source}]: {e}")
                request_log.step(f"download failed {source}: {str(e)[:80]}")
                continue

        logger.error(f"[-] All download sources exhausted for: {video_id}")
        return None

    def purge_stale_cache(self, max_age_seconds=3600):
        """پاکسازی خودکار فایل‌های واسط و کش‌های موقت yt_cache که بیش از ۱ ساعت از ساخت آن‌ها گذشته است"""
        try:
            if not os.path.exists(self.download_dir):
                return
            now = time.time()
            for fname in os.listdir(self.download_dir):
                fpath = os.path.join(self.download_dir, fname)
                if os.path.isfile(fpath):
                    try:
                        if (now - os.path.getmtime(fpath)) > max_age_seconds:
                            os.remove(fpath)
                    except Exception:
                        pass
        except Exception:
            pass

    def cleanup(self, file_path=None, video_id=None):
        """پاکسازی کامل فایل اصلی و کلیه فایل‌های موقت واسط (.webm, .m4a, .part, cmp_*)"""
        try:
            if file_path and os.path.exists(file_path):
                try: os.remove(file_path)
                except: pass

            vid = video_id
            if not vid and file_path:
                base = os.path.basename(file_path)
                vid = os.path.splitext(base)[0]
                if vid.startswith('cmp_'):
                    vid = vid[4:]

            if vid and os.path.exists(self.download_dir):
                for fname in os.listdir(self.download_dir):
                    if vid in fname:
                        fpath = os.path.join(self.download_dir, fname)
                        if os.path.isfile(fpath):
                            try: os.remove(fpath)
                            except: pass
        except Exception:
            pass

    def get_playlist_info(self, playlist_url_or_id, max_tracks=50):
        """
        استخراج مشخصات و لیست ترک‌های پلی‌لیست یوتیوب به صورت Flat و پرسرعت
        """
        clean_url = playlist_url_or_id
        if not clean_url.startswith("http"):
            clean_url = f"https://www.youtube.com/playlist?list={playlist_url_or_id}"

        ydl_opts = {
            'extract_flat': True,
            'quiet': True,
            'no_warnings': True,
            'ignoreerrors': True,
            'extractor_args': {
                'youtube': {'player_client': ['mweb', 'web']},
                'youtubepot-bgutilhttp': {'base_url': list(_POT_BASE_URLS)}
            }
        }
        if os.path.exists(Config.YT_COOKIES_PATH) and os.path.getsize(Config.YT_COOKIES_PATH) > 50:
            ydl_opts['cookiefile'] = Config.YT_COOKIES_PATH

        try:
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                res = ydl.extract_info(clean_url, download=False)
                if not res:
                    return {'status': 'error', 'message': 'Could not extract playlist information.'}

                playlist_title = res.get('title') or 'YouTube Playlist'
                entries = [e for e in res.get('entries', []) if e and e.get('id')]
                formatted_tracks = []

                for e in entries:
                    vid = e.get('id')
                    raw_title = e.get('title') or 'Unknown Track'
                    raw_artist = e.get('uploader') or e.get('channel') or 'YouTube Artist'
                    duration = e.get('duration') or 0

                    clean_artist = self.clean_artist_name(raw_artist)
                    clean_title = raw_title
                    if ' - ' in raw_title:
                        parts = raw_title.split(' - ', 1)
                        if len(parts) == 2 and len(parts[0].strip()) > 0 and len(parts[1].strip()) > 0:
                            clean_artist = self.clean_artist_name(parts[0].strip())
                            clean_title = parts[1].strip()

                    formatted_tracks.append({
                        'title': clean_title,
                        'artist': clean_artist,
                        'videoId': vid,
                        'video_id': vid,
                        'duration': duration,
                        'search_query': f"{clean_artist} {clean_title}".strip(),
                        'cover': f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg"
                    })

                    if max_tracks and len(formatted_tracks) >= max_tracks:
                        break

                if not formatted_tracks:
                    return {'status': 'error', 'message': 'No playable tracks found in this playlist.'}

                return {
                    'status': 'success',
                    'name': playlist_title,
                    'total': len(formatted_tracks),
                    'tracks': formatted_tracks,
                    'cover': f"https://i.ytimg.com/vi/{formatted_tracks[0]['videoId']}/hqdefault.jpg" if formatted_tracks else None
                }
        except Exception as e:
            logger.error(f"Failed to extract YouTube playlist: {e}")
            return {'status': 'error', 'message': str(e)}