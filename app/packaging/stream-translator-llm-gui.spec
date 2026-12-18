# -*- mode: python ; coding: utf-8 -*-
import sys
from pathlib import Path
from PyInstaller.utils.hooks import collect_data_files, collect_all, collect_dynamic_libs
from importlib.util import find_spec

app_dir = Path(SPECPATH).parent

# 找 PyQt6 的 Qt6 資源目錄（WebEngine 需要）
def find_qt6_dir():
    try:
        import PyQt6
        return Path(PyQt6.__file__).parent / 'Qt6'
    except Exception:
        return None

qt6_dir = find_qt6_dir()

# Qt WebEngine 必要的二進位與資源
qt_binaries = []
qt_datas = []

if qt6_dir:
    # QtWebEngineProcess.exe — Chromium 子程序
    webengine_proc = qt6_dir / 'bin' / 'QtWebEngineProcess.exe'
    if webengine_proc.exists():
        qt_binaries.append((str(webengine_proc), 'PyQt6/Qt6/bin'))

    # resources/ — Chromium ICU、pak 檔案
    resources_dir = qt6_dir / 'resources'
    if resources_dir.exists():
        for resource in resources_dir.iterdir():
            if resource.name == 'qtwebengine_devtools_resources.debug.pak':
                continue
            qt_datas.append((str(resource), 'PyQt6/Qt6/resources'))

    # translations/qtwebengine_locales/
    locales_dir = qt6_dir / 'translations' / 'qtwebengine_locales'
    if locales_dir.exists():
        qt_datas.append((str(locales_dir), 'PyQt6/Qt6/translations/qtwebengine_locales'))

# pywebview 只提供兩個 DLL，不匯入或收集其 GUI 程式碼。
sys.path.insert(0, str(app_dir))
from webview_engine import resolve_webview2_dll_dir
wv2_dir = resolve_webview2_dll_dir(False, None, find_spec)
wv2_binaries = [
    (str(wv2_dir / 'Microsoft.Web.WebView2.Core.dll'), 'webview2_runtime'),
    (str(wv2_dir / 'runtimes/win-x64/native/WebView2Loader.dll'), 'webview2_runtime/runtimes/win-x64/native'),
]
net_datas, net_binaries, net_imports = [], [], []
for package in ('pythonnet', 'clr_loader'):
    data, binaries, imports = collect_all(package)
    net_datas += data
    net_binaries += binaries + collect_dynamic_libs(package)
    net_imports += imports

a = Analysis(
    [str(app_dir / 'main.py')],
    pathex=[str(app_dir), str(app_dir.parent / 'stream-translator-gpt')],
    binaries=qt_binaries + wv2_binaries + net_binaries,
    datas=[
        (str(app_dir / 'backend/static'), 'backend/static'),
        (str(app_dir / 'config.example.yaml'), '.'),
        (str(app_dir / 'README.txt'), '.'),
        (str(app_dir / 'app_icon.ico'), '.'),
    ] + qt_datas + net_datas + collect_data_files('opencc'),
    hiddenimports=net_imports + [
        'clr', 'pythonnet', 'clr_loader', 'clr_loader.ffi', 'clr_loader.netfx', 'cffi',
        # The GUI backend builds worker arguments using this lightweight policy.
        'stream_translator_gpt.translation_policy',
        # /api/asr/gemini-test imports the REST helper lazily.
        'stream_translator_gpt.gemini_asr',
        'stream_translator_gpt.request_log',
        # The admin and public SSE endpoints import the cursor parser lazily.
        'stream_translator_gpt.subtitle_cursor',
        # Lightweight ctypes discovery only; capture runs in external runtime.
        'stream_translator_gpt.process_audio_targets',
        # FastAPI / uvicorn
        'uvicorn',
        'uvicorn.lifespan.on',
        'uvicorn.protocols.http.auto',
        'uvicorn.protocols.websockets.auto',
        'uvicorn.loops.auto',
        'uvicorn.logging',
        'fastapi',
        'fastapi.middleware.cors',
        'starlette',
        'starlette.routing',
        'starlette.middleware',
        'starlette.middleware.cors',
        'starlette.responses',
        'starlette.staticfiles',
        # async http (用於 probe_existing_llama_server)
        'httpx',
        'httpx._transports.default',
        'anyio',
        'anyio._backends._asyncio',
        # pydantic
        'pydantic',
        'pydantic_settings',
        # yaml
        'yaml',
        # misc
        'multipart',
        'email_validator',
        'opencc',
    ],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[str(app_dir / 'packaging' / 'pyi_rth_prefer_bundled_qt.py')],
    excludes=[
        # Exclude ML stack (handled by external _runtime subprocess environment)
        'torch', 'torchvision', 'torchaudio',
        'faster_whisper', 'whisper', 'openai_whisper',
        'transformers', 'tokenizers', 'safetensors',
        'onnxruntime', 'ctranslate2',
        'sklearn', 'scipy', 'numpy', 'numba', 'llvmlite',
        'librosa', 'soundfile', 'av', 'yt_dlp', 'pydub',
        'pandas', 'matplotlib',
        'tkinter', 'wx', 'webview',
    ],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],                 # ← onedir 模式：binaries/datas 放在 COLLECT，不塞進 EXE
    exclude_binaries=True,
    name='Stream Translator',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,          # ← WebEngine DLL 不壓縮，避免載入失敗
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=str(app_dir / 'app_icon.ico'),
    version=str(app_dir / 'version_info.txt'),
)

# onedir：把所有 DLL / 資源收集到同一個輸出資料夾
coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name='Stream Translator',
)
