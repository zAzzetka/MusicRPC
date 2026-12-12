"""Статистика прослушанного: сохраняется между запусками в history.json рядом с config.json.

Зачем: History в памяти живёт до выхода из программы, а хочется видеть картину за всё время —
сколько треков и часов послушано, какие исполнители и треки самые частые, во сколько
обычно играет музыка и из какого плеера.

Пишем только название и исполнителя (плюс ссылку, если нашлась) — приватных данных нет.
Хеш пары «исполнитель+название» нужен, чтобы не раздувать файл и быстро искать повторы.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
import time
from collections import Counter
from dataclasses import asdict, dataclass, field
from pathlib import Path

log = logging.getLogger("ymrpc.stats")

MAX_TRACKS = 300        # детальные карточки треков (для топ-треков и поиска)
MAX_PLAYS = 2000        # последние события проигрывания
FLUSH_SECONDS = 60.0    # как часто сбрасывать на диск, если изменения приходят непрерывно


def track_key(artist: str, title: str) -> str:
    """Короткий устойчивый хеш пары «исполнитель — название»."""
    from .textmatch import norm

    raw = f"{norm(artist)}\x1f{norm(title)}".lower()
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]


@dataclass
class TrackCard:
    artist: str = ""
    title: str = ""
    link: str = ""
    plays: int = 0
    seconds: float = 0.0
    first_seen: float = 0.0
    last_played: float = 0.0


@dataclass
class PlayEvent:
    key: str = ""
    artist: str = ""
    title: str = ""
    when: float = 0.0
    seconds: float = 0.0     # сколько реально послушано (по нашим часам)
    app_id: str = ""         # из какого плеера


def _num(value, default: float = 0.0) -> float:
    try:
        result = float(value)
    except (TypeError, ValueError):
        return default
    return result if result == result and result >= 0 else default  # NaN и минус отбрасываем


def _int(value, default: int = 0) -> int:
    try:
        result = int(value)
    except (TypeError, ValueError):
        return default
    return max(result, 0)


def _text(value, limit: int = 200) -> str:
    return value if isinstance(value, str) else ""


class StatsStore:
    """Потокобезопасное хранилище статистики. Методы дёргают из рабочего потока, читают из UI."""

    def __init__(self, path: Path | None = None):
        self.path = path
        self._lock = threading.Lock()
        self._dirty = False
        self._last_flush = time.time()
        self.total_seconds = 0.0
        self.days: dict[str, float] = {}          # "2026-12-12" -> секунд прослушано
        self.hours: list[int] = [0] * 24           # локальные часы -> число переключений трека
        self.apps: Counter = Counter()             # идентификатор плеера -> число треков
        self.tracks: dict[str, TrackCard] = {}
        self.plays: list[PlayEvent] = []           # от старых к новым
        if path is not None:
            self._load()

    # -- загрузка / сохранение ----------------------------------------------
    def _load(self) -> None:
        try:
            raw = json.loads(Path(self.path).read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                raise ValueError("history.json должен быть объектом")
        except FileNotFoundError:
            return
        except Exception as e:
            log.warning("Не удалось прочитать %s: %s", self.path, e)
            return
        self.total_seconds = _num(raw.get("total_seconds"))
        days = raw.get("days")
        if isinstance(days, dict):
            self.days = {str(k)[:10]: _num(v) for k, v in days.items() if _num(v) > 0}
        hours = raw.get("hours")
        if isinstance(hours, list) and len(hours) == 24:
            self.hours = [_int(h) for h in hours]
        apps = raw.get("apps")
        if isinstance(apps, dict):
            self.apps = Counter({str(k)[:80]: _int(v) for k, v in apps.items()})
        for item in raw.get("tracks") or []:
            if not isinstance(item, dict):
                continue
            key = _text(item.get("key"), 32)
            if key:
                self.tracks[key] = TrackCard(
                    artist=_text(item.get("artist"), 120),
                    title=_text(item.get("title"), 120),
                    link=_text(item.get("link"), 300),
                    plays=_int(item.get("plays")),
                    seconds=_num(item.get("seconds")),
                    first_seen=_num(item.get("first_seen")),
                    last_played=_num(item.get("last_played")),
                )
        for item in raw.get("plays") or []:
            if not isinstance(item, dict):
                continue
            self.plays.append(PlayEvent(
                key=_text(item.get("key"), 32),
                artist=_text(item.get("artist"), 120),
                title=_text(item.get("title"), 120),
                when=_num(item.get("when")),
                seconds=_num(item.get("seconds")),
                app_id=_text(item.get("app_id"), 80),
            ))
        self.plays.sort(key=lambda p: p.when)
        self._trim()

    def _trim(self) -> None:
        if len(self.plays) > MAX_PLAYS:
            del self.plays[:-MAX_PLAYS]
        if len(self.tracks) > MAX_TRACKS:
            keep = sorted(self.tracks.values(), key=lambda c: (c.last_played, c.plays), reverse=True)
            dropped = set(self.tracks) - {track_key(c.artist, c.title) for c in keep[:MAX_TRACKS]}
            for key in dropped:
                self.tracks.pop(key, None)

    def flush(self, force: bool = False) -> None:
        """Записывает на диск, если были изменения (не чаще раза в FLUSH_SECONDS, если не force)."""
        with self._lock:
            if not self._dirty or self.path is None:
                return
            now = time.time()
            if not force and now - self._last_flush < FLUSH_SECONDS:
                return
            self._last_flush = now
            payload = {
                "version": 1,
                "total_seconds": round(self.total_seconds, 1),
                "days": {d: round(s, 1) for d, s in self.days.items()},
                "hours": self.hours,
                "apps": dict(self.apps.most_common(30)),
                "tracks": [dict(asdict(c), key=k) for k, c in
                           sorted(self.tracks.items(), key=lambda kv: kv[1].last_played, reverse=True)],
                "plays": [asdict(p) for p in self.plays[-MAX_PLAYS:]],
            }
        try:
            path = Path(self.path)
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, path)
        except OSError as e:
            log.warning("Не удалось сохранить статистику: %s", e)
            return
        with self._lock:
            self._dirty = False

    # -- запись ---------------------------------------------------------------
    def note_track(self, artist: str, title: str, app_id: str = "", link: str = "") -> None:
        """Новый трек начал играть: фиксируем факт переключения."""
        if not (artist or title):
            return
        key = track_key(artist, title)
        now = time.time()
        with self._lock:
            card = self.tracks.get(key)
            if card is None:
                card = self.tracks[key] = TrackCard(artist=artist[:120], title=title[:120])
                card.first_seen = now
            card.plays += 1
            card.last_played = now
            if link and not card.link:
                card.link = link[:300]
            if app_id:
                self.apps[app_id[:80]] += 1
            self.hours[time.localtime(now).tm_hour] += 1
            self.plays.append(PlayEvent(key=key, artist=card.artist, title=card.title, when=now, app_id=app_id[:80]))
            self._dirty = True
            self._trim()

    def note_link(self, artist: str, title: str, link: str) -> None:
        if not link:
            return
        with self._lock:
            card = self.tracks.get(track_key(artist, title))
            if card is not None and not card.link:
                card.link = link[:300]
                self._dirty = True

    def add_seconds(self, artist: str, title: str, seconds: float) -> None:
        """Прибавляет послушанные секунды треку и в общую копилку (и по дням)."""
        seconds = _num(seconds)
        if seconds <= 0 or seconds > 3 * 3600 or not (artist or title):
            return
        now = time.time()
        day = time.strftime("%Y-%m-%d", time.localtime(now))
        key = track_key(artist, title)
        with self._lock:
            self.total_seconds += seconds
            self.days[day] = self.days.get(day, 0.0) + seconds
            card = self.tracks.get(key)
            if card is not None:
                card.seconds += seconds
            for event in reversed(self.plays):     # последнее переключение этого трека
                if event.key == key and event.seconds == 0.0:
                    event.seconds = seconds
                    break
            self._dirty = True

    # -- чтение для отчётов -----------------------------------------------------
    def snapshot(self) -> dict:
        with self._lock:
            return {
                "total_seconds": self.total_seconds,
                "days": dict(self.days),
                "hours": list(self.hours),
                "apps": dict(self.apps),
                "tracks": {k: asdict(c) for k, c in self.tracks.items()},
                "plays": [asdict(p) for p in self.plays],
            }


# ---------------------------------------------------------------------------
# Отчёт: чистая функция, легко тестировать
# ---------------------------------------------------------------------------
def _hhmm(seconds: float) -> str:
    total = int(round(seconds))
    h, m = divmod(total // 60, 60)
    return f"{h}:{m:02d}" if h else f"{m} мин"


def _label(card: dict) -> str:
    if card.get("artist") and card.get("title"):
        return f"{card['artist']} — {card['title']}"
    return card.get("title") or card.get("artist") or "?"


def build_report(snap: dict, period_days: int = 0, top: int = 5) -> str:
    """Текстовый отчёт. period_days = 0 за всё время, иначе за последние N дней."""
    tracks: dict = snap.get("tracks") or {}
    plays: list = snap.get("plays") or []
    days: dict = snap.get("days") or {}
    hours: list = snap.get("hours") or [0] * 24
    apps: dict = snap.get("apps") or {}

    cutoff = 0.0
    if period_days > 0:
        cutoff = time.time() - period_days * 86400

    in_period = lambda ts: cutoff <= 0 or ts >= cutoff  # noqa: E731

    window_plays = [p for p in plays if in_period(_num(p.get("when")))]
    if cutoff > 0:
        day_seconds = sum(_num(s) for d, s in days.items()
                          if time.mktime(time.strptime(d, "%Y-%m-%d")) >= cutoff)
        window_tracks = {k: c for k, c in tracks.items() if in_period(_num(c.get("last_played")))}
    else:
        day_seconds = _num(snap.get("total_seconds"))
        window_tracks = tracks

    listened = sum(_num(p.get("seconds")) for p in window_plays)
    if day_seconds > 0:
        listened = max(listened, min(day_seconds, listened if listened else day_seconds) or day_seconds)
        listened = day_seconds if period_days == 0 else max(listened, day_seconds)

    lines: list[str] = []
    scope = "За всё время" if period_days <= 0 else f"За {period_days} дн."
    lines.append(f"{scope}: {_hhmm(listened)} музыки, {len(window_plays)} переключений, "
                 f"{len(window_tracks)} разных треков.")

    # Топ исполнителей (по числу прослушанных секунд, где есть карточка; остальное — по переключениям)
    by_artist: dict[str, list] = {}
    for key, card in window_tracks.items():
        artist = (card.get("artist") or "").strip() or "Без исполнителя"
        entry = by_artist.setdefault(artist, [0.0, 0])
        entry[0] += _num(card.get("seconds"))
        entry[1] += _int(card.get("plays"))
    ranked = sorted(by_artist.items(), key=lambda kv: (kv[1][0], kv[1][1]), reverse=True)
    if ranked:
        lines.append("")
        lines.append("Исполнители:")
        for artist, (secs, cnt) in ranked[:top]:
            tail = _hhmm(secs) if secs > 0 else f"{cnt} раз"
            lines.append(f"  {artist} — {tail}")

    best = sorted(window_tracks.values(),
                  key=lambda c: (_num(c.get("seconds")), _int(c.get("plays"))), reverse=True)
    best = [c for c in best if _num(c.get("seconds")) > 0][:top]
    if best:
        lines.append("")
        lines.append("Треки:")
        for card in best:
            lines.append(f"  {_label(card)} — {_hhmm(_num(card.get('seconds')))}")

    active_hours = [(h, n) for h, n in enumerate(hours) if n]
    if active_hours and period_days <= 0:
        peak = max(active_hours, key=lambda hn: hn[1])[0]
        lines.append("")
        lines.append(f"Чаще всего музыка играет около {peak}:00.")

    if apps and period_days <= 0:
        main_app = max(apps.items(), key=lambda kv: _int(kv[1]))[0]
        lines.append(f"Основной плеер: {main_app}.")

    recent = [p for p in window_plays if p.get("title")][-3:]
    if recent:
        lines.append("")
        lines.append("Недавние:")
        for p in reversed(recent):
            ago = _ago(time.time() - _num(p.get("when")))
            lines.append(f"  {ago} · {(p.get('artist') + ' — ') if p.get('artist') else ''}{p.get('title')}")

    if len(lines) == 1:
        return "Пока ничего не слушал(а) — включите музыку, и здесь появится отчёт."
    return "\n".join(lines)


def _ago(seconds: float) -> str:
    seconds = max(int(seconds), 0)
    if seconds < 90:
        return "только что"
    if seconds < 3600:
        return f"{seconds // 60} мин назад"
    if seconds < 86400:
        return f"{seconds // 3600} ч назад"
    return f"{seconds // 86400} дн назад"
