import pytest

from stream_translator_gpt.hy_mt3 import language_name
from stream_translator_gpt.qwen3_asr_postprocess import (
    is_traditional_chinese_target,
    normalize_chinese_script,
    normalize_translation_script,
)


# Independent snapshot of the 102 official mappings from the language audit.
OFFICIAL = (
    ("zh", "Chinese", "中文"),
    ("it", "Italian", "意大利语"),
    ("en", "English", "英语"),
    ("de", "German", "德语"),
    ("fr", "French", "法语"),
    ("vi", "Vietnamese", "越南语"),
    ("pt", "Portuguese", "葡萄牙语"),
    ("es", "Spanish", "西班牙语"),
    ("id", "Indonesian", "印尼语"),
    ("ja", "Japanese", "日语"),
    ("hi", "Hindi", "印地语"),
    ("ru", "Russian", "俄语"),
    ("ar", "Arabic", "阿拉伯语"),
    ("ko", "Korean", "韩语"),
    ("th", "Thai", "泰语"),
    ("zh-TR", "Traditional Chinese", "繁体中文"),
    ("km", "Khmer", "高棉语"),
    ("my", "Burmese", "缅甸语"),
    ("fa", "Persian", "波斯语"),
    ("ms", "Malay", "马来语"),
    ("gu", "Gujarati", "古吉拉特语"),
    ("ur", "Urdu", "乌尔都语"),
    ("tl", "Filipino", "菲律宾语"),
    ("te", "Telugu", "泰卢固语"),
    ("tr", "Turkish", "土耳其语"),
    ("mr", "Marathi", "马拉地语"),
    ("he", "Hebrew", "希伯来语"),
    ("pl", "Polish", "波兰语"),
    ("bn", "Bengali", "孟加拉语"),
    ("cs", "Czech", "捷克语"),
    ("ta", "Tamil", "泰米尔语"),
    ("nl", "Dutch", "荷兰语"),
    ("uk", "Ukrainian", "乌克兰语"),
    ("bo", "Tibetan", "藏语"),
    ("mn", "Traditional Mongolian", "传统蒙古语"),
    ("yue", "Cantonese", "粤语"),
    ("kk", "Arabic Kazakh", "阿拉伯字母哈萨克语"),
    ("ug", "Uyghur", "维吾尔语"),
    ("el", "Greek", "希腊语"),
    ("cy", "Welsh", "威尔士语"),
    ("si", "Sinhala", "僧伽罗语"),
    ("ro", "Romanian", "罗马尼亚语"),
    ("ca", "Catalan", "加泰罗尼亚语"),
    ("pa", "Punjabi", "旁遮普语"),
    ("hu", "Hungarian", "匈牙利语"),
    ("gl", "Galician", "加利西亚语"),
    ("sd", "Sindhi", "信德语"),
    ("bg", "Bulgarian", "保加利亚语"),
    ("eu", "Basque", "巴斯克语"),
    ("as", "Assamese", "阿萨姆语"),
    ("sr", "Serbian", "塞尔维亚语"),
    ("af", "Afrikaans", "南非荷兰语"),
    ("or", "Odia", "奥里亚语"),
    ("hr", "Croatian", "克罗地亚语"),
    ("lb", "Luxembourgish", "卢森堡语"),
    ("kn", "Kannada", "卡纳达语"),
    ("sk", "Slovak", "斯洛伐克语"),
    ("mt", "Maltese", "马耳他语"),
    ("ml", "Malayalam", "马拉雅拉姆语"),
    ("sl", "Slovenian", "斯洛文尼亚语"),
    ("eo", "Esperanto", "世界语"),
    ("sa", "Sanskrit", "梵语"),
    ("sq", "Albanian", "阿尔巴尼亚语"),
    ("yi", "Yiddish", "意第绪语"),
    ("lo", "Lao", "老挝语"),
    ("mk", "Macedonian", "马其顿语"),
    ("hy", "Armenian", "亚美尼亚语"),
    ("jv", "Javanese", "爪哇语"),
    ("be", "Belarusian", "白俄罗斯语"),
    ("ka", "Georgian", "格鲁吉亚语"),
    ("su", "Sundanese", "巽他语"),
    ("lt", "Lithuanian", "立陶宛语"),
    ("az", "Azerbaijani", "阿塞拜疆语"),
    ("ceb", "Cebuano", "宿务语"),
    ("lv", "Latvian", "拉脱维亚语"),
    ("uz", "Uzbek", "乌兹别克语"),
    ("war", "Waray", "瓦瑞语"),
    ("et", "Estonian", "爱沙尼亚语"),
    ("ky", "Kyrgyz", "吉尔吉斯语"),
    ("sw", "Swahili", "斯瓦希里语"),
    ("fi", "Finnish", "芬兰语"),
    ("tk", "Turkmen", "土库曼语"),
    ("am", "Amharic", "阿姆哈拉语"),
    ("sv", "Swedish", "瑞典语"),
    ("tg", "Tajik", "塔吉克语"),
    ("so", "Somali", "索马里语"),
    ("da", "Danish", "丹麦语"),
    ("tt", "Tatar", "鞑靼语"),
    ("mg", "Malagasy", "马达加斯加语"),
    ("nb", "Norwegian", "挪威语"),
    ("ba", "Bashkir", "巴什基尔语"),
    ("ht", "Haitian Creole", "海地克里奥尔语"),
    ("nn", "Norwegian Nynorsk", "新挪威语"),
    ("ku", "Kurdish", "库尔德语"),
    ("kk-Cyrl", "Cyrillic Kazakh", "西里尔哈萨克语"),
    ("is", "Icelandic", "冰岛语"),
    ("ckb", "Central Kurdish", "中库尔德语"),
    ("mn-Cyrl", "Cyrillic Mongolian", "西里尔蒙古语"),
    ("ga", "Irish", "爱尔兰语"),
    ("ps", "Pashto", "普什图语"),
    ("gd", "Scottish Gaelic", "苏格兰盖尔语"),
    ("ne", "Nepali", "尼泊尔语"),
)


def test_language_inventory():
    assert len(OFFICIAL) == len({code for code, _, _ in OFFICIAL}) == 102


@pytest.mark.parametrize("code,english,expected", OFFICIAL)
def test_official_targets(code, english, expected):
    assert language_name(code) == language_name(english) == expected
    assert language_name(code.upper().replace("-", "_")) == expected
    assert language_name("  " + english.lower().replace(" ", "_") + " ") == expected
    assert language_name(english.replace(" ", "   ")) == expected


@pytest.mark.parametrize("target", ["zh-TR", "zh-tr", "zh_TR", "zh-TR-TW", "Traditional_Chinese", "繁中"])
def test_traditional_target_consistency(target):
    assert is_traditional_chinese_target(target)
    assert language_name(target) == "繁体中文"
    assert normalize_chinese_script("汉语", target) == "漢語"
    assert normalize_translation_script("汉语", target) == "漢語"


@pytest.mark.parametrize("target,expected", [
    ("kk-Cyrl-KZ", "西里尔哈萨克语"), ("mn_Cyrl_MN", "西里尔蒙古语"),
    ("kk-Arab", "阿拉伯字母哈萨克语"), ("mn-Mong", "传统蒙古语"),
    ("zh-Hans-CN", "简体中文"), ("en-US", "英语"), ("jp", "日语"),
    ("tr", "土耳其语"), ("  Unknown Locale  ", "Unknown Locale"),
])
def test_target_fallbacks(target, expected):
    assert language_name(target) == expected
