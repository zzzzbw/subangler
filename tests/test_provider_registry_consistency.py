"""自建字幕源登记一致性守护。

新增一个自建源需同步：工厂描述（provider_descriptors）、配置中心凭证键（DEFAULTS）、
字幕源页凭证字段（_CREDENTIAL_FIELDS）。本测试防止漏登导致看板/设置页缺项。
"""

from __future__ import annotations

from subangler.api.routes.providers import _CREDENTIAL_FIELDS
from subangler.config import DEFAULTS
from subangler.providers.custom.factory import CUSTOM_PROVIDER_NAMES, provider_descriptors


def test_custom_providers_registered_everywhere():
    descriptors = {d["name"]: d for d in provider_descriptors()}
    assert set(descriptors) == set(CUSTOM_PROVIDER_NAMES)

    for name, desc in descriptors.items():
        assert desc.get("display_name"), f"{name} 缺少 display_name"
        assert desc.get("languages"), f"{name} 缺少 languages 展示表"
        cred_key = desc["credential_key"]
        assert cred_key in DEFAULTS, f"{name} 的凭证键 {cred_key} 未登记到 config.DEFAULTS"
        assert DEFAULTS[cred_key].sensitive, f"{cred_key} 应标记为敏感项"
        fields = _CREDENTIAL_FIELDS.get(name)
        assert fields, f"{name} 缺少字幕源页凭证字段 _CREDENTIAL_FIELDS"
        assert cred_key in [f["key"] for f in fields], f"{name} 凭证字段未包含 {cred_key}"
