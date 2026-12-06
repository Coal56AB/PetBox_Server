"""Проверка музыкального плана и преобразование в штатные команды PetBox."""

import re
from typing import NamedTuple

from voice_music import (FIND_STEPS, MusicQuery, ORDERS, PLAYER_STEPS, PLAYLIST_ID,
                         SEEK_STEPS, SOURCE_STEPS, VOLUME_STEPS, pack_plan, source_start_command)


PLANNER_INSTRUCTIONS = (
    " Для музыки сам выбирай действия по смыслу всей реплики, общему контексту и фактическому состоянию. "
    "Для названного трека или плейлиста Яндекса используй MUSIC_FIND_TRACK или MUSIC_FIND_PLAYLIST "
    "даже без других действий. В query передай название или исполнителя без слов команды. "
    "Чтобы самому выбрать сохранённый плейлист Яндекса, сначала верни один шаг MUSIC_READ_LIBRARY. "
    "После получения music_library_sample выбери плейлист и передай его id в query шага MUSIC_PLAY_PLAYLIST_ID "
    "с index 0. Копируй ID из полученного списка. Первым идёт случайный кандидат. Если попросили другой "
    "плейлист, сравни с предыдущим выбором из истории. Если выбор отсутствует, кратко ответь почему. "
    "Остальные шаги, например установка громкости и повтора, верни вместе с запуском в нужном порядке. "
    "Если условие опирается на текущее playing или source, проверь его по снимку и выбери одну ветвь. "
    "Короткое «да» после предложения о запуске подтверждает это предложение. "
    "Сведения о предыдущем плане означают, что он передан устройству, фактическое состояние бери из снимка."
)


class MusicPlan(NamedTuple):
    commands: tuple
    lookup: object
    playlist_title: object

    def bind(self, ticket=None):
        if self.lookup is None:
            return pack_plan(self.commands)
        if not isinstance(ticket, str) or not re.fullmatch(r"[a-f0-9]{32}", ticket):
            return None
        return pack_plan(tuple(f"MUSIC FIND {ticket}" if item is None else item for item in self.commands))


def compile_music_plan(decision, catalog, playlists):
    commands = []
    lookup = None
    playlist_title = None
    sources = catalog.get("available_sources", ())
    for action, index, query in decision.steps:
        if action in PLAYER_STEPS:
            command = PLAYER_STEPS[action]
        elif action in SOURCE_STEPS:
            command = source_start_command(SOURCE_STEPS[action], catalog)
        elif action in VOLUME_STEPS:
            command = VOLUME_STEPS[action]
        elif action == "VOLUME_SET":
            command = f"VOLUME SET {index}"
        elif action in ORDERS:
            command = f"MUSIC ORDER {action}"
        elif action in SEEK_STEPS:
            command = f"MUSIC SEEK {SEEK_STEPS[action] * index}"
        elif action == "SELECT" and catalog.get("source", "LOCAL") == "LOCAL" and index < len(catalog["tracks"]):
            command = f"MUSIC SELECT {catalog['generation']} {index}"
        elif (action in (*FIND_STEPS, PLAYLIST_ID) and lookup is None and catalog.get("find") and
              "YANDEX" in sources):
            if action == PLAYLIST_ID:
                if query not in playlists:
                    return None
                lookup = MusicQuery(query, "playlist_id")
                playlist_title = playlists[query]
            else:
                lookup = MusicQuery(query, FIND_STEPS[action])
            commands.append(None)
            continue
        else:
            return None
        if not command:
            return None
        commands.append(command)
    plan = MusicPlan(tuple(commands), lookup, playlist_title)
    if not plan.bind("0" * 32):
        return None
    return plan
