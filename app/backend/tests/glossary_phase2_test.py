from backend.core.hy_mt2_glossary_presets import PRESETS, PRESET_ASR_VARIANTS, session_vocabulary


HOLO = "hololive_vtuber"


def test_hololive_audited_expansion():
    terms = PRESETS[HOLO]
    assert len(terms) == 9 + 42 + 30 + 36 + 20
    assert terms.keys().isdisjoint(PRESETS["general_chat"])
    assert {
        "ホロライブ": "Hololive", "星街すいせい": "星街彗星",
        "ロボ子さん": "蘿蔔子", "FLOW GLOW": "FLOW GLOW",
        "鷹嶺ルイ": "鷹嶺露依", "ときのそら": "時乃空",
        "ココ会長": "可可會長", "ママ街": "母街",
        "すいこパス": "星式變態", "金の斧": "金斧頭",
    }.items() <= terms.items()

    variants = PRESET_ASR_VARIANTS[HOLO]
    assert len(variants) == 24
    assert variants.keys() <= terms.keys()
    # みこさん / まいくら would rewrite ふみこさん / うまいくらい on any stream.
    assert "さくらみこ" not in variants
    assert variants["マイクラ"] == ["マインクラフト"]
    assert variants["すいこパス"] == ["スイコパス", "水子パス"]
    assert variants["0期生"] == ["ゼロ期生", "れいきせい"]
    aliases = [alias for group in variants.values() for alias in group]
    assert len(aliases) == len(set(aliases)) == 35
    assert terms.keys().isdisjoint(aliases)
    session = session_vocabulary({"terminology": {"active_categories": [HOLO]}})
    for source, group in variants.items():
        for alias in group:
            assert session["translation_terms"][alias] == terms[source]


def test_hololive_excludes_conflicting_and_ambiguous_spellings():
    excluded = {
        "桃鈴ねね", "響咲リオナ", "Stellar Stellar", "ビビデバ", "NEXT COLOR PLANET",
        "天球、彗星は夜を跨いで", "Studio STELLAR", "メン限", "スパチャ", "切り抜き",
        "彗星のごとく現れたスターの原石", "みこち", "みこちゃん", "スバル", "トワ様",
        "ミオしゃ", "こより", "ルイ姉", "あずきち", "そらちゃん", "いろはちゃん", "フブちゃん", "ねねち",
        "ココ", "だって僕は", "すいせい", "まつり", "はあと", "あずき", "アズキ", "おかゆ",
        "ぼたん", "ねね", "メル", "ルイ", "るい", "こよ", "はじめ", "にこ", "ニコ", "すう", "スウ",
        "ビビ", "奏", "おまる", "山田", "会長", "座長", "番長", "総帥", "姫様", "ござる",
        "35", "486", "446", "168", "Ao", "Su", "Mel", "La+", "w", "草", "待機", "初見",
        "噛む", "フラグ", "すり抜け", "尊い", "サイコパス", "天球", "ホロ", "Echoes",
        "SuperNova", "Once Upon a Stellar",
    }
    aliases = {alias for group in PRESET_ASR_VARIANTS[HOLO].values() for alias in group}
    assert excluded.isdisjoint(PRESETS[HOLO].keys() | aliases)


def test_hololive_custom_targets_and_asr_only_overrides():
    session = session_vocabulary({"terminology": {
        "active_categories": [HOLO],
        "glossary_list": [
            {"original": "すいこパス", "translated": "自訂", "scope": HOLO},
            {"original": "水子パス", "translated": "另譯", "scope": HOLO},
            {"original": "歌枠", "translated": "", "scope": HOLO},
        ],
    }})
    terms = session["translation_terms"]
    assert terms["すいこパス"] == terms["スイコパス"] == "自訂"
    assert terms["水子パス"] == "另譯"
    assert all("水子パス" not in rule["aliases"] for rule in session["asr_rules"])
    assert {"歌枠", "うたわく", "歌わく"}.isdisjoint(terms)
    assert PRESETS[HOLO]["すいこパス"] == "星式變態"
