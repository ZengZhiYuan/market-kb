"""钉钉集成的公共客户端接口，供知识库各业务模块调用。"""

from .client import (
    CALLBACK_PATH,
    DingTalkClient,
    DingTalkConfig,
    DingTalkIdentity,
    DingTalkProviderError,
    NoRedirect,
    required_text,
)

__all__ = [
    "CALLBACK_PATH",
    "DingTalkClient",
    "DingTalkConfig",
    "DingTalkIdentity",
    "DingTalkProviderError",
    "NoRedirect",
    "required_text",
]
