"""Языки: русский (основной) и кыргызский.

Ключ перевода — сам русский текст. tr("ky", "Нет доступа") вернёт кыргызский вариант, а если
перевода нет — русский текст (так новые фразы не ломают бота, а просто остаются по-русски).
Подстановки — как в str.format: tr(lang, "Зал «{name}»", name=...).
Значение подстановки, обёрнутое в L(...), тоже переводится (например, название роли).
"""
from i18n_ky import KY

LANGS = ("ru", "ky")
DEFAULT_LANG = "ru"


class L(str):
    """Подстановка, которую тоже нужно перевести: tr(lang, "Вы — {role}", role=L("тренер"))."""


def tr(lang: str | None, text: str, **kw) -> str:
    if lang == "ky":
        text = KY.get(text, text)
    if not kw:
        return text
    kw = {k: (tr(lang, v) if isinstance(v, L) else v) for k, v in kw.items()}
    return text.format(**kw)


def lang_from_telegram(language_code: str | None) -> str:
    """Язык по умолчанию — по языку Telegram: кыргызский, если он у человека кыргызский."""
    return "ky" if (language_code or "").lower().startswith("ky") else DEFAULT_LANG


def clean_lang(value) -> str:
    if value not in LANGS:
        raise ValueError("Неизвестный язык")
    return value
