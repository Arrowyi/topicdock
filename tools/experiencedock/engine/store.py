# ===================== ed L1: store 布局、寻址、初始化与侧车（C2） =====================

import json
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta

ED_STORE_DIRNAME = ".experiencedock"
ED_STATE_DIRNAME = ".ed"
ED_MARKER_NAME = "store.json"
ED_ENV_STORE_DIR = "EXPERIENCEDOCK_DIR"
ED_OBSERVATIONS_JSON = "observations.json"
ED_STATS_JSON = "stats.json"
ED_SIDECAR_SCHEMA_VERSION = 1
ED_OBSERVATION_TTL_DAYS = 60

_ED_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


# ---- 异常层级（按退出码契约分类；CLI 映射在后续里程碑接入） ----


class EdError(Exception):
    """ed 基础异常（未细分错误 → exit 1）。"""


class EdUninitializedStoreError(EdError):
    """store 未初始化（缺 .ed/store.json）→ exit 3。"""


class EdNotFoundError(EdError):
    """目标文档不存在 → exit 5。"""


class EdSchemaVersionError(EdError):
    """schema_version 不受支持 → exit 6。"""


class EdInvalidInputError(EdError):
    """输入 / 语法非法 → exit 7。"""


class EdYamlError(EdInvalidInputError):
    """frontmatter / Markdown 结构无法按 C2 语法解析。"""


# ---- 基础校验与时间 ----


def ed_now_iso() -> str:
    """当前 UTC 时间（秒精度 ISO-8601 `YYYY-MM-DDTHH:MM:SSZ`）。"""
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def ed_today() -> str:
    """当前 UTC 日期 `YYYY-MM-DD`。"""
    return time.strftime("%Y-%m-%d", time.gmtime())


def ed_validate_date(value, label: str = "date") -> str:
    """校验 `YYYY-MM-DD` 日历日期；违规抛 INVALID_INPUT。"""
    if not isinstance(value, str) or not _ED_DATE_RE.fullmatch(value):
        raise EdInvalidInputError(f"{label} 必须是 YYYY-MM-DD: {value!r}")
    try:
        time.strptime(value, "%Y-%m-%d")
    except ValueError as exc:
        raise EdInvalidInputError(f"{label} 不是有效日期: {value!r}") from exc
    return value


# ---- store 句柄与寻址（C2：--store-dir > $EXPERIENCEDOCK_DIR > ~/.experiencedock/，无向上发现） ----


@dataclass
class EdStore:
    """已定位的 ed store：根目录 + C2 约定路径。"""

    root: Path
    source: str = ""

    @property
    def entities_dir(self) -> Path:
        return self.root / "entities"

    @property
    def lessons_dir(self) -> Path:
        return self.root / "lessons"

    @property
    def state_dir(self) -> Path:
        return self.root / ED_STATE_DIRNAME

    @property
    def marker_path(self) -> Path:
        return self.state_dir / ED_MARKER_NAME

    @property
    def observations_path(self) -> Path:
        return self.state_dir / ED_OBSERVATIONS_JSON

    @property
    def stats_path(self) -> Path:
        return self.state_dir / ED_STATS_JSON

    @property
    def undo_dir(self) -> Path:
        return self.state_dir / "undo"

    @property
    def db_path(self) -> Path:
        return self.state_dir / "experiencedock.db"

    def is_initialized(self) -> bool:
        """store 标记存在且可按 v1 契约解析 ⇔ 已初始化（只读，fail-soft）。"""
        try:
            return _ed_read_marker(self.marker_path) is not None
        except EdError:
            return False


def resolve_store(explicit_dir=None, home=None) -> EdStore:
    """定位生效 store 路径（纯只读，零写盘；v1 无仓库向上自动发现）：

    1. explicit_dir（--store-dir / init 显式根）；
    2. $EXPERIENCEDOCK_DIR；
    3. 默认全局根 `~/.experiencedock/`。
    """
    if explicit_dir is not None and str(explicit_dir).strip():
        return EdStore(Path(explicit_dir).expanduser().resolve(), source="explicit")
    env_value = os.environ.get(ED_ENV_STORE_DIR) or ""
    if env_value.strip():
        return EdStore(Path(env_value).expanduser().resolve(), source="env")
    home_path = (Path(home) if home is not None else Path.home()).expanduser().resolve()
    return EdStore(home_path / ED_STORE_DIRNAME, source="global_default")


def _ed_read_marker(marker_path: Path):
    """读 `.ed/store.json`：缺失返回 None；损坏 / 非对象 / 缺整数 schema_version
    抛 INVALID_INPUT；schema_version != 1 抛 SCHEMA_VERSION。"""
    try:
        raw = Path(marker_path).read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except UnicodeDecodeError as exc:
        raise EdInvalidInputError(
            f"store 标记不是合法 UTF-8 {marker_path}: {exc}"
        ) from exc
    except OSError as exc:
        raise EdInvalidInputError(f"无法读取 store 标记 {marker_path}: {exc}") from exc
    try:
        data = json.loads(raw)
    except ValueError as exc:
        raise EdInvalidInputError(f"store 标记 JSON 损坏 {marker_path}: {exc}")
    if not isinstance(data, dict):
        raise EdInvalidInputError(f"store 标记顶层必须是 JSON 对象: {marker_path}")
    version = data.get("schema_version")
    if isinstance(version, bool) or not isinstance(version, int):
        raise EdInvalidInputError(f"store 标记缺少整数 schema_version: {marker_path}")
    if version != EXPERIENCEDOCK_SCHEMA_VERSION:
        raise EdSchemaVersionError(
            f"store 标记 schema_version={version} 不受支持"
            f"（仅支持 {EXPERIENCEDOCK_SCHEMA_VERSION}）: {marker_path}"
        )
    return data


def require_initialized(store: EdStore) -> EdStore:
    """要求 store 已初始化（`.ed/store.json` 存在且合法）；否则抛结构化错误。"""
    marker = store.marker_path
    if not marker.exists():
        raise EdUninitializedStoreError(
            f"ExperienceDock store 未初始化（缺少 {marker}）；"
            "请先运行 experiencedock init"
        )
    _ed_read_marker(marker)
    return store


def init_store(scope="global", path=None, store_dir=None, home=None, cwd=None):
    """初始化（或幂等补齐）store 骨架，返回 `(store, created)`。

    - 显式 `store_dir` 永远优先（原样作为 store 根）；
    - `scope="local"` → `<path 或 cwd>/.experiencedock/`；
    - `scope="global"` → 默认全局根 `~/.experiencedock/`（不接受 path）。
    仅创建目录结构与空的 v1 侧车 / 标记；已初始化时是幂等成功（不重写标记与
    既有侧车）。标记损坏或版本不符 fail-closed（0 写盘）。
    """
    if scope not in ("global", "local"):
        raise EdInvalidInputError(f"init scope 只允许 global/local: {scope!r}")
    if store_dir is not None and str(store_dir).strip():
        root = Path(store_dir).expanduser().resolve()
        source = "explicit"
    elif scope == "local":
        if path is not None:
            base = Path(path).expanduser()
        elif cwd is not None:
            base = Path(cwd)
        else:
            base = Path.cwd()
        root = (base / ED_STORE_DIRNAME).resolve()
        source = "local"
    else:
        if path is not None:
            raise EdInvalidInputError(
                "init scope=global 不接受 path（全局根固定为 ~/.experiencedock/；"
                "局部沙箱请用 scope=local）"
            )
        home_path = (
            Path(home) if home is not None else Path.home()
        ).expanduser().resolve()
        root = home_path / ED_STORE_DIRNAME
        source = "global_default"
    store = EdStore(root=root, source=source)
    if store.marker_path.exists():
        _ed_read_marker(store.marker_path)  # 损坏 / 版本不符 fail-closed（0 写盘）
        created = False
    else:
        created = True
    for child in (
        store.entities_dir,
        store.lessons_dir,
        store.state_dir,
        store.undo_dir,
    ):
        child.mkdir(parents=True, exist_ok=True)
    if created:
        marker_payload = {
            "schema_version": EXPERIENCEDOCK_SCHEMA_VERSION,
            "created_at": ed_now_iso(),
        }
        atomic_write_text_unique(
            store.marker_path,
            json.dumps(marker_payload, ensure_ascii=False, sort_keys=True) + "\n",
        )
    if not store.observations_path.exists():
        atomic_write_text_unique(store.observations_path, render_observations_text([]))
    if not store.stats_path.exists():
        atomic_write_text_unique(store.stats_path, render_stats_text({}))
    return store, created


# ---- 非丢弃侧车：.ed/observations.json（1A 60 天观察窗） ----


_OBSERVATION_REQUIRED_KEYS = (
    "topic_key",
    "label",
    "sessions",
    "first_seen",
    "last_seen",
    "expires_at",
)
_OBSERVATION_OPTIONAL_KEYS = ("entity_id", "key")
_OBSERVATION_ALLOWED_KEYS = frozenset(
    _OBSERVATION_REQUIRED_KEYS + _OBSERVATION_OPTIONAL_KEYS
)


def validate_observation(observation) -> dict:
    """校验单个观察项（fail-closed）；返回按已知键整理的副本。"""
    if not isinstance(observation, dict):
        raise EdInvalidInputError(f"observation 必须是对象: {observation!r}")
    unknown = sorted(set(observation) - _OBSERVATION_ALLOWED_KEYS)
    if unknown:
        raise EdInvalidInputError(f"observation 含未知键 {unknown}")
    missing = [key for key in _OBSERVATION_REQUIRED_KEYS if key not in observation]
    if missing:
        raise EdInvalidInputError(f"observation 缺少键 {missing}")
    topic_key = observation["topic_key"]
    if not isinstance(topic_key, str) or not topic_key.strip():
        raise EdInvalidInputError(f"observation.topic_key 必须是非空字符串: {topic_key!r}")
    label = observation["label"]
    if not isinstance(label, str) or not label.strip():
        raise EdInvalidInputError(f"observation.label 必须是非空字符串: {label!r}")
    sessions = observation["sessions"]
    if not isinstance(sessions, list):
        raise EdInvalidInputError(f"observation.sessions 必须是列表: {sessions!r}")
    for session_id in sessions:
        if not isinstance(session_id, str) or not session_id.strip():
            raise EdInvalidInputError(
                f"observation.sessions 元素必须是非空字符串: {session_id!r}"
            )
    cleaned = {
        "topic_key": topic_key,
        "label": label,
        "sessions": list(sessions),
        "first_seen": ed_validate_date(observation["first_seen"], "observation.first_seen"),
        "last_seen": ed_validate_date(observation["last_seen"], "observation.last_seen"),
        "expires_at": ed_validate_date(observation["expires_at"], "observation.expires_at"),
    }
    if "entity_id" in observation:
        entity_id = observation["entity_id"]
        if not isinstance(entity_id, str) or not DOC_ID_RE.fullmatch(entity_id):
            raise EdInvalidInputError(
                f"observation.entity_id 违反语法 {DOC_ID_RE.pattern}: {entity_id!r}"
            )
        cleaned["entity_id"] = entity_id
    if "key" in observation:
        entry_key = observation["key"]
        if not isinstance(entry_key, str) or not KEY_RE.fullmatch(entry_key):
            raise EdInvalidInputError(
                f"observation.key 违反语法 {KEY_RE.pattern}: {entry_key!r}"
            )
        cleaned["key"] = entry_key
    return cleaned


def validate_observations(observations) -> list:
    if not isinstance(observations, list):
        raise EdInvalidInputError("observations 必须是列表")
    return [validate_observation(item) for item in observations]


def render_observations_text(observations) -> str:
    """渲染 `.ed/observations.json` v1（确定性 JSON，尾换行）。"""
    validated = validate_observations(observations)
    payload = {
        "schema_version": ED_SIDECAR_SCHEMA_VERSION,
        "observations": validated,
    }
    return json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n"


def _load_sidecar_payload(path: Path, section_key: str, label: str):
    """读取并校验侧车 JSON 顶层（schema_version + 唯一 section）；缺失返回 None。"""
    try:
        raw = Path(path).read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except UnicodeDecodeError as exc:
        raise EdInvalidInputError(f"{label} 不是合法 UTF-8: {exc}") from exc
    except OSError as exc:
        raise EdInvalidInputError(f"{label} 无法读取: {exc}") from exc
    try:
        data = json.loads(raw)
    except ValueError as exc:
        raise EdInvalidInputError(f"{label} JSON 损坏: {exc}")
    if not isinstance(data, dict):
        raise EdInvalidInputError(f"{label} 顶层必须是 JSON 对象")
    version = data.get("schema_version")
    if isinstance(version, bool) or not isinstance(version, int):
        raise EdInvalidInputError(f"{label} 缺少整数 schema_version")
    if version != ED_SIDECAR_SCHEMA_VERSION:
        raise EdSchemaVersionError(
            f"{label} schema_version={version} 不受支持"
            f"（仅支持 {ED_SIDECAR_SCHEMA_VERSION}）"
        )
    expected_keys = {"schema_version", section_key}
    unknown = sorted(set(data) - expected_keys)
    if unknown:
        raise EdInvalidInputError(f"{label} 含未知顶层键 {unknown}")
    if section_key not in data:
        raise EdInvalidInputError(f"{label} 缺少 {section_key} 字段")
    return data[section_key]


def load_observations(store: EdStore) -> list:
    """读取 `.ed/observations.json`；缺失视为空列表（fail-closed 校验）。"""
    require_initialized(store)
    section = _load_sidecar_payload(
        store.observations_path, "observations", ED_OBSERVATIONS_JSON
    )
    if section is None:
        return []
    return validate_observations(section)


def save_observations(store: EdStore, observations) -> None:
    """全量校验后原子写 `.ed/observations.json`（校验失败 0 写盘）。"""
    require_initialized(store)
    text = render_observations_text(observations)
    atomic_write_text_unique(store.observations_path, text)


def observation_expires_at(
    first_seen: str, ttl_days: int = ED_OBSERVATION_TTL_DAYS
) -> str:
    """由 first_seen 计算 1A 观察窗到期日（默认 60 天 TTL）。"""
    ed_validate_date(first_seen, "first_seen")
    base = datetime.strptime(first_seen, "%Y-%m-%d").date()
    return (base + timedelta(days=ttl_days)).isoformat()


def purge_expired_observations(observations, today=None) -> list:
    """纯函数：仅保留 `expires_at >= today` 的观察项（today 缺省取 UTC 当日）。"""
    today_str = ed_today() if today is None else ed_validate_date(today, "today")
    kept = []
    for item in validate_observations(observations):
        if item["expires_at"] >= today_str:
            kept.append(item)
    return kept


def maintain_observations(store: EdStore, today=None):
    """侧车维护：清除过期观察项，返回 `(kept, removed_count)`。

    仅在确有删除时原子回写；无过期项时 0 写盘。
    """
    require_initialized(store)
    today_str = ed_today() if today is None else ed_validate_date(today, "today")
    observations = load_observations(store)
    kept = purge_expired_observations(observations, today=today_str)
    removed = len(observations) - len(kept)
    if removed:
        save_observations(store, kept)
    return kept, removed


# ---- 非丢弃侧车：.ed/stats.json（反馈计数，与 Markdown SHA 解耦） ----


_STAT_ENTRY_KEYS = frozenset(("helpful", "harmful", "last_feedback_at"))


def validate_stat_entry(lesson_id, entry) -> dict:
    """校验单条反馈计数 `{helpful, harmful, last_feedback_at}`。"""
    if not isinstance(lesson_id, str) or not DOC_ID_RE.fullmatch(lesson_id):
        raise EdInvalidInputError(
            f"stats 键（lesson_id）违反语法 {DOC_ID_RE.pattern}: {lesson_id!r}"
        )
    if not isinstance(entry, dict):
        raise EdInvalidInputError(f"stats[{lesson_id}] 必须是对象: {entry!r}")
    if set(entry) != _STAT_ENTRY_KEYS:
        raise EdInvalidInputError(
            f"stats[{lesson_id}] 必须恰含键 {sorted(_STAT_ENTRY_KEYS)}: {sorted(entry)}"
        )
    for field_name in ("helpful", "harmful"):
        count = entry[field_name]
        if isinstance(count, bool) or not isinstance(count, int) or count < 0:
            raise EdInvalidInputError(
                f"stats[{lesson_id}].{field_name} 必须是非负整数: {count!r}"
            )
    last_feedback_at = entry["last_feedback_at"]
    if not isinstance(last_feedback_at, str) or not last_feedback_at.strip():
        raise EdInvalidInputError(
            f"stats[{lesson_id}].last_feedback_at 必须是非空字符串: {last_feedback_at!r}"
        )
    return {
        "helpful": entry["helpful"],
        "harmful": entry["harmful"],
        "last_feedback_at": last_feedback_at,
    }


def validate_stats(stats) -> dict:
    if not isinstance(stats, dict):
        raise EdInvalidInputError("stats 必须是对象")
    cleaned = {}
    for lesson_id in sorted(stats):
        cleaned[lesson_id] = validate_stat_entry(lesson_id, stats[lesson_id])
    return cleaned


def render_stats_text(stats) -> str:
    """渲染 `.ed/stats.json` v1（确定性 JSON，尾换行）。"""
    validated = validate_stats(stats)
    payload = {
        "schema_version": ED_SIDECAR_SCHEMA_VERSION,
        "stats": validated,
    }
    return json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n"


def load_stats(store: EdStore) -> dict:
    """读取 `.ed/stats.json`；缺失视为空映射（fail-closed 校验）。"""
    require_initialized(store)
    section = _load_sidecar_payload(store.stats_path, "stats", ED_STATS_JSON)
    if section is None:
        return {}
    return validate_stats(section)


def save_stats(store: EdStore, stats) -> None:
    """全量校验后原子写 `.ed/stats.json`（校验失败 0 写盘）。"""
    require_initialized(store)
    text = render_stats_text(stats)
    atomic_write_text_unique(store.stats_path, text)
