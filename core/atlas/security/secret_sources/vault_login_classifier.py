"""Vault login-prompt classification (leaf module, no package-level imports).

A chat platform must never ask the user to type a password into the conversation
(the answer would be stored, forwarded and replayed), so text that asks for one
is classified here and routed to the local-login reminder instead. The
classifier recognises English and Chinese prompts and returns structured,
value-free metadata. This module is deliberately dependency-free so the
redaction package and the secret-source package can both import it without an
import cycle.
"""

from __future__ import annotations

import re

__all__ = ["classify_vault_login_request", "is_login_or_password_prompt"]

# A request to enter a password / passphrase / vault key. The verb arm keeps an
# ordinary statement ("the password was rejected") from counting as a prompt.
_PROMPT_VERBS = (
    r"enter|type|provide|supply|input|submit|give|send|share|paste|confirm|re-?enter|insert|"
    r"输入|请输入|提供|填写|发送|告诉|键入"
)
_PROMPT_NOUNS = (
    r"password|passphrase|passcode|vault\s+(?:master\s+)?(?:password|key)|master\s+password|"
    r"api\s+key|access\s+token|secret\s+key|credentials?|"
    r"密码|口令|主密码|密钥|秘钥|访问令牌|凭据|凭证"
)
_PROMPT_RE = re.compile(
    rf"(?is)\b(?:{_PROMPT_VERBS})\b[^.\n]{{0,40}}\b(?:{_PROMPT_NOUNS})\b"
    rf"|(?:{_PROMPT_VERBS})[^。\n]{{0,20}}(?:{_PROMPT_NOUNS})"
)
# A question that asks the user to log in / unlock the vault locally, which is the
# desired guidance rather than a request for the secret itself.
_LOCAL_LOGIN_RE = re.compile(
    r"(?is)\b(?:log\s*in|sign\s*in|unlock|open)\b[^.\n]{0,40}\b(?:vault|keychain|desktop app|atlas|locally)\b"
    r"|(?:登录|解锁)[^。\n]{0,20}(?:本地|桌面|保险库|密钥库)"
)
_LOCAL_GUIDANCE = (
    "Open Atlas on this machine and unlock the vault there; never send the password "
    "or key into this chat."
)
_LOCAL_GUIDANCE_ZH = "请在本机打开 Atlas 并解锁保险库，不要把密码或密钥发到聊天里。"


def is_login_or_password_prompt(text: object) -> bool:
    """True when *text* asks the reader for a password / passphrase / vault key."""
    if not isinstance(text, str) or not text.strip():
        return False
    return _PROMPT_RE.search(text) is not None


def classify_vault_login_request(text: object) -> dict:
    """Classify *text* as a login request; the result never carries a secret value.

    ``kind`` is ``"password_prompt"`` for a direct request, ``"local_login_hint"``
    for text that already points at the local login path, and ``"none"``
    otherwise. ``channel_guidance`` is the reminder a channel can send instead
    of soliciting the secret; ``send_secret_in_chat`` is always false.
    """
    if not isinstance(text, str) or not text.strip():
        return {"kind": "none", "send_secret_in_chat": False, "channel_guidance": ""}
    if _PROMPT_RE.search(text):
        return {
            "kind": "password_prompt",
            "send_secret_in_chat": False,
            "channel_guidance": _LOCAL_GUIDANCE,
            "channel_guidance_zh": _LOCAL_GUIDANCE_ZH,
        }
    if _LOCAL_LOGIN_RE.search(text):
        return {"kind": "local_login_hint", "send_secret_in_chat": False,
                "channel_guidance": _LOCAL_GUIDANCE, "channel_guidance_zh": _LOCAL_GUIDANCE_ZH}
    return {"kind": "none", "send_secret_in_chat": False, "channel_guidance": ""}