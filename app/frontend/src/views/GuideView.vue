<script setup lang="ts">
import { useRouter } from 'vue-router';
import { asrEngineLabel } from '../utils/asrModelLabels';

const router = useRouter();

function goToSettings(tab: string) {
  router.push({ path: '/settings', query: { tab } });
}

function goToHome() {
  router.push('/');
}
</script>

<template>
  <div class="fw-page commercial-page commercial-guide mx-auto max-w-6xl p-5 pb-12 sm:p-8">
    <div class="fw-page-header mb-7 flex flex-wrap items-end justify-between gap-4">
      <div>
        <h1 class="text-2xl font-semibold tracking-tight text-white sm:text-3xl">使用教學</h1>
        <p class="mt-2 max-w-2xl text-sm leading-relaxed text-white/55">第一次使用請先選擇音訊來源與語言；缺少語音辨識模型時，程式會自動提示並協助下載。需要翻譯時再挑選雲端或本機翻譯服務。</p>
      </div>
      <button type="button" class="rounded-xl guide-action mt-0 px-4 py-2.5" @click="goToHome">回到即時轉譯</button>
    </div>

    <div class="mb-7 grid grid-cols-2 gap-3 md:grid-cols-3">
      <a href="#quick-start" class="guide-summary-card"><span>01</span><strong>快速開始</strong><small>即時轉譯、模式切換與影音轉 SRT</small></a>
      <a href="#asr" class="guide-summary-card"><span>02</span><strong>語音辨識模型</strong><small>6 大引擎比較、下載與日文補強</small></a>
      <a href="#gemini" class="guide-summary-card"><span>03</span><strong>雲端翻譯</strong><small>Gemini API Key 取得與設定</small></a>
      <a href="#llama" class="guide-summary-card"><span>04</span><strong>本地翻譯與環境</strong><small>執行環境管理與 GGUF 模型</small></a>
      <a href="#subtitle-style" class="guide-summary-card"><span>05</span><strong>字幕外觀</strong><small>浮動視窗、置頂設定與手機同步</small></a>
      <a href="#faq" class="guide-summary-card"><span>06</span><strong>常見問題</strong><small>下載、翻譯、音量與排錯</small></a>
    </div>

    <section id="quick-start" class="fw-panel guide-section">
      <div class="guide-section-heading"><span class="guide-number">01</span><div><h2>快速開始</h2><p>即時字幕與離線影音轉檔的最快上手流程</p></div></div>
      <div class="grid gap-4 md:grid-cols-3">
        <div class="guide-step"><b>1. 選擇音訊來源</b><p>「即時轉譯」首頁提供「指定應用程式」、「系統音訊」與「直播網址」三種即時來源。選擇直播網址後，可貼上 YouTube Live、Twitch、X、TikTok 等支援平台的網址。</p></div>
        <div class="guide-step"><b>2. 選擇語言與翻譯模式</b><p>先選擇輸入語言，再用「僅轉錄／轉錄＋翻譯」按鈕決定是否翻譯。需要翻譯時，在簡單模式選「翻譯方式（雲端翻譯／本機翻譯）」；在進階模式選「翻譯模型／後端」與目標語言。</p></div>
        <div class="guide-step"><b>3. 按下啟動即時轉譯</b><p>第一次使用若尚未下載語音模型，程式會先提醒、顯示進度並協助下載，完成後自動接續啟動。</p></div>
      </div>
      <div class="mt-4 grid gap-4 md:grid-cols-2">
        <div class="guide-card">
          <h3>簡單模式與進階模式</h3>
          <ul>
            <li><strong>簡單模式</strong>：預設使用 CPU（Sherpa-ONNX）離線辨識，依語言自動配置 <strong>Haas（日文・CPU 首選）</strong>、<strong>SenseVoice Small（中文）</strong> 或 <strong>Parakeet 0.6B v3（歐洲 25 語）</strong>，並隱藏進階細項。</li>
            <li><strong>進階模式</strong>：可在左側完整管理 GPU／CPU 語音模型、執行環境、音訊切片／VAD、術語表與進階診斷工具。隨時可從左側底部的「介面模式」下拉選單切換。</li>
          </ul>
        </div>
        <div class="guide-card">
          <h3>影音轉 SRT（離線影片／音檔）</h3>
          <ul>
            <li>前往左側「工作區 → <RouterLink to="/file-srt" class="guide-link font-semibold">影音轉 SRT</RouterLink>」，選取本機影片或音檔。</li>
            <li>頁面內可直接設定輸入語言、語音辨識引擎與模型，並選擇輸出模式為「僅原文轉錄」或「雙語字幕」（選雙語字幕時可設定目標語言與「翻譯服務」）。</li>
            <li>按下「開始轉成 SRT」，轉檔完成後會自動停止並產生字幕檔。</li>
          </ul>
        </div>
      </div>
      <div class="guide-note"><strong>純轉錄模式</strong>：在首頁切換為「僅轉錄」（或於進階模式的「翻譯模型／後端」選擇「不翻譯」）即可直接顯示即時原文，適合練習聽力或單純記錄字幕。使用 Haas 或日文 Parakeet 時，同樣適用日文標點補強與幻覺過濾。</div>
    </section>

    <section id="asr" class="fw-panel guide-section">
      <div class="guide-section-heading"><span class="guide-number">02</span><div><h2>語音辨識（ASR）模型怎麼選</h2><p>ASR = Automatic Speech Recognition，負責把聲音轉成文字</p></div></div>
      <div class="overflow-x-auto rounded-xl border border-white/10">
        <table class="w-full min-w-[700px] text-left text-xs">
          <thead><tr class="border-b border-white/10 bg-white/5 text-white/55"><th class="px-4 py-3">引擎</th><th class="px-4 py-3">適合情境</th><th class="px-4 py-3">特色</th><th class="px-4 py-3">選用建議</th></tr></thead>
          <tbody class="divide-y divide-white/5 text-white/70">
            <tr><td class="px-4 py-3 font-bold text-cyan-200">{{ asrEngineLabel('faster-whisper') }}</td><td class="px-4 py-3">一般多語言、影片與直播（僅 GPU）</td><td class="px-4 py-3">穩定、模型尺寸選擇完整</td><td class="px-4 py-3">入門可用 Whisper Base；顯卡足夠推薦 Whisper Large v3 Turbo（快又準）或 Large v3</td></tr>
            <tr><td class="px-4 py-3 font-bold text-cyan-200">{{ asrEngineLabel('parakeet-ctc-ja') }}</td><td class="px-4 py-3">日文與歐洲 25 語即時轉錄</td><td class="px-4 py-3">速度快、非常適合 CPU（Sherpa-ONNX）</td><td class="px-4 py-3">日文 CPU 首選 Haas（簡單模式日文預設）；歐洲語言選 Parakeet 0.6B v3（僅 CPU）；GPU 可選 0.6B（日文）或 1.1B（英文／日文）</td></tr>
            <tr><td class="px-4 py-3 font-bold text-cyan-200">{{ asrEngineLabel('sensevoice') }}</td><td class="px-4 py-3">中、粵、英、日、韓多語言</td><td class="px-4 py-3">體積小、啟動快、內建標點</td><td class="px-4 py-3">中文 CPU 首選 SenseVoice Small（簡單模式中文預設），GPU／CPU 皆可使用</td></tr>
            <tr><td class="px-4 py-3 font-bold text-cyan-200">{{ asrEngineLabel('qwen3-asr') }}</td><td class="px-4 py-3">30 語與日文動畫／遊戲語音</td><td class="px-4 py-3">辨識能力強、內建標點</td><td class="px-4 py-3">GPU 足夠推薦 Qwen3-ASR 1.7B（或動畫版）；追求速度或 CPU 運行可選 0.6B</td></tr>
            <tr><td class="px-4 py-3 font-bold text-cyan-200">{{ asrEngineLabel('fun-asr-nano') }}</td><td class="px-4 py-3">中英日三語與 31 語混合語音</td><td class="px-4 py-3">針對中文與多語場景優化</td><td class="px-4 py-3">Fun-ASR Nano（中英日）支援 CPU／GPU；多語（31 語）版本僅限 GPU</td></tr>
            <tr><td class="px-4 py-3 font-bold text-cyan-200">{{ asrEngineLabel('openai-api') }}</td><td class="px-4 py-3">免下載本機模型、無本機算力需求</td><td class="px-4 py-3">雲端推論、支援 whisper-1 與 gpt-4o-transcribe</td><td class="px-4 py-3">需於「轉錄選項」填入 OpenAI ASR API Key，依官方用量計費</td></tr>
          </tbody>
        </table>
      </div>
      <div class="mt-4 grid gap-4 md:grid-cols-2">
        <div class="guide-card">
          <h3>如何下載語音模型</h3>
          <ol>
            <li>到左側「引擎與模型 → 語音辨識模型」（進階模式顯示於側邊欄）。</li>
            <li>先在上方切換「GPU 原生模型」或「Sherpa-ONNX CPU 模型」。</li>
            <li>按「下載」，等待進度到 100%。</li>
            <li>回到「即時轉譯」或「影音轉 SRT」，選擇對應引擎與模型即可。</li>
          </ol>
          <p class="guide-muted">也可以直接在「即時轉譯」按啟動；若模型尚未下載，程式會跳出提示並自動下載。</p>
        </div>
        <div class="guide-card">
          <h3>下載與執行環境提醒</h3>
          <ul>
            <li>模型檔通常較大，第一次下載需要等待，請勿在下載中關閉程式。</li>
            <li>Sherpa-ONNX CPU 模型與 GPU 原生模型格式不同，彼此分開存放，不會互相覆蓋。</li>
            <li>若使用 CUDA／ROCm 打包版想切換到 CPU 語音模型，可先到左側「執行環境管理」安裝 CPU 語音辨識 sidecar。</li>
            <li>下載完成後會顯示「已下載」，之後不需重複下載。</li>
          </ul>
        </div>
      </div>
      <div class="guide-card mt-4">
        <h3>日文無標點模型補強（Haas／日文 Parakeet）</h3>
        <ul>
          <li>下載 Haas 或日文 Parakeet 時，程式會一併下載約 42 MB 的輕量日文標點補強模型。</li>
          <li>先前已安裝辨識模型時，點選首頁提醒橫幅即可補下載標點模型。</li>
          <li>在左側「辨識與翻譯設定 → 翻譯選項」的「日文無標點模型補強」卡片，可隨時下載或移除模型，並分別開關條件式外掛標點及日文笑聲／孤立數字幻覺過濾（純轉錄模式同樣適用）。</li>
        </ul>
      </div>
      <div class="guide-actions">
        <button type="button" class="guide-action" @click="goToSettings('model_management')">前往語音辨識模型</button>
        <button type="button" class="guide-action secondary" @click="goToSettings('translation')">前往翻譯選項</button>
        <button type="button" class="guide-action secondary" @click="router.push('/runtimes')">前往執行環境管理</button>
      </div>
    </section>

    <section id="gemini" class="fw-panel guide-section">
      <div class="guide-section-heading"><span class="guide-number">03</span><div><h2>使用 Gemini API 翻譯</h2><p>用 Google AI Studio 的 API Key 進行雲端翻譯</p></div></div>
      <div class="grid gap-4 md:grid-cols-2">
        <div class="guide-card">
          <h3>A. 取得 Gemini API Key</h3>
          <ol>
            <li>登入 <a class="guide-link" href="https://aistudio.google.com/app/apikey" target="_blank" rel="noreferrer">Google AI Studio API Keys</a>。</li>
            <li>按「Create API key」；若畫面要求選專案，選擇或匯入要使用的 Google Cloud 專案。</li>
            <li>複製新建立的 API Key。請妥善保管，不要貼到公開文章、截圖或 Git。</li>
          </ol>
          <p class="guide-muted">免費額度、模型可用性與計費規則由 Google 帳戶及專案決定；長時間直播前請先確認配額與帳單設定。</p>
        </div>
        <div class="guide-card">
          <h3>B. 填入程式設定</h3>
          <ol>
            <li>開啟左側「辨識與翻譯設定 → 翻譯選項」。</li>
            <li>將「翻譯服務」選為「Google Gemini」。</li>
            <li>在「API Key」貼上剛才複製的金鑰；模型名稱保留畫面預設值，或改成帳戶目前可用的 Gemini 模型。若需確認 API Base URL，可展開「API 端點」並保留 <code>https://generativelanguage.googleapis.com/v1beta</code>。</li>
            <li>按「測試連線」確認通過即可（設定頁會自動儲存）。</li>
          </ol>
        </div>
      </div>
      <div class="guide-card mt-4">
        <h3>C. 開始翻譯</h3>
        <ol>
          <li>回到左側「工作區 → 即時轉譯」，切換為「轉錄＋翻譯」並選好輸入與目標語言。</li>
          <li>簡單模式請選「雲端翻譯」並將「雲端服務」設為「Google Gemini」；進階模式請在「翻譯模型／後端」選擇「Google Gemini」。</li>
          <li>按「啟動即時轉譯」；ASR 會先把語音轉成文字，再交給 Gemini 翻譯。</li>
        </ol>
      </div>
      <div class="guide-warning">如果測試失敗，先檢查 API Key 是否完整、模型名稱是否仍可用、網路與 Google 配額是否正常。OpenAI ASR Key、OpenAI GPT 翻譯 Key 與 Gemini Key 是三組不同的金鑰，不能互相代用。</div>
      <div class="guide-actions">
        <button type="button" class="guide-action" @click="goToSettings('translation')">前往翻譯選項</button>
      </div>
    </section>

    <section id="llama" class="fw-panel guide-section">
      <div class="guide-section-heading"><span class="guide-number">04</span><div><h2>本地翻譯（llama.cpp）與執行環境管理</h2><p>本地 LLM 負責離線翻譯，不負責語音辨識</p></div></div>
      <div class="grid gap-4 md:grid-cols-2">
        <div class="guide-card">
          <h3>A. 在「執行環境管理」準備 Runtime</h3>
          <ol>
            <li>開啟左側「引擎與模型 → 執行環境管理」（進階模式顯示於側邊欄）。CPU 語音辨識（Sherpa-ONNX）與本地翻譯（llama.cpp）的執行環境都集中於此。</li>
            <li>程式會自動檢查目前版本與官方最新版，並顯示硬體推薦（CUDA、ROCm、Vulkan 或 CPU）。</li>
            <li>若尚未安裝或有新版，按一下即可自動下載、驗證與安裝；也可直接指定本機既有的 <code>llama-server.exe</code> 路徑。</li>
          </ol>
          <p class="guide-muted">NVIDIA 顯卡通常選 CUDA；AMD 顯卡可選 ROCm 或 Vulkan；不確定時跟著畫面上的硬體推薦即可。</p>
        </div>
        <div class="guide-card">
          <h3>B. 在「本地翻譯模型」下載並試譯</h3>
          <ol>
            <li>開啟左側「引擎與模型 → 本地翻譯模型」。</li>
            <li><strong>簡單模式</strong>：直接按「開始設定」一鍵下載推薦模型，完成後可用「啟動／停止」、「試譯」與「更換模型」。</li>
            <li><strong>進階模式</strong>：於「推薦下載」挑選 GGUF 模型並按「下載並使用」（或切換「本機已有」掃描資料夾），在「啟動」區按「啟動伺服器」待狀態顯示「伺服器已就緒」，再到「試譯」確認效果。</li>
          </ol>
          <p class="guide-muted">進階模式可展開頁面下方的「進階設定」，調整「GPU 卸載層數」、上下文長度或伺服器參數。</p>
        </div>
      </div>
      <div class="guide-card mt-4">
        <h3>C. 在即時轉譯啟用本地翻譯</h3>
        <ol>
          <li>回到「即時轉譯」，切換為「轉錄＋翻譯」並選好輸入與目標語言。</li>
          <li>簡單模式將「翻譯方式」選為「本機翻譯」；進階模式在「翻譯模型／後端」選擇「Llama（本機／相容服務）」。</li>
          <li>可打開首頁「本機翻譯模型」卡片的開關預先啟動伺服器（或直接按「啟動即時轉譯」，程式會按需啟動模型伺服器）。</li>
          <li>看到「服務已就緒」後即可即時離線翻譯。</li>
        </ol>
        <div class="guide-warning">若想改用 OpenAI GPT 或 Google Gemini，切換為對應雲端服務即可，並可順手關閉本地模型伺服器以釋放記憶體與顯存。</div>
      </div>
      <div class="guide-actions">
        <button type="button" class="guide-action" @click="router.push('/local-translation')">前往本地翻譯模型</button>
        <button type="button" class="guide-action secondary" @click="router.push('/runtimes')">前往執行環境管理</button>
      </div>
    </section>

    <section id="subtitle-style" class="fw-panel guide-section">
      <div class="guide-section-heading"><span class="guide-number">05</span><div><h2>浮動字幕與外觀設定</h2><p>即時調整桌面浮動視窗，並支援手機與電腦網頁同步觀看</p></div></div>
      <div class="grid gap-4 md:grid-cols-2">
        <div class="guide-card">
          <h3>桌面浮動字幕與置頂外觀視窗</h3>
          <ul>
            <li>將滑鼠移到桌面浮動字幕視窗上並點擊工具列的齒輪圖示（或直接雙擊字幕視窗），會開啟獨立的<strong>置頂外觀設定視窗</strong>，不需切回主控台即可微調。</li>
            <li>視窗上方提供<strong>即時雙語預覽</strong>：「字型與顯示」分頁可調字體大小、字體粗細與最大顯示句數；「色彩與背景」分頁可調背景透明度與原文／翻譯／背景顏色。</li>
            <li>「字型與顯示」下方另提供 6 張快速開關卡片（顯示原文、顯示翻譯、顯示時間戳、顯示處理延遲、自動捲動、滑鼠穿透），修改立即生效。若開啟「滑鼠穿透」後點不到字幕視窗，可從左側「字幕外觀」關閉穿透。</li>
          </ul>
        </div>
        <div class="guide-card">
          <h3>主控台「字幕外觀」與手機同步</h3>
          <ul>
            <li>也可以從左側「辨識與翻譯設定 → 字幕外觀」調整桌面浮動字幕樣式。</li>
            <li>預設開啟區域網路字幕分享（連接埠 <code>8765</code>）；同一個 Wi-Fi 下的手機或電腦瀏覽器，複製「行動端／行動版字幕 <code>/mobile</code>」或「電腦端／桌面版字幕 <code>/desktop</code>」網址即可即時同步觀看（網頁端可各自獨立調整顯示字級）。</li>
            <li>分享網址可在進階模式首頁的分享卡片取得，或前往左側「系統與說明 → 一般設定 → 即時字幕分享」查看。</li>
          </ul>
        </div>
      </div>
      <div class="guide-actions">
        <button type="button" class="guide-action" @click="router.push('/subtitle-style')">前往字幕外觀</button>
      </div>
    </section>

    <section id="faq" class="fw-panel guide-section">
      <div class="guide-section-heading"><span class="guide-number">06</span><div><h2>常見問題</h2><p>遇到問題時先看這裡</p></div></div>
      <div class="grid gap-3 md:grid-cols-2">
        <details class="guide-faq"><summary>按啟動後為什麼要下載模型？</summary><p>模型尚未預先下載時，程式會先建立下載任務。看到進度完成後會自動接續啟動，不需要手動重開。</p></details>
        <details class="guide-faq"><summary>找不到「語音辨識模型」或「執行環境管理」？</summary><p>這些分頁屬於進階功能，在「簡單模式」下會自動隱藏。在左側底部的「介面模式」下拉選單切換為「進階模式」即可顯示完整選單。</p></details>
        <details class="guide-faq"><summary>有辨識出原文，為什麼沒有翻譯？</summary><p>請確認首頁沒有選在「僅轉錄」（進階模式的「翻譯模型／後端」也不是「不翻譯」），且目標語言與輸入語言不同。使用本地翻譯時，也請確認「本地翻譯模型」已選妥 GGUF 模型且伺服器正常啟動。</p></details>
        <details class="guide-faq"><summary>聲音太小、整段字幕沒出現怎麼辦？</summary><p>程式已預設開啟「自動放大小聲音訊（AGC）」來改善小聲來源。若仍常漏句，可切換為進階模式後到左側「辨識與翻譯設定 → 音訊切片 / VAD」調低「OmniStreamVAD 語音閾值」，或檢查音量來源。</p></details>
        <details class="guide-faq"><summary>Gemini 測試連線失敗怎麼辦？</summary><p>回到左側「辨識與翻譯設定 → 翻譯選項」，確認「翻譯服務」是 Google Gemini、API Key 沒有多餘空白、模型名稱為帳戶目前可用的模型，再按一次「測試連線」。</p></details>
        <details class="guide-faq"><summary>本地翻譯伺服器啟動失敗怎麼辦？</summary><p>先切換為進階模式後到左側「引擎與模型 → 執行環境管理」確認 llama.cpp 已安裝且版本正常，再檢查 GGUF 模型路徑是否正確；NVIDIA 顯卡建議優先使用 CUDA Runtime。</p></details>
      </div>
    </section>
  </div>
</template>

<style scoped>
.guide-summary-card { display:grid; gap:4px; border:1px solid var(--fw-border); border-radius:14px; padding:18px; background:var(--fw-surface); transition:background .15s; }
.guide-summary-card:hover { background:var(--fw-surface-secondary); }
.guide-summary-card span { color:var(--fw-muted); font-size:.75rem; font-weight:600; }
.guide-summary-card strong { color:var(--fw-text); font-size:1rem; font-weight:600; }
.guide-summary-card small { color:var(--fw-muted); font-size:.8125rem; }
.guide-section { margin-top:24px; padding:24px; scroll-margin-top:24px; }
.guide-section-heading { display:flex; align-items:center; gap:12px; margin-bottom:20px; }
.guide-section-heading h2 { color:var(--fw-text); font-size:1.125rem; font-weight:600; letter-spacing:-.015em; }
.guide-section-heading p { color:var(--fw-muted); font-size:.8125rem; margin-top:4px; }
.guide-number { display:inline-flex; width:36px; height:36px; align-items:center; justify-content:center; border-radius:10px; background:var(--fw-surface-secondary); color:var(--fw-muted); font-size:.75rem; font-weight:600; }
.guide-step, .guide-card { border:1px solid var(--fw-border); border-radius:12px; background:var(--fw-surface-secondary); padding:18px; min-width:0; }
.guide-step b, .guide-card h3 { color:var(--fw-text); font-size:.9375rem; font-weight:600; }
.guide-step p, .guide-card p, .guide-card li { color:var(--fw-muted); font-size:.875rem; line-height:1.7; overflow-wrap:anywhere; }
.guide-card h3 { margin-bottom:10px; }
.guide-card ol, .guide-card ul { padding-left:20px; list-style:decimal; }
.guide-card ul { list-style:disc; }
.guide-card li::marker { color:var(--fw-muted); }
.guide-muted { margin-top:12px; }
.guide-note, .guide-warning { margin-top:18px; border-radius:12px; background:var(--fw-surface-secondary); padding:14px 16px; color:var(--fw-muted); font-size:.875rem; line-height:1.7; }
.guide-warning { background:rgba(251,191,36,.08); color:#e7c87b; }
.guide-actions { display:flex; flex-wrap:wrap; gap:8px; margin-top:18px; }
.guide-action { min-height:44px; border-radius:10px; background:var(--fw-accent); padding:10px 16px; color:white; font-size:.875rem; font-weight:600; transition:background .15s; }
.guide-action:hover { background:#4287e7; }
.fw-page-header .guide-action { margin-top:0; }
.guide-action.secondary { background:var(--fw-surface-secondary); color:var(--fw-text); border:1px solid var(--fw-border); }
.guide-action.secondary:hover { background:rgba(255,255,255,.1); }
.guide-link { color:#82b5fa; text-decoration:underline; text-underline-offset:3px; }
.guide-faq { border:1px solid var(--fw-border); border-radius:12px; background:var(--fw-surface-secondary); padding:0 18px; }
.guide-faq summary { cursor:pointer; color:var(--fw-text); font-size:.9375rem; font-weight:600; padding:14px 0; min-height:48px; }
.guide-faq p { padding-bottom:16px; color:var(--fw-muted); font-size:.875rem; line-height:1.7; }
.commercial-guide :is(button,a,summary):focus-visible { outline:2px solid var(--fw-accent); outline-offset:3px; }
.guide-action:active, .guide-summary-card:active { opacity:.8; }
@media (max-width:640px) { .guide-section { padding:18px; } }
@media (prefers-reduced-motion:reduce) { .guide-summary-card, .guide-action { transition:none; } }
</style>
