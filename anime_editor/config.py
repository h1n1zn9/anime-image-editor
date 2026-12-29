import json
from pathlib import Path
from dataclasses import dataclass, field, asdict

OCR_EXTS = (".jpg", ".jpeg", ".png", ".webp", ".bmp")
COMMENT_EXTS = (".jpg", ".jpeg", ".png")
IMAGE_EXTS = (".jpg", ".jpeg", ".png", ".webp", ".bmp", ".gif")
SKIP_FILES = {"desktop.ini", "thumbs.db"}

SUBTITLE_RATIO = 0.35   # 只辨識圖片下方多少比例（字幕區）；設 1.0 = 整張圖
UPSCALE = 2             # 放大倍率，小字比較容易辨識
CJK_MIN_CONF = 0.30     # 中文字的最低信心度
ASCII_MIN_CONF = 0.70   # 純英數字片段門檻較高（雜訊多半是這類）
HEIGHT_RATIO = 0.6      # 字高小於「最大字高*此比例」的視為背景小字，丟棄
MAX_LEN = 40            # 檔名最大長度
REVIEW_PREFIX = "待檢查_"  # 辨識失敗或信心太低時加的前綴
MIN_AVG_CONF = 0.45

TYPO_RULES = {"她": "他", "妳": "你", "瀦": "豬", "東酉": "東西"}
RESERVED = {"con", "prn", "aux", "nul", *(f"com{n}" for n in range(1, 10)), *(f"lpt{n}" for n in range(1, 10))}
OCR_LOG_HEADER = ["原檔名", "新檔名", "OCR原始文字", "平均信心", "狀態"]

DEFAULT_TYPO_RULES = TYPO_RULES


@dataclass
class EditorConfig:
    engine: str = "auto"
    subtitle_ratio: float = SUBTITLE_RATIO
    upscale: int = UPSCALE
    adaptive_scale: bool = True
    contrast_boost: bool = False
    cjk_min_conf: float = CJK_MIN_CONF
    ascii_min_conf: float = ASCII_MIN_CONF
    height_ratio: float = HEIGHT_RATIO
    min_avg_conf: float = MIN_AVG_CONF
    max_len: int = MAX_LEN
    review_prefix: str = REVIEW_PREFIX
    bilingual_cjk_only: bool = False
    auto_s2t: bool = False
    use_cache: bool = True
    batch_size: int = 8
    prefetch_workers: int = 4
    typo_rules: dict[str, str] = field(default_factory=DEFAULT_TYPO_RULES.copy)
    python_override: str = ""

    def __post_init__(self):
        if self.engine not in ("auto", "easyocr", "rapidocr", "winocr"):
            raise ValueError(self.engine)
        for key, value in vars(self).items():
            kind = self.__annotations__[key]
            if kind is float:
                if type(value) not in (int, float) or not 0 <= value <= 1:
                    raise ValueError(key)
            elif kind is int:
                if type(value) is not int or value < 1:
                    raise ValueError(key)
            elif kind in (str, bool) and type(value) is not kind:
                raise ValueError(key)
        self.subtitle_ratio = max(.1, self.subtitle_ratio)
        if not isinstance(self.typo_rules, dict) or not all(
            isinstance(x, str) for pair in self.typo_rules.items() for x in pair
        ):
            raise ValueError("typo_rules")

    @classmethod
    def load(cls, path="config.json"):
        try:
            return cls(**json.loads(Path(path).read_text(encoding="utf-8-sig")))
        except (ValueError, TypeError, OSError):
            return cls()

    def save(self, path="config.json"):
        Path(path).write_text(json.dumps(asdict(self), ensure_ascii=False, indent=2), encoding="utf-8")
