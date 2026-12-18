"""Начать новый сериал из файла: python -m app.start_series app/assets/series/otgruzka.json

Файл — JSON: title (название), bible (библия с планом сезона), actors ({slug: {name, role, appearance,
personality, voice}}), необязательно style. Бесплатно: портреты нарисуются перед первой съёмкой.
Запускается один раз на сервере (docker compose exec bot python -m app.start_series …).
"""

import asyncio
import json
import sys
from pathlib import Path

from app.db import SessionLocal
from app.services import studio


async def main(path: Path) -> None:
    data = json.loads(path.read_text(encoding="utf-8"))
    async with SessionLocal() as session:
        answers = await studio.start_series(session, data["title"], data["bible"], data["actors"],
                                            data.get("style", ""))
    print(f"Сериал «{data['title']}» начат.")
    print("\n".join(answers))


if __name__ == "__main__":
    asyncio.run(main(Path(sys.argv[1])))
