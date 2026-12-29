"""Small, closed comparison grammar. No execution of source or model text."""
import hashlib
import re
from fractions import Fraction

UNITS = {"ms": ("time", 1), "s": ("time", 1000), "min": ("time", 60000),
         "mm": ("length", 1), "cm": ("length", 10), "m": ("length", 1000)}
ROW = re.compile(r"([A-Za-z][\w-]{0,40}):\s*(.+)")
RATE = re.compile(r"(\d{1,12}) (\w+) (?:among|of|out of) (\d{1,12})")
VALUE = re.compile(r"(-?\d{1,12}(?:\.\d{1,12})?) (ms|s|min|mm|cm|m)")


def verify(question, sources, answer):
    """Compare two complete labeled records. Reject ambiguous supported tasks."""
    q = question.strip().lower()
    result = {"status": "unchecked"}
    match = re.fullmatch(r"which (?:arm|group|site|sample) (?:had|has) (?:(?:the|a) )?"
                        r"(higher|lower|longer|shorter) (?:(\w+) )?(rate|duration|distance|length)\??", q)
    if not match:
        return result
    result["status"] = "unresolved"
    comparison, qualifier, measure = match.groups()
    if measure == "rate" and comparison in ("shorter", "longer") or measure != "rate" and qualifier:
        return result
    rows = [(sid, part.strip()) for sid, text in sources.items()
            for part in re.split(r"\.\s+|[;\n]", text.strip().rstrip(".")) if part.strip()]
    if len(rows) != 2:
        return result
    values, trace = {}, []
    metric = None
    for sid, part in rows:
        row = ROW.fullmatch(part)
        if not row or row[1].lower() == "tie" or row[1].lower() in values:
            return result
        label, raw = row.groups()
        if measure == "rate":
            m = RATE.fullmatch(raw)
            if not m or not 0 <= int(m[1]) <= int(m[3]) or int(m[3]) == 0:
                return result
            kind, value = m[2].lower(), Fraction(int(m[1]), int(m[3]))
            if qualifier and qualifier != kind.removesuffix("s"):
                return result
            operation = f"{m[1]}/{m[3]}"
        else:
            m = VALUE.fullmatch(raw)
            if not m:
                return result
            kind, factor = UNITS[m[2]]
            if kind != ("time" if measure == "duration" else "length"):
                return result
            value = Fraction(m[1]) * factor
            operation = f"{m[1]} * {factor}"
        if metric is not None and metric != kind:
            return result
        metric = kind
        values[label.lower()] = value
        trace.append(dict(source=sid, offset=sources[sid].index(part), label=label,
                          sha256=hashlib.sha256(sources[sid].encode()).hexdigest(),
                          operation=operation, exact=str(value)))
    direction = "min" if comparison in ("lower", "shorter") else "max"
    winner = (min if direction == "min" else max)(values, key=values.get)
    if len(set(values.values())) == 1:
        winner = "tie"
    result.update(trace=trace, direction=direction, expected=winner,
                  unit="proportion" if measure == "rate" else "ms" if metric == "time" else "mm")
    choice = answer.strip().lower().rstrip(".")
    for label in values:
        if choice == label or choice in (f"{label} has the higher withdrawal rate", f"{label} had the higher withdrawal rate") and "higher withdrawal rate" in q:
            choice = label
            break
    if choice in values or choice == "tie":
        result["status"] = "verified" if choice == winner else "contradicted"
    return result
