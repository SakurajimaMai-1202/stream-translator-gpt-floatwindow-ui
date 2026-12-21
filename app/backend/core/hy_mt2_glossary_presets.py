"""Small, opt-in translation glossaries for common Japanese livestream topics."""

# Words local models keep in katakana. The マシュマロ variants are how ASR
# usually mishears it; Japanese viewers call レンタルスペース レンスペ.
_LIVESTREAM_TERMS = {
    "マシュマロ": "棉花糖",
    "コスプレ": "Cosplay",
    "チェキ": "拍立得",
    "レンタルスペース": "租借場地",
    "レンスペ": "租借場地",
    # Everyday chat words collected from real streams. Ambiguous ones such as
    # ポスト (post box), トマホーク (missile) or チャッピー (a common pet name)
    # are left to the model.
    "ノンデリ": "沒神經",
    "ハッシュタグ": "hashtag",
    "ツイート": "推文",
    "リツイート": "轉推",
    "お便り": "來信",
    "ふつおた": "普通來信",
    "メン限": "會員限定",
    "バーチャルアイドル": "虛擬偶像",
    "ポンポンペイン": "肚子痛",
    "アクアパッツァ": "義式水煮魚",
    "鯛の塩釜焼き": "鹽釜烤鯛魚",
    "塩釜焼き": "鹽釜燒",
}

PRESETS: dict[str, dict[str, str]] = {
    "general_chat": {
        **_LIVESTREAM_TERMS,
        "雑談配信": "雜談直播",
        "コラボ配信": "連動直播",
        "切り抜き": "精華片段",
        "同時視聴": "同步觀看",
        "推し活": "推活",
        "初見さん": "第一次來看的觀眾",
        "スパチャ": "SC 贊助",
        "炎上": "炎上",
    },
    "hololive_vtuber": {
        "ホロライブ": "Hololive",
        "ホロメン": "Hololive 成員",
        "ホロスターズ": "HOLOSTARS",
        "星街すいせい": "星街彗星",
        "白上フブキ": "白上吹雪",
        "さくらみこ": "櫻巫女",
        "兎田ぺこら": "兔田佩克拉",
        "猫又おかゆ": "貓又小粥",
        "宝鐘マリン": "寶鐘瑪琳",
        # Members and groups
        "ロボ子さん": "蘿蔔子",
        "アキ・ローゼンタール": "亞綺·羅森塔爾",
        "潤羽るしあ": "潤羽露西婭",
        "桐生ココ": "桐生可可",
        "ラプラス・ダークネス": "拉普拉斯·達克妮絲",
        "儒烏風亭らでん": "儒烏風亭螺鈿",
        "轟はじめ": "轟一",
        "虎金妃笑虎": "虎金妃笑虎",
        "水宮枢": "水宮樞",
        "綺々羅々ヴィヴィ": "綺綺羅羅薇薇",
        "森カリオペ": "森美聲",
        "小鳥遊キアラ": "小鳥遊琪亞拉",
        "一伊那尓栖": "一伊那爾棲",
        "がうる・ぐら": "噶嗚·古拉",
        "ワトソン・アメリア": "華生·艾米莉亞",
        "オーロ・クロニー": "奧羅·克羅尼",
        "ハコス・ベールズ": "哈克斯·貝爾茲",
        "セレス・ファウナ": "塞莉絲·法娜",
        "七詩ムメイ": "七詩無名",
        "シオリ・ノヴェラ": "希歐莉·諾維拉",
        "古石ビジュー": "古石碧珠",
        "ネリッサ・レイヴンクロフト": "奈莉莎·雷溫克洛夫特",
        "フワワ・アビスガード": "芙瓦瓦·阿比斯加德",
        "モココ・アビスガード": "莫科科·阿比斯加德",
        "エリザベス・ローズ・ブラッドフレイム": "伊莉莎白·羅斯·布拉德弗雷姆",
        "ジジ・ムリン": "吉吉·姆林",
        "セシリア・イマーグリーン": "塞西莉亞·伊默格林",
        "ラオーラ・パンテーラ": "拉奧拉·潘特拉",
        "アユンダ・リス": "阿勇達·麗絲",
        "ムーナ・ホシノヴァ": "慕娜·霍希諾瓦",
        "アイラニ・イオフィフティーン": "艾拉妮·伊歐菲芙婷",
        "クレイジー・オリー": "克蕾西·奧莉",
        "アーニャ・メルフィッサ": "阿妮婭·梅爾菲莎",
        "パヴォリア・レイネ": "帕沃莉亞·蕾內",
        "ベスティア・ゼータ": "維斯提亞·澤塔",
        "カエラ・コヴァルスキア": "卡埃拉·科瓦爾斯基亞",
        "こぼ・かなえる": "科博·卡娜埃露",
        "YAGOO": "YAGOO",
        "ねぽらぼ": "NePoLaBo",
        "秘密結社holoX": "秘密結社 holoX",
        "ReGLOSS": "ReGLOSS",
        "FLOW GLOW": "FLOW GLOW",
        # Members with established spellings
        "ときのそら": "時乃空",
        "AZKi": "AZKi",
        "夏色まつり": "夏色祭",
        "赤井はあと": "赤井心",
        "夜空メル": "夜空梅露",
        "百鬼あやめ": "百鬼綾目",
        "癒月ちょこ": "癒月巧可",
        "大空スバル": "大空昴",
        "湊あくあ": "湊阿庫婭",
        "紫咲シオン": "紫咲詩音",
        "大神ミオ": "大神澪",
        "戌神ころね": "戌神沁音",
        "不知火フレア": "不知火芙蕾雅",
        "白銀ノエル": "白銀諾艾爾",
        "天音かなた": "天音彼方",
        "角巻わため": "角卷綿芽",
        "常闇トワ": "常闇永遠",
        "姫森ルーナ": "姬森璐娜",
        "雪花ラミィ": "雪花菈米",
        "獅白ぼたん": "獅白牡丹",
        "尾丸ポルカ": "尾丸波爾卡",
        "鷹嶺ルイ": "鷹嶺露依",
        "博衣こより": "博衣小夜璃",
        "風真いろは": "風真伊呂波",
        "沙花叉クロヱ": "沙花叉克蘿耶",
        "火威青": "火威青",
        "音乃瀬奏": "音乃瀨奏",
        "一条莉々華": "一条莉莉華",
        "輪堂千速": "輪堂千速",
        "IRyS": "IRyS",
        # Nicknames and units
        "ロボ子": "蘿蔔子",
        "アキロゼ": "亞綺",
        "ちょこ先": "巧可老師",
        "あやめちゃん": "綾目",
        "シオンちゃん": "詩音",
        "ふーたん": "芙蕾雅",
        "ノエル団長": "諾艾爾團長",
        "マリン船長": "瑪琳船長",
        "ぺこーら": "佩克拉",
        "かなたそ": "彼方",
        "ルーナたん": "璐娜",
        "ココ会長": "可可會長",
        "ラミィちゃん": "菈米",
        "ポルちゃん": "波爾卡",
        "ラプラス": "拉普",
        "ラプ様": "拉普大人",
        "沙花叉": "沙花叉",
        "クロヱ": "克蘿耶",
        "らでん": "螺鈿",
        "らでんちゃん": "螺鈿",
        "はじめちゃん": "轟一",
        "ニコたん": "笑虎",
        "すうちゃん": "小樞",
        "ヴィヴィ": "Vivi",
        "不知火建設": "不知火建設",
        "フワモコ": "FUWAMOCO",
        "miComet": "miComet",
        "Startend": "Startend",
        "Midnight Grand Orchestra": "Midnight Grand Orchestra",
        "TAKU INOUE": "TAKU INOUE",
        "戌亥とこ": "戌亥床",
        "ビジネスてぇてぇ": "商業貼貼",
        "ママ街": "母街",
        "こんすい": "こんすい",
        "0期生": "0期生",
        "holoX": "holoX",
        # Livestream vocabulary
        "歌枠": "歌回",
        "雑談枠": "雜談回",
        "アーカイブ": "存檔",
        "コラボ": "連動",
        "凸待ち": "突擊待機",
        "逆凸": "逆突擊",
        "マイクラ": "麥塊",
        "ペンライト": "螢光棒",
        "フラスタ": "花籃",
        "エラー落ち": "閃退",
        "てぇてぇ": "貼貼",
        "ナキリウム": "百鬼能量",
        "リスナー": "觀眾",
        "控え室": "休息室",
        "待機所": "待機室",
        "赤スパ": "紅SC",
        "青スパ": "藍SC",
        "テトリス": "俄羅斯方塊",
        "すいこパス": "星式變態",
        "金の斧": "金斧頭",
    },
    "cosplay": {
        "コスプレイヤー": "Coser",
        "ウィッグ": "假髮",
        "カラコン": "變色隱形眼鏡",
        "衣装製作": "服裝製作",
        "撮影会": "攝影會",
        "宅コス": "居家 Cosplay",
        "コスイベ": "Cosplay 活動",
    },
    "tech_keynote": {
        # AI / Models / Compute
        "LLM": "大型語言模型",
        "inference": "推論",
        "fine-tuning": "微調",
        "pre-training": "預訓練",
        "quantization": "量化",
        "context window": "上下文視窗",
        "multimodal": "多模態",
        "agentic": "代理式",
        "on-device": "裝置端",
        "edge AI": "邊緣 AI",
        "Neural Engine": "神經網路引擎",
        "Tensor Core": "Tensor 核心",
        "benchmark": "基準測試",
        "throughput": "吞吐量",
        "latency": "延遲",
        "tokens per second": "每秒 Token 數",
        # Silicon / GPU / Hardware
        "silicon": "晶片",
        "chipset": "晶片組",
        "SoC": "系統單晶片",
        "unified memory": "統一記憶體",
        "memory bandwidth": "記憶體頻寬",
        "VRAM": "視訊記憶體",
        "ray tracing": "光線追蹤",
        "path tracing": "路徑追蹤",
        "frame generation": "畫格生成",
        "upscaling": "超解析度",
        "shader": "著色器",
        "transistor": "電晶體",
        "nanometer": "奈米",
        "wafer": "晶圓",
        "chiplets": "小晶片",
        "vapor chamber": "均熱板",
        "thermal design power": "熱設計功耗",
        # Display / Product / Keynote
        "refresh rate": "更新率",
        "nits": "尼特",
        "keynote": "主題演講",
        "roadmap": "產品路線圖",
        "open-source": "開源",
        "developer preview": "開發者預覽版",
        "public beta": "公開測試版",
        "general availability": "正式推出",
        "pre-order": "預購",
        "battery life": "電池續航力",
        "form factor": "外觀尺寸",
        "ecosystem": "生態系",
    },
}


def get_preset_terms(preset: str) -> dict[str, str]:
    return dict(PRESETS.get(preset, {}))


CATEGORY_LABELS = {
    "general_chat": "一般直播",
    "hololive_vtuber": "Hololive／VTuber",
    "cosplay": "Cosplay",
    "tech_keynote": "科技發表會",
}


def active_user_terms(terminology: dict, categories) -> list[dict]:
    """Global rows precede rows in any selected category."""
    active = {categories} if isinstance(categories, str) else set(categories)
    rows = terminology.get("glossary_list", [])
    rows = [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []
    return ([row for row in rows if (row.get("scope") or "all") == "all"]
            + [row for row in rows if (row.get("scope") or "all") != "all" and row.get("scope") in active])


def effective_user_glossary(terminology: dict, categories) -> dict[str, str]:
    glossary = {}
    for row in active_user_terms(terminology, categories):
        source, target = row.get("original"), row.get("translated")
        if isinstance(source, str) and source.strip() and isinstance(target, str) and target.strip():
            for name in [source.strip(), *_term_aliases(row)]:
                glossary[name] = target.strip()
    return glossary


# How ASR usually mishears the built-in terms; corrected before translation.
PRESET_ASR_VARIANTS: dict[str, dict[str, list[str]]] = {
    "general_chat": {
        "マシュマロ": ["マシュモロ", "マシモロ"],
        # No 面言 for メン限: substring correction corrupts 当面言わない.
        "ノンデリ": ["のんでり"],
        "バーチャルアイドル": ["バーチャルアイトル"],
    },
    "hololive_vtuber": {
        "ホロライブ": ["ほろらいぶ"],
        "不知火建設": ["しらけん", "シラケン"],
        "YAGOO": ["ヤゴー", "やごー"],
        "秘密結社holoX": ["ホロックス"],
        "ReGLOSS": ["リグロス"],
        "FLOW GLOW": ["フロウグロウ", "フローグロー"],
        "Midnight Grand Orchestra": ["ミッドナイトグランドオーケストラ", "ミドグラ"],
        "TAKU INOUE": ["イノタク", "タクイノウエ"],
        "ロボ子さん": ["ろぼこさん"],
        # No "みこさん": it would rewrite names such as ふみこさん.
        "アキロゼ": ["あきろぜ"],
        "歌枠": ["うたわく", "歌わく"],
        "凸待ち": ["とつまち"],
        "逆凸": ["ぎゃくとつ", "逆とつ"],
        "マイクラ": ["マインクラフト"],  # not "まいくら": うまいくらい
        "ペンライト": ["ペンラ"],
        "フラスタ": ["フラスター", "フラワースタンド"],
        "エラー落ち": ["えらーおち"],
        "てぇてぇ": ["てえてえ"],
        "ビジネスてぇてぇ": ["ビジネスてえてえ"],
        "ママ街": ["まままち", "ママ町"],
        "すいこパス": ["スイコパス", "水子パス"],
        "赤スパ": ["あかすぱ"],
        "青スパ": ["あおすぱ"],
        "0期生": ["ゼロ期生", "れいきせい"],
    },
    "cosplay": {},
    "tech_keynote": {},
}
PRESET_ASR_VARIANTS_FLAT = frozenset(
    alias for variants in PRESET_ASR_VARIANTS.values()
    for aliases in variants.values() for alias in aliases
)

# Backends that get glossary words as a prompt. SenseVoice and Parakeet have
# no prompt input. Qwen3-ASR does, but on singing, noise or silence it copies
# its context out as the transcript (see qwen3_context in config_manager), so
# like the others it relies on corrections instead.
ASR_PROMPT_BACKENDS = frozenset({
    "whisper", "openai-api", "gemini-api",
})


def _term_aliases(item: dict) -> list[str]:
    names = item.get("aliases") or []
    if isinstance(names, str):
        names = names.split(",")
    if not isinstance(names, list):
        return []
    return list(dict.fromkeys(name.strip() for name in names if isinstance(name, str) and name.strip()))


def session_vocabulary(config: dict, *, structured_asr: bool = False) -> dict:
    """Resolve all session feeds from the same categories and enabled rows."""
    terminology = config.get("terminology", {})
    categories = {"all", *terminology.get("active_categories", [])}
    user = terminology if terminology.get("use_terminology_glossary", True) else {}
    rows = active_user_terms(terminology, categories)
    disabled = {(item.get("category"), item.get("source"))
                for item in terminology.get("builtin_disabled", []) if isinstance(item, dict)}
    user_terms = effective_user_glossary(user, categories)
    terms, variants = {}, {}
    for category, preset in PRESETS.items():
        if category not in categories:
            continue
        for source, target in preset.items():
            if (category, source) in disabled:
                continue
            terms[source] = target
            aliases = PRESET_ASR_VARIANTS.get(category, {}).get(source, [])
            if aliases:
                variants[source] = aliases
                # Built-in variants inherit a custom spelling unless explicitly overridden below.
                terms.update({alias: user_terms.get(source, target) for alias in aliases})
    # A user row filed under a built-in category overrides that built-in term;
    # with an empty 譯法 it means "correct recognition only", so the built-in
    # translation must go too. Rows in other categories (e.g. migrated 一般
    # ASR-only rows) are not overrides.
    for row in active_user_terms(user, categories):
        source = str(row.get("original") or "").strip()
        category = row.get("scope") or "all"
        if (not str(row.get("translated") or "").strip() and source in PRESETS.get(category, {})
                and (category, source) not in disabled):
            for key in (source, *PRESET_ASR_VARIANTS.get(category, {}).get(source, [])):
                terms.pop(key, None)
    terms.update(user_terms)
    originals = {str(row.get("original") or "").strip() for row in rows}
    originals.update(source for category in categories for source in PRESETS.get(category, {})
                     if (category, source) not in disabled)
    candidates = [(str(row.get("original") or "").strip(), _term_aliases(row)) for row in rows]
    candidates.extend(variants.items())

    def rewrites_a_correct_word(alias, canonical):
        # An alias inside its own original would double it (麻衣 → 桜島桜島麻衣).
        if alias in canonical:
            return True
        # Proper substrings can corrupt even ASR-only originals. Exact words
        # may be normalized only if their effective translations agree, or
        # the other original has no translation.
        return any(alias in original and (
                       alias != original or
                       (terms.get(original) and terms.get(original) != terms.get(canonical)))
                   for original in originals if original != canonical)

    rules = []
    for canonical, aliases in candidates:
        safe = [alias for alias in aliases if not rewrites_a_correct_word(alias, canonical)]
        if canonical and safe:
            rules.append({"canonical": canonical, "aliases": safe})
    misheard = {alias for _, aliases in candidates for alias in aliases}
    return {"translation_terms": terms, "asr_rules": rules, "active_categories": categories,
            "hotwords": glossary_hotwords(user, categories, misheard, max_chars=None if structured_asr else 300)}


def glossary_asr_rules(terminology: dict, categories) -> list[dict]:
    active = [categories] if isinstance(categories, str) else list(categories)
    return session_vocabulary({"terminology": {**terminology, "active_categories": active}})["asr_rules"]


def glossary_hotwords(terminology: dict, preset, misheard=frozenset(), max_chars: int | None = 200) -> list[str]:
    """Glossary originals for ASR prompts: this scope's rows, then active global words.

    Some originals are themselves a misheard spelling kept for translation;
    anything in misheard must not be suggested to the ASR as the right word."""
    rows = active_user_terms(terminology, preset)
    scoped = [item for item in rows if (item.get("scope") or "all") != "all"]
    ordered = [item.get("original") for item in scoped + [item for item in rows if item not in scoped]]
    words, used = [], 0
    for word in dict.fromkeys(str(value or "").strip() for value in ordered):
        if not word or word in PRESET_ASR_VARIANTS_FLAT or word in misheard:
            continue
        if max_chars is None:
            # Structured vocabulary preserves separators inside a term.
            words.append(word)
            continue
        if any(char in word for char in ",，、"):
            continue
        if used + len(word) + 2 > max_chars:
            break
        words.append(word)
        used += len(word) + 2
    return words
