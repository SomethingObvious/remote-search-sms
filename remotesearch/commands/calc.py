"""Arithmetic, and unit, temperature and currency conversion."""

import ast
import math
import operator
import re
from collections.abc import Callable
from typing import Any

from .. import net
from . import command

# The calculator walks the parsed expression itself instead of calling eval, so a
# text can only ever do arithmetic.
OPERATORS: dict[type, Callable[..., Any]] = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.FloorDiv: operator.floordiv,
    ast.Mod: operator.mod,
    ast.Pow: operator.pow,
    ast.USub: operator.neg,
    ast.UAdd: operator.pos,
}
FUNCTIONS: dict[str, Callable[..., Any]] = {
    "sqrt": math.sqrt,
    "abs": abs,
    "round": round,
    "sin": lambda x: math.sin(math.radians(x)),
    "cos": lambda x: math.cos(math.radians(x)),
    "tan": lambda x: math.tan(math.radians(x)),
    "log": math.log10,
    "ln": math.log,
}
CONSTANTS = {"pi": math.pi, "e": math.e}


class CalcError(Exception):
    pass


def _evaluate(node: ast.AST) -> float:
    if isinstance(node, ast.Expression):
        return _evaluate(node.body)
    if isinstance(node, ast.Constant) and isinstance(node.value, int | float):
        return node.value
    if isinstance(node, ast.Name) and node.id in CONSTANTS:
        return CONSTANTS[node.id]
    if isinstance(node, ast.UnaryOp) and type(node.op) in OPERATORS:
        return OPERATORS[type(node.op)](_evaluate(node.operand))
    if isinstance(node, ast.BinOp) and type(node.op) in OPERATORS:
        left, right = _evaluate(node.left), _evaluate(node.right)
        # 9**9**9 would take the process down trying to build the number.
        if isinstance(node.op, ast.Pow) and (abs(right) > 1000 or abs(left) > 1e100):
            raise CalcError("that power is too big to work out")
        return OPERATORS[type(node.op)](left, right)
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id in FUNCTIONS
        and len(node.args) == 1
        and not node.keywords
    ):
        return FUNCTIONS[node.func.id](_evaluate(node.args[0]))
    raise CalcError("it only does numbers, + - * / ^ %, brackets, sqrt, sin, cos, tan, log and ln")


def calculate(expression: str) -> float:
    """Work out an arithmetic expression the way it'd be typed on a phone."""
    text = (
        expression.strip()
        .rstrip("?=")
        .lower()
        .replace("\N{MULTIPLICATION SIGN}", "*")
        .replace("\N{DIVISION SIGN}", "/")
        .replace("\N{MINUS SIGN}", "-")
        .replace("\N{EN DASH}", "-")
        .replace("^", "**")
    )
    text = re.sub(r"(?<=\d),(?=\d{3}\b)", "", text)  # 1,000 is one thousand
    text = re.sub(r"(?<=[\d)])\s*x\s*(?=[\d(])", "*", text)  # 3 x 4
    text = re.sub(r"(\d+(?:\.\d+)?)\s*%\s*of\b", r"(\1/100)*", text)  # 15% of 80
    if len(text) > 100:
        raise CalcError("that's too long to work out")
    try:
        tree = ast.parse(text, mode="eval")
    except SyntaxError:
        raise CalcError("that isn't an expression it can read") from None
    try:
        result = _evaluate(tree)
        if isinstance(result, complex):
            raise CalcError("the answer isn't a real number")
        return float(result)
    except ZeroDivisionError:
        raise CalcError("it can't divide by zero") from None
    except (OverflowError, ValueError, TypeError):
        raise CalcError("the answer is out of range") from None


def number_text(value: float) -> str:
    """Up to 10 significant digits, without a trailing .0."""
    if value.is_integer() and abs(value) < 1e15:
        return f"{int(value):,}"
    return f"{value:,.10g}"


@command(
    "calc",
    "calculate",
    help="calc <sum>: arithmetic, like 'calc 15% of 80' or 'calc (3+4)^2'. It also knows "
    "sqrt, sin, cos, tan, log, ln and pi.",
)
def calc(expression: str) -> str:
    try:
        return f"{expression} = {number_text(calculate(expression))}"
    except CalcError as exc:
        return f"Couldn't work out '{expression}', as {exc}."


# Each unit's size in the base unit of its kind (metres, kilograms, litres, m/s).
UNITS: dict[str, tuple[str, float]] = {}
for kind, table in {
    "length": {
        ("mm", "millimetre", "millimeter"): 0.001,
        ("cm", "centimetre", "centimeter"): 0.01,
        ("m", "metre", "meter"): 1,
        ("km", "kilometre", "kilometer"): 1000,
        ("in", "inch", "inches"): 0.0254,
        ("ft", "foot", "feet"): 0.3048,
        ("yd", "yard"): 0.9144,
        ("mi", "mile"): 1609.344,
        ("nmi", "nautical mile"): 1852,
    },
    "weight": {
        ("mg", "milligram"): 0.000001,
        ("g", "gram"): 0.001,
        ("kg", "kilogram", "kilo"): 1,
        ("oz", "ounce"): 0.028349523125,
        ("lb", "lbs", "pound"): 0.45359237,
        ("st", "stone"): 6.35029318,
        ("tonne", "metric ton"): 1000,
    },
    "volume": {
        ("ml", "millilitre", "milliliter"): 0.001,
        ("l", "litre", "liter"): 1,
        ("tsp", "teaspoon"): 0.00492892159375,
        ("tbsp", "tablespoon"): 0.01478676478125,
        ("fl oz", "floz", "fluid ounce"): 0.0295735295625,
        ("cup",): 0.2365882365,
        ("pt", "pint"): 0.473176473,
        ("qt", "quart"): 0.946352946,
        ("gal", "gallon"): 3.785411784,
    },
    "speed": {
        ("km/h", "kmh", "kph"): 1 / 3.6,
        ("mph",): 0.44704,
        ("m/s",): 1,
        ("kn", "knot", "kt"): 1852 / 3600,
    },
    "area": {
        ("sqm", "m2", "sq m", "square metre", "square meter"): 1,
        ("sqft", "ft2", "sq ft", "square foot", "square feet"): 0.09290304,
        ("acre",): 4046.8564224,
        ("ha", "hectare"): 10000,
        ("sqkm", "km2", "sq km"): 1_000_000,
        ("sqmi", "mi2", "sq mi"): 2_589_988.110336,
    },
    "pressure": {
        ("pa", "pascal"): 1,
        ("hpa", "mbar", "millibar"): 100,
        ("kpa",): 1000,
        ("bar",): 100_000,
        ("psi",): 6894.757293168,
        ("inhg",): 3386.389,
    },
}.items():
    for names, size in table.items():
        for name in names:
            UNITS[name] = (kind, size)
TEMPERATURES = {"c": "C", "celsius": "C", "f": "F", "fahrenheit": "F", "k": "K", "kelvin": "K"}
# Common ISO 4217 currency codes so unknown 3-letter words ("ton", "mps") don't hit Frankfurter.
CURRENCIES = frozenset(
    """aud bgn brl cad chf cny czk dkk eur gbp hkd huf idr ils inr isk jpy krw mxn myr nok nzd
    php pln ron sek sgd thb try usd zar""".split()  # noqa: SIM905
)
CONVERSION = re.compile(r"(-?[\d,]*\.?\d+)\s*(.+?)\s+(?:to|in|into)\s+(.+)", re.IGNORECASE)
# Implicit math: must contain at least one arithmetic operator/percent and only math characters.
IMPLICIT_MATH = re.compile(r"^[\d\s.,()+\-*/^%\u00d7\u00f7\u2212]+=?$")


def _unit(name: str) -> str:
    """Normalize a unit name, so "Miles", "mile" and "mi." all read the same."""
    name = (
        name.lower()
        .replace("degrees ", "")
        .replace("deg ", "")
        .replace("\N{DEGREE SIGN}", "")
        .strip(" .?!")
    )
    if name in UNITS or name in TEMPERATURES:
        return name
    return name[:-1] if name.endswith("s") and name[:-1] in UNITS else name


def _temperature(value: float, src: str, dst: str) -> float:
    celsius = {"C": value, "F": (value - 32) * 5 / 9, "K": value - 273.15}[src]
    return {"C": celsius, "F": celsius * 9 / 5 + 32, "K": celsius + 273.15}[dst]


def _currency(value: float, src: str, dst: str) -> str | None:
    if src == dst:
        return f"{number_text(value)} {src} = {value:,.2f} {dst}"
    if value <= 0:
        return "Currency amounts have to be above zero."
    rates = net.get_json(
        "https://api.frankfurter.dev/v1/latest",
        "Frankfurter",
        params={"base": src, "symbols": dst, "amount": value},
    )
    rate = ((rates or {}).get("rates") or {}).get(dst)
    if rate is None:
        return (
            f"Frankfurter has no rate from {src} to {dst}. It covers about 30 currencies "
            "from the European Central Bank."
        )
    return f"{number_text(value)} {src} = {rate:,.2f} {dst} (ECB rate for {rates.get('date')})"


def _format_converted(raw: float) -> str:
    if raw != 0 and abs(raw) < 0.001:
        return f"{raw:.6g}"
    return number_text(round(raw, 4))


def implicit_convert(text: str) -> str | None:
    """Convert unambiguous unit/temperature queries typed without the 'convert' word."""
    match = CONVERSION.fullmatch(text.strip().rstrip("?!"))
    if not match:
        return None
    src, dst = _unit(match.group(2)), _unit(match.group(3))
    if (src in TEMPERATURES and dst in TEMPERATURES) or (
        src in UNITS and dst in UNITS and UNITS[src][0] == UNITS[dst][0]
    ):
        return convert(text)
    if src in CURRENCIES and dst in CURRENCIES:
        return convert(text)
    return None


def implicit_calc(text: str) -> str | None:
    """Evaluate plain arithmetic typed without 'calc', like '(3+4)*2' or '15% of 80'."""
    cleaned = text.strip().rstrip("?=")
    if not cleaned:
        return None
    has_percent = bool(re.search(r"\d\s*%\s*of\s+\d", cleaned, re.IGNORECASE))
    if not has_percent:
        if not IMPLICIT_MATH.fullmatch(cleaned):
            return None
        if not any(op in cleaned for op in "+*/^\u00d7\u00f7") and not re.search(
            r"\d\s*[-\u2212]\s*\d", cleaned
        ):
            return None
    try:
        return f"{cleaned} = {number_text(calculate(cleaned))}"
    except CalcError:
        return None


@command(
    "convert",
    "conv",
    "fx",
    help="convert <amount> <unit> to <unit>: length, weight, volume, speed, area, pressure, "
    "temperature or currency, like 'convert 10 km to mi'.",
    loose=True,
)
def convert(text: str) -> str | None:
    match = CONVERSION.fullmatch(text.strip().rstrip("?!"))
    if not match:
        return None
    value = float(match.group(1).replace(",", ""))
    src, dst = _unit(match.group(2)), _unit(match.group(3))
    if src in TEMPERATURES and dst in TEMPERATURES:
        a, b = TEMPERATURES[src], TEMPERATURES[dst]
        return f"{number_text(value)}{a} = {number_text(round(_temperature(value, a, b), 2))}{b}"
    if src in UNITS and dst in UNITS:
        (kind, size), (other, target) = UNITS[src], UNITS[dst]
        if kind != other:
            return f"Can't convert {kind} to {other}."
        amount = _format_converted(value * size / target)
        return f"{number_text(value)} {match.group(2)} = {amount} {match.group(3)}"
    if (
        re.fullmatch(r"[a-z]{3}", src)
        and re.fullmatch(r"[a-z]{3}", dst)
        and (src in CURRENCIES or dst in CURRENCIES)
    ):
        return _currency(value, src.upper(), dst.upper())
    return None
