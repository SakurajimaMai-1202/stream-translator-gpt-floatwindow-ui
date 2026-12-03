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
        <p class="mt-2 max-w-2xl text-sm leading-relaxed text-white/55">第一次使用請先準備語音辨識模型。需要翻譯時，再選擇翻譯服務。主畫面會檢查設定並提示缺少的項目。</p>
      </div>
      <button type="button" class="rounded-xl guide-action mt-0 px-4 py-2.5" @click="goToHome">回到即時轉譯</button>
    </div>

    <div class="mb-7 grid gap-3 md:grid-cols-4">
      <a href="#quick-start" class="guide-summary-card"><span>01</span><strong>快速開始</strong><small>選擇純轉錄或翻譯</small></a>
      <a href="#asr" class="guide-summary-card"><span>02</span><strong>ASR 模型</strong><small>選擇、下載與用途</small></a>
      <a href="#gemini" class="guide-summary-card"><span>03</span><strong>Gemini API</strong><small>API Key 與雲端翻譯</small></a>
      <a href="#llama" class="guide-summary-card"><span>04</span><strong>本地 LLM</strong><small>llama.cpp 與 GGUF 設定</small></a>
    </div>

    <section id="quick-start" class="fw-panel guide-section">
      <div class="guide-section-heading"><span class="guide-number">01</span><div><h2>快速開始</h2><p>最簡單的使用流程</p></div></div>
      <div class="grid gap-4 md:grid-cols-3">
        <div class="guide-step"><b>1. 選擇音訊來源</b><p>首頁提供「指定應用程式」、「系統音訊」與「直播網址」三種即時來源。選擇直播網址後，可貼上 YouTube Live、Twitch、X、TikTok 等支援平台的網址。</p></div>
        <div class="guide-step"><b>2. 選擇語言與翻譯後端</b><p>選擇輸入語言。需要翻譯時，再選目標語言與翻譯後端。只需原文時，將「翻譯後端」設為「不翻譯」。</p></div>
        <div class="guide-step"><b>3. 按下啟動</b><p>第一次使用若缺 ASR 模型，程式會先提醒、顯示進度並協助下載，完成後自動開始。</p></div>
      </div>
      <div class="guide-note">
        在左側 <RouterLink to="/file-srt" class="font-semibold text-blue-300 underline">影音轉 SRT</RouterLink> 選取本機影片或音檔，檢查檔案並選擇雙語或僅原文字幕，然後按「開始轉成 SRT」。轉檔完成後會自動停止。
      </div>
      <div class="guide-note"><strong>純轉錄模式</strong>會直接顯示即時原文，適合練習聽力或單純記錄字幕。使用 Haas-ja 或日文 Parakeet 時，也可補上日文標點與過濾幻覺。</div>
    </section>

    <section id="asr" class="fw-panel guide-section">
      <div class="guide-section-heading"><span class="guide-number">02</span><div><h2>ASR 模型怎麼選</h2><p>ASR = Automatic Speech Recognition，負責把聲音轉成文字</p></div></div>
      <div class="overflow-x-auto rounded-xl border border-white/10">
        <table class="w-full min-w-[680px] text-left text-xs">
          <thead><tr class="border-b border-white/10 bg-white/5 text-white/55"><th class="px-4 py-3">引擎</th><th class="px-4 py-3">適合情境</th><th class="px-4 py-3">優點</th><th class="px-4 py-3">建議</th></tr></thead>
          <tbody class="divide-y divide-white/5 text-white/70">
            <tr><td class="px-4 py-3 font-bold text-cyan-200">{{ asrEngineLabel('faster-whisper') }}</td><td class="px-4 py-3">一般多語言、影片與直播</td><td class="px-4 py-3">穩定、模型選擇多</td><td class="px-4 py-3">新手先用 base；GPU 足夠可用 small／large-v3</td></tr>
            <tr><td class="px-4 py-3 font-bold text-cyan-200">{{ asrEngineLabel('parakeet-ctc-ja') }}</td><td class="px-4 py-3">日文或特定語言的即時轉錄</td><td class="px-4 py-3">速度快、適合 sherpa-onnx</td><td class="px-4 py-3">日文 CPU 首選 Haas，或選 Parakeet 日文／25 語版本</td></tr>
            <tr><td class="px-4 py-3 font-bold text-cyan-200">{{ asrEngineLabel('sensevoice') }}</td><td class="px-4 py-3">中、英、日等多語言</td><td class="px-4 py-3">體積較小、啟動快</td><td class="px-4 py-3">CPU 電腦或想降低資源使用時適合</td></tr>
            <tr><td class="px-4 py-3 font-bold text-cyan-200">{{ asrEngineLabel('qwen3-asr') }}</td><td class="px-4 py-3">需要較新的多語言辨識</td><td class="px-4 py-3">辨識能力較強</td><td class="px-4 py-3">GPU 足夠時選 1.7B；追求速度選 0.6B</td></tr>
            <tr><td class="px-4 py-3 font-bold text-cyan-200">{{ asrEngineLabel('fun-asr-nano') }}</td><td class="px-4 py-3">中文、日文與混合語音</td><td class="px-4 py-3">適合特定語音場景</td><td class="px-4 py-3">依畫面顯示的可用模型選擇</td></tr>
          </tbody>
        </table>
      </div>
      <div class="mt-4 grid gap-4 md:grid-cols-2">
        <div class="guide-card"><h3>如何下載 ASR 模型</h3><ol><li>到左側「語音辨識模型」。</li><li>依目前 Runtime Profile 選擇模型。</li><li>按「下載」，等待進度到 100%。</li><li>回到即時轉譯，選擇同一個引擎與模型。</li></ol><p class="guide-muted">也可以直接在即時轉譯按「啟動」；若模型不存在，程式會提醒並自動下載。</p></div>
        <div class="guide-card"><h3>下載時注意</h3><ul><li>模型檔通常較大，第一次下載需要等待。</li><li>不要在下載中關閉程式或刪除模型資料夾。</li><li>CPU / sherpa-onnx 與 GPU / Python 模型是不同套件，請依畫面建議下載。</li><li>下載完成後會顯示「已下載」，之後不需要重複下載。</li></ul></div>
      </div>
      <div class="guide-card mt-4">
        <h3>日文無標點模型補強（Haas-ja／Parakeet-ja）</h3>
        <ul>
          <li>下載 Haas-ja 或日文 Parakeet 時，程式會一併下載約 42 MB 的輕量標點補強模型。</li>
          <li>先前已安裝辨識模型時，點選首頁提醒橫幅即可下載標點模型。</li>
          <li>在「設定 → 翻譯選項」的「日文無標點模型補強」卡片可隨時下載或移除模型，並分別開關條件式外掛標點及日文笑聲與孤立數字幻覺過濾。純轉錄模式也適用。</li>
        </ul>
      </div>
      <button type="button" class="guide-action" @click="goToSettings('model_management')">前往語音辨識模型</button>
      <button type="button" class="guide-action secondary" @click="goToSettings('translation')">前往翻譯選項</button>
    </section>

    <section id="gemini" class="fw-panel guide-section">
      <div class="guide-section-heading"><span class="guide-number">03</span><div><h2>使用 Gemini API 翻譯</h2><p>用 Google AI Studio 的 API Key 進行雲端翻譯</p></div></div>
      <div class="grid gap-4 md:grid-cols-2">
        <div class="guide-card">
          <h3>A. 取得 Gemini API Key</h3>
          <ol>
            <li>登入 <a class="guide-link" href="https://aistudio.google.com/app/apikey" target="_blank" rel="noreferrer">Google AI Studio API Keys</a>。</li>
            <li>按「Create API key」；如果畫面要求選專案，選擇或匯入要使用的 Google Cloud 專案。</li>
            <li>複製新建立的 API Key。API Key 像密碼一樣保管，不要貼到公開文章、截圖或 Git。</li>
          </ol>
          <p class="guide-muted">免費額度、模型可用性與計費規則由 Google 帳戶及專案決定；長時間直播前請先確認配額與帳單設定。</p>
        </div>
        <div class="guide-card">
          <h3>B. 填入程式設定</h3>
          <ol>
            <li>開啟左側「設定」→「翻譯選項」。</li>
            <li>將「翻譯後端」選為「Google Gemini」。</li>
            <li>在「API Key」貼上剛才複製的金鑰；模型名稱保留畫面預設值，或改成帳戶目前可用的 Gemini 模型。API Base URL 保留 <code>https://generativelanguage.googleapis.com/v1beta</code>。</li>
            <li>按右側「測試連線」，看到成功訊息後儲存設定。</li>
          </ol>
        </div>
      </div>
      <div class="guide-card mt-4">
        <h3>C. 開始翻譯</h3>
        <ol>
          <li>回到「即時轉譯」，確認「翻譯」已開啟，並選好輸入語言與目標語言。</li>
          <li>在「翻譯模型／後端」選擇「Google Gemini」，不要同時開啟「使用本地 LLM」。</li>
          <li>按「啟動即時轉譯」；ASR 會先把語音轉成文字，再交給 Gemini 翻譯。</li>
        </ol>
      </div>
      <div class="guide-warning">如果測試失敗，先檢查 API Key 是否完整、模型名稱是否仍可用、網路與 Google 配額是否正常。OpenAI ASR Key、OpenAI GPT 翻譯 Key 與 Gemini Key 是三組不同的金鑰，不能互相代用。</div>
      <button type="button" class="guide-action" @click="goToSettings('translation')">前往 Gemini 翻譯設定</button>
    </section>

    <section id="llama" class="fw-panel guide-section">
      <div class="guide-section-heading"><span class="guide-number">04</span><div><h2>本地 LLM／llama.cpp 怎麼設定</h2><p>本地 LLM 負責翻譯，不負責語音辨識</p></div></div>
      <div class="grid gap-4 md:grid-cols-2">
        <div class="guide-card"><h3>A. 先準備 llama.cpp Runtime</h3><ol><li>到左側「執行環境管理」。CPU 語音辨識與 llama.cpp 執行環境都集中在這裡。</li><li>程式會自動核對目前版本與官方最新版。</li><li>如果已是最新版本，畫面會顯示「已是最新版本」，不需要再下載。</li><li>如果有新版，選擇依硬體推薦的 CUDA、ROCm、Vulkan 或 CPU Runtime。</li><li>等待下載、驗證、安裝完成通知。</li></ol><p class="guide-muted">NVIDIA 通常選 CUDA；AMD 可選 ROCm；不確定時使用畫面上的硬體推薦。</p></div>
        <div class="guide-card"><h3>B. 選擇模型並試譯</h3><ol><li>在「本地翻譯」的「推薦下載」選擇適合這台電腦的模型，按「下載並使用」。</li><li>已有模型時，切換「本機已有」掃描資料夾並選擇模型。</li><li>在「啟動」將翻譯服務切換為本機模型，按「啟動伺服器」。</li><li>在「試譯」輸入文字，確認翻譯結果。</li></ol><p class="guide-muted">需要調整顯卡、執行環境或模型參數時，展開頁面下方的「進階設定」。</p></div>
      </div>
      <div class="guide-card mt-4"><h3>C. 在即時轉譯啟用本地翻譯</h3><ol><li>在即時轉譯頁確認「翻譯」已勾選。</li><li>在「翻譯模型／後端」選擇「Llama（本地）」。</li><li>打開底部「使用本地 LLM」開關。</li><li>看到「服務已就緒」後，再按「啟動即時轉譯」。</li></ol><div class="guide-warning">如果只想使用 OpenAI 或 Gemini，不要開啟本地 LLM；直接在翻譯模型／後端選擇對應服務並設定 API Key。</div></div>
      <button type="button" class="guide-action" @click="router.push('/local-translation')">前往本地翻譯</button>
    </section>

    <section class="fw-panel guide-section"><div class="guide-section-heading"><span class="guide-number">05</span><div><h2>常見問題</h2><p>遇到問題時先看這裡</p></div></div><div class="grid gap-3 md:grid-cols-2"><details class="guide-faq"><summary>按開始後為什麼要下載模型？</summary><p>模型沒有預先下載時，程式會先建立下載任務。看到進度完成後會自動接續啟動，不需要手動重開。</p></details><details class="guide-faq"><summary>ASR 有了，為什麼沒有翻譯？</summary><p>請確認「翻譯」勾選、目標語言已選擇，並且翻譯後端已設定。使用本地 LLM 時還要確認 llama.cpp 顯示服務已就緒。</p></details><details class="guide-faq"><summary>Gemini 測試連線失敗怎麼辦？</summary><p>回到「設定 → 翻譯選項」，確認後端是 Google Gemini、API Key 沒有多餘空白，模型名稱是帳戶目前可用的模型，再按一次「測試連線」。</p></details><details class="guide-faq"><summary>本地 LLM 啟動失敗怎麼辦？</summary><p>先確認 Runtime 已安裝、GGUF 模型路徑正確，再到「本地翻譯」頁按測試。NVIDIA 優先選 CUDA Runtime。</p></details><details class="guide-faq"><summary>模型該選大還是小？</summary><p>先用較小模型確認流程正常，再依 VRAM／RAM 增加模型大小。即時翻譯通常要在品質與延遲之間取平衡。</p></details></div></section>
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
.guide-action { min-height:44px; margin-top:18px; border-radius:10px; background:var(--fw-accent); padding:10px 16px; color:white; font-size:.875rem; font-weight:600; transition:background .15s; }
.guide-action:hover { background:#4287e7; }
.fw-page-header .guide-action { margin-top:0; }
.guide-action.secondary { margin-left:8px; background:var(--fw-surface-secondary); color:var(--fw-text); border:1px solid var(--fw-border); }
.guide-link { color:#82b5fa; text-decoration:underline; text-underline-offset:3px; }
.guide-faq { border:1px solid var(--fw-border); border-radius:12px; background:var(--fw-surface-secondary); padding:0 18px; }
.guide-faq summary { cursor:pointer; color:var(--fw-text); font-size:.9375rem; font-weight:600; padding:14px 0; min-height:48px; }
.guide-faq p { padding-bottom:16px; color:var(--fw-muted); font-size:.875rem; line-height:1.7; }
.commercial-guide :is(button,a,summary):focus-visible { outline:2px solid var(--fw-accent); outline-offset:3px; }
.guide-action:active, .guide-summary-card:active { opacity:.8; }
@media (max-width:640px) { .guide-section { padding:18px; } .guide-action.secondary { margin-left:0; margin-right:8px; } }
@media (prefers-reduced-motion:reduce) { .guide-summary-card, .guide-action { transition:none; } }
</style>
