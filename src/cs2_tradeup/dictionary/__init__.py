"""数据字典加载、平台链接生成与完整性核查模块。"""

from cs2_tradeup.dictionary.audit import DictionaryAuditReport, audit_dictionary
from cs2_tradeup.dictionary.links import build_platform_links, build_single_platform_link
from cs2_tradeup.dictionary.loader import DataDictionary, OutcomeCandidateSpec

__all__ = [
    "DataDictionary",
    "DictionaryAuditReport",
    "OutcomeCandidateSpec",
    "audit_dictionary",
    "build_platform_links",
    "build_single_platform_link",
]
