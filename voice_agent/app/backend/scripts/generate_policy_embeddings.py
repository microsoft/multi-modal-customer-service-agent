"""Offline utility to re-embed policy JSON files with versioned generation metadata."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from config import DATA_DIR, Settings
from search import compute_content_sha256
from utility import create_async_openai_client


async def regenerate_policy_file(path: Path, settings: Settings) -> None:
    with open(path, "r", encoding="utf-8") as fh:
        raw = json.load(fh)
    items = raw["items"] if isinstance(raw, dict) and "items" in raw else list(raw)

    client = create_async_openai_client(settings)
    try:
        texts = [str(item.get("policy_text", "")).replace("\n", " ") for item in items]
        vectors: list[list[float]] = []
        batch_size = 32
        for start in range(0, len(texts), batch_size):
            resp = await client.embeddings.create(
                model=settings.embedding_deployment,
                input=texts[start : start + batch_size],
            )
            vectors.extend(entry.embedding for entry in resp.data)
    finally:
        await client.close()

    for item, vec in zip(items, vectors):
        item["policy_text_embedding"] = vec

    output = {
        "generation": {
            "embedding_model": settings.embedding_deployment,
            "dimensions": len(vectors[0]) if vectors else 0,
            "content_sha256": compute_content_sha256(items),
        },
        "items": items,
    }
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        json.dump(output, fh, indent=2)
    print(f"Updated {path} -> model={settings.embedding_deployment}, items={len(items)}, dims={output['generation']['dimensions']}")


async def main() -> None:
    settings = Settings.from_env()
    for filename in ("flight_policy.json", "hotel_policy.json"):
        target = DATA_DIR / filename
        if target.exists():
            await regenerate_policy_file(target, settings)


if __name__ == "__main__":
    asyncio.run(main())
