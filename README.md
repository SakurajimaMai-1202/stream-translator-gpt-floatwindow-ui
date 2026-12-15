# Stream Translator FloatWindow

**Windows 即時語音辨識、翻譯與浮動字幕工具。**

將直播、影片、遊戲或其他系統音訊轉為原文與翻譯字幕，透過桌面浮動視窗或區網字幕頁呈現。可依硬體與使用需求，選擇本機模型、雲端服務，或兩者搭配的處理方式。

[下載最新版](https://github.com/SakurajimaMai-1202/stream-translator-gpt-floatwindow-ui/releases/latest) · [更新說明](app/docs/RELEASE_NOTES_v1.6.4_zh-TW.md) · [操作指南](USER_GUIDE.md) · [觀看示範](https://youtu.be/p1O2Ecu4js0) · [回報問題](https://github.com/SakurajimaMai-1202/stream-translator-gpt-floatwindow-ui/issues)

![Version](https://img.shields.io/badge/version-v1.6.4-blue)
![Windows](https://img.shields.io/badge/platform-Windows-lightgrey)
![CPU](https://img.shields.io/badge/ASR-CPU-blueviolet)
![CUDA](https://img.shields.io/badge/ASR-NVIDIA%20CUDA-green)
![ROCm](https://img.shields.io/badge/ASR-ROCm%20Experimental-orange)

## 主要功能

| 功能 | 說明 |
| --- | --- |
| 多種音訊來源 | 支援直播網址、本機影音、Windows 系統音訊與指定應用程式音訊。 |
| 即時辨識與翻譯 | 提供多種語音辨識引擎，可搭配 OpenAI、Google Gemini、OpenAI-compatible API 或本機翻譯模型。 |
| 桌面浮動字幕 | 置頂顯示原文與譯文，可自訂字型、顏色、透明度、位置與顯示行數。 |
| 區網字幕分享 | 透過瀏覽器、Android 字幕 app 或 Windows 遠端字幕視窗，讓同一網路內的手機、平板或其他電腦同步觀看字幕。 |
| 字幕匯出 | 保存辨識與翻譯結果，支援 SRT、TXT、ASS 等格式。 |
| 術語表 | 一份清單同時管理固定譯名與 ASR 常見誤辨，分類可多選，並能從辨識結果建議疑似聽錯的詞。 |
| 模型管理 | 在介面內下載、匯入及切換語音辨識模型；「本地翻譯」頁可直接下載推薦的 GGUF 翻譯模型並啟動。 |
| 更新管理 | 提供新版通知、檔案完整性檢查、同類型套件更新、備份及失敗回復。 |

適合直播字幕、遊戲與影音翻譯，以及需要跨裝置觀看字幕的使用情境。完成模型與執行環境準備後，可使用本機音源搭配本機辨識及翻譯；使用雲端服務時則需要網路與對應 API 金鑰。

## v1.6.4 更新亮點

- **新的 CPU 語音辨識模型。** 新增 Cohere 2B（日文錯字率約 16%，Haas 約 20%）與速度最快的 Cohere Nano；Qwen3-ASR CPU 模型改用更準確的量化版本。
- **Gemini 雲端 ASR。** 使用 `gemini-transcribe-1`，免下載本機模型。
- **精簡模型清單。** 移除 faster-whisper、Fun-ASR 等較弱的舊模型，舊設定自動遷移，模型管理頁可清理殘留檔案。
- **簡單模式更聰明。** 日文改用 Cohere 2B，並新增韓文（同樣使用 Cohere 2B），下載前先檢測 CPU 速度，偏慢時建議 Cohere Nano。
- **字幕預設整句顯示。** 逐字顯示改為選項，預設關閉，字幕更快出現。

CUDA／ROCm 版搭配 CPU 語音辨識的使用者，**必須重新安裝** v1.6.4 的 CPU ASR 元件。完整內容請參閱 [v1.6.4 更新說明](app/docs/RELEASE_NOTES_v1.6.4_zh-TW.md)。

## 下載與安裝

### 選擇套件

從 [GitHub Releases](https://github.com/SakurajimaMai-1202/stream-translator-gpt-floatwindow-ui/releases/latest) 下載與使用需求相符的完整包。

| 套件 | 適用情境 | 完整包檔名 |
| --- | --- | --- |
| **CPU** | 使用 CPU 語音辨識，或搭配雲端翻譯；不需獨立顯卡 | `StreamTranslator-win64-CPU-Full.zip` |
| **CUDA** | 使用支援 CUDA 的 NVIDIA 顯示卡進行本機語音辨識 | `StreamTranslator-win64-CUDA-Full.zip.part01`～`.part03` |
| **ROCm Experimental** | 使用相容的 AMD 顯示卡；相容性依顯卡、驅動與模型而異 | `StreamTranslator-win64-ROCm-Experimental-Full.zip` |

在其他裝置看字幕（選用，都只連到電腦的字幕分享 8765 埠）：

| 程式 | 適用情境 | 檔名 |
| --- | --- | --- |
| **遠端字幕視窗** | 另一台 Windows 電腦，外觀同主程式浮動字幕，免安裝 | `StreamTranslatorRemoteSubtitle-v1.6.4.exe` |
| **Android 字幕 app** | Android 8.0 以上手機或平板，可懸浮在其他 app 上 | `StreamTranslatorSubtitle-Android-v1.6.4.apk` |

初次使用可從 **CPU 完整包＋雲端翻譯**開始。CPU 完整包已內附 CPU ASR 執行環境，無須另裝 CPU ASR Sidecar。

套件類型決定語音辨識的執行環境；本機翻譯的顯卡與 llama.cpp 執行環境可另外設定。CPU 版也能搭配 GPU 本機翻譯。

### 安裝步驟

1. **下載完整包。** CPU／ROCm 下載對應 ZIP；CUDA 請下載全部 3 個分卷及 `merge-full-package.bat`，放在同一資料夾後執行合併。
2. **確認檔案完整性。** 使用發布頁提供的 `SHA256SUMS-v1.6.4.txt` 核對下載檔案。
3. **解壓並啟動。** 解壓到可寫入的資料夾，例如 `D:\Apps\StreamTranslator`，執行 `Stream Translator.exe`。
4. **完成首次設定。** 選擇音訊來源與辨識語言，依提示準備模型；需要翻譯時，再設定翻譯服務或本機模型。

CUDA 完整包須先合併為 ZIP 再解壓。請下載上述 Full 完整包；GitHub 自動提供的 `Source code` 檔案供原始碼使用。

完整包內附執行環境，但大型 ASR／GGUF 模型與 llama.cpp 翻譯執行環境需依需求準備。使用 API 翻譯時無須下載本機翻譯模型。

### 更新既有安裝

使用與目前安裝類型相同的 App Update：

| 目前套件 | 更新包 |
| --- | --- |
| CPU | `StreamTranslator-CPU-App-Update.zip` |
| CUDA | `StreamTranslator-CUDA-App-Update.zip.part01`、`.part02` |
| ROCm Experimental | `StreamTranslator-ROCm-Experimental-App-Update.zip` |

1. 備份 `config.yaml`、Cookies、術語與自訂規則，停止正在執行的辨識與翻譯任務。
2. 下載對應更新包與 SHA-256 清單。CUDA 更新包需下載全部 2 個分卷並放在同一資料夾。
3. 使用程式提供的更新功能；手動更新器可直接選擇 ZIP 或 `.zip.part01`，依提示完成更新。
4. 更新後確認版本為 **v1.6.4**，再啟動原本使用的音源、辨識模型與翻譯服務。

更新包包含對應執行環境，並保留既有模型、設定與輸出檔案。切換 CPU／CUDA／ROCm 類型，或無法識別的舊版安裝，請使用完整包；v1.3.11 以下版本亦建議使用完整包。

CUDA／ROCm 使用者若要改用 CPU 語音辨識，可匯入 `StreamTranslator-CPU-ASR-Sidecar-v1.6.4.zip`，再於模型管理頁準備對應的 CPU 模型。

## 開始使用

1. **選擇音訊來源：** 貼上直播網址，或選擇本機影音、系統音訊或指定應用程式。
2. **準備辨識模型：** 在「ASR 模型管理」下載模型，再於「轉錄選項」選擇相同引擎、模型與輸入語言。
3. **設定翻譯：** 本機翻譯到「本地翻譯」頁下載並啟動模型；雲端翻譯在「翻譯選項」填入 API 金鑰。用「測試模型連線」或試譯確認回應。
4. **啟動轉譯：** 在首頁開始辨識，依需要開啟浮動字幕、字幕分享或檔案輸出。只需要原文字幕時，可關閉翻譯。

指定應用程式收音需要 Windows build 20348 以上。瀏覽器可能共用程序，因此無法保證只擷取單一分頁或視窗的音訊。

## 模型與翻譯服務

### 語音辨識

可用引擎與模型格式依套件類型而異，以「ASR 模型管理」顯示的清單為準。

| 引擎 | 選擇方向 |
| --- | --- |
| **Qwen3-ASR** | 提供 0.6B 與 1.7B，支援 30 種語言並內建標點；GPU 權重與 CPU ONNX 模型分別準備。 |
| **Cohere 2B／Nano** | 僅限 CPU。2B 約 2.1 GB，日文測試錯字率約 16%；Nano 約 0.5 GB、速度最快，適合效能較弱的電腦。不支援熱詞。 |
| **Haas 日文（量化版）** | 僅限 CPU，約 480 MB；速度快，可搭配日文標點補強。 |
| **SenseVoice** | 適用於中文、粵語、英文、日文與韓文，體積小、內建標點；簡單模式的中文預設模型。 |
| **Parakeet 0.6B v3** | 支援歐洲 25 種語言並內建標點；CPU 使用 sherpa-onnx INT8，CUDA 版為實驗性支援。 |
| **OpenAI API／Gemini（雲端）** | 使用雲端辨識，無須下載本機模型；需網路與 API 金鑰，依服務用量計費。 |

選擇模型時，請同時考量主要語言、硬體資源與字幕延遲。若搭配本機翻譯模型，CPU ASR 可將顯存留給翻譯；是否能維持即時速度仍取決於 CPU 與音源。

### 翻譯後端

| 後端 | 使用方式 |
| --- | --- |
| **OpenAI** | 設定 API 金鑰與可用模型，適合使用雲端文字翻譯。 |
| **Google Gemini** | 使用 Gemini API 金鑰，模型與配額依帳戶服務而定。 |
| **本機模型（llama.cpp）** | 新安裝的預設。在「本地翻譯」頁下載 GGUF 模型並啟動，在本機執行翻譯。 |
| **OpenAI-compatible API** | 連接 LM Studio 或其他相容服務，設定對應 Base URL 與模型名稱。 |

雲端語音辨識會將音訊傳送至服務商；雲端文字翻譯會將辨識文字傳送至服務商。API 費用與配額依各服務規定。

### 本機翻譯模型

| 模型系列 | 選擇方向 |
| --- | --- |
| **Hy-MT 系列（推薦）** | **Hy-MT3 7B** 為推薦模型，官方 GGUF [`tencent/Hy-MT3-7B-GGUF`](https://huggingface.co/tencent/Hy-MT3-7B-GGUF)，Q4_K_M 約 **5.15 GB**，可使用 Flash Attention。Hy-MT3 1.8B（Q8_0 約 1.91 GB）較輕量，程式會自動關閉前文以免把前文一起翻出。舊的 Hy-MT2 1.8B／7B 仍可使用。 |
| **Index-Translate 系列** | 官方 2B／9B GGUF；Q4_K_M 約 **1.31／5.78 GB**，推薦頁顯存估算為 **4／8 GB**。 |
| **Sakura** | 日文到中文模型，涵蓋 Galgame 與文學語氣；使用前請確認所選模型授權。 |
| **其他 GGUF 模型** | 可依語言與內容需求匯入，翻譯效果取決於模型、提示詞及參數。 |

模型大小與顯存需求為選型參考。實際占用還會受上下文長度、量化格式與同時執行的語音辨識影響。

本機翻譯可在「本地翻譯」頁選擇顯卡：NVIDIA 優先使用 CUDA，AMD／Intel Arc 獨顯建議使用 Vulkan。偵測到獨立顯卡時，預設將模型完整載入顯卡；CPU 版也能透過 Vulkan 使用顯卡。程式管理的 llama.cpp 預設翻譯端點為 `http://127.0.0.1:8081/v1`；LM Studio 常見端點為 `http://127.0.0.1:1234/v1`，請以實際服務設定為準。

## 字幕與資料管理

- **字幕外觀：** 自訂字型、配色、透明度、位置與行數，搭配桌面浮動視窗或瀏覽器字幕頁。
- **字幕分享：** 使用介面顯示的區網網址，讓同一網路內的裝置觀看；需要允許 Windows 防火牆連線。也可以用遠端字幕視窗（Windows）或 Android 字幕 app 輸入電腦的區網 IP 連線。
- **術語表：** 每筆詞條包含「正確寫法」、「譯法」、「常見誤辨」與分類。填譯法可固定譯名；譯法留空只修正辨識；常見誤辨會在翻譯前改回正確寫法。支援 CSV 匯入匯出。
- **建議的常見誤辨：** 開啟「收集未命中詞」後，程式會列出疑似聽錯的詞，可一鍵加入或忽略。
- **設定與模型：** 設定保存在可寫入位置的 `config.yaml`；模型路徑可於模型管理頁查看，輸出位置由首頁指定。

字幕分享預設供區網使用。需要跨網路存取時，請使用具驗證的 HTTPS 或 VPN 配置。

## 常見問題

### 第一次使用為什麼需要等待？

首次使用可能需要下載或載入模型。請查看模型管理頁的進度，待模型準備完成後開始辨識。

### 沒有收到音訊或無法解析直播網址？

先執行來源測試。系統音訊請確認 Windows 的實際播放裝置；直播網址可能受網站變更、地區限制或登入狀態影響，部分內容需要 Netscape 格式的 `cookies.txt`。

### 翻譯沒有回應？

使用設定頁的測試功能，確認 API 金鑰、Base URL 與模型名稱。本機翻譯請先在「本地翻譯」頁啟動模型，「模型伺服器」保持「沿用目前翻譯服務」；OpenAI 語音辨識、OpenAI 翻譯與 Gemini 使用各自的金鑰設定。

### 字幕錯字或譯名不一致，應如何調整？

原文辨識錯誤時，先確認音源、語言與 ASR 模型，再到「術語表」替該詞加上常見誤辨；原文正確但譯名不一致時，替詞條填寫譯法或調整翻譯設定。

### 切換 CPU 辨識後找不到模型？

CPU 模式使用對應的 sherpa-onnx 模型，無法直接沿用 GPU 權重。請在模型管理頁準備 CPU 模型；CUDA／ROCm 使用者也需確認 CPU ASR Sidecar 已就緒。

## 文件與專案資訊

- [操作與設定指南](USER_GUIDE.md)
- [版本更新說明](app/docs/RELEASE_NOTES_v1.6.4_zh-TW.md)
- [手動更新指南](app/docs/MANUAL_UPDATE_zh-TW.md)
- [開發與打包文件](app/packaging/README.md)
- [文件索引](app/docs/README.md)（含[環境變數清單](app/docs/README.md#環境變數)）

### CI / 測試

推送至 `main` 或建立／更新 Pull Request 時，CI 會在 Windows 執行測試。
本機請使用 Python 3.13、Node.js 24，在儲存庫根目錄以 PowerShell 執行：

```powershell
$env:PYTHONUTF8 = "1"
python -m pip install torch torchaudio --index-url https://download.pytorch.org/whl/cpu
Get-Content app/constraints/runtime-cuda.txt | Where-Object { $_ -notmatch "^(torch==|torchaudio==|torchvision==|nvidia-|triton)" } | Set-Content (Join-Path $env:TEMP "runtime-ci.txt") -Encoding utf8
python -m pip install -r app/requirements.txt pytest -c (Join-Path $env:TEMP "runtime-ci.txt")
$env:PYTHONPATH = Join-Path (Get-Location).Path "stream-translator-gpt"
Push-Location app; python -m pytest backend/tests -q; Pop-Location
$env:PYTHONPATH = Join-Path (Get-Location).Path "app"
Push-Location stream-translator-gpt; python -m pytest -q; Pop-Location
Push-Location app/frontend; npm ci; npm run build
Get-ChildItem tests/*.cjs | ForEach-Object { node $_.FullName; if ($LASTEXITCODE -ne 0) { throw "回歸測試失敗：$($_.Name)" } }; Pop-Location
```

### 專案來源

- 核心專案：[ionic-bond/stream-translator-gpt](https://github.com/ionic-bond/stream-translator-gpt)
- 行動字幕參考：[W-Nana/SubtitleOverlay](https://github.com/W-Nana/SubtitleOverlay)
- 本機模型執行環境：[llama.cpp](https://github.com/ggerganov/llama.cpp)
