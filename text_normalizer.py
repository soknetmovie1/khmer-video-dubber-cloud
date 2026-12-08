import json
import re
import os

def number_to_khmer_words(num_str):
    try:
        trans = str.maketrans('០១២៣៤៥៦៧៨៩', '0123456789')
        num = int(num_str.translate(trans))
    except ValueError:
        return num_str

    if num == 0:
        return "សូន្យ"

    ones = ["", "មួយ", "ពីរ", "បី", "បួន", "ប្រាំ", "ប្រាំមួយ", "ប្រាំពីរ", "ប្រាំបី", "ប្រាំបួន"]
    tens = ["", "ដប់", "ម្ភៃ", "សាមសិប", "សែសិប", "ហាសិប", "ហុកសិប", "ចិតសិប", "ប៉ែតសិប", "កៅសិប"]

    def convert_below_1000(n):
        res = ""
        if n >= 100:
            res += ones[n // 100] + "រយ"
            n %= 100
        if n >= 10:
            res += tens[n // 10]
            n %= 10
        if n > 0:
            res += ones[n]
        return res

    result = ""
    if num >= 1000000:
        result += convert_below_1000(num // 1000000) + "លាន"
        num %= 1000000
    if num >= 1000:
        result += convert_below_1000(num // 1000) + "ពាន់"
        num %= 1000
    if num > 0:
        result += convert_below_1000(num)

    return result

def normalize_khmer_text(text, dict_path="dictionary.json"):
    if not text:
        return ""

    # ១. ជំនួសពាក្យតាម dictionary.json
    if os.path.exists(dict_path):
        with open(dict_path, "r", encoding="utf-8") as f:
            custom_dict = json.load(f)
        for key, val in custom_dict.items():
            text = text.replace(key, val)

    # ២. បំប្លែងលេខ (0-9 ឬ ០-៩) ទៅជាអក្សរខ្មែរ
    text = re.sub(r'[0-9០-៩]+', lambda m: number_to_khmer_words(m.group(0)), text)

    # ៣. លុបសញ្ញា ៗ និងសញ្ញាវណ្ណយុត្តិដែលធ្វើឱ្យ AI អានរអាក់រអួល
    punctuation_to_remove = r'[។៕៖ៗ៘៙៚?!.,"“”\'()\[\]{}\-]'
    text = re.sub(punctuation_to_remove, ' ', text)

    # ៤. សម្អាតដកឃ្លាដែលលើស
    text = re.sub(r'\s+', ' ', text).strip()
    return text