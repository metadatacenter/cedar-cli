"""GitHub Actions expressions, as far as CEDAR's workflows use them.

A workflow's `if:` conditions and its `${{ }}` substitutions decide which steps run and what they
run with. Local CI evaluates the same expressions, so it runs what GitHub would run for a push to
`develop`. Anything outside the supported language raises UnsupportedExpression rather than
evaluating to a guess: the coverage check then reports the job as one local CI cannot answer for.
"""
from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass
from typing import Callable


class UnsupportedExpression(ValueError):
    """An expression local CI cannot evaluate the way GitHub would."""


_TOKEN = re.compile(r"""
    (?P<space>\s+)
  | (?P<number>-?(?:0x[0-9a-fA-F]+|\d+(?:\.\d+)?(?:[eE][+-]?\d+)?))
  | (?P<string>'(?:[^']|'')*')
  | (?P<operator>&&|\|\||==|!=|<=|>=|<|>|!|\(|\)|\[|\]|\.|,|\*)
  | (?P<name>[A-Za-z_][A-Za-z0-9_-]*)
""", re.VERBOSE)

STATUS_FUNCTIONS = frozenset({"success", "failure", "always", "cancelled"})
# Each function local CI evaluates, with the fewest and the most arguments it takes. None is no limit.
FUNCTIONS = {
    **{name: (0, 0) for name in STATUS_FUNCTIONS},
    "contains": (2, 2), "startswith": (2, 2), "endswith": (2, 2), "format": (1, None), "join": (1, 2),
    "tojson": (1, 1), "fromjson": (1, 1),
}
_NUMBER = re.compile(r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?")


@dataclass(frozen=True)
class _Token:
    kind: str
    value: str


def _tokens(text: str) -> list[_Token]:
    tokens = []
    position = 0
    while position < len(text):
        match = _TOKEN.match(text, position)
        if not match:
            raise UnsupportedExpression(f"cannot read the expression at {text[position:]!r}")
        position = match.end()
        kind = match.lastgroup
        if kind != "space":
            tokens.append(_Token(kind, match.group(kind)))
    return tokens


class _Missing:
    """A property that does not exist: null to the expression, distinct from a stored null."""


def _null(value):
    return None if isinstance(value, _Missing) else value


def truthy(value) -> bool:
    value = _null(value)
    if value is None or value is False:
        return False
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return value != 0 and not math.isnan(value)
    if isinstance(value, str):
        return value != ""
    return True


def _number(value):
    value = _null(value)
    if value is None:
        return 0
    if isinstance(value, bool):
        return 1 if value else 0
    if isinstance(value, (int, float)):
        return value
    if isinstance(value, str):
        text = value.strip()
        if text == "":
            return 0
        if re.fullmatch(r"0[xX][0-9a-fA-F]+", text):
            return int(text, 16)
        return float(text) if _NUMBER.fullmatch(text) else math.nan
    return math.nan


def _equal(left, right) -> bool:
    left, right = _null(left), _null(right)
    if isinstance(left, (dict, list)) or isinstance(right, (dict, list)):
        # GitHub holds two objects or arrays equal only when they are the same one.
        return left is right
    if isinstance(left, str) and isinstance(right, str):
        return left.lower() == right.lower()
    if type(left) is type(right):
        return left == right
    return _number(left) == _number(right)


def _compare(operator: str, left, right) -> bool:
    left, right = _null(left), _null(right)
    if isinstance(left, str) and isinstance(right, str):
        left, right = left.lower(), right.lower()
    else:
        left, right = _number(left), _number(right)
        if math.isnan(left) or math.isnan(right):
            return False
    return {"<": left < right, "<=": left <= right, ">": left > right, ">=": left >= right}[operator]


def to_string(value) -> str:
    value = _null(value)
    if value is None:
        return ""
    if value is True:
        return "true"
    if value is False:
        return "false"
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    if isinstance(value, (dict, list)):
        return json.dumps(value, indent=2)
    return str(value)


def _format(template: str, *arguments) -> str:
    def replace(match):
        if match.group(0) in ("{{", "}}"):
            return match.group(0)[0]
        if match.group(1) is None:
            raise UnsupportedExpression(f"format() has an unpaired {match.group(0)!r}")
        index = int(match.group(1))
        if index >= len(arguments):
            raise UnsupportedExpression(f"format() has no argument {index}")
        return to_string(arguments[index])
    return re.sub(r"\{\{|\}\}|\{(\d+)\}|[{}]", replace, template)


@dataclass(frozen=True)
class _Literal:
    value: object


@dataclass(frozen=True)
class _Context:
    name: str


@dataclass(frozen=True)
class _Member:
    base: object
    key: object


@dataclass(frozen=True)
class _Call:
    name: str
    arguments: tuple


@dataclass(frozen=True)
class _Not:
    operand: object


@dataclass(frozen=True)
class _Binary:
    operator: str
    left: object
    right: object


class _Parser:
    """Reads an expression into a tree, refusing whatever local CI could not evaluate.

    Reading and evaluating are separate so that the coverage check can judge an expression without
    the values it reads, and so that `&&` and `||` leave the side GitHub would not evaluate alone.
    """

    def __init__(self, text: str):
        self.tokens = _tokens(text)
        self.index = 0

    def peek(self, value: str) -> bool:
        # A quoted string can hold any operator's text, so only the kind tells them apart.
        return (self.index < len(self.tokens) and self.tokens[self.index].kind == "operator"
                and self.tokens[self.index].value == value)

    def take(self, value: str | None = None) -> _Token:
        if self.index >= len(self.tokens):
            raise UnsupportedExpression("the expression ends early")
        token = self.tokens[self.index]
        if value is not None and not self.peek(value):
            raise UnsupportedExpression(f"expected {value!r}, found {token.value!r}")
        self.index += 1
        return token

    def parse(self):
        node = self.disjunction()
        if self.index != len(self.tokens):
            raise UnsupportedExpression(f"unexpected {self.tokens[self.index].value!r}")
        return node

    def _binary(self, operand, *operators):
        node = operand()
        while any(self.peek(operator) for operator in operators):
            node = _Binary(self.take().value, node, operand())
        return node

    def disjunction(self):
        return self._binary(self.conjunction, "||")

    def conjunction(self):
        return self._binary(self.equality, "&&")

    def equality(self):
        return self._binary(self.comparison, "==", "!=")

    def comparison(self):
        return self._binary(self.unary, "<", "<=", ">", ">=")

    def unary(self):
        if self.peek("!"):
            self.take()
            return _Not(self.unary())
        return self.postfix(self.primary())

    def primary(self):
        token = self.take()
        if token.kind == "operator" and token.value == "(":
            node = self.disjunction()
            self.take(")")
            return node
        if token.kind == "number":
            text = token.value
            return _Literal(int(text, 16) if text.lower().startswith(("0x", "-0x")) else (
                float(text) if any(c in text for c in ".eE") else int(text)))
        if token.kind == "string":
            return _Literal(token.value[1:-1].replace("''", "'"))
        if token.kind != "name":
            raise UnsupportedExpression(f"unexpected {token.value!r}")
        name = token.value
        if name in ("true", "false"):
            return _Literal(name == "true")
        if name == "null":
            return _Literal(None)
        return self.call(name) if self.peek("(") else _Context(name)

    def call(self, name: str):
        self.take("(")
        arguments = []
        if not self.peek(")"):
            arguments.append(self.disjunction())
            while self.peek(","):
                self.take()
                arguments.append(self.disjunction())
        self.take(")")
        if name.lower() not in FUNCTIONS:
            raise UnsupportedExpression(f"the function {name}() is not available locally")
        fewest, most = FUNCTIONS[name.lower()]
        if len(arguments) < fewest or (most is not None and len(arguments) > most):
            raise UnsupportedExpression(f"{name}() does not take {len(arguments)} argument(s)")
        return _Call(name.lower(), tuple(arguments))

    def postfix(self, node):
        while True:
            if self.peek("."):
                self.take()
                if self.peek("*"):
                    raise UnsupportedExpression("object filters (.*) are not available locally")
                key = self.take()
                if key.kind not in ("name", "number"):
                    raise UnsupportedExpression(f"unexpected {key.value!r} after '.'")
                node = _Member(node, _Literal(key.value))
            elif self.peek("["):
                self.take()
                if self.peek("*"):
                    raise UnsupportedExpression("object filters ([*]) are not available locally")
                key = self.disjunction()
                self.take("]")
                node = _Member(node, key)
            else:
                return node


def _member(value, key):
    value = _null(value)
    if isinstance(value, dict):
        if isinstance(key, str):
            for name, item in value.items():
                if isinstance(name, str) and name.lower() == key.lower():
                    return item
        elif key in value:
            return value[key]
        return _Missing()
    if isinstance(value, list):
        index = _number(key)
        if isinstance(index, (int, float)) and not math.isnan(index) and float(index).is_integer():
            index = int(index)
            return value[index] if 0 <= index < len(value) else _Missing()
    return _Missing()


class _Evaluator:
    def __init__(self, context: dict, status: Callable[[str], bool] | None):
        self.context = context
        self.status = status

    def value(self, node):
        if isinstance(node, _Literal):
            return node.value
        if isinstance(node, _Context):
            if node.name not in self.context:
                raise UnsupportedExpression(f"the context {node.name!r} is not available locally")
            return self.context[node.name]
        if isinstance(node, _Member):
            return _member(self.value(node.base), _null(self.value(node.key)))
        if isinstance(node, _Not):
            return not truthy(self.value(node.operand))
        if isinstance(node, _Call):
            return self.call(node)
        left = self.value(node.left)
        if node.operator == "&&":
            return self.value(node.right) if truthy(left) else left
        if node.operator == "||":
            return left if truthy(left) else self.value(node.right)
        right = self.value(node.right)
        if node.operator == "==":
            return _equal(left, right)
        if node.operator == "!=":
            return not _equal(left, right)
        return _compare(node.operator, left, right)

    def call(self, node: _Call):
        if node.name in STATUS_FUNCTIONS:
            if self.status is None:
                raise UnsupportedExpression(f"{node.name}() is only meaningful in a condition")
            return self.status(node.name)
        arguments = [_null(self.value(argument)) for argument in node.arguments]
        first = arguments[0]
        if node.name == "contains":
            if isinstance(first, list):
                return any(_equal(item, arguments[1]) for item in first)
            return to_string(arguments[1]).lower() in to_string(first).lower()
        if node.name == "startswith":
            return to_string(first).lower().startswith(to_string(arguments[1]).lower())
        if node.name == "endswith":
            return to_string(first).lower().endswith(to_string(arguments[1]).lower())
        if node.name == "format":
            return _format(to_string(first), *arguments[1:])
        if node.name == "join":
            separator = to_string(arguments[1]) if len(arguments) > 1 else ","
            return separator.join(to_string(item) for item in first) if isinstance(first, list) \
                else to_string(first)
        if node.name == "tojson":
            return json.dumps(first, indent=2)
        try:
            return json.loads(to_string(first))
        except json.JSONDecodeError as error:
            raise UnsupportedExpression(f"fromJSON() could not read its argument: {error}") from error


def evaluate(text: str, context: dict, *, status: Callable[[str], bool] | None = None):
    """The value of one expression, without its `${{ }}` delimiters."""
    return _null(_Evaluator(context, status).value(_Parser(text).parse()))


def _children(node) -> tuple:
    if isinstance(node, _Member):
        return node.base, node.key
    if isinstance(node, _Call):
        return node.arguments
    if isinstance(node, _Not):
        return (node.operand,)
    if isinstance(node, _Binary):
        return node.left, node.right
    return ()


def _nodes(node):
    """Every node of a parsed expression, the node itself first."""
    yield node
    for child in _children(node):
        yield from _nodes(child)


def uses_status_function(text: str) -> bool:
    return any(isinstance(node, _Call) and node.name in STATUS_FUNCTIONS
               for node in _nodes(_Parser(text).parse()))


def _spans(text: str) -> list[tuple[int, int, str]]:
    """Where each `${{ }}` starts and ends in a text, and the expression between the delimiters.

    A closing `}}` inside a quoted string belongs to the string, as in `fromJSON('{"a":{"b":1}}')`.
    """
    spans = []
    start = text.find("${{")
    while start != -1:
        quoted = False
        position = start + 3
        while position < len(text) and (quoted or not text.startswith("}}", position)):
            if text[position] == "'":
                quoted = not quoted
            position += 1
        if position >= len(text):
            raise UnsupportedExpression(f"the expression at {text[start:start + 40]!r} is not closed")
        spans.append((start, position + 2, text[start + 3:position]))
        start = text.find("${{", position + 2)
    return spans


def whole_expression(text: str) -> str | None:
    """The expression a value consists of, when it is one `${{ }}` and nothing else.

    `${{ a }} ${{ b }}` also starts with `${{` and ends with `}}`, but it is text holding two
    expressions, so each is substituted into the text rather than the span between them evaluated.
    """
    spans = _spans(text)
    if len(spans) == 1 and spans[0][:2] == (0, len(text)):
        return spans[0][2]
    return None


def interpolate(value, context: dict):
    """A workflow value with every `${{ }}` replaced, recursively through lists and mappings."""
    if isinstance(value, str):
        whole = whole_expression(value)
        if whole is not None:
            return evaluate(whole, context)
        parts = []
        position = 0
        for start, end, expression in _spans(value):
            parts += [value[position:start], to_string(evaluate(expression, context))]
            position = end
        return "".join([*parts, value[position:]])
    if isinstance(value, list):
        return [interpolate(item, context) for item in value]
    if isinstance(value, dict):
        return {key: interpolate(item, context) for key, item in value.items()}
    return value


def condition_expression(text: str) -> str:
    """The expression an `if:` holds, with or without the `${{ }}` GitHub lets it leave out."""
    expression = str(text).strip()
    if "${{" not in expression:
        return expression
    whole = whole_expression(expression)
    if whole is None:
        raise UnsupportedExpression(f"a condition mixing text and expressions: {text!r}")
    return whole.strip()


def condition(text, context: dict, status: Callable[[str], bool]) -> bool:
    """Whether an `if:` holds. Without a status function, GitHub requires success() as well."""
    if text is None:
        return status("success")
    if isinstance(text, bool):
        return text and status("success")
    expression = condition_expression(text)
    if not uses_status_function(expression):
        return status("success") and truthy(evaluate(expression, context))
    return truthy(evaluate(expression, context, status=status))


def expressions_in(value) -> list[str]:
    """Every `${{ }}` expression a workflow value contains, for the coverage check."""
    if isinstance(value, str):
        return [expression.strip() for _start, _end, expression in _spans(value)]
    if isinstance(value, list):
        return [expression for item in value for expression in expressions_in(item)]
    if isinstance(value, dict):
        return [expression for item in value.values() for expression in expressions_in(item)]
    return []


def referenced_contexts(text: str, *, full: bool = False) -> set[str]:
    """What an expression reads of each context: `secrets.TOKEN` for one property, however it is
    written; `secrets.*` for one chosen by another value; `secrets` for the context as a whole."""
    references = set()

    def visit(node):
        if full and isinstance(node, _Member):
            path = []
            while isinstance(node, _Member):
                visit(node.key)
                key = node.key.value if isinstance(node.key, _Literal) else None
                path.append(key if isinstance(key, str) and "." not in key else "*")
                node = node.base
            if isinstance(node, _Context):
                references.add(".".join([node.name, *reversed(path)]))
            else:
                visit(node)
        elif isinstance(node, _Member) and isinstance(node.base, _Context):
            named = isinstance(node.key, _Literal) and isinstance(node.key.value, str)
            references.add(f"{node.base.name}.{node.key.value if named else '*'}")
            visit(node.key)
        elif isinstance(node, _Context):
            references.add(node.name)
        else:
            for child in _children(node):
                visit(child)

    visit(_Parser(text).parse())
    return references
