# ===================== Shared: Text / FTS / Render =====================


def tokenize(text: object) -> set[str]:
    """混合分词（D-P5）：[a-z0-9]+ 小写词 + 汉字串相邻二元组（串长 ≤2 另加全词）。"""
    raw = str(text)
    tokens = set(re.findall(r"[a-z0-9]+", raw.lower()))
    for run in re.findall(r"[\u4e00-\u9fff]+", raw):
        if len(run) <= 2:
            tokens.add(run)
        for index in range(len(run) - 1):
            tokens.add(run[index : index + 2])
    return tokens


def tokenize_terms(text: object) -> list[str]:
    """索引侧分词（design §3.2）：词表与 `tokenize()` 一致，保留重复次数（词频）。

    中文 run 长 1 → 单字；长 2 → 该二字词一次；长 ≥3 → 相邻二元组。
    """
    raw = str(text)
    terms = re.findall(r"[a-z0-9]+", raw.lower())
    for run in re.findall(r"[\u4e00-\u9fff]+", raw):
        if len(run) <= 2:
            terms.append(run)
            continue
        for index in range(len(run) - 1):
            terms.append(run[index : index + 2])
    return terms


def _fts_quote(token: str) -> str:
    """查询词元包双引号（tokenize 产物只含 ASCII 字母数字/中文，无注入面）。"""
    return '"' + str(token) + '"'


# 人类模式输出折叠：超过 TRIGGER 字节的物理行按码点边界硬折叠，续行带 MARKER；
# 折叠后任一物理行 UTF-8 字节长度 <= 1500（TRIGGER 1200 + 标记字节数 << 1500）。
_FOLD_TRIGGER_BYTES = 1200
_FOLD_MARKER = "↪ "  # cli-contract §3 钉死的续接标记字面量（无 md 协议字面量冲突）


def _byte_prefix_len(text: str, max_bytes: int) -> int:
    """最长码点前缀的字符数，使其 UTF-8 编码不超过 max_bytes（绝不切开多字节码点）。"""
    total = 0
    for count, char in enumerate(text):
        size = len(char.encode("utf-8"))
        if total + size > max_bytes:
            return count if count > 0 else 1
        total += size
    return len(text)


def _fold_line(line: str) -> list:
    if len(line.encode("utf-8")) <= _FOLD_TRIGGER_BYTES:
        return [line]
    chunks: list = []
    rest = line
    while rest:
        cut = _byte_prefix_len(rest, _FOLD_TRIGGER_BYTES)
        chunks.append(rest[:cut])
        rest = rest[cut:]
    folded = [chunks[0]]
    folded.extend(_FOLD_MARKER + chunk for chunk in chunks[1:])
    return folded
