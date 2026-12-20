"""Явные команды обмена с партнёром в речевом и текстовом разговоре."""

import re
from typing import NamedTuple

from Messages.partner_client import PartnerError


class PartnerRequest(NamedTuple):
    mode: str
    text: str | None = None
    confirmation: str | None = None


PREFIX = r"(?:(?:слушай|ну|давай|пожалуйста)[ ,]+)*"
COMMAND = re.compile(PREFIX + r"(?P<verb>отправь|пошли|передай|напиши|скинь|"
                     r"(?:(?:можешь|можно|хочу|я хочу)\s+(?:пожалуйста\s+)?)(?:отправить|послать|передать|написать|скинуть))"
                     r"\s+(?P<body>.+)", re.IGNORECASE)
RECIPIENT = r"(?:моему партн[её]ру|моей партн[её]рше|партн[её]ру|партн[её]рше|другой колонке)"
TEXT_PREFIX = re.compile(r"^(?:(?:текстовое|обычное)\s+)?(?:сообщение|текст)\b[\s,:-]*", re.IGNORECASE)
VOICE_REQUEST = re.compile(r"^(?:голосовое(?: сообщение)?|голосовушку|голосовую запись)$", re.IGNORECASE)
REACTIONS = (
    (r"(?:сердце|сердечко|сердечки|❤️|❤|💗)", "Сердечко", "Сердечко отправлено."),
    (r"(?:объятие|объятия|обнимашку|обнимашки)", "Обнимаю", "Объятие отправлено."),
    (r"(?:цветок|цветочек|цветы|цветочки|букет)", "Цветок для тебя", "Цветок отправлен."),
    (r"(?:поцелуй|поцелуйчик|поцелуйчики|😘|💋)", "Целую 😘", "Поцелуйчик отправлен."),
)
CANCEL = re.compile(r"(?:(?:нет|ну|ладно)[ ,]+)?(?:отмена|отмени|не отправляй|не надо|передумал[а]?|стоп)(?: (?:сообщение|отправку|голосовое|пожалуйста))?")


def partner_command(text):
    cleaned = text.strip()
    direct = re.fullmatch(PREFIX + r"(обними|поцелуй)\s+(?:моего\s+)?партн[её]ра[.!?]*", cleaned, re.IGNORECASE)
    if direct:
        reaction = REACTIONS[1] if direct[1].casefold() == "обними" else REACTIONS[3]
        return PartnerRequest("reaction", reaction[1], reaction[2])
    match = COMMAND.fullmatch(cleaned)
    if not match:
        return None
    body = re.sub(r"^пожалуйста[ ,]+", "", match["body"], flags=re.IGNORECASE)
    # Адресат может стоять до или после вида сообщения.
    before = re.match(RECIPIENT + r"(?:\s*[, :]\s*|$)", body, re.IGNORECASE)
    explicit = bool(before)
    if before:
        body = body[before.end():].strip()
    action_body = re.sub(r"[, ]+пожалуйста[.!?]*$", "", body, flags=re.IGNORECASE).strip()
    after = re.search(r"\s+" + RECIPIENT + r"[.!?]*$", action_body, re.IGNORECASE)
    if after:
        explicit = True
        body = action_body[:after.start()].strip()
        action_body = body
    for pattern, reaction, confirmation in REACTIONS:
        if re.fullmatch(pattern, action_body.rstrip(".!?").strip(), re.IGNORECASE):
            return PartnerRequest("reaction", reaction, confirmation)
    if VOICE_REQUEST.fullmatch(action_body.rstrip(".!?").strip()):
        return PartnerRequest("voice")
    prefix = TEXT_PREFIX.match(body)
    if prefix:
        body = body[prefix.end():].strip()
        addressed = re.match(RECIPIENT + r"(?:\s*[, :]\s*|$)", body, re.IGNORECASE)
        if addressed:
            body = body[addressed.end():].strip()
        elif not explicit and re.match(r"(?:мне|себе|ему|ей|маме|папе|другу|подруге|всем)\b", body, re.IGNORECASE):
            return None
        explicit = True
    if explicit:
        body = re.sub(r"^что(?:\s+|$)", "", body, flags=re.IGNORECASE).strip()
        return PartnerRequest("text", body if body.strip(" .!?") else None)
    return None


def partner_reply(conversations, token, text, client, *, wav=None, listening=False):
    pending = conversations.partner_mode(token)
    normalized = " ".join(re.sub(r"[,.!?]+", " ", text.casefold().replace("ё", "е")).split())
    if pending and CANCEL.fullmatch(normalized):
        conversations.clear_partner(token)
        return "Хорошо, не отправляю."
    if listening:
        return None
    command = partner_command(text) if pending != "voice" else None
    if command is None and not pending:
        return None
    if client is None:
        conversations.clear_partner(token)
        return "Обмен с партнёром пока не настроен."
    try:
        if command is not None:
            conversations.clear_partner(token)
            if command.mode == "reaction":
                client.send(text=command.text, kind="wish")
                return command.confirmation
            if command.mode == "text" and command.text:
                client.send(text=command.text)
                return "Сообщение отправлено."
            pair = client.pair()
            if not (pair["consent"] and pair["peer_consent"]):
                raise PartnerError("pair_inactive")
            if token is None:
                return "Скажи сообщение целиком одной фразой."
            conversations.set_partner(token, command.mode)
            return "Говори, запишу голосовое." if command.mode == "voice" else "Что передать?"
        if pending == "voice":
            if wav is None:
                return "Скажи фразу голосом, чтобы записать сообщение."
            if not wav:
                return "Запись получилась слишком длинной. Скажи ещё раз покороче."
            conversations.clear_partner(token)
            client.send(wav=wav)
            return "Голосовое сообщение отправлено."
        conversations.clear_partner(token)
        client.send(text=text)
        return "Сообщение отправлено."
    except PartnerError as error:
        conversations.clear_partner(token)
        return {
            "pair_inactive": "Партнёр ещё не подключён. Нужно согласие на обмен.",
            "message_too_long": "Сообщение слишком длинное. Сократи его или отправь голосовое.",
            "invalid_text": "Не удалось разобрать сообщение. Скажи ещё раз.",
            "invalid_wav": "Не удалось записать голосовое сообщение. Попробуй ещё раз.",
        }.get(error.code, "Не удалось подтвердить отправку сообщения. Попробуй позже.")
