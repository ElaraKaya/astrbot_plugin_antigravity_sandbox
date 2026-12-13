"""Gemini Interactions + Files API client for Antigravity sandboxes.

Direct Gemini REST only (no local WebUI, no protocol gateway):
  POST https://generativelanguage.googleapis.com/v1beta/interactions
  GET  https://generativelanguage.googleapis.com/v1beta/interactions/{id}
  GET  https://generativelanguage.googleapis.com/v1beta/environments
  DELETE https://generativelanguage.googleapis.com/v1beta/environments/{id}
  GET  https://generativelanguage.googleapis.com/v1beta/environments/{id}/files/{path}
  GET  https://generativelanguage.googleapis.com/v1beta/environments/{id}/files/{path}?alt=media
  PUT  https://generativelanguage.googleapis.com/upload/v1beta/environments/{id}/files/{path}
  GET  https://generativelanguage.googleapis.com/v1beta/files/{resourceId}:download?alt=media
  POST https://generativelanguage.googleapis.com/v1beta/credentials
  PATCH https://generativelanguage.googleapis.com/v1beta/credentials/{id}
"""

from __future__ import annotations

import base64
import json
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlparse

import httpx

try:
    from astrbot.api import logger
except ImportError:  # local syntax tests without AstrBot installed

    class _NullLogger:
        def info(self, *args, **kwargs):
            pass

        def warning(self, *args, **kwargs):
            pass

        def error(self, *args, **kwargs):
            pass

    logger = _NullLogger()

GEMINI_INTERACTIONS_URL = "https://generativelanguage.googleapis.com/v1beta/interactions"
GEMINI_ENVIRONMENTS_URL = "https://generativelanguage.googleapis.com/v1beta/environments"
GEMINI_CREDENTIALS_URL = "https://generativelanguage.googleapis.com/v1beta/credentials"
IMAGE_HOST_CREDENTIAL_ID = "astrbot-image-host"
CREDENTIAL_TIMEOUT = 30.0
DEFAULT_AGENT = "antigravity-preview-09-2026"
GEMINI_MODEL_PREFIX = "gemini"
AUTO_MODEL_ALIASES = frozenset({"", "auto"})
INLINE_PER_FILE_LIMIT = 1 * 1024 * 1024
INLINE_TOTAL_LIMIT = 2 * 1024 * 1024
SUBMIT_TIMEOUT = 30.0
# 09 沙盒的取回 GET 会偶发 504/deadline_exceeded，以及 HTTP 500
# Internal error encountered / api_error（任务仍在 Google 侧跑）。
# 单个请求的超时压到 7s，超时、网关失败或 500 后原地重试一次；依旧失败才抛给上层。
RETRIEVE_GET_TIMEOUT = 7.0
RETRIEVE_GET_RETRIES = 1
DOWNLOAD_TIMEOUT = 15 * 60.0
ENV_LIST_TIMEOUT = 30.0
ENV_DELETE_TIMEOUT = 30.0
ENV_FILES_LIST_TIMEOUT = 60.0
ENV_FILES_DOWNLOAD_TIMEOUT = 15 * 60.0
ENV_FILES_UPLOAD_TIMEOUT = 15 * 60.0
GEMINI_UPLOAD_ENV_BASE = "https://generativelanguage.googleapis.com/upload/v1beta/environments"
API_REVISION = "2026-05-20"
STORAGE_QUOTA_MARKERS = (
    "environment storage quota",
    "project environment storage quota exceeded",
)

TERMINAL_STATUS = frozenset(
    {
        "completed",
        "failed",
        "cancelled",
        "incomplete",
        "budget_exceeded",
        "requires_action",
    }
)
RUNNING_STATUS = frozenset({"in_progress", "queued"})

# 续接附件写入沙盒的上限。聊天拉取（/agget、get_sandbox_task）不走这里，大小由配置决定。
CONTINUE_PUT_MAX_BYTES = 20 * 1024 * 1024
CHAT_PULL_TIMEOUT_SECONDS = 90.0
# /agget 不设总超时。下载字节数连续这么久不增加，就中止并建议换方式。
AGGET_STALL_SECONDS = 10 * 60.0
UI_PULL_CONCURRENCY = 2
UI_PULL_PROGRESS_INTERVAL = 0.5
DEFAULT_RECEIPT_TRUNCATE_CHARS = 2000
DEFAULT_IN_PROGRESS_PER_KEY = 4
DEFAULT_PULL_PROGRESS_MB = 40

MSG_NO_CAPACITY = "目前无空余沙盒分配"
MSG_ENV_404 = "沙盒环境不存在或已过期。"
MSG_KEY_INVALID = "API Key 无效或没有权限。"
MSG_PULL_TIMEOUT = "拉取超时（90 秒），已中止。请改用图床或 WebUI 获取。"
MSG_LIST_EMPTY = "该沙盒文件列表为空。"
MSG_FILE_MISSING = "沙盒中没有这个文件。"
MSG_FILE_TOO_LARGE = "文件超过大小上限，请使用图床或 WebUI 获取。"

OnStorageQuota = Callable[[str], Awaitable[int]]


def environment_id_of(env: dict[str, Any] | None) -> str:
    if not isinstance(env, dict):
        return ""
    raw = env.get("environment_id") or env.get("id") or env.get("name") or ""
    text = str(raw).strip()
    if text.startswith("environments/"):
        text = text.split("/", 1)[1].strip()
    return text


def environment_size_bytes(env: dict[str, Any] | None) -> int:
    if not isinstance(env, dict):
        return 0
    raw = env.get("size_bytes") if env.get("size_bytes") is not None else env.get("sizeBytes")
    try:
        return int(raw or 0)
    except (TypeError, ValueError):
        return 0


def normalize_environment_file_path(path: str | None, *, default: str = "") -> str:
    """Normalize an environment file path (keep '/', reject '..')."""
    text = (path or "").strip().replace("\\", "/")
    while "//" in text:
        text = text.replace("//", "/")
    text = text.lstrip("/")
    if not text:
        text = default
    parts = [p for p in text.split("/") if p not in ("", ".")]
    if any(p == ".." for p in parts) or "\x00" in text:
        raise GeminiClientError("文件路径含非法片段。")
    return "/".join(parts) if parts else default


def is_safe_local_file_path(path: Path) -> bool:
    """Validate that local file path does not access sensitive system paths."""
    try:
        resolved = path.resolve()
    except (OSError, RuntimeError):
        return False
    if not resolved.is_file():
        return False
    parts = set(resolved.parts)
    for part in parts:
        if part in {".ssh", ".gnupg", ".aws", ".docker", ".kube"} or part.startswith(".env"):
            return False
    sensitive_roots = ("/etc", "/proc", "/sys", "/dev", "/root", "/var/run", "/var/log")
    res_str = str(resolved).replace("\\", "/")
    for root in sensitive_roots:
        if res_str == root or res_str.startswith(f"{root}/"):
            return False
    return True


def encode_environment_file_path(path: str) -> str:
    """URL-encode each path segment; keep '/' separators."""
    clean = normalize_environment_file_path(path, default="")
    if not clean:
        return ""
    return "/".join(quote(seg, safe="") for seg in clean.split("/"))


def environment_media_url(env_id: str, path: str) -> str:
    """Download URL: .../files/<encoded path>?alt=media. Chinese names are percent-encoded."""
    encoded_env = quote((env_id or "").strip(), safe="")
    encoded_path = encode_environment_file_path(path)
    if encoded_path:
        return f"{GEMINI_ENVIRONMENTS_URL}/{encoded_env}/files/{encoded_path}?alt=media"
    return f"{GEMINI_ENVIRONMENTS_URL}/{encoded_env}/files?alt=media"


def workspace_download_path(name: str) -> str:
    """Prefix a chat/UI file name with workspace/ unless it already lives there."""
    raw = (name or "").strip().replace("\\", "/").lstrip("/")
    if not raw or raw == "workspace":
        rel = "workspace"
    elif raw.startswith("workspace/"):
        rel = raw
    else:
        rel = f"workspace/{raw}"
    return normalize_environment_file_path(rel, default="workspace")


def ensure_md_filename(name: str) -> tuple[str, bool]:
    """Append .md when the uploaded name has no suffix. Returns (filename, added)."""
    base = Path((name or "").replace("\\", "/")).name.strip() or "upload"
    suffix = Path(base).suffix
    if suffix and suffix != ".":
        return base, False
    stem = base[:-1] if base.endswith(".") else base
    stem = stem or "upload"
    return f"{stem}.md", True


def slim_environment_file_entry(item: dict[str, Any] | None) -> dict[str, Any]:
    """Keep only the fields chat/LLM list replies are allowed to show."""
    norm = normalize_environment_file_entry(item)
    return {
        "name": norm.get("name") or "",
        "path": norm.get("path") or "",
        "type": norm.get("type") or "file",
        "size_bytes": int(norm.get("size_bytes") or 0),
    }


def count_key_in_progress(items: list[dict[str, Any]], key_fp: str) -> int:
    """Count local-cache rows whose last_status is exactly in_progress for one key fingerprint."""
    key_fp = (key_fp or "").strip()
    if not key_fp:
        return 0
    total = 0
    for item in items:
        if not isinstance(item, dict):
            continue
        if str(item.get("last_status") or "").strip().lower() != "in_progress":
            continue
        if str(item.get("key") or "").strip() == key_fp:
            total += 1
    return total


def select_idle_keys(keys: list[str], counts: dict[str, int], limit: int) -> list[str]:
    """Keys still under the in_progress cap, preserving the configured order."""
    try:
        cap = int(limit)
    except (TypeError, ValueError):
        cap = DEFAULT_IN_PROGRESS_PER_KEY
    idle: list[str] = []
    for key in keys:
        if not key:
            continue
        if int(counts.get(key, 0) or 0) < cap:
            idle.append(key)
    return idle


def select_balanced_keys(
    keys: list[str],
    counts: dict[str, int],
    limit: int,
    current_key: str = "",
) -> list[str]:
    """Order a new submit: fewest in_progress first, then the key after current_key.

    Keys at the cap are omitted. Ties keep a rotation through the configured
    list, starting at the key immediately after current_key. With no current
    key, equally idle keys stay in configured order. Later keys are fallbacks
    for 401, 403, and 429.
    """
    try:
        cap = int(limit)
    except (TypeError, ValueError):
        cap = DEFAULT_IN_PROGRESS_PER_KEY
    ordered: list[str] = []
    seen: set[str] = set()
    for key in keys:
        if not key or key in seen:
            continue
        seen.add(key)
        ordered.append(key)
    eligible: list[tuple[str, int]] = []
    for key in ordered:
        try:
            count = int(counts.get(key, 0) or 0)
        except (TypeError, ValueError):
            count = 0
        if count < cap:
            eligible.append((key, count))
    if not eligible:
        return []
    size = len(ordered)
    current = (current_key or "").strip()
    start = ordered.index(current) if current in ordered else -1

    def rank(item: tuple[str, int]) -> tuple[int, int]:
        key, count = item
        index = ordered.index(key)
        if start < 0:
            rotation = index
        else:
            rotation = (index - start - 1) % size
        return (count, rotation)

    eligible.sort(key=rank)
    return [key for key, _ in eligible]


def clip_text(text: str, limit: int, *, keep_full: bool) -> str:
    """Truncate user-visible text. keep_full is only for a receipt that will be sent as an image."""
    body = text or ""
    if keep_full:
        return body
    try:
        cap = int(limit)
    except (TypeError, ValueError):
        cap = DEFAULT_RECEIPT_TRUNCATE_CHARS
    if cap <= 0 or len(body) <= cap:
        return body
    return body[:cap] + "\n…(过长已截断，全文见下方链接)"


def format_bytes(n: int) -> str:
    size = float(max(0, int(n or 0)))
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            if unit == "B":
                return f"{int(size)} {unit}"
            return f"{size:.2f} {unit}"
        size /= 1024
    return f"{size:.2f} GB"


def file_too_large_message(max_bytes: int) -> str:
    """User-facing cap message. Whole megabytes stay as '20MB'."""
    if max_bytes > 0 and max_bytes % (1024 * 1024) == 0:
        label = f"{max_bytes // (1024 * 1024)}MB"
    else:
        label = format_bytes(max_bytes)
    return f"文件超过 {label}，请使用图床或 WebUI 获取。"


def pull_limit_bytes(megabytes: Any) -> int | None:
    """Config megabytes → byte cap. 0, negative, or unparsable means no limit."""
    try:
        mb = int(megabytes)
    except (TypeError, ValueError):
        return None
    if mb <= 0:
        return None
    return mb * 1024 * 1024


def pull_progress_step_bytes(megabytes: Any, *, enabled: bool = True) -> int:
    """Bytes between chat-pull progress messages. 0 disables reporting."""
    if not enabled:
        return 0
    try:
        mb = int(megabytes)
    except (TypeError, ValueError):
        mb = DEFAULT_PULL_PROGRESS_MB
    if mb < 1:
        mb = DEFAULT_PULL_PROGRESS_MB
    return mb * 1024 * 1024


def agget_stall_message(seconds: float = AGGET_STALL_SECONDS) -> str:
    minutes = max(1, int(float(seconds) // 60))
    return f"拉取已中止：{minutes} 分钟没有新的下载进度。建议改用图床或 WebUI 获取。"


def format_pull_progress(short: str, name: str, loaded: int, total: int | None) -> str:
    label = (name or "").strip() or "文件"
    if total and total > 0:
        size = f"{format_bytes(loaded)} / {format_bytes(total)}"
    else:
        size = f"已下载 {format_bytes(loaded)}"
    if short:
        return f"任务编号 {short} 正在拉取 {label}：{size}"
    return f"正在拉取 {label}：{size}"


class PullProgress:
    """Fire once each time a chat pull crosses another `step` bytes.

    A known size below `step` never fires. Unknown size (0 / None) fires only
    after the download itself crosses `step`, so a smaller file stays silent.
    """

    def __init__(self, step: int, known_size: int | None = None) -> None:
        self.step = int(step or 0)
        known = int(known_size or 0)
        self.known = known if known > 0 else None
        if self.step > 0 and self.known is not None and self.known < self.step:
            self.step = 0
        self._next = self.step

    def marks(self, loaded: int) -> list[int]:
        if self.step <= 0:
            return []
        found: list[int] = []
        while loaded >= self._next:
            found.append(self._next)
            self._next += self.step
        return found


def files_error_kind(status_code: int | None, message: str, *, listing: bool) -> str:
    """Map an environment-files failure onto a fixed reply kind."""
    text = (message or "").lower()
    if status_code in (401, 403) or "http 401" in text or "http 403" in text:
        return "key"
    if status_code == 404 or "http 404" in text or "not_found" in text or "not found" in text:
        return "env" if listing else "file"
    if "timeout" in text or "timed out" in text or "超时" in text:
        return "timeout"
    return "other"


def fixed_files_message(kind: str) -> str:
    if kind == "key":
        return MSG_KEY_INVALID
    if kind == "env":
        return MSG_ENV_404
    if kind == "file":
        return MSG_FILE_MISSING
    if kind == "timeout":
        return MSG_PULL_TIMEOUT
    if kind == "empty":
        return MSG_LIST_EMPTY
    if kind == "large":
        return MSG_FILE_TOO_LARGE
    return ""


class ProgressThrottle:
    """Emit at most once per interval unless force=True (terminal events)."""

    def __init__(self, interval: float = UI_PULL_PROGRESS_INTERVAL) -> None:
        self.interval = interval
        self.last: float | None = None

    def allow(self, now: float, *, force: bool = False) -> bool:
        if force or self.last is None or (now - self.last) >= self.interval:
            self.last = now
            return True
        return False


def build_httpx_client_kwargs(
    *,
    timeout: httpx.Timeout | float,
    proxy: str = "",
    use_proxy: bool = False,
    headers: dict[str, str] | None = None,
    follow_redirects: bool = True,
) -> dict[str, Any]:
    """Plugin HTTP options. trust_env is off so an empty proxy really means direct.

    Gemini calls pass use_proxy=True. Pass follow_redirects=False for credential writes.
    """
    timeout_obj = timeout if isinstance(timeout, httpx.Timeout) else httpx.Timeout(timeout, connect=30.0)
    kwargs: dict[str, Any] = {
        "timeout": timeout_obj,
        "follow_redirects": bool(follow_redirects),
        "trust_env": False,
    }
    if headers:
        kwargs["headers"] = headers
    cleaned = (proxy or "").strip()
    if use_proxy and cleaned:
        kwargs["proxy"] = cleaned
    return kwargs


def normalize_environment_file_entry(item: dict[str, Any] | None) -> dict[str, Any]:
    """Normalize camelCase/snake_case environment file metadata for WebUI."""
    if not isinstance(item, dict):
        return {}
    raw_size = item.get("size_bytes")
    if raw_size is None:
        raw_size = item.get("sizeBytes")
    try:
        size_bytes = int(raw_size or 0)
    except (TypeError, ValueError):
        size_bytes = 0
    path = str(item.get("path") or "").strip()
    name = str(item.get("name") or "").strip()
    if not name and path:
        name = path.rstrip("/").split("/")[-1]
    ftype = str(item.get("type") or "").strip().lower()
    if not ftype:
        mime = str(item.get("mime_type") or item.get("mimeType") or "")
        if mime.endswith("directory") or path.endswith("/"):
            ftype = "directory"
        else:
            ftype = "file"
    if ftype in {"dir", "folder", "directory"}:
        ftype = "directory"
    else:
        ftype = "file"
    return {
        "name": name or path or "(unnamed)",
        "path": path or name,
        "type": ftype,
        "size_bytes": size_bytes,
        "mime_type": str(item.get("mime_type") or item.get("mimeType") or ""),
        "created": str(item.get("created") or item.get("create_time") or item.get("createTime") or ""),
        "modified": str(item.get("modified") or item.get("update_time") or item.get("updateTime") or ""),
    }


def is_storage_quota_error(resp: httpx.Response | None) -> bool:
    if resp is None or resp.status_code != 429:
        return False
    text = (resp.text or "").lower()
    return any(marker in text for marker in STORAGE_QUOTA_MARKERS)


class GeminiClientError(Exception):
    """User-facing API/client error (message is Chinese)."""

    def __init__(self, message: str = "", *, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class GeminiFileTooLargeError(GeminiClientError):
    """Chat/UI pull exceeded the configured byte cap."""


class GeminiPullCancelled(GeminiClientError):
    """Caller cancelled an in-flight environment file pull."""


class GeminiFileTimeoutError(GeminiClientError):
    """Environment file pull exceeded its deadline and was aborted."""


class GeminiSubmitTimeoutError(GeminiClientError):
    """Submit timed out after the request may already have reached Google."""


class GeminiRetrieveQueryError(GeminiClientError):
    """Retrieve GET timed out / network / gateway failure while querying interaction."""


def unwrap_interaction(payload: Any) -> dict[str, Any]:
    """Normalize {id,...} or {data:{id,...}} or {interaction:{id,...}}."""
    if not isinstance(payload, dict):
        return {}
    for key in ("data", "interaction"):
        inner = payload.get(key)
        if isinstance(inner, dict) and (
            inner.get("id") or inner.get("environment_id") or inner.get("status")
        ):
            return inner
    return payload


def extract_output_text(data: dict[str, Any]) -> str:
    """REST responses often omit SDK-only output_text; fall back to steps."""
    text = data.get("output_text")
    if isinstance(text, str) and text.strip():
        return text
    steps = data.get("steps") or []
    if not isinstance(steps, list):
        return ""
    for step in reversed(steps):
        if not isinstance(step, dict):
            continue
        if step.get("type") != "model_output":
            continue
        content = step.get("content")
        parts: list[str] = []
        if isinstance(content, str):
            parts.append(content)
        elif isinstance(content, list):
            for item in content:
                if isinstance(item, str):
                    parts.append(item)
                elif isinstance(item, dict) and item.get("text"):
                    parts.append(str(item["text"]))
        if parts:
            return "\n".join(parts)
    return ""


def summarize_steps(data: dict[str, Any], *, cap: int = 20) -> str:
    steps = data.get("steps") or []
    if not isinstance(steps, list) or not steps:
        return "(无 steps)"
    lines: list[str] = []
    for i, step in enumerate(steps):
        if i >= cap:
            lines.append(f"... 另有 {len(steps) - cap} 步未列出")
            break
        if not isinstance(step, dict):
            lines.append(f"- step[{i}]: {type(step).__name__}")
            continue
        stype = step.get("type") or "unknown"
        extra = ""
        if stype == "model_output":
            extra = " (模型输出)"
        elif "code" in stype:
            extra = " (代码执行)"
        elif "function" in stype or "tool" in stype:
            extra = " (工具)"
        lines.append(f"- [{i}] {stype}{extra}")
    return "\n".join(lines)


def sandbox_target_from_path(local_path: str) -> str:
    """target = /workspace/<basename> unless path already looks like a sandbox path."""
    raw = (local_path or "").strip().replace("\\", "/")
    if not raw:
        return "/workspace/unnamed"
    if raw.startswith(("/workspace/", ".agents/", "/home/", "/tmp/")):
        return raw
    name = Path(raw).name or "unnamed"
    return f"/workspace/{name}"


def is_reserved_upload_token_target(target: str) -> bool:
    """True when a source target is the old plaintext token file, after path cleanup."""
    text = (target or "").strip().replace("\\", "/")
    while "//" in text:
        text = text.replace("//", "/")
    if not text.startswith("/") and not text.startswith("."):
        text = f"/workspace/{Path(text).name}"
    parts: list[str] = []
    for part in text.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            return False
        parts.append(part)
    return "/".join(parts) == "workspace/upload.token"


def webhook_upload_host(url: str) -> str:
    """HTTPS host for the image-host webhook. Errors never include the raw URL."""
    text = url or ""
    if not text.strip() or any(ord(ch) < 32 or ord(ch) == 127 for ch in text):
        raise GeminiClientError("图床上传地址无效。")
    try:
        parsed = urlparse(text.strip())
        port = parsed.port
    except ValueError:
        raise GeminiClientError("图床上传地址无效。") from None
    if (parsed.scheme or "").lower() != "https":
        raise GeminiClientError("图床上传地址无效。")
    if parsed.username or parsed.password:
        raise GeminiClientError("图床上传地址无效。")
    host = parsed.hostname or ""
    if (
        not host
        or "*" in host
        or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in host)
    ):
        raise GeminiClientError("图床上传地址无效。")
    if port is not None and not 1 <= port <= 65535:
        raise GeminiClientError("图床上传地址无效。")
    return host


def image_host_network(host: str, credential_id: str = IMAGE_HOST_CREDENTIAL_ID) -> dict[str, Any]:
    """Allow all egress, and inject the bearer credential only on the upload host."""
    return {
        "allowlist": [
            {"domain": host, "credential": credential_id},
            {"domain": "*"},
        ]
    }


def build_upload_instruction(
    *,
    names: list[str],
    original_names: list[str],
    webhook: str,
    public_base: str,
    prefix: str,
) -> str:
    """Prompt text for sandbox uploads. The token is not included."""
    mapping = ", ".join(
        f"{orig} -> {stamped}" for orig, stamped in zip(original_names, names)
    )
    return (
        "\n\n【文件上传要求】任务完成后，将以下文件上传到图床："
        + ", ".join(names)
        + f"。原始文件名与上传文件名对应：{mapping}。"
        f"上传接口：{webhook}；上传目录：{prefix}/；"
        f"公网基础地址：{public_base.rstrip('/')}。"
        "必须使用上述带时间戳前缀的文件名上传，禁止使用未加前缀的原始文件名，避免覆盖历史文件。"
        "向该上传接口 POST 时不要设置 Authorization，平台会在请求离开沙盒时注入。"
        "不要读取 /workspace/upload.token 或任何 Token 文件。"
        "不要在命令输出、文件或回执里打印请求头。"
        "文件后缀以调用方指定为准；如需上传大包，建议调用方指定 .tar.gz。"
        "上传后用 GET 验证公网文件 URL 返回 200，并在最终回执中列出每个文件的公网 URL。"
    )


def resolve_model(raw: str | None) -> str:
    """Return a concrete model id, or empty string to omit agent_config.model."""
    model = (raw or "").strip()
    if model.lower() in AUTO_MODEL_ALIASES:
        return ""
    return model


def resolve_agent(raw: str | None) -> tuple[str, str]:
    """Return (agent id, warning) for the Interactions `agent` field.

    Google 更新沙盒型号后只需改配置，不用改代码。空值回退默认型号；
    误填 gemini-* 模型名时 Interactions API 会整请求 400，这里回退默认型号
    并给出警告，让任务继续可跑。
    """
    agent = (raw or "").strip()
    if not agent:
        return DEFAULT_AGENT, ""
    if agent.lower().startswith(GEMINI_MODEL_PREFIX):
        return DEFAULT_AGENT, (
            f"sandbox_agent 填的是 Gemini 模型名（{agent}），不是 Antigravity 沙盒型号，"
            f"已按默认 {DEFAULT_AGENT} 提交；底层模型请改「接入与模型」里的底层模型。"
        )
    return agent, ""


def build_image_input_parts(images: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    """把图片负载规范成 Interactions 的 input image 分节。

    每一项是 {"data": <base64 字符串>, "mime_type": "image/png"}。
    官方 Interactions API 只接受 text 和 image 输入，图片必须是 inline base64。
    续接（previous_interaction_id）同样接受——这是往已有沙盒会话传图的唯一
    可靠通道：Files PUT 目前服务端落 0 字节，environment_id + sources 会 400。
    """
    parts: list[dict[str, Any]] = []
    for image in images or []:
        if not isinstance(image, dict):
            continue
        data = str(image.get("data") or "").strip()
        if not data:
            continue
        mime = str(image.get("mime_type") or image.get("mime") or "").strip()
        parts.append(
            {
                "type": "image",
                "mime_type": mime or "image/png",
                "data": data,
            }
        )
    return parts


class GeminiSandboxClient:
    def __init__(
        self,
        *,
        api_key: str = "",
        api_keys: list[str] | None = None,
        default_model: str = "auto",
        agent: str = DEFAULT_AGENT,
        submit_background: bool = True,
        max_total_tokens: int = 0,
        proxy: str = "",
        system_instruction: str = "",
    ) -> None:
        raw_keys = list(api_keys or [])
        if api_key:
            raw_keys.append(api_key)
        self.api_keys = list(
            dict.fromkeys(str(key).strip() for key in raw_keys if str(key).strip())
        )
        self.api_key = self.api_keys[0] if self.api_keys else ""
        self.default_model = resolve_model(default_model)
        self.agent, self.agent_warning = resolve_agent(agent)
        self.submit_background = bool(submit_background)
        try:
            self.max_total_tokens = int(max_total_tokens or 0)
        except (TypeError, ValueError):
            self.max_total_tokens = 0
        self.proxy = (proxy or "").strip()
        self.system_instruction = (system_instruction or "").strip()

    @property
    def model_label(self) -> str:
        if self.default_model:
            return self.default_model
        return "auto (omit agent_config.model)"

    @property
    def agent_label(self) -> str:
        return self.agent or DEFAULT_AGENT

    def _client_kwargs(
        self,
        timeout: float,
        api_key: str | None = None,
        *,
        content_type: str | None = "application/json",
        follow_redirects: bool = True,
    ) -> dict[str, Any]:
        headers = {
            "x-goog-api-key": api_key or self.api_key,
            "Api-Revision": API_REVISION,
        }
        if content_type:
            headers["Content-Type"] = content_type
        return build_httpx_client_kwargs(
            timeout=httpx.Timeout(timeout, connect=30.0),
            proxy=self.proxy,
            use_proxy=True,
            headers=headers,
            follow_redirects=follow_redirects,
        )

    def require_api_key(self) -> None:
        if not self.api_keys:
            raise GeminiClientError("未配置 Gemini API Key。请在插件设置「接入与模型」中填写。")

    def _agent_config(self) -> dict[str, Any] | None:
        cfg: dict[str, Any] = {"type": "antigravity"}
        if self.default_model:
            cfg["model"] = self.default_model
        if self.max_total_tokens and self.max_total_tokens > 0:
            cfg["max_total_tokens"] = self.max_total_tokens
        # Official (2026-09-08): omit agent_config to default to gemini-3.8-flash.
        if "model" not in cfg and "max_total_tokens" not in cfg:
            return None
        return cfg

    def build_environment(
        self,
        *,
        new_sandbox: bool,
        sandbox_id: str | None,
        sources: list[dict[str, Any]] | None,
        network: dict[str, Any] | None = None,
    ) -> str | dict[str, Any]:
        sources = sources or []
        net = network if isinstance(network, dict) and network else None
        if new_sandbox:
            if not sources and net is None:
                return "remote"
            env: dict[str, Any] = {"type": "remote"}
            if sources:
                env["sources"] = sources
            if net is not None:
                env["network"] = net
            return env
        env_id = (sandbox_id or "").strip()
        if not env_id:
            raise GeminiClientError(
                "new_sandbox=false 时必须提供 sandbox_id（environment_id）以复用沙盒。"
            )
        if not sources and net is None:
            return env_id
        # Official EnvironmentConfig.environment_id updates an existing env.
        env = {"type": "remote", "environment_id": env_id}
        if sources:
            env["sources"] = sources
        if net is not None:
            env["network"] = net
        return env

    def build_sources_from_files(
        self,
        file_paths: str | None,
        file_contents: str | None,
    ) -> list[dict[str, Any]]:
        sources: list[dict[str, Any]] = []
        total = 0

        def _add_inline(target: str, content: str, encoding: str | None = None) -> None:
            nonlocal total
            if encoding == "base64":
                # 只解码一次：非法 base64 按原长度计，异常不向上抛，
                # 由随后的官方限制检查决定是否拒绝。
                try:
                    raw_len = len(base64.b64decode(content or "", validate=False))
                except Exception:
                    raw_len = len(content or "")
            else:
                raw_len = len(content.encode("utf-8"))
            if raw_len > INLINE_PER_FILE_LIMIT:
                raise GeminiClientError(
                    f"内联文件超过官方限制 1MB/文件: {target} ({raw_len} bytes)"
                )
            if total + raw_len > INLINE_TOTAL_LIMIT:
                raise GeminiClientError("内联文件合计超过官方限制 2MB。请减少附件。")
            total += raw_len
            item: dict[str, Any] = {
                "type": "inline",
                "target": target,
                "content": content,
            }
            if encoding:
                item["encoding"] = encoding
            sources.append(item)

        if file_paths:
            for piece in str(file_paths).split(","):
                local = piece.strip()
                if not local:
                    continue
                if is_reserved_upload_token_target(sandbox_target_from_path(local)):
                    continue
                path = Path(local).expanduser()
                if not path.is_file():
                    raise GeminiClientError(f"本地文件不存在或不是文件: {local}")
                if not is_safe_local_file_path(path):
                    raise GeminiClientError(f"安全限制：禁止读取受保护的文件路径: {local}")
                size = path.stat().st_size
                if size > INLINE_PER_FILE_LIMIT:
                    raise GeminiClientError(
                        f"本地文件超过官方 inline 1MB 限制: {local} ({size} bytes)"
                    )
                data = path.read_bytes()
                target = sandbox_target_from_path(local)
                try:
                    text = data.decode("utf-8")
                    _add_inline(target, text, encoding=None)
                except UnicodeDecodeError:
                    # REST EnvironmentConfig documents optional encoding=base64.
                    # agent-environment tutorial describes inline as raw text;
                    # binary is sent as base64 and documented in MODEL.md.
                    b64 = base64.b64encode(data).decode("ascii")
                    _add_inline(target, b64, encoding="base64")

        if file_contents:
            raw = str(file_contents).strip()
            if raw:
                try:
                    parsed = json.loads(raw)
                except json.JSONDecodeError as e:
                    raise GeminiClientError(f"file_contents 不是合法 JSON 列表: {e}") from e
                if not isinstance(parsed, list):
                    raise GeminiClientError(
                        "file_contents 必须是 JSON 列表，例如 "
                        '[{"target":"/workspace/a.txt","content":"..."}]'
                    )
                for item in parsed:
                    if not isinstance(item, dict):
                        raise GeminiClientError("file_contents 列表项必须是对象")
                    target = str(item.get("target") or "").strip()
                    content = item.get("content")
                    if not target:
                        raise GeminiClientError("file_contents 项缺少 target")
                    if content is None:
                        raise GeminiClientError(f"file_contents 项缺少 content: {target}")
                    encoding = item.get("encoding")
                    enc = str(encoding).strip() if encoding else None
                    if not target.startswith("/") and not target.startswith("."):
                        target = f"/workspace/{Path(target).name}"
                    if is_reserved_upload_token_target(target):
                        continue
                    _add_inline(target, str(content), encoding=enc)

        return sources

    def build_create_payload(
        self,
        *,
        prompt: str,
        new_sandbox: bool,
        sandbox_id: str | None,
        new_session: bool,
        previous_task_id: str | None,
        sources: list[dict[str, Any]],
        background: bool | None = None,
        network: dict[str, Any] | None = None,
        images: list[dict[str, Any]] | None = None,
        system_instruction: str | None = None,
    ) -> dict[str, Any]:
        prompt = (prompt or "").strip()
        if not prompt:
            raise GeminiClientError("prompt 不能为空。")
        if sources and not new_sandbox:
            # 2026-10-07 实测：environment_id + sources 组合 Google 一律 400
            # invalid_request（与 new_session 无关）。往已有沙盒传图请走 images
            # 多模态 input；传文件只能走 Files PUT（当前服务端落 0 字节，见
            # _put_continue_uploads 的回读校验）。
            raise GeminiClientError(
                "复用已有沙盒（environment_id）时不能携带 sources，"
                "Google 将返回 400 invalid_request。"
            )
        env = self.build_environment(
            new_sandbox=new_sandbox,
            sandbox_id=sandbox_id,
            sources=sources,
            network=network,
        )
        # 有图片时 input 用 Content 数组：text 分节 + image 分节（inline base64）。
        # 无图片时保持纯字符串，行为与旧版本一致。
        image_parts = build_image_input_parts(images)
        payload: dict[str, Any] = {
            "agent": self.agent or DEFAULT_AGENT,
            "input": (
                [{"type": "text", "text": prompt}, *image_parts]
                if image_parts
                else prompt
            ),
            "environment": env,
        }
        inst = (
            self.system_instruction
            if system_instruction is None
            else str(system_instruction or "")
        ).strip()
        if inst:
            payload["system_instruction"] = inst
        agent_config = self._agent_config()
        if agent_config:
            payload["agent_config"] = agent_config
        bg = self.submit_background if background is None else bool(background)
        if bg:
            payload["background"] = True
            # background 任务必须落库，否则后续按 id 查询/续接时背面链路取不到
            # 这条交互。仅 09 沙盒上没配 store 时会表现为取回 504 / 查不到。
            payload["store"] = True
        if not new_session:
            prev = (previous_task_id or "").strip()
            if not prev:
                raise GeminiClientError(
                    "new_session=false 时必须提供 previous_task_id"
                    "（previous_interaction_id）以延续对话。"
                )
            if sources:
                raise GeminiClientError(
                    "延续会话（previous_interaction_id）时会话上下文与环境绑定，"
                    "不允许在请求中携带 sources 增量挂载文件，否则 Google 将返回 400 invalid_request。"
                )
            payload["previous_interaction_id"] = prev
        return payload

    @staticmethod
    def _credential_failure(
        stage: str,
        credential_id: str,
        status: int | None,
    ) -> GeminiClientError:
        if status is None:
            logger.warning(f"凭据{stage}失败 id={credential_id} 超时或网络错误")
            return GeminiClientError(f"凭据{stage}失败: id={credential_id} 超时或网络错误")
        logger.warning(f"凭据{stage}失败 id={credential_id} HTTP {status}")
        return GeminiClientError(f"凭据{stage}失败: id={credential_id} HTTP {status}")

    @staticmethod
    def _credential_code_is_aborted(resp: httpx.Response) -> bool:
        try:
            payload = resp.json()
        except Exception:
            return False
        if not isinstance(payload, dict):
            return False
        err = payload.get("error")
        if not isinstance(err, dict):
            return False
        return err.get("code") == "aborted"

    @staticmethod
    def _require_credential_json(resp: httpx.Response, *, stage: str, credential_id: str) -> None:
        try:
            payload = resp.json()
        except Exception:
            raise GeminiSandboxClient._credential_failure(
                stage, credential_id, resp.status_code
            ) from None
        if not isinstance(payload, dict):
            raise GeminiSandboxClient._credential_failure(
                stage, credential_id, resp.status_code
            ) from None

    async def ensure_bearer_credential(self, api_key: str, credential_id: str, token: str) -> None:
        """Create or update a project bearer credential. Errors omit secrets and response bodies."""
        key = (api_key or "").strip()
        if not key:
            raise GeminiClientError("凭据准备失败: API Key 为空。")
        cred_id = (credential_id or "").strip()
        if not cred_id:
            raise GeminiClientError("凭据准备失败: 凭据 ID 为空。")
        if not (token or "").strip():
            raise GeminiClientError("凭据准备失败: Token 为空。")
        create_body = {
            "id": cred_id,
            "type": "bearer_token",
            "token": token,
            "header_name": "Authorization",
            "prefix": "Bearer",
        }
        patch_body = {
            "type": "bearer_token",
            "token": token,
            "header_name": "Authorization",
            "prefix": "Bearer",
        }
        patch_url = f"{GEMINI_CREDENTIALS_URL}/{quote(cred_id, safe='')}"
        stage = "创建"
        try:
            async with httpx.AsyncClient(
                **self._client_kwargs(CREDENTIAL_TIMEOUT, key, follow_redirects=False)
            ) as client:
                resp = await client.post(GEMINI_CREDENTIALS_URL, json=create_body)
                if resp.status_code in (200, 201):
                    self._require_credential_json(resp, stage="创建", credential_id=cred_id)
                    logger.info(f"凭据已创建 id={cred_id} HTTP {resp.status_code}")
                    return
                if resp.status_code == 409 and self._credential_code_is_aborted(resp):
                    logger.info(f"凭据已存在，改为更新 id={cred_id} HTTP 409")
                    stage = "更新"
                    resp = await client.patch(patch_url, json=patch_body)
                    if resp.status_code in (200, 201):
                        self._require_credential_json(resp, stage="更新", credential_id=cred_id)
                        logger.info(f"凭据已更新 id={cred_id} HTTP {resp.status_code}")
                        return
                    raise self._credential_failure("更新", cred_id, resp.status_code) from None
                raise self._credential_failure("创建", cred_id, resp.status_code) from None
        except GeminiClientError:
            raise
        except httpx.TimeoutException:
            raise self._credential_failure(stage, cred_id, None) from None
        except httpx.HTTPError:
            raise self._credential_failure(stage, cred_id, None) from None

    async def ensure_credentials_for_keys(
        self,
        keys: list[str],
        credential_id: str,
        token: str,
    ) -> list[str]:
        """Keep keys whose credential write succeeded, in the original order."""
        ready: list[str] = []
        last_error: GeminiClientError | None = None
        for key in keys:
            if not str(key or "").strip():
                last_error = GeminiClientError("凭据准备失败: API Key 为空。")
                continue
            try:
                await self.ensure_bearer_credential(key, credential_id, token)
            except GeminiClientError as exc:
                last_error = exc
                logger.warning(f"凭据准备未使用该 Key: {exc}")
                continue
            ready.append(key)
        if ready:
            return ready
        if last_error is not None:
            raise last_error
        raise GeminiClientError("凭据准备失败: 没有可用的 API Key。")

    async def _post_interaction(self, payload: dict[str, Any], api_key: str) -> httpx.Response:
        async with httpx.AsyncClient(**self._client_kwargs(SUBMIT_TIMEOUT, api_key)) as client:
            try:
                return await client.post(GEMINI_INTERACTIONS_URL, json=payload)
            except httpx.TimeoutException as e:
                raise GeminiSubmitTimeoutError(
                    f"提交等待超过 {int(SUBMIT_TIMEOUT)} 秒；请求可能已经被 Google 接收，"
                    "后台任务也可能已经创建并继续执行，但本次未取得 task_id 和 sandbox_id。"
                ) from e
            except httpx.HTTPError as e:
                raise GeminiClientError(f"提交网络错误: {e}") from e

    async def create_interaction(
        self,
        payload: dict[str, Any],
        *,
        api_key: str | None = None,
        candidate_keys: list[str] | None = None,
        on_storage_quota: OnStorageQuota | None = None,
    ) -> tuple[dict[str, Any], str]:
        self.require_api_key()
        logger.info("提交沙盒任务：Gemini Interactions API")
        if api_key:
            keys_to_try = [api_key]
        elif candidate_keys is not None:
            keys_to_try = [key for key in candidate_keys if key]
        else:
            keys_to_try = list(self.api_keys)
        if not keys_to_try:
            raise GeminiClientError(MSG_NO_CAPACITY)
        resp: httpx.Response | None = None
        used_key = keys_to_try[0]
        for index, key in enumerate(keys_to_try):
            used_key = key
            storage_retried = False
            while True:
                resp = await self._post_interaction(payload, key)
                if (
                    is_storage_quota_error(resp)
                    and on_storage_quota is not None
                    and not storage_retried
                ):
                    preview = self._http_error_body_preview(resp)
                    logger.warning(
                        f"Gemini Key #{index + 1} 环境存储配额耗尽，尝试回收后用同一把 Key 重试。"
                        f" 响应内容: {preview}"
                    )
                    storage_retried = True
                    deleted = 0
                    try:
                        deleted = int(await on_storage_quota(key) or 0)
                    except Exception as e:
                        logger.warning(f"环境存储配额回收失败: {e}")
                    if deleted > 0:
                        logger.warning(
                            f"Gemini Key #{index + 1} 已回收 {deleted} 个环境，重试提交"
                        )
                        continue
                    logger.warning(
                        f"Gemini Key #{index + 1} 回收了 0 个环境，无法靠回收解除存储配额"
                    )
                break
            if api_key:
                break
            if resp.status_code not in {401, 403, 429} or index == len(keys_to_try) - 1:
                break
            logger.warning(
                f"Gemini Key #{index + 1} 提交返回 HTTP {resp.status_code}，"
                f"切换下一个备用 Key。响应内容: {self._http_error_body_preview(resp)}"
            )
        if resp is None:
            raise GeminiClientError("没有可用的 Gemini API Key。")
        return self._parse_json_response(resp, action="提交任务"), used_key

    async def get_interaction(
        self, task_id: str, *, api_key: str | None = None
    ) -> dict[str, Any]:
        """查询一次交互。短超时 + 原地重试，避免 09 沙盒偶发网关失败直接判负。

        重试是安全的：任务状态存在 Google 侧，与本次连接无关，重试只是再探一次。
        """
        self.require_api_key()
        task_id = (task_id or "").strip()
        if not task_id:
            raise GeminiClientError("task_id 不能为空。")
        encoded = quote(task_id, safe="")
        url = f"{GEMINI_INTERACTIONS_URL}/{encoded}"
        target_key = api_key or (self.api_keys[0] if self.api_keys else None)
        if not target_key:
            raise GeminiClientError("没有可用的 Gemini API Key。")
        attempts = 1 + max(0, int(RETRIEVE_GET_RETRIES))
        last_query_error: GeminiRetrieveQueryError | None = None
        for attempt in range(attempts):
            retrying = attempt + 1 < attempts
            async with httpx.AsyncClient(
                **self._client_kwargs(RETRIEVE_GET_TIMEOUT, target_key)
            ) as client:
                try:
                    resp = await client.get(url)
                except httpx.TimeoutException as e:
                    last_query_error = GeminiRetrieveQueryError(
                        "查询任务超时或网络错误（可能仍在跑）"
                    )
                    if retrying:
                        logger.warning(
                            f"查询任务 {attempt + 1}/{attempts} 超时"
                            f"（>{int(RETRIEVE_GET_TIMEOUT)}s），原地重试一次"
                        )
                        continue
                    raise last_query_error from e
                except httpx.HTTPError as e:
                    detail = str(e).strip()
                    # Empty httpx messages used to surface as bare "查询任务网络错误: "
                    last_query_error = GeminiRetrieveQueryError(
                        "查询任务超时或网络错误（可能仍在跑）"
                        + (f": {detail}" if detail else "")
                    )
                    if retrying:
                        logger.warning(
                            f"查询任务 {attempt + 1}/{attempts} 网络错误，原地重试一次: {detail}"
                        )
                        continue
                    raise last_query_error from e
            if self._is_retrieve_query_gateway_failure(resp):
                last_query_error = GeminiRetrieveQueryError(
                    "查询任务超时或网络错误（可能仍在跑）"
                )
                preview = self._http_error_body_preview(resp)
                if retrying:
                    logger.warning(
                        f"查询任务 {attempt + 1}/{attempts} 命中网关失败"
                        f"（HTTP {resp.status_code}），原地重试一次: {preview}"
                    )
                    continue
                logger.warning(
                    f"查询任务 {attempt + 1}/{attempts} 命中网关失败"
                    f"（HTTP {resp.status_code}），已用尽重试: {preview}"
                )
                raise last_query_error
            return self._parse_json_response(resp, action="查询任务")
        # 循环只会在 raise 时退出；兜底以防 attempts 计算异常
        if last_query_error is not None:
            raise last_query_error
        raise GeminiRetrieveQueryError("查询任务超时或网络错误（可能仍在跑）")

    @staticmethod
    def _is_retrieve_query_gateway_failure(resp: httpx.Response) -> bool:
        """Transient poll failures: HTTP 500/504, or deadline_exceeded.

        500 here is Google's ``Internal error encountered`` / ``api_error`` on
        interaction GET. The task state lives server-side, so the poll can be
        retried. A 200 body may quote the same words and must not match.
        """
        status = resp.status_code
        body = (resp.text or "").lower()
        if status in (500, 504):
            return True
        # Only on error responses — a 200 body may quote these strings (e.g. agent
        # edited this plugin's source) and must not be treated as a gateway failure.
        if status >= 400 and (
            "deadline_exceeded" in body or "deadline exceeded" in body
        ):
            return True
        # Empty or opaque gateway bodies on 502/503 often mean upstream hang.
        if status in (502, 503) and (
            not body.strip()
            or "gateway" in body
            or "timeout" in body
            or "timed out" in body
        ):
            return True
        return False

    async def get_interaction_status(
        self, task_id: str, *, api_key: str | None = None
    ) -> str:
        """只取交互状态文本。响应 id 必须与请求一致，避免把别的交互当成本条。"""
        data = await self.get_interaction(task_id, api_key=api_key)
        returned = str(data.get("id") or "").strip()
        if returned and returned != task_id.strip():
            raise GeminiClientError("交互响应 id 与请求不一致。")
        status = str(data.get("status") or "").strip().lower()
        if not status:
            raise GeminiClientError("交互响应缺少 status 字段。")
        return status

    async def cancel_interaction(
        self, task_id: str, *, api_key: str | None = None
    ) -> dict[str, Any]:
        """停止运行中的单条交互。

        官方提供 POST /v1beta/interactions/{id}/cancel；若网关不支持（返回 404/405/501），
        兼容回退至 DELETE /v1beta/interactions/{id} 直接停止并移除运行中交互。
        """
        self.require_api_key()
        task_id = (task_id or "").strip()
        if not task_id:
            raise GeminiClientError("task_id 不能为空。")
        if ".." in task_id or "\x00" in task_id:
            raise GeminiClientError("task_id 含非法路径字符。")
        target_key = api_key or (self.api_keys[0] if self.api_keys else None)
        if not target_key:
            raise GeminiClientError("没有可用的 Gemini API Key。")
        encoded = quote(task_id, safe="")
        cancel_url = f"{GEMINI_INTERACTIONS_URL}/{encoded}/cancel"
        delete_url = f"{GEMINI_INTERACTIONS_URL}/{encoded}"
        async with httpx.AsyncClient(
            **self._client_kwargs(RETRIEVE_GET_TIMEOUT, target_key)
        ) as client:
            try:
                resp = await client.post(cancel_url)
                if resp.status_code in (404, 405, 501):
                    del_resp = await client.delete(delete_url)
                    if del_resp.status_code < 400:
                        return {"id": task_id, "status": "cancelled"}
                    raise GeminiClientError(
                        self._format_http_error(del_resp, "停止任务"),
                        status_code=del_resp.status_code,
                    )
            except GeminiClientError:
                raise
            except httpx.TimeoutException as e:
                raise GeminiClientError("停止任务超时。") from e
            except httpx.HTTPError as e:
                raise GeminiClientError(f"停止任务网络错误: {e}") from e
        if resp.status_code >= 400:
            raise GeminiClientError(
                self._format_http_error(resp, "停止任务"),
                status_code=resp.status_code,
            )
        try:
            payload = resp.json() if (resp.text or "").strip() else {}
        except Exception:
            payload = {}
        data = unwrap_interaction(payload)
        if not isinstance(data, dict) or not data:
            return {"id": task_id, "status": "cancelled"}
        result = dict(data)
        if not str(result.get("id") or "").strip():
            result["id"] = task_id
        if not str(result.get("status") or "").strip():
            result["status"] = "cancelled"
        return result

    async def delete_interaction(
        self, task_id: str, *, api_key: str | None = None
    ) -> None:
        """删除单条交互（WebUI 删除会话）。

        官方提供 DELETE /v1beta/interactions/{id}。固定显式 Key，不轮换；
        404 说明远端已不存在，交由上层决定是否只清本地。
        """
        self.require_api_key()
        task_id = (task_id or "").strip()
        if not task_id:
            raise GeminiClientError("task_id 不能为空。")
        if ".." in task_id or "\x00" in task_id:
            raise GeminiClientError("task_id 含非法路径字符。")
        target_key = api_key or (self.api_keys[0] if self.api_keys else None)
        if not target_key:
            raise GeminiClientError("没有可用的 Gemini API Key。")
        url = f"{GEMINI_INTERACTIONS_URL}/{quote(task_id, safe='')}"
        async with httpx.AsyncClient(
            **self._client_kwargs(RETRIEVE_GET_TIMEOUT, target_key)
        ) as client:
            try:
                resp = await client.delete(url)
            except httpx.TimeoutException as e:
                raise GeminiClientError("删除会话超时。") from e
            except httpx.HTTPError as e:
                raise GeminiClientError(f"删除会话网络错误: {e}") from e
        if resp.status_code >= 400:
            raise GeminiClientError(
                self._format_http_error(resp, "删除会话"),
                status_code=resp.status_code,
            )

    async def get_environment(
        self, env_id: str, *, api_key: str | None = None
    ) -> dict[str, Any]:
        """查询单个环境，不访问文件列表或解包交互响应。"""
        self.require_api_key()
        env_id = environment_id_of({"id": env_id})
        if not env_id:
            raise GeminiClientError("environment_id 不能为空。")
        if ".." in env_id or "\x00" in env_id:
            raise GeminiClientError("environment_id 含非法路径字符。")
        target_key = api_key or (self.api_keys[0] if self.api_keys else None)
        if not target_key:
            raise GeminiClientError("没有可用的 Gemini API Key。")
        url = f"{GEMINI_ENVIRONMENTS_URL}/{quote(env_id, safe='')}"
        async with httpx.AsyncClient(
            **self._client_kwargs(ENV_LIST_TIMEOUT, target_key)
        ) as client:
            try:
                resp = await client.get(url)
            except httpx.TimeoutException as e:
                raise GeminiClientError("查询沙盒环境超时。") from e
            except httpx.HTTPError as e:
                raise GeminiClientError(f"查询沙盒环境网络错误: {e}") from e
        if resp.status_code >= 400:
            raise GeminiClientError(
                self._format_http_error(resp, "查询沙盒环境"),
                status_code=resp.status_code,
            )
        try:
            payload = resp.json()
        except ValueError as e:
            raise GeminiClientError("查询沙盒环境返回的不是 JSON。") from e
        if not isinstance(payload, dict):
            raise GeminiClientError("查询沙盒环境响应格式无法解析。")
        if environment_id_of(payload) != env_id:
            raise GeminiClientError("查询沙盒环境响应的 environment_id 缺失或不匹配。")
        return payload

    async def list_environments(self, *, api_key: str | None = None) -> list[dict[str, Any]]:
        self.require_api_key()
        target_key = api_key or (self.api_keys[0] if self.api_keys else None)
        if not target_key:
            raise GeminiClientError("没有可用的 Gemini API Key。")
        environments: list[dict[str, Any]] = []
        page_token = ""
        async with httpx.AsyncClient(
            **self._client_kwargs(ENV_LIST_TIMEOUT, target_key)
        ) as client:
            while True:
                params: dict[str, Any] = {"pageSize": 1000}
                if page_token:
                    params["pageToken"] = page_token
                try:
                    resp = await client.get(GEMINI_ENVIRONMENTS_URL, params=params)
                except httpx.HTTPError as e:
                    raise GeminiClientError(f"列出沙盒环境网络错误: {e}") from e
                if resp.status_code >= 400:
                    raise GeminiClientError(self._format_http_error(resp, "列出沙盒环境"))
                try:
                    payload = resp.json()
                except Exception as e:
                    snippet = (resp.text or "")[:500]
                    raise GeminiClientError(
                        f"列出沙盒环境返回的不是 JSON: {e}; body={snippet}"
                    ) from e
                if not isinstance(payload, dict):
                    raise GeminiClientError("列出沙盒环境响应格式无法解析。")
                batch = payload.get("environments") or []
                if isinstance(batch, list):
                    environments.extend(item for item in batch if isinstance(item, dict))
                page_token = str(
                    payload.get("next_page_token") or payload.get("nextPageToken") or ""
                ).strip()
                if not page_token:
                    break
        return environments

    async def delete_environment(self, env_id: str, *, api_key: str | None = None) -> None:
        self.require_api_key()
        env_id = environment_id_of({"id": env_id}) or (env_id or "").strip()
        if not env_id:
            raise GeminiClientError("environment_id 不能为空。")
        if ".." in env_id or "\x00" in env_id:
            raise GeminiClientError("environment_id 含非法路径字符。")
        target_key = api_key or (self.api_keys[0] if self.api_keys else None)
        if not target_key:
            raise GeminiClientError("没有可用的 Gemini API Key。")
        encoded = quote(env_id, safe="")
        url = f"{GEMINI_ENVIRONMENTS_URL}/{encoded}"
        async with httpx.AsyncClient(
            **self._client_kwargs(ENV_DELETE_TIMEOUT, target_key)
        ) as client:
            try:
                resp = await client.delete(url)
            except httpx.HTTPError as e:
                raise GeminiClientError(f"删除沙盒环境网络错误: {e}") from e
        if resp.status_code >= 400:
            raise GeminiClientError(self._format_http_error(resp, "删除沙盒环境"))


    async def list_environment_files(
        self,
        env_id: str,
        path: str = "",
        *,
        recursive: bool = True,
        page_size: int = 1000,
        api_key: str | None = None,
    ) -> list[dict[str, Any]]:
        """List files under an environment path (Environments Files API)."""
        self.require_api_key()
        env_id = environment_id_of({"id": env_id}) or (env_id or "").strip()
        if not env_id:
            raise GeminiClientError("environment_id 不能为空。")
        if ".." in env_id or "\x00" in env_id:
            raise GeminiClientError("environment_id 含非法路径字符。")
        target_key = api_key or (self.api_keys[0] if self.api_keys else None)
        if not target_key:
            raise GeminiClientError("没有可用的 Gemini API Key。")
        rel = normalize_environment_file_path(path, default="")
        encoded_env = quote(env_id, safe="")
        encoded_path = encode_environment_file_path(rel)
        if encoded_path:
            url = f"{GEMINI_ENVIRONMENTS_URL}/{encoded_env}/files/{encoded_path}"
        else:
            url = f"{GEMINI_ENVIRONMENTS_URL}/{encoded_env}/files"
        # Environments Files List 不接受 pageSize/pageToken（会 400）。
        # page_size 形参保留以免破坏调用方，实际忽略。
        _ = page_size
        files: list[dict[str, Any]] = []
        params: dict[str, Any] = {}
        if recursive:
            params["recursive"] = "true"
        async with httpx.AsyncClient(
            **self._client_kwargs(ENV_FILES_LIST_TIMEOUT, target_key)
        ) as client:
            try:
                resp = await client.get(url, params=params or None)
            except httpx.HTTPError as e:
                raise GeminiClientError(f"列出沙盒文件网络错误: {e}") from e
            if resp.status_code >= 400:
                raise GeminiClientError(
                    self._format_http_error(resp, "列出沙盒文件"),
                    status_code=resp.status_code,
                )
            try:
                payload = resp.json()
            except Exception as e:
                snippet = (resp.text or "")[:500]
                raise GeminiClientError(
                    f"列出沙盒文件返回的不是 JSON: {e}; body={snippet}"
                ) from e
            if not isinstance(payload, dict):
                raise GeminiClientError("列出沙盒文件响应格式无法解析。")
            batch = payload.get("files") or []
            if isinstance(batch, list):
                for item in batch:
                    if isinstance(item, dict):
                        files.append(normalize_environment_file_entry(item))
        return files

    async def download_environment_file(
        self,
        env_id: str,
        path: str,
        *,
        api_key: str | None = None,
    ) -> bytes:
        """Download a single environment file into memory."""
        chunks: list[bytes] = []
        async for chunk in self.iter_environment_file(env_id, path, api_key=api_key):
            chunks.append(chunk)
        return b"".join(chunks)

    def _environment_file_url(self, env_id: str, path: str) -> tuple[str, str, str]:
        """Return (env_id, relative path, media-less files URL)."""
        env_id = environment_id_of({"id": env_id}) or (env_id or "").strip()
        if not env_id:
            raise GeminiClientError("environment_id 不能为空。")
        if ".." in env_id or "\x00" in env_id:
            raise GeminiClientError("environment_id 含非法路径字符。")
        rel = normalize_environment_file_path(path, default="")
        encoded_env = quote(env_id, safe="")
        encoded_path = encode_environment_file_path(rel)
        if encoded_path:
            url = f"{GEMINI_ENVIRONMENTS_URL}/{encoded_env}/files/{encoded_path}"
        else:
            url = f"{GEMINI_ENVIRONMENTS_URL}/{encoded_env}/files"
        return env_id, rel, url

    async def head_environment_file_size(
        self,
        env_id: str,
        path: str,
        *,
        api_key: str | None = None,
        timeout: float | None = None,
    ) -> int | None:
        """HEAD alt=media and return Content-Length. None if the server omits it or rejects HEAD."""
        self.require_api_key()
        target_key = api_key or (self.api_keys[0] if self.api_keys else None)
        if not target_key:
            raise GeminiClientError("没有可用的 Gemini API Key。")
        _env, _rel, url = self._environment_file_url(env_id, path)
        client_timeout = ENV_FILES_DOWNLOAD_TIMEOUT if timeout is None else timeout
        async with httpx.AsyncClient(
            **self._client_kwargs(client_timeout, target_key, content_type=None)
        ) as client:
            try:
                resp = await client.head(url, params={"alt": "media"})
            except httpx.HTTPError as e:
                raise GeminiClientError(f"检查沙盒文件大小网络错误: {e}") from e
        if resp.status_code in {405, 501}:
            return None
        if resp.status_code >= 400:
            raise GeminiClientError(
                self._format_http_error(resp, "检查沙盒文件大小"),
                status_code=resp.status_code,
            )
        raw = resp.headers.get("content-length")
        if not raw:
            return None
        try:
            return int(raw)
        except (TypeError, ValueError):
            return None

    async def iter_environment_file(
        self,
        env_id: str,
        path: str,
        *,
        api_key: str | None = None,
        chunk_size: int = 1024 * 1024,
        cancel_event: Any = None,
        max_bytes: int | None = None,
        timeout: float | None = None,
        timeout_message: str | None = None,
    ):
        """Stream an environment file (alt=media) as byte chunks.

        cancel_event stops the read between chunks. max_bytes aborts instead of truncating.
        timeout is the httpx read idle limit, not a cap on the whole download.
        """
        self.require_api_key()
        target_key = api_key or (self.api_keys[0] if self.api_keys else None)
        if not target_key:
            raise GeminiClientError("没有可用的 Gemini API Key。")
        _env, _rel, url = self._environment_file_url(env_id, path)
        client_timeout = ENV_FILES_DOWNLOAD_TIMEOUT if timeout is None else timeout
        total = 0
        async with httpx.AsyncClient(
            **self._client_kwargs(client_timeout, target_key, content_type=None)
        ) as client:
            try:
                async with client.stream("GET", url, params={"alt": "media"}) as resp:
                    if resp.status_code >= 400:
                        body = await resp.aread()
                        raise GeminiClientError(
                            self._format_http_error_body(resp.status_code, body, "下载沙盒文件"),
                            status_code=resp.status_code,
                        )
                    async for chunk in resp.aiter_bytes(chunk_size):
                        if cancel_event is not None and cancel_event.is_set():
                            raise GeminiPullCancelled("下载已取消")
                        if not chunk:
                            continue
                        if max_bytes is not None and total + len(chunk) > max_bytes:
                            raise GeminiFileTooLargeError(file_too_large_message(max_bytes))
                        total += len(chunk)
                        yield chunk
            except GeminiClientError:
                raise
            except httpx.TimeoutException as e:
                raise GeminiFileTimeoutError(timeout_message or MSG_PULL_TIMEOUT) from e
            except httpx.HTTPError as e:
                raise GeminiClientError(f"下载沙盒文件网络错误: {e}") from e

    async def put_environment_file(
        self,
        env_id: str,
        path: str,
        content: bytes,
        *,
        content_type: str = "application/octet-stream",
        overwrite: bool = True,
        api_key: str | None = None,
    ) -> dict[str, Any]:
        """PUT bytes onto a living environment. Does not use interaction sources.

        Official (2026-09-17):
        PUT /upload/v1beta/environments/{id}/files/{path}
        """
        self.require_api_key()
        env_id, data, rel, target_key = self._prepare_upload(
            env_id, path, content, api_key=api_key
        )
        url = self._resumable_upload_url(env_id, rel)
        return await self._resumable_put(
            url,
            data,
            mime=self._upload_mime(content_type),
            params=self._upload_params(overwrite),
            api_key=target_key,
            target_key=target_key,
            action="写入沙盒文件",
        )

    def _prepare_upload(
        self,
        env_id: str,
        path: str,
        content: Any,
        *,
        api_key: str | None,
    ) -> tuple[str, bytes, str, str]:
        """共用上传前置：Key、环境 ID、路径、正文与 MIME 归一化。"""
        self.require_api_key()
        env_id = environment_id_of({"id": env_id}) or (env_id or "").strip()
        if not env_id:
            raise GeminiClientError("environment_id 不能为空。")
        if ".." in env_id or "\x00" in env_id:
            raise GeminiClientError("environment_id 含非法路径字符。")
        target_key = api_key or (self.api_keys[0] if self.api_keys else None)
        if not target_key:
            raise GeminiClientError("没有可用的 Gemini API Key。")
        if content is None:
            raise GeminiClientError("上传内容不能为空。")
        data = content if isinstance(content, (bytes, bytearray)) else bytes(content)
        rel = normalize_environment_file_path(path, default="")
        if not rel:
            raise GeminiClientError("上传路径不能为空。")
        return env_id, data, rel, target_key

    def _resumable_upload_url(self, env_id: str, rel: str) -> str:
        encoded_env = quote(env_id, safe="")
        encoded_path = encode_environment_file_path(rel)
        if encoded_path:
            return f"{GEMINI_UPLOAD_ENV_BASE}/{encoded_env}/files/{encoded_path}"
        return f"{GEMINI_UPLOAD_ENV_BASE}/{encoded_env}/files"

    def _upload_params(self, overwrite: bool) -> dict[str, Any]:
        params: dict[str, Any] = {"uploadType": "resumable"}
        if overwrite:
            params["overwrite"] = "true"
        return params

    def _upload_mime(self, content_type: str | None) -> str:
        return (content_type or "application/octet-stream").strip() or "application/octet-stream"

    async def download_environment_file_to(
        self,
        env_id: str,
        path: str,
        dest: Path,
        *,
        api_key: str | None = None,
    ) -> Path:
        """Stream an environment file onto disk; returns dest path."""
        dest = Path(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        with dest.open("wb") as out:
            async for chunk in self.iter_environment_file(env_id, path, api_key=api_key):
                out.write(chunk)
        return dest

    async def upload_environment_file(
        self,
        env_id: str,
        path: str,
        content: bytes,
        *,
        content_type: str = "application/octet-stream",
        overwrite: bool = True,
        api_key: str | None = None,
    ) -> dict[str, Any]:
        """Upload bytes into an environment (WebUI upload route).

        Official (2026-09-17) resumable session:
        PUT /upload/v1beta/environments/{id}/files/{path}?uploadType=resumable
        with X-Upload-Content-Type / X-Upload-Content-Length and an empty body,
        then PUT the payload at the Location URL with a Content-Range header.
        """
        self.require_api_key()
        env_id, data, rel, target_key = self._prepare_upload(
            env_id, path, content, api_key=api_key
        )
        url = self._resumable_upload_url(env_id, rel)
        return await self._resumable_put(
            url,
            data,
            mime=self._upload_mime(content_type),
            params=self._upload_params(overwrite),
            api_key=target_key,
            target_key=target_key,
            action="上传沙盒文件",
        )

    async def _resumable_put(
        self,
        url: str,
        data: bytes,
        *,
        mime: str,
        params: dict[str, Any],
        api_key: str,
        target_key: str,
        action: str,
    ) -> dict[str, Any]:
        """官方 resumable 上传：空正文开会话，再带 Content-Range 传正文。

        直接 PUT 正文（文档里的单文件 curl）在沙盒侧常回 504
        deadline_exceeded，改为走文档的 uploadType=resumable 会话。
        """
        total = len(data)
        start_headers = {
            "x-goog-api-key": api_key,
            "Api-Revision": API_REVISION,
            "X-Upload-Content-Type": mime,
            "X-Upload-Content-Length": str(total),
        }
        async with httpx.AsyncClient(
            **self._client_kwargs(ENV_FILES_UPLOAD_TIMEOUT, target_key, content_type=None)
        ) as client:
            try:
                start_resp = await client.put(
                    url, params=params, headers=start_headers, content=b""
                )
            except httpx.HTTPError as e:
                raise GeminiClientError(f"{action}网络错误: {e}") from e
            if start_resp.status_code >= 400:
                raise GeminiClientError(
                    self._format_http_error(start_resp, action),
                    status_code=start_resp.status_code,
                )
            session_url = (start_resp.headers.get("location") or "").strip()
            if not session_url:
                raise GeminiClientError(f"{action}未返回上传会话地址（Location）。")
            put_headers = {
                "Content-Type": mime,
                "Content-Range": f"bytes 0-{max(total - 1, 0)}/{total}",
            }
            try:
                put_resp = await client.put(
                    session_url, headers=put_headers, content=data
                )
            except httpx.HTTPError as e:
                raise GeminiClientError(f"{action}网络错误: {e}") from e
            if put_resp.status_code >= 400:
                raise GeminiClientError(
                    self._format_http_error(put_resp, action),
                    status_code=put_resp.status_code,
                )
            try:
                payload = put_resp.json()
            except Exception:
                payload = {}
        if isinstance(payload, dict) and payload:
            batch = payload.get("files")
            if isinstance(batch, list) and batch and isinstance(batch[0], dict):
                normalized = normalize_environment_file_entry(batch[0])
                if normalized.get("name") or normalized.get("path"):
                    return normalized
            normalized = normalize_environment_file_entry(payload)
            if normalized.get("name") or normalized.get("path"):
                return normalized
        rel = normalize_environment_file_path(
            url.rsplit("/files/", 1)[-1], default=""
        ) if "/files/" in url else ""
        name = rel.rsplit("/", 1)[-1] if rel else "upload"
        return {
            "name": name,
            "path": rel or name,
            "type": "file",
            "size_bytes": total,
            "mime_type": mime,
        }

    def _parse_json_response(self, resp: httpx.Response, *, action: str) -> dict[str, Any]:
        if resp.status_code >= 400:
            raise GeminiClientError(
                self._format_http_error(resp, action),
                status_code=resp.status_code,
            )
        try:
            payload = resp.json()
        except Exception as e:
            snippet = (resp.text or "")[:500]
            raise GeminiClientError(f"{action}返回的不是 JSON: {e}; body={snippet}") from e
        data = unwrap_interaction(payload)
        if not isinstance(data, dict):
            raise GeminiClientError(f"{action}响应格式无法解析。")
        return data

    def _format_http_error(self, resp: httpx.Response, action: str) -> str:
        return self._format_http_error_body(resp.status_code, resp.content, action)

    @staticmethod
    def _http_error_body_preview(resp: httpx.Response, *, limit: int = 1500) -> str:
        try:
            payload = resp.json()
        except Exception:
            payload = None
        if isinstance(payload, dict):
            err = payload.get("error")
            if isinstance(err, dict):
                parts: list[str] = []
                for key in ("status", "code", "message"):
                    value = err.get(key)
                    if value not in (None, ""):
                        parts.append(f"{key}={value}")
                details = err.get("details")
                if details:
                    parts.append(f"details={json.dumps(details, ensure_ascii=False)}")
                if parts:
                    return " ".join(parts)[:limit]
            try:
                return json.dumps(payload, ensure_ascii=False)[:limit]
            except (TypeError, ValueError):
                pass
        text = (resp.text or "").strip().replace("\r\n", "\n")
        if not text:
            return "<empty>"
        return text[:limit]

    @staticmethod
    def _format_http_error_body(status: int, body: bytes, action: str) -> str:
        text = ""
        try:
            text = body.decode("utf-8", errors="replace")[:1500]
        except Exception:
            text = "<unreadable>"
        hint = ""
        if status in (401, 403):
            hint = "（请检查 API Key 是否有效、是否有 Interactions/Agents 权限）"
        elif status == 404:
            hint = "（任务或沙盒可能已过期：免费档交互约保留 1 天，沙盒闲置 7 天后删除）"
        elif status == 429:
            lowered = text.lower()
            if any(marker in lowered for marker in STORAGE_QUOTA_MARKERS):
                hint = "（项目沙盒环境存储配额已满。请删除闲置 environment，不要只换 Key）"
            else:
                hint = "（触发配额/速率限制。免费档有用量配额；单次任务常消耗 10 万+ token）"
        elif status == 400:
            hint = "（请求参数被拒绝。延续对话时前序任务必须已完成，且需同时传 environment）"
        return f"{action}失败 HTTP {status}{hint}: {text}"
