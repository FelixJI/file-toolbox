"""formulas 模式:把同一来源内的直接跨工作表引用改到合并后实际分配的工作表名。

只用 openpyxl 自带的公式 Tokenizer 区分引用(OPERAND/RANGE)与文字(OPERAND/TEXT),
按位置只替换引用里的工作表名,公式的其他字符(含空格与换行)保持原字面;不计算公式。
INDIRECT 按单元格或动态参数生成的引用、定义名称、#REF!、外部工作簿、三维
引用的指向无法安全判断,合并后可能悄悄指向其他来源的数据,因此一律让该来源失败并
给出位置与纠正方式,既不原样复制也不猜测改写。
"""

from __future__ import annotations

import re
from collections.abc import Collection, Mapping, Sequence

from openpyxl.formula.tokenizer import Token, Tokenizer, TokenizerError
from openpyxl.utils import FORMULAE
from openpyxl.worksheet.formula import ArrayFormula

from file_toolbox.core.excel_merge.types import FormulaRedirectError

# 可以不加引号的工作表名:字母或下划线开头,只含字母/数字/下划线
_PLAIN_NAME = re.compile(r"(?:[^\W\d_]|_)\w*\Z")
# 形似单元格地址或 R1C1 的列标,必须加引号
_CELL_LIKE = re.compile(r"(?:[A-Za-z]{1,3}[0-9]+|[RC])\Z")
# 直接的单元格引用:A1、$B$2、A1:B2、整列 B:B、整行 2:2(单独的 JPY、123 是定义名)
_CELL = r"\$?[A-Za-z]{1,3}\$?[0-9]+"
_DIRECT_REF = re.compile(
    rf"(?:{_CELL}(?::{_CELL})?|\$?[A-Za-z]{{1,3}}:\$?[A-Za-z]{{1,3}}|\$?[0-9]+:\$?[0-9]+)\Z"
)
# INDIRECT 参数里只允许嵌套这些函数:它们只返回数字,不可能带出工作表名
_NUMERIC_FUNCTIONS = frozenset({"row", "column"})
# Microsoft Excel 的公式字符和工作表坐标上限。
_MAX_FORMULA_LENGTH = 8192
_EXCERPT_LEN = 80
_VALUES = "或改用 values 模式"
_INDIRECT_CALL = re.compile(r"indirect\s*\(", re.IGNORECASE)
_REFERENCE_CALL = re.compile(r"(?:indirect|sheet|hyperlink)\s*\(", re.IGNORECASE)
# 引号内的换行属于文字或工作表名，不能转换为空格。
_QUOTED = r""""(?:[^"]|"")*"|'(?:[^']|'')*'"""
_LITERALS = re.compile(_QUOTED)
# 仅拆出表达式开头的 @ 和引用末尾的 #。跳过文字、表名和 #REF! 等错误值。
_TOKEN_SEPARATOR = re.compile(
    _QUOTED + r"|[\t\r\n]|(?<=[=+\-*/^&(<>,;:{\s])@" + r"|(?<=[\w)\]])#(?=$|[\s+\-*/^&=<>%,;:)}])"
)
_THREE_D = (
    "三维引用 {ref} 在合并后可能指向其他来源的工作表,无法安全重定向;"
    f"请改为对各工作表的直接引用{_VALUES}"
)
_UNPARSABLE = f"公式含无法解析的语法,无法确认其中的跨工作表引用;请修正公式{_VALUES}"
_BROKEN = "引用已失效({ref}):被引用的工作表或单元格在源文件中已被删除;请修正该引用" + _VALUES
_NOT_DIRECT = (
    "{ref} 的 {rest} 不是直接的单元格引用(可能是表内定义名称);合并不复制定义名称,"
    f"无法保证其指向;请改为直接引用{_VALUES}"
)


def _excerpt(formula: str) -> str:
    if len(formula) <= _EXCERPT_LEN:
        return formula
    return formula[: _EXCERPT_LEN - 1] + "…"


def _fail(cell: str, formula: str, detail: str) -> FormulaRedirectError:
    return FormulaRedirectError(f"{cell} ({_excerpt(formula)}): {detail}")


def _render_sheet(name: str, quoted: bool) -> str:
    """沿用原引用的引号习惯;目标名不能裸写时加引号(加引号总是合法)。"""
    if quoted or not (_PLAIN_NAME.match(name) and not _CELL_LIKE.match(name)):
        return "'" + name.replace("'", "''") + "'"
    return name


def _parse_sheet(text: str) -> tuple[str, bool]:
    """解析引用中的工作表名部分,返回 (原名, 是否带引号);'' 还原为 '。"""
    quoted = len(text) >= 2 and text.startswith("'") and text.endswith("'")
    name = text[1:-1].replace("''", "'") if quoted else text
    return name, quoted


def _marks(ref: str) -> list[tuple[int, str]]:
    """引号之外的 ! 与 : 位置;单引号内的 '' 是转义。"""
    marks: list[tuple[int, str]] = []
    quoted = False
    for i, char in enumerate(ref):
        if char == "'":  # 成对的转义单引号连续切换两次，仍在引号内。
            quoted = not quoted
        elif not quoted and char in "!:":
            marks.append((i, char))
    return marks


def _token_source(formula: str) -> str:
    """仅供分词。换行、隐式交集和溢出运算符按同宽空白分隔，写回时使用原文。"""
    if not any(char in formula for char in "\n\r\t@#"):
        return formula
    return _TOKEN_SEPARATOR.sub(lambda m: " " if len(m[0]) == 1 else m[0], formula)


def _neighbor(tokens: Sequence[Token], index: int, step: int = 1) -> Token | None:
    """取得前一个或后一个非空白标记，输出时保留原空白。"""
    index += step
    while 0 <= index < len(tokens):
        if tokens[index].type != Token.WSPACE:
            return tokens[index]
        index += step
    return None


class _SheetIndex:
    """源工作簿的工作表索引:先按原名精确匹配,仅大小写不同且无歧义时才回退。

    用 lower() 而非 casefold():Excel 把 Straße 与 Strasse 视为两张不同的工作表,
    折叠等同会让引用悄悄接到另一张表。
    """

    def __init__(self, targets: Mapping[str, str], hidden: Collection[str]) -> None:
        self._targets = dict(targets)
        self._hidden = set(hidden)
        self._folded: dict[str, list[str]] = {}
        for title in [*self._targets, *self._hidden]:
            self._folded.setdefault(title.lower(), []).append(title)

    def resolve(self, name: str) -> tuple[str, str]:
        """返回 (状态, 目标工作表名或说明);状态为 target / hidden / missing / ambiguous。"""
        if name in self._targets:
            return "target", self._targets[name]
        if name in self._hidden:
            return "hidden", name
        candidates = self._folded.get(name.lower(), [])
        if len(candidates) > 1:
            return "ambiguous", "、".join(f"「{title}」" for title in candidates)
        if candidates:
            return (
                ("target", self._targets[candidates[0]])
                if candidates[0] in self._targets
                else ("hidden", candidates[0])
            )
        return "missing", name


class FormulaRedirector:
    """按「源工作表标题 -> 输出工作表名」改写一个源工作簿内的公式。

    targets 不含、但属于 hidden 的标题是未进入输出的隐藏表,报错时提示包含隐藏表。
    """

    def __init__(
        self,
        targets: Mapping[str, str],
        hidden: Collection[str] = (),
        *,
        tables: Collection[str] = (),
    ) -> None:
        self._index = _SheetIndex(targets, hidden)
        self._tables = {name.casefold() for name in tables}

    def redirect_value(
        self, value: object, cell: str, defined_names: frozenset[str] = frozenset()
    ) -> object:
        """改写单元格公式值:字符串公式返回新文本,数组公式返回新对象,其余原样。"""
        if isinstance(value, ArrayFormula):
            text = self.redirect(value.text or "", cell, defined_names)
            return value if text == value.text else ArrayFormula(value.ref, text)
        if isinstance(value, str):
            return self.redirect(value, cell, defined_names)
        return value

    def redirect(self, formula: str, cell: str, defined_names: frozenset[str] = frozenset()) -> str:
        """返回改到输出表名的公式文本;不能安全重定向时抛 FormulaRedirectError。"""
        result = self._redirect(formula, cell, defined_names)
        if len(result) > _MAX_FORMULA_LENGTH:
            raise _fail(
                cell,
                formula,
                f"输出公式长 {len(result)} 个字符，超出 Excel 的 {_MAX_FORMULA_LENGTH} 字符限制。"
                f"请缩短表名、尝试保留原名(CLI 用 --naming keep){_VALUES}",
            )
        return result

    def _redirect(self, formula: str, cell: str, defined_names: frozenset[str]) -> str:
        if not formula.startswith("="):
            return formula
        if (
            not defined_names
            and not self._tables
            and "[" not in formula
            and "!" not in formula
            and (
                not _REFERENCE_CALL.search(formula)
                or not _REFERENCE_CALL.search(_LITERALS.sub("", formula))
            )
        ):
            return formula
        source = _token_source(formula)
        try:
            tokens = Tokenizer(source).items
        except (TokenizerError, IndexError):
            expression = _LITERALS.sub("", formula)
            if _INDIRECT_CALL.search(expression):
                raise _fail(cell, formula, self._indirect("无法解析")) from None
            if (
                "!" in expression
                or "[" in expression
                or defined_names
                or self._tables
                or _REFERENCE_CALL.search(expression)
            ):
                raise _fail(cell, formula, _UNPARSABLE) from None
            return formula
        pieces: list[str] = []
        arguments: dict[int, str] = {}
        cursor = 1  # 跳过开头的 =
        indirect_start: int | None = None
        functions: list[str] = []  # 当前所在的函数名(casefold),用于识别 INDIRECT 的参数
        for index, token in enumerate(tokens):
            if not source.startswith(token.value, cursor):
                raise _fail(cell, formula, _UNPARSABLE)
            end = cursor + len(token.value)
            if token.type == Token.WSPACE:
                # Tokenizer 只返回连续空白的首字符，写回时沿用原始空白。
                while end < len(source) and source[end] == " ":
                    end += 1
                pieces.append(formula[cursor:end])
            else:
                self._check_name(token, defined_names, cell, formula)
                new_text = self._token_text(token, index, tokens, functions, cell, formula)
                if token.type == Token.FUNC:
                    if token.subtype == Token.OPEN:
                        if functions[-1] == "indirect":
                            indirect_start = end
                        elif functions[-1] in ("sheet", "hyperlink"):
                            self._map_target(functions[-1], tokens, index, arguments, cell, formula)
                    elif indirect_start is not None and "indirect" not in functions:
                        self._check_indirect(source[indirect_start:cursor].strip(), cell, formula)
                        indirect_start = None
                pieces.append(arguments.get(index, new_text or token.value))
            cursor = end
        if cursor != len(formula) or indirect_start is not None:
            raise _fail(cell, formula, _UNPARSABLE)
        return "=" + "".join(pieces)

    def _check_name(
        self, token: Token, defined_names: frozenset[str], cell: str, formula: str
    ) -> None:
        """检查合并时不会带入的表格和定义名称，保留文本和整列区间。"""
        if not (
            (token.type == Token.OPERAND and token.subtype != Token.TEXT)
            or (token.type == Token.FUNC and token.subtype == Token.OPEN)
        ):
            return
        ref = token.value.removesuffix("(")
        start, _, name = ref.rpartition(":")
        function = name.lstrip("@").upper().removeprefix("_XLFN.")
        if token.type == Token.FUNC and (function in FORMULAE or function == "SHEET"):
            # Amount:INDEX( 会合成一个标记。仅豁免函数名，区间起点仍可能丢失。
            if not start:
                return
            ref = start
        if token.type == Token.OPERAND and function == "INDIRECT":
            # 函数名与括号之间的空白会被解析成分离的操作数，不能跳过安全检查。
            raise _fail(cell, formula, self._indirect("请去除函数名与括号之间的空格后再预览"))
        if token.type == Token.OPERAND and function in ("SHEET", "HYPERLINK"):
            raise _fail(cell, formula, f"请去除 {function} 与括号之间的空格{_VALUES}")
        if "!" in ref:
            return  # 带工作表名的引用交由 _redirect_reference 校验。
        if "[" in ref or "]" in ref:
            raise _fail(
                cell,
                formula,
                f"合并不保留表格结构或外部工作簿引用「{ref}」，请改为直接引用{_VALUES}",
            )
        if not (defined_names or self._tables):
            return
        # B:B 是整列引用。INF、NaN 等定义名称可能被 Tokenizer 识别为数字。
        if _DIRECT_REF.fullmatch(ref) and ":" in ref:
            self._require_direct(ref, ref, cell, formula)
            return
        for part in ref.split(":"):
            key = part.lstrip("@").casefold()
            if key in self._tables or key in defined_names:
                kind = "表格" if key in self._tables else "定义名称"
                raise _fail(
                    cell,
                    formula,
                    f"公式引用了不会复制的{kind}「{part}」，请改为直接引用{_VALUES}",
                )

    def _token_text(
        self,
        token: Token,
        index: int,
        tokens: Sequence[Token],
        functions: list[str],
        cell: str,
        formula: str,
    ) -> str | None:
        """返回 token 的新文本(无需改写时 None);不安全时抛 FormulaRedirectError。"""
        if token.type == Token.FUNC:
            if token.subtype == Token.OPEN:
                # 明细!B2:INDEX( 的起点与函数在同一标记中，分别处理。
                start, _, head = token.value[:-1].rpartition(":")
                if "!" in head:
                    raise _fail(cell, formula, _UNPARSABLE)
                name = head.lstrip("@").casefold().removeprefix("_xlfn.")
                if "indirect" in functions and name not in _NUMERIC_FUNCTIONS:
                    raise _fail(cell, formula, self._indirect(f"由函数 {name.upper()} 动态生成"))
                functions.append(name)
                if "!" in start:
                    return f"{self._redirect_reference(start, cell, formula)}:{head}("
            elif functions:
                functions.pop()
            return None
        if token.type == Token.OPERAND:
            if token.subtype == Token.TEXT:
                if "indirect" in functions and "!" in token.value:
                    raise _fail(cell, formula, self._indirect(f"文字 {token.value} 含跨表引用"))
            elif token.subtype == Token.ERROR and token.value.startswith("#REF!"):
                following = _neighbor(tokens, index)
                ref = token.value
                if following is not None and following.type == Token.OPERAND:
                    ref += following.value
                raise _fail(cell, formula, _BROKEN.format(ref=ref))
            elif token.subtype == Token.RANGE:
                if "indirect" in functions:
                    raise _fail(cell, formula, self._indirect(f"引用了单元格 {token.value}"))
                if "!" in token.value:
                    # INDEX(...):明细!B3 中的冒号与终点合并。冒号两侧的空白可能
                    # 也会把区间拆开，仅在另一侧确有参数时拆出端点。
                    if token.value.startswith(":"):
                        before = _neighbor(tokens, index, -1)
                        if before is not None and (
                            before.subtype == Token.CLOSE or "!" in before.value
                        ):
                            return ":" + self._redirect_reference(token.value[1:], cell, formula)
                    if token.value.endswith(":"):
                        after = _neighbor(tokens, index)
                        if after is not None and after.subtype in (Token.OPEN, Token.RANGE):
                            return self._redirect_reference(token.value[:-1], cell, formula) + ":"
                    return self._redirect_reference(token.value, cell, formula)
        return None

    def _map_target(
        self,
        name: str,
        tokens: Sequence[Token],
        index: int,
        arguments: dict[int, str],
        cell: str,
        formula: str,
    ) -> None:
        """只改 SHEET 的表名或 HYPERLINK 的同簿目标。显示文字仍按普通公式处理。"""
        following = (i for i in range(index + 1, len(tokens)) if tokens[i].type != Token.WSPACE)
        first = next(following, None)
        if first is None:
            raise _fail(cell, formula, _UNPARSABLE)
        arg = tokens[first]
        if name == "sheet" and arg.type == Token.FUNC and arg.subtype == Token.CLOSE:
            return  # SHEET() 返回当前表序号。
        end = next(following, None)
        complete = end is not None and tokens[end].value in (",", ")")
        if arg.type == Token.OPERAND:
            if name == "sheet" and complete and arg.subtype == Token.RANGE:
                return  # 直接引用由常规路径检查和重定向。
            if arg.subtype == Token.TEXT:
                value = arg.value[1:-1].replace('""', '"')
                if name == "hyperlink" and value.strip() and not value.lstrip().startswith("#"):
                    return  # 外部网址与文件路径，保留片段和查询字符串。
                if complete and name == "sheet":
                    quoted = "'" + value.replace("'", "''") + "'"
                    target = self._resolve(quoted, value, cell, formula)[0]
                    arguments[first] = '"' + target.replace('"', '""') + '"'
                    return
                if complete and value.startswith("#"):
                    if "!" not in value:
                        self._require_direct(value[1:], value, cell, formula)
                        return
                    target = self._redirect_reference(value[1:], cell, formula)
                    arguments[first] = '"#' + target.replace('"', '""') + '"'
                    return
        raise _fail(cell, formula, f"无法确定 {name.upper()} 目标，请改用明确的表名或地址{_VALUES}")

    def _check_indirect(self, argument: str, cell: str, formula: str) -> None:
        # 文字没有 ! 也可能指向丢失的定义名称，例如 INDIRECT("Amount")。
        # 明确的本表坐标和 "A"&ROW() 依旧有效；不尝试计算任意字符串表达式。
        literal = re.fullmatch(r'"([^"]+)"(?:\s*,\s*(?:TRUE|1))?', argument, re.IGNORECASE)
        current_row = re.fullmatch(
            r'"(\$?[a-zA-Z]{1,3})"\s*&\s*ROW\(\s*\)', argument, re.IGNORECASE
        )
        if literal:
            self._require_direct(literal[1], "INDIRECT", cell, formula)
        elif current_row:
            self._require_direct(current_row[1] + "1", "INDIRECT", cell, formula)
        else:
            raise _fail(cell, formula, self._indirect("可能引用定义名称，无法确认本表坐标"))

    @staticmethod
    def _indirect(reason: str) -> str:
        return (
            f"INDIRECT 的参数({reason})在合并前无法确定,"
            f"合并后可能指向其他来源的工作表;请改为直接引用{_VALUES}"
        )

    def _redirect_reference(self, ref: str, cell: str, formula: str) -> str:
        marks = _marks(ref)
        bangs = [i for i, char in marks if char == "!"]
        if any(ref[max(0, end - 4) : end + 1] == "#REF!" for end in bangs):
            raise _fail(cell, formula, _BROKEN.format(ref=ref))
        colons = [i for i, char in marks if char == ":"]
        if colons and bangs and colons[0] < bangs[0]:
            raise _fail(cell, formula, _THREE_D.format(ref=ref))  # 明细:汇总!B2
        if len(bangs) == 1:
            head, rest = ref[: bangs[0]], ref[bangs[0] + 1 :]
            self._require_direct(rest, ref, cell, formula)
            return self._resolve(head, ref, cell, formula)[1] + "!" + rest
        if len(bangs) == 2 and len(colons) == 1 and bangs[0] < colons[0] < bangs[1]:
            # 工作表!A1:工作表!B2:两端各带表名,解析到同一张输出表才合法
            first = ref[: bangs[0]], ref[bangs[0] + 1 : colons[0]]
            second = ref[colons[0] + 1 : bangs[1]], ref[bangs[1] + 1 :]
            self._require_direct(f"{first[1]}:{second[1]}", ref, cell, formula)
            (first_key, first_head), (second_key, second_head) = (
                self._resolve(head, ref, cell, formula) for head, _ in (first, second)
            )
            if first_key != second_key:
                raise _fail(
                    cell,
                    formula,
                    f"区间 {ref} 跨越两个工作表,合并后可能指向其他来源,无法安全重定向;"
                    f"请改为对各工作表的直接引用{_VALUES}",
                )
            return f"{first_head}!{first[1]}:{second_head}!{second[1]}"
        raise _fail(cell, formula, f"无法识别的跨工作表引用 {ref};请改为直接引用{_VALUES}")

    @staticmethod
    def _require_direct(rest: str, ref: str, cell: str, formula: str) -> None:
        """引用的单元格部分必须是直接坐标:A1、$B$2、A1:B2、B:B、2:2。"""
        if not _DIRECT_REF.fullmatch(rest):
            raise _fail(cell, formula, _NOT_DIRECT.format(ref=ref, rest=rest))
        # 超出表格范围的 XFE1 等可以是定义名称，不可当成有效的单元格重写。
        for endpoint in rest.replace("$", "").upper().split(":"):
            column = endpoint.rstrip("0123456789")
            row = endpoint[len(column) :]
            if (len(column) == 3 and column > "XFD") or (
                row and (len(row) > 7 or not 1 <= int(row) <= 1_048_576)
            ):
                raise _fail(cell, formula, _NOT_DIRECT.format(ref=ref, rest=rest))

    def _resolve(self, text: str, ref: str, cell: str, formula: str) -> tuple[str, str]:
        """把引用中的工作表名部分换成输出名,返回 (输出工作表名, 新的工作表名部分)。"""
        name, quoted = _parse_sheet(text)
        if "[" in name or "]" in name:
            raise _fail(
                cell,
                formula,
                f"引用了外部工作簿 {ref};合并不保留外部链接,请先在源文件中断开链接{_VALUES}",
            )
        if ":" in name:  # 'Sheet 1:Sheet 2'!A1
            raise _fail(cell, formula, _THREE_D.format(ref=ref))
        status, info = self._index.resolve(name)
        if status == "target":
            return info, _render_sheet(info, quoted)
        if status == "hidden":
            raise _fail(
                cell,
                formula,
                f"引用了未进入输出的隐藏工作表「{info}」;"
                f"请包含隐藏工作表(CLI 加 --include-hidden){_VALUES}",
            )
        if status == "ambiguous":
            raise _fail(
                cell,
                formula,
                f"引用「{name}」可能指 {info},无法确定是哪一张工作表;"
                f"请改用与工作表名大小写一致的引用{_VALUES}",
            )
        raise _fail(
            cell,
            formula,
            f"引用了源工作簿中不存在的工作表「{name}」;请在源文件中修正该引用{_VALUES}",
        )
