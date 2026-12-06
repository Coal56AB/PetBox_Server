"""Проверка музыкального плана и преобразование в штатные команды PetBox."""

import re
from typing import NamedTuple

from voice_music import (FIND_STEPS, MusicQuery, ORDERS, PLAYER_STEPS, PLAYLIST_ID,
                         SEEK_STEPS, SOURCE_STEPS, VK_FIND_STEPS, VK_PLAYLIST_ID, VOLUME_STEPS,
                         pack_plan, source_start_command)


PLANNER_INSTRUCTIONS = (
    " Для музыки сам выбирай действия по смыслу всей реплики, общему контексту и фактическому состоянию. "
    "Для названного трека или плейлиста Яндекса используй MUSIC_FIND_TRACK или MUSIC_FIND_PLAYLIST "
    "даже без других действий. В query передай название или исполнителя без слов команды. "
    "Чтобы самому выбрать сохранённый плейлист Яндекса, сначала верни один шаг MUSIC_READ_LIBRARY. "
    "После получения music_library_sample выбери плейлист и передай его id в query шага MUSIC_PLAY_PLAYLIST_ID "
    "с index 0. Для VK при find_vk доступны MUSIC_FIND_VK_TRACK, MUSIC_FIND_VK_PLAYLIST и "
    "MUSIC_PLAY_VK_PLAYLIST_ID. Для запуска по ID сначала прочитай медиатеку и используй ID только из списка "
    "нужного сервиса. Выбирай сервис по запросу пользователя или активному источнику. "
    "Чтобы выбрать плейлист из медиатеки без точного названия, верни MUSIC_READ_LIBRARY, даже если сервис указан явно. "
    "Копируй ID из полученного списка. Если попросили другой "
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
        provider = "VK " if self.lookup.provider == "VK" else ""
        return pack_plan(tuple(f"MUSIC FIND {provider}{ticket}" if item is None else item for item in self.commands))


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
        elif action in (*FIND_STEPS, PLAYLIST_ID, *VK_FIND_STEPS, VK_PLAYLIST_ID) and lookup is None:
            vk = action in (*VK_FIND_STEPS, VK_PLAYLIST_ID)
            provider = "VK" if vk else "YANDEX"
            if provider not in sources or not catalog.get("find_vk" if vk else "find"):
                return None
            if action in (PLAYLIST_ID, VK_PLAYLIST_ID):
                key = (provider, query) if vk else query
                if key not in playlists:
                    return None
                lookup = MusicQuery(query, "playlist_id", provider)
                playlist_title = playlists[key]
            else:
                lookup = MusicQuery(query, (VK_FIND_STEPS if vk else FIND_STEPS)[action], provider)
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
