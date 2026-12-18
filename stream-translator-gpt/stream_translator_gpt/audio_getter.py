import importlib.util
import json
import os
import queue
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from functools import lru_cache
from pathlib import Path
from urllib.parse import urlparse

import ffmpeg
import numpy as np

from .common import AudioSourceQueue, AUDIO_STREAM_GAP, SAMPLE_RATE, SAMPLES_PER_FRAME, FRAME_DURATION, LoopWorkerBase, INFO, WARNING, ERROR, QueueBacklogMonitor


# Definite configuration failures; ambiguous extractor/decoder failures need repetition.
_HTTP_DENIED = 'HTTP 403 來源拒絕存取'
_HTTP_MISSING = 'HTTP 404 找不到來源'
_SPACE_NOT_FOUND = '找不到這個 X Space（網址錯誤、已刪除、尚未開始，或需要登入 Cookie）'
_AUTH_ERRORS = (
    (r"sign in to confirm you(?:['’]re| are) not a bot", '防機器人驗證：請更新登入 Cookies', True),
    (r'\bmembers?[- ]only\b|join this channel|only available to (?:channel )?members|subscribers?[- ]only',
     '需要會員權限，請使用有權限帳號的 Cookies', True),
    (r'cookies?[^\n]*(?:invalid|expired|no longer valid|netscape format)|(?:expired|invalid) cookies?',
     'Cookies 無效或已過期，請重新匯出', True),
    (r'private video|this video is private|sign in to confirm|(?:login|log in|sign in|authentication) (?:is )?required'
     r'|requires? (?:a )?login|(?:please |must |to )(?:log in|login|sign in)|(?:sign|log) in to (?:view|watch|access)',
     '來源需要登入，請設定有效的 Cookies', True),
)
_TRANSIENT_ERRORS = (
    (r'\b429\b.*too many requests|(?:http(?: error)?|server returned)\s*429\b', 'HTTP 429 請求過於頻繁', False),
    (r'network (?:error|is unreachable|unavailable)|connection (?:reset|refused|aborted|timed out|error)'
     r'|timed? out|timeout|name resolution|getaddrinfo|unable to resolve|remote end closed|no route to host',
     '網路連線失敗', False),
)
_STREAM_CONFIG_ERRORS = (
    *_AUTH_ERRORS,
    # Also seen for scheduled Spaces and transient guest-token failures: repeat first.
    (r'twitter space not found', _SPACE_NOT_FOUND, False),
    (r'space ended and replay is disabled', 'X Space 已結束，且主持人沒有開放重播', True),
    (r'unsupported url|invalid url|not a valid url', '網址無效或不受支援', True),
    (r'no module named [\'"]?yt_dlp|ffmpeg.*(?:not found|not installed)', '缺少 yt-dlp 或 ffmpeg', True),
    (r'requested format.*not available', '要求的音訊格式無法使用', True),
    # yt-dlp reports "HTTP Error 403: Forbidden". ffmpeg's "HTTP error 404 Not
    # Found" / "Server returned 403" can be a live playlist that is not ready
    # yet, so it must repeat before the stream is given up; it sits below the
    # definite rules so a login or cookies message in the same tail wins.
    (r'http error\s*403:', _HTTP_DENIED, True),
    (r'http error\s*404:', _HTTP_MISSING, True),
    (r'cookies?.*(?:no such file|not found)', 'Cookies 檔案不存在', True),
    (r'(?:http(?: error)?|server returned)\s*403\b', _HTTP_DENIED, False),
    (r'(?:http(?: error)?|server returned)\s*404\b', _HTTP_MISSING, False),
    (r'unable to extract|invalid data found when processing input', '無法解析來源音訊', False),
    *_TRANSIENT_ERRORS,
)


def _capture_stream_stderr(process):
    process._stderr_tail = b''

    def drain():
        try:
            while True:
                chunk = process.stderr.read(1024)
                if not chunk:
                    break
                process._stderr_tail = (process._stderr_tail + chunk)[-8192:]
        except (OSError, ValueError):
            pass

    thread = threading.Thread(target=drain, daemon=True, name='stream-stderr')
    process._stderr_thread = thread
    thread.start()


def _is_twitter_url(url: str) -> bool:
    """判斷是否為 X/Twitter 相關網址。"""
    try:
        hostname = (urlparse(url).hostname or '').lower()
    except ValueError:
        return False

    if not hostname:
        return False

    return hostname in {
        'x.com',
        'www.x.com',
        'twitter.com',
        'www.twitter.com',
        'mobile.x.com',
        'mobile.twitter.com',
    } or hostname.endswith('.x.com') or hostname.endswith('.twitter.com')


def _is_tiktok_url(url: str) -> bool:
    try:
        hostname = (urlparse(url).hostname or '').lower()
    except ValueError:
        return False
    return hostname == 'tiktok.com' or hostname.endswith('.tiktok.com')


def _is_youtube_url(url: str) -> bool:
    try:
        hostname = (urlparse(url).hostname or '').lower()
    except ValueError:
        return False
    return hostname in {'youtube.com', 'www.youtube.com', 'm.youtube.com', 'youtu.be'} or hostname.endswith('.youtube.com')


def _resolve_cookie_file(url: str, cookies: str | None) -> str | None:
    """解析 cookies 檔案，缺失或明顯不相干時自動忽略。"""
    if not cookies:
        return None

    cookie_path = os.path.expandvars(os.path.expanduser(str(cookies).strip()))
    if not cookie_path:
        return None

    if not os.path.isfile(cookie_path):
        print(f'{WARNING}Cookies 檔案不存在，已忽略。')
        return None

    if _is_twitter_url(url) and 'youtu' in os.path.basename(cookie_path).lower():
        print(f'{WARNING}X/Twitter 網址已忽略 YouTube Cookies。')
        return None

    try:
        host = (urlparse(url).hostname or '').lower()
        sites = (host,)
        # Keep aliases aligned with backend.core.cookie_manager.COOKIE_PLATFORMS.
        for aliases in (
            ('youtube.com', 'youtu.be', 'googlevideo.com'),
            ('x.com', 'twitter.com', 'twimg.com'),
            ('twitch.tv',),
            ('tiktok.com', 'tiktokv.com', 'tiktokcdn.com'),
            ('bilibili.com', 'biliapi.com'),
        ):
            if any(host == site or host.endswith('.' + site) for site in aliases):
                sites = aliases
                break
        found = usable = False
        now = time.time()
        with open(cookie_path, encoding='utf-8-sig', errors='replace') as jar:
            # yt-dlp also loads files without the Netscape header line.
            for line in jar:
                line = line.removeprefix('#HttpOnly_').rstrip('\r\n')
                if not line.strip() or line.startswith('#'):
                    continue
                try:
                    domain, subdomains, _, _, expiry, _, _ = line.split('\t')
                    expires = float(expiry or 0)
                except ValueError:
                    continue
                domain = domain.lower().lstrip('.')
                if any(domain == site or domain.endswith('.' + site) or
                       (subdomains == 'TRUE' and site.endswith('.' + domain)) for site in sites):
                    found = True
                    usable |= expires == 0 or expires > now
    except (OSError, ValueError):
        print(f'{WARNING}Cookies 檔案無法讀取，已忽略，請確認檔案路徑或重新匯出。')
        return None
    if found and not usable:
        print(f'{WARNING}本站 Cookies 已全部過期，已忽略，請重新匯出。')
        return None
    if not found:
        print(f'{WARNING}找不到本站的 Cookies，仍會傳給 yt-dlp 供轉址或嵌入播放器使用。')

    return cookie_path


def _append_site_specific_ytdlp_args(cmd: list[str], url: str) -> None:
    """依站點補上較穩定的 yt-dlp 參數。"""
    if _is_twitter_url(url):
        # X/Twitter 的 GraphQL / guest token 經常波動；
        # 官方 issue 建議改走 syndication endpoint 作為 workaround。
        cmd.extend(['--extractor-args', 'twitter:api=syndication'])
    elif _is_youtube_url(url):
        # Live manifests occasionally return a transient missing fragment.  Let
        # yt-dlp keep following the manifest instead of silently ending after
        # the small batch of fragments that was initially available.
        cmd.extend([
            '--fragment-retries', 'infinite',
            '--retry-sleep', 'fragment:1',
        ])


def _build_ytdlp_command(url: str,
                         format: str,
                         cookies: str,
                         proxy: str,
                         *,
                         ffmpeg_dir: str | None = None,
                         js_runtime_arg: str | None = None,
                         metadata: bool = False) -> list[str]:
    """建構 yt-dlp 命令列，方便重用與測試。"""
    if metadata:
        cmd = _resolve_ytdlp_command() + [
            url, '--skip-download', '--dump-single-json', '--no-playlist', '-q', '--no-warnings',
        ]
        if _is_twitter_url(url):
            # Same X/Twitter API workaround as the download command; no download retry args.
            cmd.extend(['--extractor-args', 'twitter:api=syndication'])
    else:
        cmd = _resolve_ytdlp_command() + [url, '-f', format, '-o', '-', '-q', '--downloader-args', 'ffmpeg:-loglevel error']
        _append_site_specific_ytdlp_args(cmd, url)

    if ffmpeg_dir:
        cmd.extend(['--ffmpeg-location', ffmpeg_dir])
    if js_runtime_arg:
        cmd.extend(['--js-runtimes', js_runtime_arg])
        # 啟用 EJS 挑戰解算元件，降低 YouTube 簽章失敗造成的中斷
        cmd.extend(['--remote-components', 'ejs:github'])

    resolved_cookies = _resolve_cookie_file(url, cookies)
    if resolved_cookies:
        cmd.extend(['--cookies', resolved_cookies])
    if proxy:
        cmd.extend(['--proxy', proxy])

    return cmd


# Deliberately duplicated: engine must not import backend; keep both copies in sync.
YTDLP_SPACE_ID_PATCH = (
    "for module in ('yt_dlp.extractor.extractors', 'yt_dlp.extractor.twitter'):\n"
    '    try:\n'
    "        cls = __import__(module, fromlist=['TwitterSpacesIE']).TwitterSpacesIE\n"
    "        old = '(?P<id>[0-9a-zA-Z]{13})'\n"
    '        if old in cls._VALID_URL:\n'
    "            cls._VALID_URL = cls._VALID_URL.replace(old, '(?P<id>[0-9a-zA-Z]{13,})')\n"
    "            if '_VALID_URL_RE' in cls.__dict__:\n"
    "                delattr(cls, '_VALID_URL_RE')\n"
    '    except Exception:\n'
    '        pass\n'
)
YTDLP_BOOTSTRAP = ';'.join((
    'import sys',
    'sys.path.insert(0,sys.argv.pop(1))',
    "sys.argv[0]='yt-dlp'",
    'import yt_dlp',
    'exec(' + repr(YTDLP_SPACE_ID_PATCH) + ')', 'yt_dlp.main()',
))
YTDLP_MODULE_BOOTSTRAP = ';'.join((
    'import sys',
    "sys.argv[0]='yt-dlp'",
    'import yt_dlp',
    'exec(' + repr(YTDLP_SPACE_ID_PATCH) + ')', 'yt_dlp.main()',
))


def _resolve_ytdlp_command() -> list[str]:
    """解析可用的 yt-dlp 呼叫方式。

    優先順序：
    1) 目前 Python 環境中已安裝的 yt_dlp 模組
    2) 目前 Python 環境旁的 yt-dlp.exe
    3) PATH 中的 yt-dlp / yt-dlp.exe

    打包版必須優先使用 runtime 內已驗證的版本，避免被使用者電腦
    PATH 中較舊的全域 yt-dlp.exe 覆蓋。
    """
    addon = os.environ.get('STREAM_TRANSLATOR_YTDLP_ADDON', '')
    if addon and (Path(addon) / 'yt_dlp' / '__main__.py').is_file():
        # -I drops PYTHONUTF8; without -X utf8 yt-dlp's stderr uses the console code page.
        return [sys.executable, '-I', '-X', 'utf8', '-c', YTDLP_BOOTSTRAP, addon]
    if importlib.util.find_spec('yt_dlp') is not None:
        return [sys.executable, '-c', YTDLP_MODULE_BOOTSTRAP]

    py_dir = os.path.dirname(sys.executable)
    local_candidates = (
        os.path.join(py_dir, 'yt-dlp.exe'),
        os.path.join(py_dir, 'Scripts', 'yt-dlp.exe'),
    )
    for local_ytdlp_exe in local_candidates:
        if os.path.exists(local_ytdlp_exe):
            return [local_ytdlp_exe]

    ytdlp_exe = shutil.which('yt-dlp') or shutil.which('yt-dlp.exe')
    if ytdlp_exe:
        return [ytdlp_exe]

    return [sys.executable, '-c', YTDLP_MODULE_BOOTSTRAP]


def _resolve_ffmpeg_dir() -> str | None:
    """解析 ffmpeg 所在目錄，優先使用系統可見路徑，否則嘗試專案內建目錄。"""
    ffmpeg_exe = shutil.which('ffmpeg') or shutil.which('ffmpeg.exe')
    if ffmpeg_exe:
        return os.path.dirname(ffmpeg_exe)

    # 某些 PATH 會錯誤地放入 ...\ffmpeg.exe（檔案）而不是資料夾，這裡容錯處理
    for raw in os.environ.get('PATH', '').split(';'):
        p = raw.strip().strip('"')
        if not p:
            continue
        if p.lower().endswith('ffmpeg.exe') and os.path.exists(p):
            return os.path.dirname(p)

    # 專案內常見位置：<repo>/ffmpeg-8.1-essentials_build/ffmpeg-8.1-essentials_build/bin
    repo_root = Path(__file__).resolve().parents[2]
    candidates = [
        repo_root / 'ffmpeg-8.1-essentials_build' / 'ffmpeg-8.1-essentials_build' / 'bin',
        repo_root / 'ffmpeg' / 'bin',
    ]
    for d in candidates:
        if (d / 'ffmpeg.exe').exists() or (d / 'ffmpeg').exists():
            return str(d)

    return None


@lru_cache(maxsize=1)
def _resolve_js_runtime_arg() -> str | None:
    """解析 yt-dlp JavaScript runtime，包含 UI 啟動時可能遺失的 Windows PATH。"""
    executable_dir = Path(sys.executable).resolve().parent
    app_root = Path(__file__).resolve().parents[2]
    program_files = Path(os.environ.get('ProgramFiles', r'C:\Program Files'))
    local_app_data = Path(os.environ.get('LOCALAPPDATA', '')) if os.environ.get('LOCALAPPDATA') else None

    node_candidates = [
        # Release-bundled Node is verified with yt-dlp; a user's older PATH
        # installation must not override it.
        executable_dir / '_js_runtime' / 'node.exe',
        executable_dir.parent / '_js_runtime' / 'node.exe',
        executable_dir / 'node.exe',
        executable_dir.parent / 'node.exe',
        app_root / 'node' / 'node.exe',
        app_root / 'runtime' / 'node.exe',
        shutil.which('node'),
        shutil.which('node.exe'),
        program_files / 'nodejs' / 'node.exe',
        local_app_data / 'Programs' / 'nodejs' / 'node.exe' if local_app_data else None,
    ]
    deno_candidates = [
        shutil.which('deno'),
        shutil.which('deno.exe'),
        executable_dir / 'deno.exe',
        executable_dir.parent / 'deno.exe',
        app_root / 'deno' / 'deno.exe',
        local_app_data / 'deno' / 'bin' / 'deno.exe' if local_app_data else None,
    ]

    for runtime, candidates in (('node', node_candidates), ('deno', deno_candidates)):
        for candidate in candidates:
            if not candidate:
                continue
            path = Path(candidate).expanduser()
            if path.is_file():
                resolved = str(path.resolve())
                print(f'{INFO}yt-dlp JavaScript runtime: {runtime} ({resolved})')
                return f'{runtime}:{resolved}'

    print(f'{WARNING}找不到 yt-dlp 支援的 JavaScript runtime；YouTube 可用格式可能不完整。')
    return None


def _snapshot_children(process):
    if not getattr(process, 'pid', None) or process.poll() is not None:
        return
    try:
        import psutil
    except ImportError:
        return
    try:
        parent = psutil.Process(process.pid)
        if process.poll() is None:
            # Keep identity-aware handles even if a downloader becomes orphaned.
            known = getattr(process, '_capture_children', set())
            process._capture_children = {c for c in known if c.is_running()}.union(
                parent.children(recursive=True))
    except psutil.Error:
        pass


def _open_stream(url: str, format: str, cookies: str, proxy: str, cwd: str):
    ffmpeg_dir = _resolve_ffmpeg_dir()
    js_runtime_arg = _resolve_js_runtime_arg()

    cmd = _build_ytdlp_command(url,
                               format,
                               cookies,
                               proxy,
                               ffmpeg_dir=ffmpeg_dir,
                               js_runtime_arg=js_runtime_arg)

    env = os.environ.copy()
    if ffmpeg_dir:
        env['PATH'] = ffmpeg_dir + os.pathsep + env.get('PATH', '')
    if js_runtime_arg and ':' in js_runtime_arg:
        runtime_path = js_runtime_arg.split(':', 1)[1]
        runtime_dir = str(Path(runtime_path).parent)
        env['PATH'] = runtime_dir + os.pathsep + env.get('PATH', '')

    try:
        ytdlp_process = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, cwd=cwd, env=env)
    except FileNotFoundError as e:
        raise FileNotFoundError(
            '無法啟動 yt-dlp。請確認已安裝 yt_dlp 套件，或可執行檔可由系統找到。'
        ) from e

    _capture_stream_stderr(ytdlp_process)

    try:
        ffmpeg_cmd = os.path.join(ffmpeg_dir, 'ffmpeg.exe') if ffmpeg_dir else 'ffmpeg'
        graph = ffmpeg.input('pipe:', loglevel='error').output(
            'pipe:', format='f32le', acodec='pcm_f32le', ac=1, ar=SAMPLE_RATE)
        # Let the OS forward bytes and EOF, without a writer thread to cancel.
        ffmpeg_process = subprocess.Popen(
            ffmpeg.compile(graph, cmd=ffmpeg_cmd), stdin=ytdlp_process.stdout,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    except ffmpeg.Error as exc:
        StreamAudioGetter._stop_process(ytdlp_process, tree=True)
        raise RuntimeError('ffmpeg 無法啟動') from exc
    except OSError:
        StreamAudioGetter._stop_process(ytdlp_process, tree=True)
        raise

    finally:
        ytdlp_process.stdout.close()

    _capture_stream_stderr(ffmpeg_process)
    return ffmpeg_process, ytdlp_process


class StreamAudioGetter(LoopWorkerBase):

    STREAM_READ_TIMEOUT_SECONDS = 8.0
    YOUTUBE_RECONNECT_DELAY_SECONDS = 1.0
    TIKTOK_HINT_AFTER_FAILURES = 3
    MAX_UNKNOWN_EOF_CHECKS = 3
    MAX_UNKNOWN_EOF_SECONDS = 10 * 60.0

    STOP_TIMEOUT_SECONDS = 5.0
    MAX_RECONNECT_DELAY_SECONDS = 15.0

    def _transition(self, state, reason):
        if self._state != state:
            print(f'{INFO}串流狀態 {self._state or "初始"} → {state}：{reason}', flush=True)
            self._state = state

    def _retry_wait(self, reason):
        self._transition('reconnecting', reason)
        delay = min(self.MAX_RECONNECT_DELAY_SECONDS,
                    self.YOUTUBE_RECONNECT_DELAY_SECONDS * 2 ** self._retry_step)
        self._retry_step = min(4, self._retry_step + 1)
        return self._stop_event.wait(delay)

    def _probe(self, cmd, **kwargs):
        with self._probe_lock:
            if not self.running or self._stop_event.is_set():
                return None
            deadline = time.monotonic() + 15
            process = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, **kwargs)
            self._probe_process = process
            if not self.running or self._stop_event.is_set():
                self._stop_process(process, self._stop_deadline, tree=True)
        drained = False
        try:
            # communicate drains both pipes even when metadata exceeds pipe capacity.
            while self.running and not self._stop_event.is_set():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise subprocess.TimeoutExpired(cmd, 15)
                try:
                    stdout, stderr = process.communicate(timeout=min(0.1, remaining))
                except subprocess.TimeoutExpired:
                    continue
                drained = True
                return subprocess.CompletedProcess(cmd, process.returncode, stdout, stderr)
        finally:
            with self._probe_lock:
                self._stop_process(process, self._stop_deadline, tree=True)
                self._probe_process = None
            if not drained:
                try:
                    remaining = 0.5 if self._stop_deadline is None else self._stop_deadline - time.monotonic()
                    process.communicate(timeout=max(0, min(0.5, remaining)))
                except (subprocess.TimeoutExpired, OSError, ValueError):
                    # Windows communicate readers close their own handles. Closing
                    # a buffered pipe while read() holds its lock can block stop.
                    for name in ('stdout', 'stderr'):
                        reader = getattr(process, name + '_thread', None)
                        pipe = getattr(process, name, None)
                        if pipe and not (reader and reader.is_alive()):
                            pipe.close()

    def _source_status(self):
        """Return live, finite, ended, or unknown; transport EOF is not proof."""
        self._metadata_answered = False
        try:
            cmd = _build_ytdlp_command(
                self.url, self.format, self.cookies, self.proxy,
                ffmpeg_dir=_resolve_ffmpeg_dir(), js_runtime_arg=_resolve_js_runtime_arg(),
                metadata=True)
            # Metadata is bounded and must not inherit infinite fragment retries.
            result = self._probe(cmd, text=True, encoding='utf-8', errors='replace')
            if result is None or not self.running:
                return 'unknown'
            if result.returncode:
                self._check_stream_error(getattr(result, 'stderr', ''), failed_probe=True)
                return 'unknown'
            info = json.loads(result.stdout)
        except FileNotFoundError as exc:
            self._check_stream_error('', exc)
            raise
        except subprocess.TimeoutExpired:
            if self.running:
                self._check_stream_error('network timeout')
            return 'unknown'
        except (OSError, ValueError):
            self._check_stream_error('')
            return 'unknown'
        if not isinstance(info, dict):
            return 'unknown'
        self._metadata_answered = True
        status = info.get('live_status')
        if status in ('post_live', 'was_live'):
            return 'ended'
        if info.get('is_live') or status in ('is_live', 'is_upcoming'):
            return 'live'
        if status == 'not_live' or info.get('is_live') is False:
            return 'finite'
        return 'unknown'

    def __init__(self, url: str, format: str, cookies: str, proxy: str, realtime_throttle: bool = False) -> None:
        self.url = url
        self.format = format
        self.cookies = cookies
        self.proxy = proxy
        self.realtime_throttle = realtime_throttle
        self.temp_dir = tempfile.mkdtemp()
        self.ffmpeg_process = None
        self.ytdlp_process = None
        self._reader_thread = None
        self._stop_event = threading.Event()
        self._probe_lock = threading.RLock()
        self._stop_deadline = None
        self._probe_process = None
        self._state = None
        self._retry_step = 0
        self.byte_size = round(SAMPLES_PER_FRAME * 4)  # Factor 4 comes from float32 (4 bytes per sample)
        self.running = True
        self._received_audio = False
        self._metadata_answered = False
        self._tiktok_failed_attempts = 0
        self._tiktok_hint_active = False
        self._startup_error = None
        self._startup_failures = 0
        self._bot_check_failures = 0

    def _check_stream_error(self, text, exc=None, *, failed_probe=False):
        text = '\n'.join(line for line in text.splitlines() if not line.startswith('WARNING:'))
        errors = '\n'.join(re.sub(r'https?://\S+', '', line) for line in text.splitlines()
                           if line.startswith('ERROR:'))
        rule = None
        reason = None
        permanent = False
        if isinstance(exc, FileNotFoundError):
            reason, permanent = '缺少 yt-dlp 或 ffmpeg 執行檔', True
        else:
            for candidate in _STREAM_CONFIG_ERRORS:
                pattern, label, definite = candidate
                if re.search(pattern, errors if candidate in _AUTH_ERRORS else text, re.IGNORECASE):
                    rule = candidate
                    reason, permanent = label, definite
                    break
        if reason:
            self._reconnect_notice(f'串流來源錯誤：{reason}')
        if rule in _TRANSIENT_ERRORS:
            self._startup_error = None
            self._startup_failures = 0
            return
        if reason and not permanent and not self._received_audio:
            # ffmpeg lines carry a per-process pointer ("[https @ 0x…]") and often
            # a signed URL, so the same denial never repeats as identical text.
            # Space lookups may add varying warning lines around the same error.
            signature = reason if reason == _SPACE_NOT_FOUND else text.strip()
            if reason in (_HTTP_DENIED, _HTTP_MISSING):
                signature = 'HTTP 403/404'
            self._startup_failures = self._startup_failures + 1 if signature == self._startup_error else 1
            self._startup_error = signature
            permanent = self._startup_failures >= 5
        elif not reason:
            self._startup_error = None
            self._startup_failures = 0
        # YouTube's bot check is often temporary (IP reputation), so once audio has
        # flowed it only ends the session after repeated failed status probes.
        if permanent and self._received_audio and failed_probe and rule is _AUTH_ERRORS[0]:
            self._bot_check_failures += 1
            permanent = self._bot_check_failures >= 3
        elif failed_probe:
            self._bot_check_failures = 0
        # Download tails may refer to stale fragments long after playback starts.
        if permanent and (not self._received_audio or (failed_probe and rule in _AUTH_ERRORS)):
            # Never echo raw stderr: URLs, cookies and headers can contain credentials.
            message = f'串流設定錯誤，無法開啟來源：{reason}'
            self._transition('given_up', reason)
            print(f'{ERROR}{message}', flush=True)
            raise RuntimeError(message) from exc

    @staticmethod
    def _stop_process(process, deadline=None, *, tree=False) -> None:
        if not process or (process.poll() is not None and not getattr(process, '_capture_children', None)):
            return
        if deadline is None:
            deadline = time.monotonic() + StreamAudioGetter.STOP_TIMEOUT_SECONDS
        if tree:
            _snapshot_children(process)
        if tree and os.name == 'nt' and getattr(process, 'pid', None) and process.poll() is None:
            try:
                subprocess.run(['taskkill.exe', '/PID', str(process.pid), '/T', '/F'],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                               creationflags=subprocess.CREATE_NO_WINDOW,
                               timeout=max(0, min(2, deadline - time.monotonic())))
            except (OSError, subprocess.TimeoutExpired):
                pass
        if tree and getattr(process, '_capture_children', None):
            import psutil
            for child in process._capture_children:
                try:
                    child.kill()
                except psutil.Error:
                    pass
        if process.poll() is not None:
            return
        try:
            process.terminate()
            process.wait(timeout=max(0, min(0.5, deadline - time.monotonic())))
        except Exception:
            try:
                process.kill()
                process.wait(timeout=max(0, deadline - time.monotonic()))
            except Exception:
                pass

    def _close_stream(self) -> None:
        deadline = self._stop_deadline or time.monotonic() + self.STOP_TIMEOUT_SECONDS
        if self._probe_lock.acquire(timeout=max(0, deadline - time.monotonic())):
            try:
                self._stop_process(self._probe_process, deadline, tree=True)
            finally:
                self._probe_lock.release()
        ffmpeg_process = self.ffmpeg_process
        ytdlp_process = self.ytdlp_process
        reader_thread = self._reader_thread
        self._stop_process(ytdlp_process, deadline, tree=True)
        self._stop_process(ffmpeg_process, deadline)
        current_thread = threading.current_thread()
        for thread in (reader_thread,
                       getattr(ffmpeg_process, '_stderr_thread', None),
                       getattr(ytdlp_process, '_stderr_thread', None)):
            if thread and thread is not current_thread and thread.is_alive():
                thread.join(timeout=max(0, deadline - time.monotonic()))
        self.ffmpeg_process = None
        self.ytdlp_process = None
        self._reader_thread = None

    def _reconnect_notice(self, text):
        if getattr(self, '_tiktok_hint_active', False):
            # The backend drops [DEBUG] lines on stdout entirely; on stderr they
            # are logged at debug level, so the failure reason stays traceable.
            # The stdout warning path masked URLs; keep that for this path too.
            text = re.sub(r'https?://\S+', '<redacted-url>', str(text))
            print(f'[DEBUG] {text}', file=sys.stderr, flush=True)
        else:
            print(f'{WARNING}{text}')

    def _record_tiktok_attempt(self, received_audio):
        if received_audio or not _is_tiktok_url(getattr(self, 'url', '')):
            return
        failed_attempts = getattr(self, '_tiktok_failed_attempts', 0) + 1
        self._tiktok_failed_attempts = failed_attempts
        if (failed_attempts >= self.TIKTOK_HINT_AFTER_FAILURES
                and not getattr(self, '_tiktok_hint_active', False)
                and getattr(self, 'running', True)):
            print(
                f'{WARNING}TikTok 目前常擋自動連線，網址模式可能一直連不上。'
                '建議改用「指定應用程式音訊」或「系統音訊」收瀏覽器播放的聲音。',
                flush=True)
            self._tiktok_hint_active = True

    def _read_stream_frames(self):
        """Yield PCM frames without allowing a live pipe read to block forever."""
        process = self.ffmpeg_process
        read_queue = queue.SimpleQueue()
        backlog = QueueBacklogMonitor(read_queue, 'stream reader -> audio getter')
        finished = object()

        def reader():
            try:
                while self.running and process:
                    chunk = process.stdout.read(self.byte_size)
                    if not chunk:
                        break
                    read_queue.put(chunk)
                    backlog.check()
            finally:
                read_queue.put(finished)

        self._reader_thread = threading.Thread(target=reader, daemon=True, name='stream-audio-reader')
        self._reader_thread.start()
        expires = time.monotonic() + self.STREAM_READ_TIMEOUT_SECONDS
        next_snapshot = 0
        while self.running:
            if time.monotonic() >= next_snapshot:
                _snapshot_children(self.ytdlp_process)
                next_snapshot = time.monotonic() + 1
            try:
                chunk = read_queue.get(timeout=0.1)
            except queue.Empty as exc:
                if time.monotonic() < expires:
                    continue
                raise TimeoutError(
                    f'串流已連續 {self.STREAM_READ_TIMEOUT_SECONDS:g} 秒沒有音訊資料'
                ) from exc
            backlog.check()
            expires = time.monotonic() + self.STREAM_READ_TIMEOUT_SECONDS
            if chunk is finished:
                return
            if len(chunk) == self.byte_size:
                yield chunk

    def stop(self) -> None:
        if self._stop_deadline is None:
            self._stop_deadline = time.monotonic() + self.STOP_TIMEOUT_SECONDS
        self.running = False
        self._stop_event.set()
        self._close_stream()

    def __del__(self):
        if hasattr(self, 'temp_dir') and os.path.exists(self.temp_dir):
            shutil.rmtree(self.temp_dir, ignore_errors=True)

    def _exit_handler(self, signum, frame):
        self.stop()
        if hasattr(self, 'temp_dir') and os.path.exists(self.temp_dir):
            shutil.rmtree(self.temp_dir, ignore_errors=True)
        sys.exit(0)

    def loop(self, output_queue: queue.SimpleQueue[np.array]):
        self._transition('connecting', '檢查來源狀態')
        frame_count = 0
        start_time = time.monotonic()
        source_status = self._source_status()
        confirmed_live = source_status == 'live'
        gap_started_at = None
        last_frame_received_at = None
        while self.running:
            self._transition('connecting', '重新開啟來源')
            healthy_since = None
            stream_failed = False
            failure = None
            processes = ()
            try:
                with self._probe_lock:
                    if not self.running:
                        break
                    processes = _open_stream(
                        self.url, self.format, self.cookies, self.proxy, self.temp_dir
                    )
                    self.ffmpeg_process, self.ytdlp_process = processes
                    if not self.running:
                        # Even if stop exhausted its lock timeout, finally owns cleanup.
                        break
                for in_bytes in self._read_stream_frames():
                    if not self.running:
                        break
                    frame_received_at = time.monotonic()
                    audio = np.frombuffer(in_bytes, np.float32).flatten()
                    if self.realtime_throttle:
                        expected_time = frame_count * FRAME_DURATION
                        elapsed = time.monotonic() - start_time
                        sleep_time = expected_time - elapsed
                        if sleep_time > 0:
                            if self._stop_event.wait(sleep_time):
                                break
                    frame_count += 1
                    if self._state != 'streaming':
                        self._transition('streaming', '收到音訊')
                        healthy_since = frame_received_at
                    elif frame_received_at - healthy_since >= 30:
                        self._retry_step = 0
                    self._received_audio = True
                    self._startup_error = None
                    self._startup_failures = 0
                    self._bot_check_failures = 0
                    self._tiktok_failed_attempts = 0
                    self._tiktok_hint_active = False
                    missing = 0.0
                    if gap_started_at is not None:
                        if confirmed_live:
                            # Include the stalled read, not just reconnect work.
                            # Only the resumed frame adds media since the last receipt.
                            missing = max(0.0, frame_received_at - gap_started_at
                                          - len(audio) / SAMPLE_RATE)
                        gap_started_at = None
                    if isinstance(output_queue, AudioSourceQueue):
                        output_queue.put(audio, timeline_advance=missing)
                    else:
                        output_queue.put(audio)
                    last_frame_received_at = frame_received_at
                if self.running:
                    # Flush the last speech before cleanup or slow metadata queries.
                    if gap_started_at is None:
                        gap_started_at = (last_frame_received_at if last_frame_received_at is not None
                                          else time.monotonic())
                    output_queue.put(AUDIO_STREAM_GAP)
                    producer = processes[1]
                    if producer and producer.poll() is None:
                        try:
                            producer.wait(timeout=0.5)
                        except subprocess.TimeoutExpired:
                            pass
                stream_failed = any(
                    process and process.poll() not in (None, 0)
                    for process in processes
                )
            except TimeoutError as exc:
                self._transition('stalled', '音訊讀取逾時')
                self._record_tiktok_attempt(healthy_since is not None)
                self._reconnect_notice(str(exc))
                # Flush speech collected before the transport gap now. Without
                # this marker AudioSlicer can only discover the boundary when
                # the first post-reconnect frame arrives.
                if gap_started_at is None:
                    gap_started_at = (last_frame_received_at if last_frame_received_at is not None
                                      else time.monotonic())
                output_queue.put(AUDIO_STREAM_GAP)
            except (OSError, RuntimeError) as exc:
                failure = exc
                if self.running:
                    if gap_started_at is None:
                        gap_started_at = (last_frame_received_at if last_frame_received_at is not None
                                          else time.monotonic())
                    output_queue.put(AUDIO_STREAM_GAP)
            finally:
                self._close_stream()

            if self.running:
                stderr = '\n'.join(getattr(process, '_stderr_tail', b'').decode('utf-8', errors='replace')
                                   for process in processes)
                self._check_stream_error((str(failure) if failure else '') + '\n' + stderr, failure)
                if self._state != 'stalled':
                    self._record_tiktok_attempt(healthy_since is not None)
                if failure is not None:
                    if source_status in ('finite', 'ended'):
                        self._transition('given_up', '有限音訊來源連線失敗')
                        raise failure
                    reason = '網路或音訊讀取失敗'
                    if str(failure).startswith(('串流已連續', 'ffmpeg 無法啟動', '無法啟動 yt-dlp')):
                        reason = str(failure)
                    elif isinstance(failure, TimeoutError):
                        reason = '連線逾時'
                    elif isinstance(failure, ConnectionError):
                        reason = '網路連線中斷'
                    self._reconnect_notice(f'串流連線失敗，稍後重試：{reason}')

            stalled = self._state == 'stalled'
            if self.running and source_status in ('finite', 'ended') and (stalled or stream_failed):
                self._transition('given_up', '有限音訊來源讀取失敗')
                raise RuntimeError('有限音訊來源讀取失敗；未確認正常結束，無法安全從頭重播。')
            if not self.running or source_status in ('finite', 'ended'):
                break
            # Remember live confirmation across outages. For a possible VOD,
            # only successful metadata answers without a live flag count as EOF
            # evidence; failed requests must remain retryable.
            unknown_checks = 0
            unknown_started_at = None
            while self.running:
                self._transition('connecting', '重新確認來源狀態')
                source_status = self._source_status()
                confirmed_live = confirmed_live or source_status == 'live'
                if source_status != 'unknown' or confirmed_live:
                    break
                # Bound failed metadata requests too, but only for never-live sources.
                now = time.monotonic()
                if unknown_started_at is None:
                    unknown_started_at = now
                if now - unknown_started_at >= self.MAX_UNKNOWN_EOF_SECONDS:
                    self._transition('given_up', '來源狀態確認逾時')
                    if stalled or stream_failed:
                        # A mid-session stall is a failure, not a normal end of stream.
                        raise RuntimeError('音訊串流中斷且無法確認來源狀態；已達等待上限，停止轉譯。')
                    print(f'{ERROR}無法確認來源狀態，等待逾時且未曾確認為直播，停止轉譯。',
                          flush=True)
                    source_status = 'ended'
                    break
                if self._metadata_answered:
                    unknown_checks += 1
                else:
                    unknown_checks = 0
                if unknown_checks >= self.MAX_UNKNOWN_EOF_CHECKS:
                    self._transition('given_up', '多次查詢仍無直播標記')
                    print(f'{WARNING}停止讀取來源：連續 {unknown_checks} 次查詢成功但沒有直播標記，未曾確認為直播。', flush=True)
                    source_status = 'ended'
                    break
                # Each failed TikTok status check is another failed attempt: the
                # bot challenge keeps this inner loop spinning for minutes.
                self._record_tiktok_attempt(False)
                self._reconnect_notice('無法確認來源狀態，等待後重新確認…')
                if self._retry_wait('無法確認來源狀態'):
                    break
            if not self.running:
                break
            if source_status in ('finite', 'ended'):
                break
            self._reconnect_notice('來源尚未確認結束，正在重新連線…')
            if self._retry_wait('讀取逾時' if stalled else '連線中斷或音訊結束'):
                break

        if self.running and self._state != 'given_up' and source_status in ('finite', 'ended'):
            self._transition('ended', '音訊來源已結束')
        if hasattr(self, 'temp_dir') and os.path.exists(self.temp_dir):
            shutil.rmtree(self.temp_dir, ignore_errors=True)
        output_queue.put(None)


class LocalFileAudioGetter(LoopWorkerBase):

    def __init__(self, file_path: str, realtime_throttle: bool = False) -> None:
        self.file_path = file_path
        self.realtime_throttle = realtime_throttle
        self.ffmpeg_process = None
        self.byte_size = round(SAMPLES_PER_FRAME * 4)  # Factor 4 comes from float32 (4 bytes per sample)
        self.running = True

    def stop(self) -> None:
        self.running = False
        if self.ffmpeg_process and self.ffmpeg_process.poll() is None:
            try:
                self.ffmpeg_process.terminate()
            except Exception:
                pass

    def _exit_handler(self, signum, frame):
        if self.ffmpeg_process:
            self.ffmpeg_process.kill()
        sys.exit(0)

    def loop(self, output_queue: queue.SimpleQueue[np.array]):
        print(f'{INFO}Opening local file: {self.file_path}')
        try:
            self.ffmpeg_process = (ffmpeg.input(self.file_path,
                                                loglevel='panic').output('pipe:',
                                                                         format='f32le',
                                                                         acodec='pcm_f32le',
                                                                         ac=1,
                                                                         ar=SAMPLE_RATE).run_async(pipe_stdin=True,
                                                                                                   pipe_stdout=True))
        except ffmpeg.Error as e:
            raise RuntimeError(f'Failed to load audio: {e.stderr.decode()}') from e

        frame_count = 0
        start_time = time.monotonic()
        while self.running and self.ffmpeg_process.poll() is None:
            in_bytes = self.ffmpeg_process.stdout.read(self.byte_size)
            if not self.running or not in_bytes:
                break
            if len(in_bytes) != self.byte_size:
                continue
            audio = np.frombuffer(in_bytes, np.float32).flatten()
            if self.realtime_throttle:
                expected_time = frame_count * FRAME_DURATION
                elapsed = time.monotonic() - start_time
                sleep_time = expected_time - elapsed
                if sleep_time > 0:
                    time.sleep(sleep_time)
            frame_count += 1
            output_queue.put(audio)

        self.ffmpeg_process.kill()
        output_queue.put(None)


class _LoopbackDecimator:
    """Continuous 48 kHz to 16 kHz FIR decimation for one capture stream."""

    def __init__(self):
        position = np.arange(63) - 31
        self.taps = np.sinc(2 * 7200 / 48000 * position) * np.hamming(63)
        self.taps /= self.taps.sum()
        self.history = np.zeros(len(self.taps) - 1)
        self.offset = 0

    def process(self, mono):
        if not len(mono):
            return np.empty(0, dtype=np.float32)
        padded = np.concatenate((self.history, mono))
        filtered = np.convolve(padded, self.taps, mode='valid')
        self.history = padded[1 - len(self.taps):].copy()
        output = filtered[self.offset::3].astype(np.float32)
        self.offset = (self.offset - len(mono)) % 3
        return output


class DeviceAudioGetter(LoopWorkerBase):

    MAX_DEVICE_FAILURES = 5
    DEVICE_RETRY_DELAY_SECONDS = 0.25
    DEVICE_MAX_RETRY_DELAY_SECONDS = 2.0
    DEVICE_POLL_SECONDS = 0.05
    DEVICE_RECOVERY_SECONDS = 1.0

    def __init__(self, device_index: int, recording_interval: float, use_loopback: bool = False) -> None:
        import sys
        from .common import INFO, ERROR
        
        self.use_loopback = use_loopback
        self.recording_interval = recording_interval
        self.remaining_audio = np.array([], dtype=np.float32)
        self.backend = 'sounddevice'  # 預設後端
        self.total_reads = 0
        self.running = True
        self._stop_event = threading.Event()
        
        # 嘗試使用 PyAudioWPatch loopback (僅 Windows)
        if use_loopback:
            if sys.platform != 'win32':
                msg = 'WASAPI loopback system audio capture requires Windows.'
                print(f'{ERROR}{msg}')
                raise RuntimeError(msg)
            try:
                self._init_pyaudiowpatch(device_index)
            except ImportError as exc:
                msg = 'WASAPI loopback system audio capture requires pyaudiowpatch.'
                print(f'{ERROR}{msg}')
                raise RuntimeError(msg) from exc
            except Exception as exc:
                msg = f'WASAPI loopback system audio capture failed to initialize: {exc}'
                print(f'{ERROR}{msg}')
                raise RuntimeError(msg) from exc
            self.backend = 'pyaudiowpatch'
            print(f'{INFO}✅ 使用 WASAPI Loopback 捕獲系統音頻：{self.device_name}')
        else:
            self._init_sounddevice(device_index)

    def stop(self) -> None:
        self.running = False
        self._stop_event.set()
    
    def _init_sounddevice(self, device_index: int) -> None:
        """初始化 SoundDevice 後端"""
        import sounddevice as sd
        
        if device_index is None:
            device_index = sd.default.device[0]
        else:
            sd.default.device[0] = device_index
        self.device_index = device_index
        self.device_name = sd.query_devices(device_index)['name']
        self.backend = 'sounddevice'
    
    def _init_pyaudiowpatch(self, device_index: int) -> None:
        """初始化 PyAudioWPatch 後端 (WASAPI Loopback)"""
        import pyaudiowpatch as pyaudio
        
        self.p = pyaudio.PyAudio()
        
        # 如果指定了 device_index，優先使用
        if device_index is not None:
            device_info = self.p.get_device_info_by_index(device_index)
            self.device_index = device_index
            self.device_name = device_info['name']
        else:
            # 自動查找 loopback 設備
            loopback_device = self._find_loopback_device()
            if loopback_device:
                self.device_index = loopback_device['index']
                self.device_name = loopback_device['name']
            else:
                # 無法找到 loopback 設備，拋出錯誤
                raise RuntimeError(
                    f'{ERROR}無法找到 WASAPI loopback 設備！\n'
                    f'  請確認：\n'
                    f'  1. pyaudiowpatch 已正確安裝\n'
                    f'  2. 系統支援 WASAPI loopback\n'
                    f'  3. 至少有一個播放設備可用\n'
                    f'  提示：執行 "python 檢查loopback設備.py" 查看可用設備'
                )
    
    def _find_loopback_device(self):
        """查找 WASAPI loopback 設備（預設揚聲器的鏡像）"""
        import pyaudiowpatch as pyaudio
        
        try:
            # 獲取預設輸出設備（揚聲器）
            default_speakers = self.p.get_default_output_device_info()
            default_name = default_speakers.get('name', '')
            
            # 查找 WASAPI host API
            wasapi_info = self.p.get_host_api_info_by_type(pyaudio.paWASAPI)
            
            # 第一輪：嘗試找到與預設揚聲器對應的 loopback
            for i in range(wasapi_info.get('deviceCount')):
                device = self.p.get_device_info_by_host_api_device_index(
                    wasapi_info.get('index'), i
                )
                
                # 必須是 loopback 設備
                if not device.get('isLoopbackDevice', False):
                    continue
                
                device_name = device.get('name', '')
                
                # 比對名稱：loopback 設備名稱可能包含 [Loopback] 後綴
                # 移除後綴後比對
                clean_name = device_name.replace(' [Loopback]', '').strip()
                
                # 檢查是否匹配（支援部分匹配，因為名稱可能被截斷）
                if (clean_name == default_name or 
                    clean_name in default_name or 
                    default_name in clean_name):
                    print(f'{INFO}找到預設播放設備的 loopback: {device_name}')
                    return device
            
            # 第二輪：如果沒找到匹配的，返回第一個 loopback 設備
            for i in range(wasapi_info.get('deviceCount')):
                device = self.p.get_device_info_by_host_api_device_index(
                    wasapi_info.get('index'), i
                )
                
                if device.get('isLoopbackDevice', False):
                    print(f'{WARNING}未找到預設播放設備的 loopback，使用第一個可用的: {device.get("name")}')
                    return device
                    
        except Exception as e:
            print(f'{ERROR}查找 loopback 設備時發生錯誤: {e}')
        
        return None

    def loop(self, output_queue: queue.SimpleQueue[np.array]):
        print(f'{INFO}Recording device: {self.device_name}')
        
        failures = 0
        try:
            while self.running:
                self._capture_seconds = 0.0
                try:
                    if self.backend == 'pyaudiowpatch':
                        self._loop_pyaudiowpatch(output_queue)
                    else:
                        self._loop_sounddevice(output_queue)
                    break
                except Exception as exc:
                    if not self.running:
                        break
                    if self._capture_seconds >= self.DEVICE_RECOVERY_SECONDS:
                        failures = 0
                    failures += 1
                    if failures >= self.MAX_DEVICE_FAILURES:
                        message = 'Audio device unavailable after repeated capture failures'
                        print(f'{ERROR}{message}', flush=True)
                        raise RuntimeError(message) from exc
                    print(f'{WARNING}Audio device capture failed; retrying', flush=True)
                    self.remaining_audio = np.array([], dtype=np.float32)
                    output_queue.put(AUDIO_STREAM_GAP)
                    delay = min(self.DEVICE_RETRY_DELAY_SECONDS * 2 ** (failures - 1),
                                self.DEVICE_MAX_RETRY_DELAY_SECONDS)
                    if self._stop_event.wait(delay):
                        break
        finally:
            self.running = False
            self._stop_event.set()
            if self.backend == 'pyaudiowpatch':
                self.p.terminate()
        output_queue.put(None)
    
    def _loop_sounddevice(self, output_queue: queue.SimpleQueue[np.array]):
        """SoundDevice 後端的錄音迴圈"""
        import sounddevice as sd

        def audio_callback(indata: np.ndarray, frames: int, time_info, status) -> None:
            if not self.running:
                return
            if status:
                print(f'[WARNING] Audio capture status: {status}', file=sys.stderr, flush=True)

            self._capture_seconds += len(indata) / SAMPLE_RATE
            audio = np.concatenate([self.remaining_audio, indata.flatten().astype(np.float32)])
            num_samples = len(audio)
            num_chunks = num_samples // SAMPLES_PER_FRAME
            remaining_samples = num_samples % SAMPLES_PER_FRAME

            for i in range(num_chunks):
                chunk = audio[i * SAMPLES_PER_FRAME:(i + 1) * SAMPLES_PER_FRAME]
                output_queue.put(chunk)

            self.remaining_audio = audio[-remaining_samples:] if remaining_samples > 0 else np.array([],
                                                                                                     dtype=np.float32)

        with sd.InputStream(samplerate=SAMPLE_RATE,
                            blocksize=round(SAMPLE_RATE * self.recording_interval),
                            device=self.device_index,
                            channels=1,
                            dtype=np.float32,
                            callback=audio_callback) as stream:
            while self.running:
                if self._stop_event.wait(self.DEVICE_POLL_SECONDS):
                    break
                if not stream.active:
                    raise RuntimeError('Audio input stream became inactive')
    
    def _loop_pyaudiowpatch(self, output_queue: queue.SimpleQueue[np.array]):
        """PyAudioWPatch 後端的錄音迴圈（已優化）"""
        import pyaudiowpatch as pyaudio
        from math import gcd

        # ── 查詢設備規格 ────────────────────────────────────────────
        device_info = self.p.get_device_info_by_index(self.device_index)
        device_sample_rate = int(device_info.get('defaultSampleRate', SAMPLE_RATE))

        # WASAPI loopback 幾乎都是立體聲（2ch）
        # maxInputChannels 為 0 時改查 maxOutputChannels
        device_channels = int(device_info.get('maxInputChannels', 0))
        if device_channels == 0:
            device_channels = int(device_info.get('maxOutputChannels', 2))
        device_channels = max(1, device_channels)

        # ── 預先建立重採樣函式（只計算一次）────────────────────────
        needs_resampling = (device_sample_rate != SAMPLE_RATE)
        _do_resample = None
        decimator = None
        if device_sample_rate == 48000 and SAMPLE_RATE == 16000:
            decimator = _LoopbackDecimator()
        elif needs_resampling:
            g = gcd(device_sample_rate, SAMPLE_RATE)
            up   = SAMPLE_RATE      // g
            down = device_sample_rate // g
            try:
                from scipy.signal import resample_poly as _rp
                _do_resample = lambda a: _rp(a, up, down).astype(np.float32)
                print(f'{INFO}設備採樣率 {device_sample_rate}Hz ({device_channels}ch)，'
                      f'使用 scipy.signal.resample_poly ({up}/{down}) → {SAMPLE_RATE}Hz')
            except ImportError:
                _do_resample = None
                print(f'{INFO}設備採樣率 {device_sample_rate}Hz ({device_channels}ch)，'
                      f'使用線性插值重採樣（安裝 scipy 可顯著降低 CPU 占用）')
        else:
            print(f'{INFO}設備採樣率 {device_sample_rate}Hz ({device_channels}ch)，無需重採樣')

        frames_per_buffer = max(1, round(device_sample_rate * self.recording_interval))
        native_audio = np.array([], dtype=np.float32)
        if needs_resampling and decimator is None:
            # Fixed ratio-aligned blocks decouple filtering from device read sizes.
            resample_block = max(1, round(device_sample_rate * FRAME_DURATION / down)) * down

        try:
            # 以設備實際聲道數開啟串流，避免驅動層隱式轉換帶來的額外開銷
            stream = self.p.open(
                format=pyaudio.paFloat32,
                channels=device_channels,
                rate=device_sample_rate,
                input=True,
                input_device_index=self.device_index,
                frames_per_buffer=frames_per_buffer
            )

            while self.running:
                try:
                    # Only read frames already available. A blocking read for the
                    # recording interval cannot otherwise be interrupted by stop().
                    available = stream.get_read_available()
                    if available <= 0:
                        if not stream.is_active():
                            raise RuntimeError('Loopback input stream became inactive')
                        if self._stop_event.wait(self.DEVICE_POLL_SECONDS):
                            break
                        continue
                    # exception_on_overflow=False：略過溢出警告，避免 Python 例外開銷
                    data = stream.read(min(frames_per_buffer, available), exception_on_overflow=False)
                    if not self.running:
                        break
                    self.total_reads += 1

                    audio = np.frombuffer(data, dtype=np.float32)

                    # 多聲道 → 單聲道（reshape + mean，比逐樣本迴圈快數倍）
                    if device_channels > 1:
                        audio = audio.reshape(-1, device_channels).mean(axis=1).astype(np.float32)

                    # 重採樣（scipy polyphase 對整數倍率遠比 np.interp 快）
                    self._capture_seconds += len(audio) / device_sample_rate
                    if decimator is not None:
                        audio = decimator.process(audio)
                    elif needs_resampling:
                        native_audio = np.concatenate([native_audio, audio])
                        whole_samples = len(native_audio) // resample_block * resample_block
                        if not whole_samples:
                            continue
                        blocks = native_audio[:whole_samples].reshape(-1, resample_block)
                        native_audio = native_audio[whole_samples:].copy()
                        if _do_resample is not None:
                            audio = np.concatenate([_do_resample(block) for block in blocks])
                        else:
                            target_length = resample_block // down * up
                            positions = np.arange(target_length) * down / up
                            audio = np.concatenate([
                                np.interp(positions, np.arange(resample_block), block)
                                for block in blocks
                            ]).astype(np.float32)

                    # 合併剩餘樣本（只在有剩餘時才 concatenate，避免無謂分配）
                    if len(self.remaining_audio) > 0:
                        audio = np.concatenate([self.remaining_audio, audio])

                    num_samples = len(audio)
                    num_chunks = num_samples // SAMPLES_PER_FRAME
                    remaining_samples = num_samples % SAMPLES_PER_FRAME

                    for i in range(num_chunks):
                        output_queue.put(audio[i * SAMPLES_PER_FRAME:(i + 1) * SAMPLES_PER_FRAME])

                    self.remaining_audio = (audio[-remaining_samples:] if remaining_samples > 0
                                            else np.array([], dtype=np.float32))

                except Exception:
                    if not self.running:
                        break
                    raise

        finally:
            # On stop, retain the final ratio-aligned tail too. During capture it
            # stays buffered so read boundaries never become filter boundaries.
            if needs_resampling and not self.running and len(native_audio):
                count = len(native_audio) // down * down
                if count:
                    tail = native_audio[:count]
                    if _do_resample is not None:
                        tail = _do_resample(tail)
                    else:
                        tail = np.interp(np.arange(count // down * up) * down / up,
                                         np.arange(count), tail).astype(np.float32)
                    audio = np.concatenate([self.remaining_audio, tail])
                    complete = len(audio) // SAMPLES_PER_FRAME * SAMPLES_PER_FRAME
                    for offset in range(0, complete, SAMPLES_PER_FRAME):
                        output_queue.put(audio[offset:offset + SAMPLES_PER_FRAME])
                    self.remaining_audio = audio[complete:].copy()
            if 'stream' in locals():
                try:
                    stream.stop_stream()
                finally:
                    stream.close()
