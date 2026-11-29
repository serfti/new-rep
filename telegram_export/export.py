"""
Выгрузка видео (и подписей к ним) из папок Telegram.

Структура результата:
    export/<Папка>/<Чат или канал>/[<Тема форума>/]<id>_<дата>.<ext>
    export/index.csv   — таблица всех сообщений: папка, чат, тема, дата, подпись, файл, ссылка
    export/index.json  — то же самое в JSON

Запуск:
    python export.py --list                 # только показать папки/чаты и сколько в них видео
    python export.py                        # скачать всё
    python export.py --folders "Египет,Турция"
    python export.py --media all            # видео + фото + документы
    python export.py --no-download          # только таблица с подписями, без файлов
"""
import argparse
import asyncio
import csv
import json
import os
import re
import sys
from pathlib import Path

from telethon import TelegramClient, functions, types

MEDIA_FILTERS = {
    "video": [types.InputMessagesFilterVideo()],
    "video+photo": [types.InputMessagesFilterPhotoVideo()],
    "all": [None],
}


def safe(name: str, limit: int = 80) -> str:
    name = re.sub(r'[\\/:*?"<>|\r\n\t]+', " ", str(name or "")).strip(" .")
    return (name or "без_названия")[:limit]


def title_of(obj) -> str:
    t = getattr(obj, "title", None)
    if hasattr(t, "text"):  # TextWithEntities в новых версиях API
        t = t.text
    if t:
        return t
    first = getattr(obj, "first_name", "") or ""
    last = getattr(obj, "last_name", "") or ""
    return (first + " " + last).strip() or str(getattr(obj, "id", "?"))


def link_of(entity, msg_id: int) -> str:
    username = getattr(entity, "username", None)
    if username:
        return f"https://t.me/{username}/{msg_id}"
    if isinstance(entity, types.Channel):
        return f"https://t.me/c/{entity.id}/{msg_id}"
    return ""


def is_wanted(msg, media: str) -> bool:
    if not msg.media or isinstance(msg.media, types.MessageMediaWebPage):
        return False
    if media == "all":
        return True
    if msg.video or (msg.document and (msg.file and (msg.file.mime_type or "").startswith("video/"))):
        return True
    return media == "video+photo" and bool(msg.photo)


async def get_folders(client):
    res = await client(functions.messages.GetDialogFiltersRequest())
    filters = getattr(res, "filters", res)
    out = []
    for f in filters:
        if isinstance(f, types.DialogFilterDefault):
            continue
        peers = list(getattr(f, "pinned_peers", []) or []) + list(getattr(f, "include_peers", []) or [])
        flag_based = any(getattr(f, k, False) for k in ("contacts", "non_contacts", "groups", "broadcasts", "bots"))
        out.append({"title": title_of(f), "peers": peers, "flag_based": flag_based})
    return out


async def get_topics(client, entity):
    """Темы форума (если чат — супергруппа с темами). Иначе [None]."""
    if not getattr(entity, "forum", False):
        return [None]
    topics, offset_id, offset_topic, offset_date = [], 0, 0, None
    while True:
        req_cls = getattr(functions.messages, "GetForumTopicsRequest", None)
        if req_cls is not None:
            req = req_cls(peer=entity, offset_date=offset_date, offset_id=offset_id, offset_topic=offset_topic, limit=100)
        else:  # старые версии Telethon
            req = functions.channels.GetForumTopicsRequest(channel=entity, offset_date=offset_date,
                                                           offset_id=offset_id, offset_topic=offset_topic, limit=100)
        res = await client(req)
        batch = [t for t in res.topics if isinstance(t, types.ForumTopic)]
        topics.extend(batch)
        if len(batch) < 100:
            break
        last = batch[-1]
        offset_topic, offset_id, offset_date = last.id, last.top_message, last.date
    return topics or [None]


async def main():
    ap = argparse.ArgumentParser(description="Выгрузка видео из папок Telegram")
    ap.add_argument("--list", action="store_true", help="только показать структуру и количество, ничего не качать")
    ap.add_argument("--folders", default="", help="через запятую: какие папки выгружать (по умолчанию все)")
    ap.add_argument("--media", choices=list(MEDIA_FILTERS), default="video")
    ap.add_argument("--out", default="export")
    ap.add_argument("--no-download", action="store_true", help="собрать только таблицу с подписями")
    ap.add_argument("--session", default="tg_session")
    args = ap.parse_args()

    api_id = os.environ.get("TG_API_ID") or input("api_id: ").strip()
    api_hash = os.environ.get("TG_API_HASH") or input("api_hash: ").strip()

    client = TelegramClient(args.session, int(api_id), api_hash)
    client.flood_sleep_threshold = 300  # при ограничениях Telegram просто ждём, а не падаем
    await client.start()

    wanted = {w.strip().lower() for w in args.folders.split(",") if w.strip()}
    folders = await get_folders(client)
    if not folders:
        print("Папок в этом аккаунте не найдено.")
        return

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    rows, downloaded = [], {}  # downloaded: (chat_id, msg_id) -> путь, чтобы не качать дважды
    total_files = 0

    for folder in folders:
        if wanted and folder["title"].lower() not in wanted:
            continue
        print(f"\n📁 {folder['title']}  (чатов: {len(folder['peers'])})")
        if folder["flag_based"]:
            print("   ⚠ папка собирается по типам чатов (напр. «все каналы») — учтены только явно добавленные чаты")

        for peer in folder["peers"]:
            try:
                entity = await client.get_entity(peer)
            except Exception as e:
                print(f"   ✗ не удалось открыть чат: {e}")
                continue
            chat_name = title_of(entity)

            for topic in await get_topics(client, entity):
                topic_name = topic.title if topic else ""
                label = f"{chat_name} / {topic_name}" if topic_name else chat_name
                reply_to = topic.id if topic else None

                if args.list:
                    n = 0
                    for flt in MEDIA_FILTERS[args.media]:
                        r = await client.get_messages(entity, limit=0, filter=flt, reply_to=reply_to)
                        n += r.total
                    print(f"   • {label}: {n}")
                    continue

                # Собираем все сообщения: подписи к альбомам бывают только у одного сообщения группы
                msgs = [m async for m in client.iter_messages(entity, reply_to=reply_to)]
                album_caption = {}
                for m in msgs:
                    if m.grouped_id and m.message:
                        album_caption.setdefault(m.grouped_id, m.message)

                target = out / safe(folder["title"]) / safe(chat_name)
                if topic_name:
                    target = target / safe(topic_name)

                count = 0
                for m in reversed(msgs):  # от старых к новым
                    caption = m.message or album_caption.get(m.grouped_id, "")
                    has_media = is_wanted(m, args.media)
                    if not has_media and not caption:
                        continue
                    path = ""
                    if has_media and not args.no_download:
                        key = (entity.id, m.id)
                        if key in downloaded:
                            path = downloaded[key]
                        else:
                            target.mkdir(parents=True, exist_ok=True)
                            ext = (m.file.ext if m.file else "") or ""
                            fname = target / f"{m.id}_{m.date:%Y-%m-%d}{ext}"
                            if not fname.exists():
                                print(f"   ⬇ {label}: {fname.name} ({(m.file.size or 0) / 1e6:.1f} МБ)")
                                tmp = fname.with_name(fname.name + ".part")  # недокачанный файл не примется за готовый
                                await client.download_media(m, file=str(tmp))
                                tmp.replace(fname)
                            path = str(fname.relative_to(out))
                            downloaded[key] = path
                            total_files += 1
                    if has_media:
                        count += 1
                    rows.append({
                        "folder": folder["title"],
                        "chat": chat_name,
                        "topic": topic_name,
                        "message_id": m.id,
                        "date": m.date.strftime("%Y-%m-%d %H:%M"),
                        "type": ("video" if m.video else "photo" if m.photo else "file") if has_media else "text",
                        "caption": caption,
                        "file": path,
                        "size_mb": round((m.file.size or 0) / 1e6, 1) if has_media and m.file else "",
                        "duration_s": getattr(m.file, "duration", "") if has_media and m.file else "",
                        "link": link_of(entity, m.id),
                    })
                print(f"   ✓ {label}: медиа {count}")

    if not args.list:
        with open(out / "index.csv", "w", newline="", encoding="utf-8-sig") as f:  # utf-8-sig — чтобы Excel открыл кириллицу
            w = csv.DictWriter(f, fieldnames=list(rows[0].keys()) if rows else ["folder"])
            w.writeheader()
            w.writerows(rows)
        with open(out / "index.json", "w", encoding="utf-8") as f:
            json.dump(rows, f, ensure_ascii=False, indent=2)
        print(f"\nГотово: записей {len(rows)}, файлов {total_files}. Таблица: {out / 'index.csv'}")

    await client.disconnect()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        sys.exit("\nОстановлено. Повторный запуск продолжит с места остановки (скачанные файлы пропускаются).")
