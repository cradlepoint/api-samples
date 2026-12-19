"""Pure logic for the Bulk Config app: CSV parsing, template placeholders,
per-row rendering, router identifiers and log redaction.

No network access and no web framework in here, so everything can be checked
on its own.

Template format
---------------
The JSON editor holds what NCM's device-level Edit Config screen shows under
"View Pending Changes": a two-element config diff ``[updates, removals]``.
``{"configuration": [updates, removals]}`` and a bare updates object are also
accepted. A value is made per-router by replacing it with a placeholder that
names a CSV column:

    "system_id": "{{hostname}}"          string
    "vrid": {{vrid}}                     bare placeholder, auto-typed
    "vrid": "{{vrid|int}}"               explicit type
    "ssid": "Site-{{store}}-guest"       interpolated into a longer string

Filters (after ``|``): str, int, float, bool, json, auto.
A bare placeholder is ``auto``: whole numbers, decimals, true/false and null
become JSON values, anything else stays a string. A quoted whole-value
placeholder with no filter always stays a string.
"""

import csv
import io
import json
import re

PLACEHOLDER_RE = re.compile(r"\{\{\s*([^{}|]+?)\s*(?:\|\s*([A-Za-z]+)\s*)?\}\}")
FILTERS = ("str", "int", "float", "bool", "json", "auto")
EMPTY_MODES = ("error", "empty", "omit")
ID_TYPES = ("id", "mac", "serial_number")

_OMIT = object()

_ID_COLUMN_GUESS = {
    "id": ("id", "router_id", "router id", "routerid"),
    "mac": ("mac", "mac_address", "mac address", "macaddress"),
    "serial_number": ("serial_number", "serial number", "serial", "sn"),
}
_LABEL_COLUMN_GUESS = ("name", "hostname", "system_id", "router_name", "site")


class TemplateError(ValueError):
    """The JSON template cannot be used."""


class RenderError(ValueError):
    """One CSV row cannot be rendered into a config."""


# ---------------------------------------------------------------------------
# CSV
# ---------------------------------------------------------------------------

def parse_csv(text):
    """Parse CSV text into ``(headers, rows)``.

    ``rows`` is a list of dicts: ``{"n": 1-based data row, "line": CSV line
    number, "data": {header: value}, "error": str|None}``. Blank lines are
    skipped. A row with more cells than headers is flagged rather than
    silently truncated, since that nearly always means an unquoted comma.
    """
    text = (text or "").lstrip("\ufeff")
    if not text.strip():
        return [], []
    reader = csv.reader(io.StringIO(text))
    try:
        raw_headers = next(reader)
    except StopIteration:
        return [], []
    headers = [h.strip() for h in raw_headers]
    while headers and headers[-1] == "":
        headers.pop()          # trailing commas from spreadsheet exports
    problems = []
    seen = set()
    for h in headers:
        if not h:
            problems.append("empty column header")
        elif h.lower() in seen:
            problems.append(f"duplicate column header '{h}'")
        seen.add(h.lower())
    if problems:
        raise ValueError("CSV header problem: " + "; ".join(problems))

    rows = []
    n = 0
    try:
        for cells in reader:
            if not cells or all(c.strip() == "" for c in cells):
                continue
            n += 1
            error = None
            extra = cells[len(headers):]
            if any(c.strip() for c in extra):
                error = (f"{len(cells)} cells but only {len(headers)} columns "
                         f"(unquoted comma?)")
            data = {h: (cells[i] if i < len(cells) else "")
                    for i, h in enumerate(headers)}
            rows.append({"n": n, "line": reader.line_num, "data": data,
                         "error": error})
    except csv.Error as exc:
        raise ValueError(f"CSV parse error near line {reader.line_num}: {exc}")
    return headers, rows


def find_column(headers, name):
    """Exact header match first, then a case-insensitive unique match."""
    if name in headers:
        return name
    folded = [h for h in headers if h.lower() == str(name).strip().lower()]
    return folded[0] if len(folded) == 1 else None


def guess_id_column(headers, id_type):
    for guess in _ID_COLUMN_GUESS.get(id_type, ()):
        for h in headers:
            if h.lower() == guess:
                return h
    return None


def guess_label_column(headers):
    for guess in _LABEL_COLUMN_GUESS:
        for h in headers:
            if h.lower() == guess:
                return h
    return None


# ---------------------------------------------------------------------------
# Router identifiers
# ---------------------------------------------------------------------------

def normalize_identifier(id_type, value):
    """Return the canonical identifier, or raise ValueError."""
    value = (value or "").strip()
    if not value:
        raise ValueError("router identifier is empty")
    if id_type == "id":
        if not value.isdigit():
            raise ValueError(f"router ID '{value}' is not a number")
        return str(int(value))
    if id_type == "mac":
        digits = re.sub(r"[:\-.\s]", "", value)
        if not re.fullmatch(r"[0-9A-Fa-f]{12}", digits):
            raise ValueError(f"'{value}' is not a MAC address")
        digits = digits.lower()
        return ":".join(digits[i:i + 2] for i in range(0, 12, 2))
    if id_type == "serial_number":
        return value.upper()      # NCM's serial filter is case-sensitive
    raise ValueError(f"unknown identifier type '{id_type}'")


# ---------------------------------------------------------------------------
# Template
# ---------------------------------------------------------------------------

def quote_bare_placeholders(text):
    """Turn placeholders written outside a JSON string into quoted ones.

    ``"vrid": {{vrid}}`` becomes ``"vrid": "{{vrid|auto}}"`` so the text can
    be parsed as JSON. Anything inside a string is left alone. Line breaks are
    never added or removed, so JSON error line numbers still match the editor.
    """
    out = []
    i, n = 0, len(text)
    in_str = False
    while i < n:
        ch = text[i]
        if in_str:
            out.append(ch)
            if ch == "\\" and i + 1 < n:
                out.append(text[i + 1])
                i += 2
                continue
            if ch == '"':
                in_str = False
            i += 1
            continue
        if ch == '"':
            in_str = True
            out.append(ch)
            i += 1
            continue
        if text.startswith("{{", i):
            end = text.find("}}", i + 2)
            if end != -1:
                m = PLACEHOLDER_RE.fullmatch(text[i:end + 2])
                if m:
                    flt = (m.group(2) or "auto").lower()
                    out.append(json.dumps("{{%s|%s}}" % (m.group(1), flt)))
                    i = end + 2
                    continue
        out.append(ch)
        i += 1
    return "".join(out)


def _normalize_shape(obj):
    """Return ``[updates, removals]`` from any accepted template shape."""
    if isinstance(obj, dict) and "configuration" in obj and len(obj) == 1:
        obj = obj["configuration"]
    if isinstance(obj, dict):
        return [obj, []]
    if isinstance(obj, list) and len(obj) in (1, 2):
        updates = obj[0]
        removals = obj[1] if len(obj) == 2 else []
        if isinstance(updates, dict) and isinstance(removals, list):
            return [updates, removals]
    raise TemplateError(
        "Expected the config diff from View Pending Changes: a list of two "
        "items, [ {settings to set}, [paths to remove] ]")


def parse_template(text):
    """Parse the editor text. Returns the normalized ``[updates, removals]``.

    Raises TemplateError with a line/column hint when the JSON is invalid.
    """
    if not (text or "").strip():
        raise TemplateError("The JSON template is empty")
    try:
        obj = json.loads(quote_bare_placeholders(text))
    except json.JSONDecodeError as exc:
        raise TemplateError(
            f"Invalid JSON at line {exc.lineno}, column {exc.colno}: {exc.msg}")
    return _normalize_shape(obj)


def _walk_strings(obj):
    if isinstance(obj, str):
        yield obj
    elif isinstance(obj, dict):
        for k, v in obj.items():
            yield k
            yield from _walk_strings(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from _walk_strings(v)


def find_placeholders(template):
    """Distinct ``(column, filter)`` pairs in order of first use."""
    seen, found = set(), []
    for s in _walk_strings(template):
        for m in PLACEHOLDER_RE.finditer(s):
            col = m.group(1)
            flt = (m.group(2) or "").lower()
            if (col, flt) not in seen:
                seen.add((col, flt))
                found.append((col, flt))
    return found


def check_placeholders(template, headers):
    """Return ``(missing_columns, bad_filters)`` for a parsed template."""
    missing, bad = [], []
    for col, flt in find_placeholders(template):
        if find_column(headers, col) is None and col not in missing:
            missing.append(col)
        if flt and flt not in FILTERS and flt not in bad:
            bad.append(flt)
    return missing, bad


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------

_TRUE = {"true", "yes", "y", "1", "on", "enabled"}
_FALSE = {"false", "no", "n", "0", "off", "disabled"}


def _auto(value):
    v = value.strip()
    if re.fullmatch(r"-?(0|[1-9]\d*)", v):
        return int(v)
    if re.fullmatch(r"-?(0|[1-9]\d*)\.\d+", v):
        return float(v)
    low = v.lower()
    if low == "true":
        return True
    if low == "false":
        return False
    if low == "null":
        return None
    return value


def _convert(value, flt, col):
    if flt in ("", "str"):
        return value
    if flt == "auto":
        return _auto(value)
    try:
        if flt == "int":
            return int(value.strip())
        if flt == "float":
            return float(value.strip())
        if flt == "json":
            return json.loads(value)
    except ValueError:
        raise RenderError(
            f"column '{col}' value '{_clip(value)}' is not valid for |{flt}")
    if flt == "bool":
        low = value.strip().lower()
        if low in _TRUE:
            return True
        if low in _FALSE:
            return False
        raise RenderError(
            f"column '{col}' value '{_clip(value)}' is not a yes/no value")
    raise RenderError(f"unknown filter '|{flt}'")


def _clip(value, limit=40):
    return value if len(value) <= limit else value[:limit] + "…"


def _render_str(s, row, headers, empty_mode):
    m = PLACEHOLDER_RE.fullmatch(s)
    if m:
        col = find_column(headers, m.group(1))
        if col is None:
            raise RenderError(f"column '{m.group(1)}' is not in the CSV")
        value = row.get(col, "")
        if value == "":
            if empty_mode == "omit":
                return _OMIT
            if empty_mode == "error":
                raise RenderError(f"column '{col}' is empty")
        return _convert(value, (m.group(2) or "").lower(), col) if value != "" \
            else ""

    def sub(match):
        col = find_column(headers, match.group(1))
        if col is None:
            raise RenderError(f"column '{match.group(1)}' is not in the CSV")
        value = row.get(col, "")
        if value == "" and empty_mode == "error":
            raise RenderError(f"column '{col}' is empty")
        return value

    return PLACEHOLDER_RE.sub(sub, s)


def _render(obj, row, headers, empty_mode):
    if isinstance(obj, str):
        return _render_str(obj, row, headers, empty_mode)
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            key = _render_str(k, row, headers, "error") if "{{" in k else k
            if not isinstance(key, str):
                key = str(key)
            val = _render(v, row, headers, empty_mode)
            if val is not _OMIT:
                out[key] = val
        # A block whose settings were all left out is dropped too, so an
        # empty "system": {} is never sent.
        return _OMIT if obj and not out else out
    if isinstance(obj, list):
        return [v for v in (_render(i, row, headers, empty_mode) for i in obj)
                if v is not _OMIT]
    return obj


def render_row(template, row, headers, empty_mode="error"):
    """Build the PATCH body for one CSV row.

    ``template`` is the normalized ``[updates, removals]``. Raises
    RenderError naming the column when a value cannot be filled in.
    """
    if empty_mode not in EMPTY_MODES:
        raise ValueError(f"empty_mode must be one of {EMPTY_MODES}")
    updates = _render(template[0], row, headers, empty_mode)
    removals = _render(template[1], row, headers, empty_mode)
    if updates is _OMIT:
        updates = {}
    if not updates and not removals:
        raise RenderError("nothing left to send after dropping empty values")
    return {"configuration": [updates, removals]}


# ---------------------------------------------------------------------------
# Redaction (for logs and anything shown after a push)
# ---------------------------------------------------------------------------

_SECRET_KEY_RE = re.compile(
    r"(^|_)(pass|passwd|password|passphrase|pwd|psk|secret|token|community"
    r"|key|keys)(_|$)")
_SECRET_SUFFIXES = ("psk", "password", "passwd", "secret", "passphrase")
REDACTED = "<redacted>"


def _is_secret_key(key):
    k = str(key).lower()
    return bool(_SECRET_KEY_RE.search(k)) or k.endswith(_SECRET_SUFFIXES)


def redact(obj):
    """Copy of ``obj`` with secret-looking settings replaced by a marker."""
    if isinstance(obj, dict):
        return {k: (REDACTED if _is_secret_key(k)
                    and isinstance(v, (str, int, float)) and not isinstance(v, bool)
                    else redact(v))
                for k, v in obj.items()}
    if isinstance(obj, list):
        return [redact(v) for v in obj]
    return obj


def secret_values(obj):
    """Every scalar value stored under a secret-looking key."""
    found = set()

    def walk(o):
        if isinstance(o, dict):
            for k, v in o.items():
                if (_is_secret_key(k) and isinstance(v, (str, int, float))
                        and not isinstance(v, bool) and str(v)):
                    found.add(str(v))
                else:
                    walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)

    walk(obj)
    return found


def scrub(text, secrets):
    """Mask secret values that an API error message may have echoed back."""
    for s in sorted(secrets, key=len, reverse=True):
        if len(s) >= 3:       # shorter values would mangle ordinary words
            text = text.replace(s, "***")
    return text
