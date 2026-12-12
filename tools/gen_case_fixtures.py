"""生成端到端 fixtures：50 份病案首页（MRPage）+ 100 段病程（CaseNote）。

用法（在项目根目录 ``mr-coding-copilot/`` 下）::

    python tools/gen_case_fixtures.py

产物
----
- ``tests/fixtures/cases/C001.json`` ~ ``C050.json``
  病案首页，字段与 :class:`mr_coding_copilot.schemas.MRPage` 一一对应
  （模型 ``extra="forbid"``，多一个键就校验失败）。
- ``tests/fixtures/notes/C002_note.json`` ~ ``C100_note.json``
  病程 4 段文本，字段与 :class:`mr_coding_copilot.schemas.CaseNote` 对应。
  ``C001_note.json`` 是更早任务手写的，**本脚本不覆盖**。

编码来源
--------
诊断编码一律从 ``tests/fixtures/dict/nhsa_icd10_v2026.json`` 的 ``entries``
里**按下标**取，不硬编码码值字符串——保证「每个编码都落在本轮字典版本内」
这一不变量恒成立（字典只收录前 200 条：呼吸 / 循环 / 消化 / 内分泌 /
泌尿生殖 / 神经 / 肌骨 / 肿瘤前段）。

``dict_hash_prefix`` 由字典文件内容现算（与
:meth:`mr_coding_copilot.integrations.dict_client.DictClient` 的
``_write_version`` 同一算法：``sha256(json.dumps(payload, ensure_ascii=False,
indent=2))`` 取前 8 位），因此与 ``tests/fixtures/mr_page/expected_C001.json``
中的 ``9903f819`` 一致。

硬红线
------
产物只含业务字段，**不含**患者姓名 / 身份证 / 联系电话等可识别明细。
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
DICT_FIXTURE = ROOT / "tests" / "fixtures" / "dict" / "nhsa_icd10_v2026.json"
CASES_DIR = ROOT / "tests" / "fixtures" / "cases"
NOTES_DIR = ROOT / "tests" / "fixtures" / "notes"

DICT_VERSION = "nhsa_icd10_v2026"

# 抓取 / 编码时间基准（fixture 内部自洽，不与真实系统时间挂钩）
BASE_FETCHED_AT = "2026-10-18T08:00:00+00:00"
BASE_CODED_AT = "2026-10-18T09:00:00+00:00"

CASE_COUNT = 50
NOTE_COUNT = 100

# ---------------------------------------------------------------------------
# 手术操作元信息：code -> (术式名称, 术中所见, 术后处理)
# ---------------------------------------------------------------------------

OP_META: dict[str, tuple[str, str, str]] = {
    "00.66": ("全身化疗", "按方案给予化疗药物", "监测骨髓抑制及胃肠道反应"),
    "36.031": ("冠状动脉造影术", "左主干及前降支造影，狭窄程度明确", "围术期抗血小板治疗"),
    "36.061": ("冠状动脉造影术", "左前降支狭窄约70%", "予抗血小板及调脂治疗"),
    "37.12": ("胸腔穿刺置管术", "置管后抽出淡黄色积液送检", "术后抗感染"),
    "37.34": ("心内膜射频消融术", "环肺静脉消融，恢复窦性心律", "术后抗凝并复查心电图"),
    "39.50": ("髂动脉球囊扩张成形术", "导丝通过狭窄段，扩张后血流恢复", "术后抗凝"),
    "42.33": ("急诊内镜下止血术", "镜下见十二指肠溃疡面出血，予钛夹夹闭", "禁食观察及抑酸治疗"),
    "45.61": ("胃部分切除术", "距肿瘤远端5cm切断胃体，行胃空肠吻合", "术后联合化疗"),
    "45.76": ("乙状结肠癌根治术", "游离乙状结肠并清扫区域淋巴结", "术后化疗及营养支持"),
    "45.79": ("直肠癌前切除术", "游离直肠上段，行Dixon术式吻合", "术后化疗及肠外营养支持"),
    "46.20": ("小肠部分切除术", "切除坏死肠段约40cm，行端端吻合", "术后肠外营养支持"),
    "47.09": ("阑尾切除术", "阑尾根部结扎，残端包埋，未见穿孔", "抗感染及补液治疗"),
    "51.23": ("腹腔镜胆囊切除术", "分离胆囊三角，结扎胆囊管后切除胆囊", "术后抗感染"),
    "56.01": ("输尿管镜下钬激光碎石取石术", "镜下见输尿管上段结石，粉碎后取石", "术后观察尿色"),
    "60.29": ("经尿道前列腺电切术", "电切增生腺体约45g", "术后持续膀胱冲洗"),
    "81.46": ("全膝关节置换术", "假体试模后骨水泥固定，关节稳定", "术后康复训练"),
    "96.71": ("气管插管机械通气", "经口气管插管接呼吸机辅助通气", "气道湿化及营养支持"),
    "32.41": ("左肺上叶切除术", "清扫肺门淋巴结，残端缝合严密", "术后胸腔引流及镇痛"),
    "01.241": ("开颅血肿清除术", "清除血肿约30ml，见活动性出血", "术后脱水降颅压"),
}

# ---------------------------------------------------------------------------
# 文书模板（轮换使用，避免 50 份病程文本完全同形）
# ---------------------------------------------------------------------------

VITALS = (
    "体温正常，脉搏平稳，呼吸平顺",
    "神志清楚，体温正常，心率齐",
    "一般情况可，腹软，无压痛及反跳痛",
    "生命体征平稳，双肺呼吸音清，未闻及明显干湿啰音",
    "神志清楚，对答切题，双下肢无水肿",
)

LAB_ITEMS = (
    ("血常规", "未见明显异常"),
    ("肝肾功能", "较入院时改善"),
    ("电解质", "血钾恢复正常"),
    ("心电图", "较前无明显动态变化"),
    ("胸部影像", "病灶较前吸收"),
    ("腹部超声", "未见明显新发异常"),
    ("血糖监测", "空腹血糖较前下降"),
)

PHYSICAL = (
    "心律齐，各瓣膜听诊区未闻及病理性杂音",
    "双肺呼吸音清，未闻及明显干湿啰音",
    "腹平软，无压痛、反跳痛，未触及包块",
    "脊柱生理弯曲存在，腰部叩击痛阴性",
    "四肢关节活动正常，双下肢无静脉曲张",
)

AUX_CHECKS = (
    "胸片未见明显肺部感染灶",
    "心脏彩超示左室射血分数轻度下降",
    "腹部增强CT未见明显占位",
    "头颅MRI未见新发梗死灶",
    "腹部超声示肝内未见明显占位",
    "血常规及生化未见明显异常",
)

TRENDS = (
    "病情稳定好转",
    "症状较前明显缓解",
    "指标逐步回落至正常范围",
    "各项指标趋于平稳",
    "经治疗后症状减轻",
)

MODE_TEXT = {
    "治愈": "痊愈出院",
    "好转": "好转出院",
    "未愈": "病情无明显好转，予出院门诊继续治疗",
    "死亡": "经积极抢救无效，临床死亡",
}

# ---------------------------------------------------------------------------
# 病案场景表（49 条 + C001 单独处理）
#   primary / other  -> 字典 entries 的**下标**
#   op               -> ICD-9-CM 手术操作码（空串表示未手术）
#   mode             -> 出院方式
#   tx               -> 治疗要点，写进病程与出院小结
#   path             -> 临床路径（空串表示未走路径）
# ---------------------------------------------------------------------------

SCENARIOS: list[dict[str, Any]] = [
    # C002
    {"primary": 39, "other": [31, 117], "op": "36.031", "mode": "好转", "tx": "抗凝、降脂",
     "path": "急性心肌梗死临床路径", "rescue": 0, "vent": 0, "autopsy": False, "unique": True},
    # C003
    {"primary": 8, "other": [], "op": "", "mode": "好转", "tx": "抗感染、祛痰",
     "path": "", "rescue": 0, "vent": 0, "autopsy": False, "unique": True},
    # C004
    {"primary": 80, "other": [], "op": "47.09", "mode": "治愈", "tx": "抗感染、补液",
     "path": "急性阑尾炎临床路径", "rescue": 0, "vent": 0, "autopsy": False, "unique": True},
    # C005
    {"primary": 97, "other": [111], "op": "51.23", "mode": "好转", "tx": "抗感染、控糖",
     "path": "", "rescue": 0, "vent": 0, "autopsy": False, "unique": True},
    # C006
    {"primary": 125, "other": [], "op": "56.01", "mode": "治愈", "tx": "解痉止痛、补液",
     "path": "", "rescue": 0, "vent": 0, "autopsy": False, "unique": True},
    # C007
    {"primary": 199, "other": [], "op": "32.41", "mode": "未愈", "tx": "术后对症支持",
     "path": "肺癌临床路径", "rescue": 0, "vent": 0, "autopsy": False, "unique": True},
    # C008
    {"primary": 54, "other": [31], "op": "", "mode": "好转", "tx": "强心、利尿、限盐",
     "path": "", "rescue": 0, "vent": 0, "autopsy": False, "unique": True},
    # C009
    {"primary": 18, "other": [], "op": "", "mode": "好转", "tx": "解痉平喘、雾化",
     "path": "", "rescue": 0, "vent": 0, "autopsy": False, "unique": True},
    # C010
    {"primary": 60, "other": [31, 117], "op": "", "mode": "好转", "tx": "抗血小板、康复训练",
     "path": "脑卒中临床路径", "rescue": 0, "vent": 0, "autopsy": False, "unique": True},
    # C011
    {"primary": 109, "other": [111], "op": "", "mode": "好转", "tx": "降糖、营养神经",
     "path": "", "rescue": 0, "vent": 0, "autopsy": False, "unique": True},
    # C012
    {"primary": 104, "other": [97], "op": "42.33", "mode": "好转", "tx": "禁食、抑酸、止血",
     "path": "", "rescue": 1, "vent": 0, "autopsy": False, "unique": True},
    # C013
    {"primary": 175, "other": [], "op": "81.46", "mode": "好转", "tx": "镇痛、术后康复",
     "path": "", "rescue": 0, "vent": 0, "autopsy": False, "unique": True},
    # C014
    {"primary": 64, "other": [31, 117], "op": "39.50", "mode": "好转", "tx": "抗血小板、调脂",
     "path": "", "rescue": 0, "vent": 0, "autopsy": False, "unique": True},
    # C015
    {"primary": 29, "other": [8], "op": "96.71", "mode": "好转", "tx": "机械通气、抗感染",
     "path": "", "rescue": 1, "vent": 36, "autopsy": False, "unique": True},
    # C016
    {"primary": 52, "other": [31], "op": "37.34", "mode": "好转", "tx": "抗凝、复律",
     "path": "", "rescue": 0, "vent": 0, "autopsy": False, "unique": True},
    # C017
    {"primary": 131, "other": [111], "op": "", "mode": "治愈", "tx": "抗感染、多饮水",
     "path": "", "rescue": 0, "vent": 0, "autopsy": False, "unique": True},
    # C018
    {"primary": 93, "other": [], "op": "", "mode": "好转", "tx": "保肝、戒酒",
     "path": "", "rescue": 0, "vent": 0, "autopsy": False, "unique": True},
    # C019
    {"primary": 191, "other": [], "op": "", "mode": "好转", "tx": "补钙、抗骨吸收",
     "path": "", "rescue": 0, "vent": 0, "autopsy": False, "unique": True},
    # C020
    {"primary": 55, "other": [31, 111], "op": "", "mode": "好转", "tx": "强心、利尿、控糖",
     "path": "", "rescue": 0, "vent": 0, "autopsy": False, "unique": True},
    # C021
    {"primary": 118, "other": [111], "op": "", "mode": "治愈", "tx": "补钾、监测心电",
     "path": "", "rescue": 0, "vent": 0, "autopsy": False, "unique": True},
    # C022
    {"primary": 6, "other": [119], "op": "", "mode": "好转", "tx": "抗感染、补液",
     "path": "", "rescue": 0, "vent": 0, "autopsy": False, "unique": True},
    # C023
    {"primary": 35, "other": [31], "op": "36.061", "mode": "好转", "tx": "扩冠、降脂",
     "path": "冠心病临床路径", "rescue": 0, "vent": 0, "autopsy": False, "unique": True},
    # C024
    {"primary": 152, "other": [], "op": "", "mode": "好转", "tx": "左旋多巴、康复",
     "path": "", "rescue": 0, "vent": 0, "autopsy": False, "unique": True},
    # C025
    {"primary": 86, "other": [111], "op": "", "mode": "治愈", "tx": "补液、调节肠道菌群",
     "path": "", "rescue": 0, "vent": 0, "autopsy": False, "unique": True},
    # C026
    {"primary": 58, "other": [31], "op": "01.241", "mode": "死亡", "tx": "开颅清除血肿、脱水降颅压",
     "path": "脑卒中临床路径", "rescue": 3, "vent": 48, "autopsy": True, "unique": True},
    # C027
    {"primary": 113, "other": [111], "op": "", "mode": "治愈", "tx": "补糖、调整降糖方案",
     "path": "", "rescue": 0, "vent": 0, "autopsy": False, "unique": True},
    # C028
    {"primary": 20, "other": [], "op": "", "mode": "好转", "tx": "解痉平喘、糖皮质激素",
     "path": "", "rescue": 0, "vent": 0, "autopsy": False, "unique": True},
    # C029
    {"primary": 122, "other": [109], "op": "", "mode": "好转", "tx": "降糖、护肾",
     "path": "", "rescue": 0, "vent": 0, "autopsy": False, "unique": True},
    # C030
    {"primary": 87, "other": [], "op": "46.20", "mode": "好转", "tx": "胃肠减压、肠外营养",
     "path": "", "rescue": 0, "vent": 0, "autopsy": False, "unique": True},
    # C031
    {"primary": 195, "other": [], "op": "45.76", "mode": "未愈", "tx": "术后化疗",
     "path": "结直肠癌临床路径", "rescue": 0, "vent": 0, "autopsy": False, "unique": True},
    # C032
    {"primary": 157, "other": [], "op": "", "mode": "好转", "tx": "抗癫痫、控制诱因",
     "path": "", "rescue": 0, "vent": 0, "autopsy": False, "unique": True},
    # C033
    {"primary": 31, "other": [117], "op": "", "mode": "好转", "tx": "降压、生活方式干预",
     "path": "", "rescue": 0, "vent": 0, "autopsy": False, "unique": True},
    # C034 —— 主诊断不唯一（编码员需人工确认主次）
    {"primary": 117, "other": [31], "op": "", "mode": "好转", "tx": "调脂、饮食干预",
     "path": "", "rescue": 0, "vent": 0, "autopsy": False, "unique": False},
    # C035
    {"primary": 21, "other": [], "op": "", "mode": "好转", "tx": "解痉平喘、雾化吸入",
     "path": "", "rescue": 1, "vent": 0, "autopsy": False, "unique": True},
    # C036
    {"primary": 59, "other": [31], "op": "", "mode": "好转", "tx": "抗栓、康复训练",
     "path": "脑卒中临床路径", "rescue": 0, "vent": 0, "autopsy": False, "unique": True},
    # C037
    {"primary": 79, "other": [], "op": "47.09", "mode": "治愈", "tx": "抗感染、补液",
     "path": "急性阑尾炎临床路径", "rescue": 0, "vent": 0, "autopsy": False, "unique": True},
    # C038
    {"primary": 133, "other": [], "op": "60.29", "mode": "好转", "tx": "术后持续冲洗",
     "path": "", "rescue": 0, "vent": 0, "autopsy": False, "unique": True},
    # C039
    {"primary": 12, "other": [], "op": "", "mode": "治愈", "tx": "抗过敏、脱离变应原",
     "path": "", "rescue": 0, "vent": 0, "autopsy": False, "unique": True},
    # C040
    {"primary": 44, "other": [31], "op": "", "mode": "好转", "tx": "抗凝、氧疗",
     "path": "", "rescue": 1, "vent": 0, "autopsy": False, "unique": True},
    # C041
    {"primary": 25, "other": [8], "op": "37.12", "mode": "好转", "tx": "胸腔引流、抗感染",
     "path": "", "rescue": 0, "vent": 0, "autopsy": False, "unique": True},
    # C042
    {"primary": 84, "other": [], "op": "", "mode": "好转", "tx": "诱导缓解、营养支持",
     "path": "", "rescue": 0, "vent": 0, "autopsy": False, "unique": True},
    # C043
    {"primary": 120, "other": [109], "op": "", "mode": "好转", "tx": "利尿、免疫调节",
     "path": "", "rescue": 0, "vent": 0, "autopsy": False, "unique": True},
    # C044
    {"primary": 171, "other": [], "op": "", "mode": "好转", "tx": "抗风湿、缓解病情",
     "path": "", "rescue": 0, "vent": 0, "autopsy": False, "unique": True},
    # C045
    {"primary": 172, "other": [], "op": "", "mode": "治愈", "tx": "降尿酸、碱化尿液",
     "path": "", "rescue": 0, "vent": 0, "autopsy": False, "unique": True},
    # C046
    {"primary": 188, "other": [], "op": "", "mode": "治愈", "tx": "局部理疗、主动活动",
     "path": "", "rescue": 0, "vent": 0, "autopsy": False, "unique": True},
    # C047
    {"primary": 194, "other": [], "op": "45.61", "mode": "未愈", "tx": "术后联合化疗",
     "path": "胃癌临床路径", "rescue": 0, "vent": 0, "autopsy": False, "unique": True},
    # C048
    {"primary": 196, "other": [], "op": "45.79", "mode": "未愈", "tx": "术后化疗",
     "path": "结直肠癌临床路径", "rescue": 0, "vent": 0, "autopsy": False, "unique": True},
    # C049
    {"primary": 45, "other": [18, 31], "op": "", "mode": "好转", "tx": "控制感染、利尿、氧疗",
     "path": "", "rescue": 0, "vent": 0, "autopsy": False, "unique": True},
    # C050
    {"primary": 62, "other": [31, 117], "op": "", "mode": "好转", "tx": "抗血小板、调脂",
     "path": "", "rescue": 0, "vent": 0, "autopsy": False, "unique": True},
]

# C001：与 tests/fixtures/mr_page/expected_C001.json 逐字对齐（历史 fixture）
CASE_C001: dict[str, Any] = {
    "primary_dx": "E11.9",
    "other_dx": ["I10", "E78.5"],
    "primary_op": "00.66",
    "other_op": [],
    "admitted_condition": "2型糖尿病伴血糖控制不佳",
    "discharge_mode": "好转",
    "injury_code": "",
    "path_dx": "",
    "autopsy_flag": False,
    "rescue_count": 0,
    "ventilator_hours": 0,
    "is_primary_unique": True,
    "coder_id": "B-0023",
    # 供病程文本使用（不写进病案首页 JSON）
    "_primary_name": "2型糖尿病",
    "_other_names": ["原发性高血压", "高脂血症"],
    "_op": "00.66",
    "_tx": "降糖、控压、调脂",
}


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def load_dict_entries() -> list[dict[str, str]]:
    """读取字典 fixture 的 entries（保持文件内顺序，下标即查表键）。"""
    payload = json.loads(DICT_FIXTURE.read_text(encoding="utf-8"))
    entries = payload.get("entries")
    if not isinstance(entries, list) or not entries:
        raise SystemExit(f"字典 fixture 无 entries：{DICT_FIXTURE}")
    return entries


def dict_hash_prefix(payload: dict[str, Any]) -> str:
    """按 DictClient._write_version 的同一算法算字典版本指纹（前 8 位 sha256）。"""
    body = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
    return hashlib.sha256(body).hexdigest()[:8]


def _shift(base_iso: str, minutes: int) -> str:
    """在基准时间上加 n 分钟，输出带 +00:00 偏移的 ISO 字符串。"""
    from datetime import datetime, timedelta, timezone

    base = datetime.fromisoformat(base_iso)
    return (base + timedelta(minutes=minutes)).astimezone(timezone.utc).isoformat()


def _build_case_payload(
    case_id: str,
    *,
    dict_vid: str,
    hash_prefix: str,
    primary: str,
    other: list[str],
    primary_op: str,
    other_op: list[str],
    admitted: str,
    mode: str,
    injury: str,
    path: str,
    autopsy: bool,
    rescue: int,
    vent: int,
    unique: bool,
    coder: str,
    index: int,
) -> dict[str, Any]:
    """组装一份病案首页 payload（字段名与 MRPage 一一对应）。"""
    return {
        "case_id": case_id,
        "dict_version": dict_vid,
        "dict_hash_prefix": hash_prefix,
        "primary_dx": primary,
        "other_dx": other,
        "primary_op": primary_op,
        "other_op": other_op,
        "admitted_condition": admitted,
        "discharge_mode": mode,
        "injury_code": injury,
        "path_dx": path,
        "autopsy_flag": autopsy,
        "rescue_count": rescue,
        "ventilator_hours": vent,
        "is_primary_unique": unique,
        "coder_id": coder,
        "coded_at": _shift(BASE_CODED_AT, index),
    }


def _build_note_payload(
    case_id: str,
    *,
    primary_name: str,
    other_names: list[str],
    op_code: str,
    tx: str,
    mode: str,
    index: int,
) -> dict[str, Any]:
    """组装一段病程 4 段文本（字段名与 CaseNote 对应）。"""
    admitted = primary_name if mode != "好转" else primary_name
    other_text = "、".join(other_names) if other_names else "无其他明确诊断"
    trend = TRENDS[index % len(TRENDS)]
    vitals = VITALS[index % len(VITALS)]
    lab_item, lab_result = LAB_ITEMS[index % len(LAB_ITEMS)]
    physical = PHYSICAL[index % len(PHYSICAL)]
    aux = AUX_CHECKS[index % len(AUX_CHECKS)]
    day = 2 + (index % 7)

    discharge_summary = (
        f"患者因「{admitted}」入院。入院后完善相关检查，主要诊断为{primary_name}，"
        f"合并{other_text}。予{tx}等对症支持治疗，{trend}。"
        f"经治疗{MODE_TEXT[mode]}。"
    )
    progress_note = (
        f"住院第{day}日：神志清楚，{vitals}。{tx}方案继续执行，"
        f"未诉特殊不适。复查{lab_item}示{lab_result}。继续观察病情变化。"
    )
    if op_code:
        op_name, op_detail, post_tx = OP_META[op_code]
        surgery_note = (
            f"患者于住院第{day}日行{op_name}，术中{op_detail}，手术顺利。"
            f"术后予{post_tx}，恢复良好，切口对合良好，无渗出。"
        )
    else:
        surgery_note = "本次住院期间未行手术及相关操作。"
    exam_findings = f"入院查体：{physical}。辅助检查：{aux}。"

    return {
        "case_id": case_id,
        "discharge_summary": discharge_summary,
        "progress_note": progress_note,
        "surgery_note": surgery_note,
        "exam_findings": exam_findings,
        "fetched_at": _shift(BASE_FETCHED_AT, index),
    }


def _dump(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=2)
        fh.write("\n")


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------

def main() -> None:
    dict_payload = json.loads(DICT_FIXTURE.read_text(encoding="utf-8"))
    entries = load_dict_entries()
    hash_prefix = dict_hash_prefix(dict_payload)
    dict_vid = str(dict_payload.get("version") or DICT_VERSION)

    def code_at(idx: int) -> str:
        if not 0 <= idx < len(entries):
            raise SystemExit(f"字典下标越界：{idx}（entries={len(entries)}）")
        return str(entries[idx]["icd_code"])

    def name_at(idx: int) -> str:
        if not 0 <= idx < len(entries):
            raise SystemExit(f"字典下标越界：{idx}（entries={len(entries)}）")
        return str(entries[idx]["icd_name"])

    coders = ("B-0023", "B-0024", "B-0025", "B-0031", "B-0042")

    # ---- 1) 50 份病案首页 ----
    case_count = 0
    for i in range(1, CASE_COUNT + 1):
        case_id = f"C{i:03d}"
        if i == 1:
            payload = _build_case_payload(
                case_id,
                dict_vid=dict_vid,
                hash_prefix=hash_prefix,
                primary=CASE_C001["primary_dx"],
                other=list(CASE_C001["other_dx"]),
                primary_op=CASE_C001["primary_op"],
                other_op=list(CASE_C001["other_op"]),
                admitted=CASE_C001["admitted_condition"],
                mode=CASE_C001["discharge_mode"],
                injury=CASE_C001["injury_code"],
                path=CASE_C001["path_dx"],
                autopsy=CASE_C001["autopsy_flag"],
                rescue=CASE_C001["rescue_count"],
                vent=CASE_C001["ventilator_hours"],
                unique=CASE_C001["is_primary_unique"],
                coder=CASE_C001["coder_id"],
                index=i - 1,
            )
        else:
            sc = SCENARIOS[i - 2]
            payload = _build_case_payload(
                case_id,
                dict_vid=dict_vid,
                hash_prefix=hash_prefix,
                primary=code_at(sc["primary"]),
                other=[code_at(x) for x in sc["other"]],
                primary_op=sc["op"],
                other_op=[],
                admitted=name_at(sc["primary"]),
                mode=sc["mode"],
                injury="",
                path=sc["path"],
                autopsy=sc["autopsy"],
                rescue=sc["rescue"],
                vent=sc["vent"],
                unique=sc["unique"],
                coder=coders[i % len(coders)],
                index=i - 1,
            )
        _dump(CASES_DIR / f"{case_id}.json", payload)
        case_count += 1

    # ---- 2) 100 段病程（C001 保留手写版本） ----
    note_count = 0
    for i in range(1, NOTE_COUNT + 1):
        case_id = f"C{i:03d}"
        if i == 1:
            # C001_note.json 是更早任务手写的，不覆盖、不重算
            continue
        scenario_idx = (i - 1) % (CASE_COUNT - 1)
        if i <= CASE_COUNT:
            sc = SCENARIOS[i - 2]
            primary_name = name_at(sc["primary"])
            other_names = [name_at(x) for x in sc["other"]]
            op_code = sc["op"]
            tx = sc["tx"]
            mode = sc["mode"]
        else:
            sc = SCENARIOS[scenario_idx]
            primary_name = name_at(sc["primary"])
            other_names = [name_at(x) for x in sc["other"]]
            op_code = sc["op"]
            tx = sc["tx"]
            mode = sc["mode"]
        payload = _build_note_payload(
            case_id,
            primary_name=primary_name,
            other_names=other_names,
            op_code=op_code,
            tx=tx,
            mode=mode,
            index=i - 1,
        )
        _dump(NOTES_DIR / f"{case_id}_note.json", payload)
        note_count += 1

    print(f"dict_version    : {dict_vid}")
    print(f"dict_hash_prefix: {hash_prefix}")
    print(f"case fixtures   : {case_count} -> {CASES_DIR}")
    print(f"note fixtures   : {note_count} -> {NOTES_DIR}（C001_note.json 保留手写版本）")


if __name__ == "__main__":
    main()
