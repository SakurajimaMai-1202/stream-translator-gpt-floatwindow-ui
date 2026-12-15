# 打包流程

> v1.6.4 起不再發布 ROCm 套件：`build_all_profiles.ps1` 只打包 `cuda` 與 `cpu`。下列 `rocm` 相關腳本與說明保留，供既有安裝與必要時手動建置。

本專案的目標是維持同一份功能程式碼，依照 runtime profile 產生不同發行包。

## Runtime Profiles

| Profile | 產物目錄 | Full zip | App Update zip |
| --- | --- | --- | --- |
| `cuda` | `app/dist-cuda/StreamTranslator-win64-CUDA/` | `StreamTranslator-win64-CUDA-Full.zip` | `StreamTranslator-CUDA-App-Update.zip` |
| `cpu` | `app/dist-cpu/StreamTranslator-win64-CPU/` | `StreamTranslator-win64-CPU-Full.zip` | `StreamTranslator-CPU-App-Update.zip` |
| `rocm` | `app/dist-rocm/StreamTranslator-win64-ROCm-Experimental/` | `StreamTranslator-win64-ROCm-Experimental-Full.zip` | `StreamTranslator-ROCm-Experimental-App-Update.zip` |

## 建議入口

在 `app` 目錄執行：

```powershell
.\build_release.ps1 -Profile cuda
.\build_release.ps1 -Profile cpu
.\build_release.ps1 -Profile rocm
```

只重建 runtime cache：

```powershell
.\build_runtime.ps1 -Profile cuda
.\build_runtime.ps1 -Profile cpu
.\build_runtime.ps1 -Profile rocm
```

舊入口仍保留為相容 alias：

```powershell
.\build_cuda_release.ps1
.\build_cuda_runtime.ps1
```

這兩個舊入口等同於 `-Profile cuda`。

`app/packaging/` 目錄放的是內部實作，不是主要操作入口。開發者日常打包請優先使用 `app/build_release.ps1`、`app/build_runtime.ps1`、`app/check_runtime_profile_env.ps1` 與 validator wrapper。`app/packaging/legacy/` 只保留舊版 one-profile 打包流程，除非回溯歷史問題，否則不建議使用。

## Build Python 要求

打包腳本不負責在線安裝不同 torch 版本。請先準備對應 profile 的 Python 環境，必要時用 `STREAM_TRANSLATOR_BUILD_PYTHON` 指向該環境。

| Profile | Build Python 內的 torch 要求 |
| --- | --- |
| `cuda` | CUDA 版 PyTorch，`torch.version.cuda` 必須存在 |
| `cpu` | CPU-only PyTorch；目前打包腳本會拒絕 CUDA / ROCm torch，避免產物夾帶錯誤 GPU runtime |
| `rocm` | ROCm/HIP 版 PyTorch，`torch.version.hip` 必須存在 |

範例：

```powershell
$env:STREAM_TRANSLATOR_BUILD_PYTHON = "F:\AI\floatwindow\app\venv\Scripts\python.exe"
.\check_runtime_profile_env.ps1 -Profile cuda
.\build_release.ps1 -Profile cuda -SkipFullZip
```

也可以直接指定 Python：

```powershell
.\check_runtime_profile_env.ps1 -Profile rocm -Python "F:\AI\rocm-runtime\python.exe"
```

檢查結果解讀：

- `cuda` 必須顯示 `cuda` 欄位。
- `rocm` 必須顯示 `hip` 欄位。
- `cpu` 必須顯示 CPU backend；若偵測到 CUDA/HIP，打包會停止，請改用 CPU-only Build Python。

`build_runtime.ps1` 會在複製 runtime 前做同樣檢查。若用 CUDA torch 去跑 `-Profile rocm`，會在前置檢查階段直接停止，不會先複製大型 runtime。

## Runtime manifest

每個 runtime cache 會產生 `_runtime/runtime-version.json`，用來確認 profile 與 torch backend 是否一致。重要欄位：

| 欄位 | 說明 |
| --- | --- |
| `schema` | manifest 格式版本，目前為 `2` |
| `profile` | 打包 profile：`cuda` / `cpu` / `rocm` |
| `torch_backend` | 實際 torch backend：`cuda` / `cpu` / `rocm` |
| `cuda` | CUDA torch 版本，非 CUDA runtime 為空 |
| `hip` | ROCm/HIP torch 版本，非 ROCm runtime 為空 |
| `policy_forces_cpu` | CPU profile 會是 `true`，表示功能層會強制 CPU |

## Artifact 驗證

打包後請用 validator 檢查發行目錄、`config.yaml`、runtime manifest 與 App Update zip：

```powershell
.\validate_runtime_artifact.ps1 -Profile cuda
.\validate_runtime_artifact.ps1 -Profile cpu -ExpectedTorchBackend cpu
.\validate_runtime_artifact.ps1 -Profile rocm
```

正式 CPU 包必須使用 CPU-only torch Build Python，所以 `profile` 是 `cpu`，`torch_backend` 是 `cpu`，且 `policy_forces_cpu` 是 `true`。

也可以一次檢查整個矩陣：

```powershell
.\validate_runtime_matrix.ps1 -CpuExpectedTorchBackend cpu -AllowMissingRocm
```

正式完成三種 profile 實包後，請移除 `-AllowMissingRocm`：

```powershell
.\validate_runtime_matrix.ps1 -CpuExpectedTorchBackend cpu
```

## Config 注入

每個 full package 會從 `config.example.yaml` 產生 `config.yaml`，並自動寫入：

```yaml
runtime:
  profile: cuda
  device_policy: auto_discrete
```

CPU 與 ROCm 包會分別寫成 `cpu` / `rocm`。CPU 包會同步寫入 `device_policy: cpu`；CUDA 與 ROCm 包維持 `device_policy: auto_discrete`。其餘功能設定仍共用同一份 config 範本。

## 支援邊界

完整支援矩陣請見 `app/docs/RUNTIME_PROFILES_zh-TW.md`。

重點：

- CUDA：正式支援 Faster-Whisper 全系列、Qwen3-ASR offline 0.6B / 1.7B / 1.7B-JA；SenseVoiceSmall 列 compatibility。
- CPU：v1.3.9 起使用 sherpa-onnx／ONNX Runtime，不支援 Faster-Whisper；CPU 模型必須使用 Sherpa-ONNX 模型管理頁提供的相容格式。
- ROCm：正式列 Qwen3-ASR offline 0.6B / 1.7B / 1.7B-JA；SenseVoiceSmall 已由 AMD ROCm 實機驗證可用。

## 三版本統一快速打包

三版 GUI 與前端程式碼相同，實際功能差異由各包的 `config.yaml`、
`runtime-version.json` 與 Runtime Capability API 決定。因此 Vite 與
PyInstaller 可以只建置一次，再分別組裝 CUDA、CPU 與 ROCm runtime。

快速驗證：

```powershell
.\build_all_profiles.ps1 -Version 1.3.7 -Mode Quick -ReuseRuntimeCache
```

正式發佈：

```powershell
.\build_all_profiles.ps1 `
  -Version 1.3.7 `
  -Mode Final `
  -ReuseRuntimeCache `
  -CompressionLevel 7 `
  -SplitSizeMiB 1900 `
  -CopyThreads 16
```

- 大型目錄使用 `robocopy /MT`，exit code `0` 到 `7` 視為成功。
- Quick 的 App Update 只包含 GUI 與核心引擎，不重複複製 ASR runtime
  相依套件；Final 預設保留相容更新所需依賴。
- App Update ZIP 根目錄直接包含 `Stream Translator.exe`、`_internal` 與
  `_runtime`，解壓到既有同 profile 完整包時才會覆蓋實際執行內容；不可
  額外包一層 `App-Update` 資料夾。
- PyInstaller GUI 建置固定使用 `--clean`，避免沿用舊 Analysis 而把前一次
  的 `backend/static` 包進新版 EXE。
- ZIP 使用標準 Deflate 與 7-Zip 多執行緒壓縮，維持一般解壓工具相容性。
- Full ZIP 完成後才切成 `.part01`、`.part02` 等檔案。
- 分割完成後會重新合併、比對原始 SHA256，並再次執行 ZIP 測試。
- 上傳資料集中會產生 `release-manifest-v<版本>.json` 與
  `SHA256SUMS-v<版本>.txt`。
- 統一流程只重用三個已驗證 runtime cache。依賴變更時，必須先使用正確
  profile 的 Build Python 個別重建 runtime，不能用 CUDA 環境重建 CPU 或 ROCm。

## Runtime diagnostics

Full 與 App Update package 不再附帶 PowerShell smoke／diagnose 腳本。使用者可在「設定 → ASR 模型管理」匯出 Runtime 診斷 JSON；報告包含 package profile、GPU 選擇、CPU ASR sidecar、模型根目錄，以及目前 llama Runtime／模型位置，且不包含 API Key、Cookie 或字幕內容。

匯出報告只確認環境與資源解析狀態，不代表完整 ASR inference 已通過；完整驗證仍需使用目標機器、實際音檔及所選模型。原始碼中的腳本可保留作工程調查，不列入正式發佈包。

SenseVoiceSmall 已通過 AMD ROCm 實機測試；ROCm package 仍保留 Experimental 標示，因整體 ROCm/HIP 相容性仍依顯卡、驅動與 PyTorch ROCm build 而定。
## CUDA Parakeet CTC JA 打包注意

- CUDA 版現在包含 `Parakeet CTC JA` experimental 後端，模型為 `grider-transwithai/parakeet-ctc-1.1b-ja`。
- build Python 需要同時具備 CUDA torch、Qwen3-ASR、Faster-Whisper、FunASR、torchaudio、PyInstaller，以及 NVIDIA NeMo ASR。
- NeMo 依賴請用 `app/requirements_cuda_parakeet.txt` 安裝；`check_runtime_profile_env.ps1 -Profile cuda` 會檢查 `nemo.collections.asr.models`。
- HuggingFace repo 內的實際模型檔是 `.nemo`，目前預設使用 `parakeet-ja.nemo`，程式會以 `ASRModel.restore_from()` 載入。
- CPU / ROCm 包不啟用 Parakeet；不要把 CUDA App Update 覆蓋到 CPU 或 ROCm 完整包。
# App Update 大小與 Runtime 相容性

一般版本使用預設 `-UpdateMode app_only`，保留已安裝的 `_runtime`。
目前 `-MinimumRuntimeVersion` 預設為 `1.4.9`（含 OmniStreamVAD 的基準）；
更新端與獨立 updater 都會檢查 Runtime manifest、profile、Python 與 OmniStreamVAD 檔案。
舊 Runtime 或缺少 manifest 的安裝需先使用同 profile Full 包／含 Runtime 更新包。

新增或變更 Runtime 依賴時，維護者必須明確指定 `-UpdateMode runtime_replace`
並將 `-MinimumRuntimeVersion` 提高到該次版本；依賴相容性不以主程式版本自動猜測。
後續僅改程式的版本仍使用該 Runtime 基準與 `app_only`。
`Quick`／`Final` 只控制壓縮與 Full 包輸出，不會偷偷改變更新模式。
重用 App Update 產物時會核對版本、profile、模式與 Runtime 基準，不相符即停止。
舊參數 `SkipRuntimeDependenciesInAppUpdate` 僅相容 app_only，與 runtime_replace 並用會報錯。
