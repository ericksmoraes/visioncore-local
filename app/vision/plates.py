"""Normalização e validação de placas brasileiras.

Formatos aceitos:
  antiga   LLL9999   (ex.: ABC1234)
  mercosul LLL9L99   (ex.: ABC1D23)
A 5ª posição pode ser letra ou dígito, então nunca é "corrigida" automaticamente.
"""
import re

MERCOSUL = re.compile(r"^[A-Z]{3}[0-9][A-Z][0-9]{2}$")
ANTIGA = re.compile(r"^[A-Z]{3}[0-9]{4}$")

# Confusões típicas do OCR. Usadas só quando o caractere lido é do tipo errado para a posição.
DIGIT_TO_LETTER = {"0": "O", "1": "I", "2": "Z", "3": "B", "4": "A", "5": "S", "6": "G", "7": "T", "8": "B", "9": "B"}
LETTER_TO_DIGIT = {"O": "0", "Q": "0", "D": "0", "U": "0", "C": "0", "I": "1", "L": "1", "J": "1",
                   "Z": "2", "E": "3", "A": "4", "S": "5", "G": "6", "T": "7", "B": "8", "R": "8"}

LETTER_POSITIONS = (0, 1, 2)
DIGIT_POSITIONS = (3, 5, 6)
NOISE_TOKENS = ("BRASIL", "BRAZIL", "MERCOSUL", "MERCOSUR")

Learned = dict[tuple[str, str], str]


def clean(text: str) -> str:
    return re.sub(r"[^A-Z0-9]", "", (text or "").upper())


def plate_format(plate: str) -> str:
    if MERCOSUL.match(plate):
        return "mercosul"
    if ANTIGA.match(plate):
        return "antiga"
    return "invalida"


def fix_positions(window: str, learned: Learned | None = None) -> str:
    learned = learned or {}
    chars = list(window)
    for i in LETTER_POSITIONS:
        c = chars[i]
        if not c.isalpha():
            chars[i] = learned.get(("letter", c)) or DIGIT_TO_LETTER.get(c, c)
    for i in DIGIT_POSITIONS:
        c = chars[i]
        if not c.isdigit():
            chars[i] = learned.get(("digit", c)) or LETTER_TO_DIGIT.get(c, c)
    return "".join(chars)


def best_plate(raw_text: str, learned: Learned | None = None) -> tuple[str, str, str]:
    """Retorna (placa, formato, janela_lida). janela_lida é o trecho de 7 caracteres antes da correção."""
    text = clean(raw_text)
    if len(text) > 7:
        for token in NOISE_TOKENS:
            text = text.replace(token, "")
        if len(text) > 7 and text.startswith("BR"):
            text = text[2:]
    if len(text) < 7:
        return text, "invalida", text
    windows = [text[i:i + 7] for i in range(len(text) - 6)]
    for window in windows:
        fixed = fix_positions(window, learned)
        fmt = plate_format(fixed)
        if fmt != "invalida":
            return fixed, fmt, window
    return fix_positions(windows[0], learned), "invalida", windows[0]


def edit_distance(a: str, b: str) -> int:
    if a == b:
        return 0
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1]


def confusions_from_correction(window: str, corrected: str) -> list[tuple[str, str, str]]:
    """Pares (tipo_posição, lido, correto) úteis para o aprendizado.

    Só registramos casos em que o OCR leu um caractere do tipo errado para a posição
    (ex.: dígito onde deveria haver letra), que é exatamente o que fix_positions usa.
    """
    if len(window) != 7 or len(corrected) != 7:
        return []
    pairs = []
    for i in LETTER_POSITIONS:
        if not window[i].isalpha() and corrected[i].isalpha():
            pairs.append(("letter", window[i], corrected[i]))
    for i in DIGIT_POSITIONS:
        if not window[i].isdigit() and corrected[i].isdigit():
            pairs.append(("digit", window[i], corrected[i]))
    return pairs


# Conversão oficial antiga -> Mercosul: o 2º dígito vira letra (0=A, 1=B, ..., 9=J).
MERCOSUL_LETTERS = "ABCDEFGHIJ"


def canonical_plate(plate: str) -> str:
    """Forma única para comparar placas: ABC1234 e ABC1C34 resultam em ABC1C34."""
    plate = clean(plate)
    if ANTIGA.match(plate):
        return plate[:4] + MERCOSUL_LETTERS[int(plate[4])] + plate[5:]
    return plate


# ---------------------------------------------------------------------------
# Validação rigorosa (padrão desde a v0.6): reduz falsos positivos.
#   antiga   LLL-NNNN   (letras nas posições 1-3, números nas 4-7)
#   mercosul LLLNLNN    (letra na 5ª posição)
# ---------------------------------------------------------------------------
FORMAT_POSITIONS = {
    "antiga": ("L", "L", "L", "N", "N", "N", "N"),
    "mercosul": ("L", "L", "L", "N", "L", "N", "N"),
}
STRICT_MAX_CORRECTIONS = 1


def display_plate(plate: str) -> str:
    """Formato de exibição: antiga com hífen (ABC-1234), Mercosul sem (ABC1D23)."""
    plate = clean(plate)
    return f"{plate[:3]}-{plate[3:]}" if ANTIGA.match(plate) else plate


def coerce(window: str, fmt: str, learned: Learned | None = None) -> tuple[str | None, int]:
    """Ajusta a janela ao formato posição a posição. Retorna (placa, nº de trocas) ou (None, 0)."""
    learned = learned or {}
    out, changes = [], 0
    for ch, kind in zip(window, FORMAT_POSITIONS[fmt]):
        if kind == "L":
            if ch.isalpha():
                out.append(ch)
                continue
            new = learned.get(("letter", ch)) or DIGIT_TO_LETTER.get(ch)
        else:
            if ch.isdigit():
                out.append(ch)
                continue
            new = learned.get(("digit", ch)) or LETTER_TO_DIGIT.get(ch)
        if not new:
            return None, 0
        out.append(new)
        changes += 1
    return "".join(out), changes


def analyze_plate(raw_text: str, learned: Learned | None = None, *, strict: bool = True,
                  band: str | None = None, max_corrections: int = STRICT_MAX_CORRECTIONS) -> dict:
    """Interpreta o texto lido. Em modo rigoroso, rejeita o que não for claramente uma placa.

    band: formato indicado pela cor da placa ("mercosul" se há faixa azul, "antiga" se não há,
          None se a imagem não tem cor suficiente, como no infravermelho noturno).
    Retorna dict com plate, format, window, corrections e reject (motivo, ou None se aceita).
    """
    upper = (raw_text or "").upper()
    hyphen = bool(re.search(r"[A-Z0-9]{3}\s*-\s*[A-Z0-9]{4}", upper))
    text = clean(raw_text)
    if len(text) > 7:
        for token in NOISE_TOKENS:
            text = text.replace(token, "")
        if len(text) > 7 and text.startswith("BR"):
            text = text[2:]
    result = {"plate": text, "format": "invalida", "window": text[:7], "corrections": 0, "reject": None}

    if strict:
        if len(text) != 7:
            result["reject"] = f"{len(text)} caracteres (placa tem 7)"
            return result
        windows = [text]
    else:
        if len(text) < 7:
            result["reject"] = "texto curto"
            return result
        windows = [text[i:i + 7] for i in range(len(text) - 6)]

    hint = band or ("antiga" if hyphen else None)
    best = None
    for window in windows:
        options = {}
        for fmt in ("mercosul", "antiga"):
            plate, changes = coerce(window, fmt, learned)
            if plate:
                options[fmt] = (plate, changes)
        if not options:
            continue
        if hint in options:
            chosen = hint
        else:
            chosen = min(options, key=lambda f: options[f][1])
        plate, changes = options[chosen]
        if best is None or changes < best[3]:
            best = (plate, chosen, window, changes)
        if changes == 0:
            break
    if best is None:
        result["reject"] = "caracteres não formam uma placa"
        return result
    plate, fmt, window, changes = best
    result.update(plate=plate, format=fmt, window=window, corrections=changes)
    if strict and changes > max_corrections:
        result.update(format="invalida", reject=f"precisaria trocar {changes} caracteres")
    return result
