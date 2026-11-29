"""Outil de calcul : le modèle n'effectue jamais un calcul « de tête ».

Il écrit à la place un bloc ```calc``` où chaque ligne nomme une valeur relevée (avec sa
source) ou un calcul ; ce module l'exécute de façon sûre (aucun code arbitraire) et remplace
le bloc par les valeurs, leurs sources puis le résultat.

    ```calc
    longueur = 12.40   # [1]
    largeur = 8.20     # [2]
    surface = longueur * largeur
    ```
"""

from __future__ import annotations

import ast
import math
import operator
import re

OPS = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul, ast.Div: operator.truediv,
       ast.Pow: operator.pow, ast.Mod: operator.mod, ast.FloorDiv: operator.floordiv}
UNARY = {ast.UAdd: operator.pos, ast.USub: operator.neg}
FUNCS = {"round": round, "min": min, "max": max, "abs": abs, "sqrt": math.sqrt, "sum": lambda *a: sum(a),
         "ceil": math.ceil, "floor": math.floor}
BLOCK = re.compile(r"```calc\s*\n(.*?)```", re.S)


class CalcError(ValueError):
    pass


def _eval(node, env: dict[str, float]) -> float:
    if isinstance(node, ast.Expression):
        return _eval(node.body, env)
    if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)) and not isinstance(node.value, bool):
        return node.value
    if isinstance(node, ast.Name):
        if node.id in env:
            return env[node.id]
        if node.id == "pi":
            return math.pi
        raise CalcError(f"valeur inconnue : {node.id}")
    if isinstance(node, ast.BinOp) and type(node.op) in OPS:
        left, right = _eval(node.left, env), _eval(node.right, env)
        if isinstance(node.op, ast.Pow) and abs(right) > 100:
            raise CalcError("exposant trop grand")
        try:
            return OPS[type(node.op)](left, right)
        except ZeroDivisionError as e:
            raise CalcError("division par zéro") from e
    if isinstance(node, ast.UnaryOp) and type(node.op) in UNARY:
        return UNARY[type(node.op)](_eval(node.operand, env))
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in FUNCS and not node.keywords:
        return FUNCS[node.func.id](*[_eval(a, env) for a in node.args])
    raise CalcError("expression non autorisée")


def fmt(x: float) -> str:
    if isinstance(x, float) and x.is_integer() and abs(x) < 1e15:
        x = int(x)
    s = f"{x:,.4f}".rstrip("0").rstrip(".") if isinstance(x, float) else f"{x:,}"
    return s.replace(",", " ").replace(".", ",")


def run_block(src: str) -> str:
    env: dict[str, float] = {}
    inputs, steps = [], []
    for raw in src.strip().splitlines():
        line, _, comment = raw.partition("#")
        line, comment = line.strip(), comment.strip()
        if not line:
            continue
        m = re.fullmatch(r"([A-Za-z_]\w*)\s*=\s*(.+)", line)
        if not m:
            raise CalcError(f"ligne incomprise : {line}")
        name, expr = m.groups()
        expr = re.sub(r"(?<=\d),(?=\d)", ".", expr)  # 12,40 → 12.40
        tree = ast.parse(expr, mode="eval")
        value = _eval(tree, env)
        env[name] = value
        is_input = isinstance(tree.body, ast.Constant) or (
            isinstance(tree.body, ast.UnaryOp) and isinstance(tree.body.operand, ast.Constant))
        label = name.replace("_", " ")
        if is_input:
            inputs.append(f"- {label} = {fmt(value)}" + (f" {comment}" if comment else " (source non indiquée)"))
        else:
            steps.append(f"- {label} = {expr.strip()} = **{fmt(value)}**")
    out = ["**Valeurs relevées**", *inputs] if inputs else []
    out += ["**Calcul (exécuté par l'outil, pas par le modèle)**", *steps]
    return "\n".join(out)


def apply_calc_blocks(text: str) -> str:
    def repl(m: re.Match) -> str:
        try:
            return run_block(m.group(1))
        except (CalcError, SyntaxError, TypeError, ValueError, OverflowError) as e:
            return f"_Calcul impossible ({e}) : vérifiez les valeurs ci-dessus._"
    return BLOCK.sub(repl, text)
