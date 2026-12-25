"""Search in the runbooks: in the Bedrock Knowledge Base when hosted, or in the local files."""

from __future__ import annotations

import math
import re
from collections import Counter
from pathlib import Path
from typing import Any, Protocol

FOLDER = Path(__file__).resolve().parent.parent / "runbooks"
MAX_TEXT = 3_000

_FILLER = {
    "a", "an", "and", "are", "as", "at", "be", "but", "by", "can", "do", "does", "for", "from", "has", "have", "how", "if",
    "in", "is", "it", "its", "of", "on", "or", "our", "so", "that", "the", "then", "this", "to", "we", "what", "when",
    "with",
}


class Runbooks(Protocol):
    def search(self, query: str, count: int) -> list[dict[str, Any]]:
        """The best matching passages, best first, each with "runbook" (file name) and "text"."""
        ...


class LocalRunbooks:
    """Ranks the sections of the local files by the words they share with the query (BM25)."""

    def __init__(self, folder: Path = FOLDER):
        self._sections = []
        for path in sorted(folder.glob("*.md")):
            title, *sections = re.split(r"^## ", path.read_text(encoding="utf-8"), flags=re.MULTILINE)
            heading = title.strip()
            for section in sections:
                self._sections.append({"runbook": path.name, "text": f"{heading}\n\n## {section.strip()}"})
        self._words = [Counter(_words(section["text"])) for section in self._sections]
        self._average = sum(words.total() for words in self._words) / len(self._words)

    def search(self, query, count):
        scores = [self._score(set(_words(query)), words) for words in self._words]
        ranked = sorted(zip(scores, range(len(scores)), strict=True), key=lambda item: (-item[0], item[1]))
        return [self._sections[index] for score, index in ranked[:count] if score > 0]

    def _score(self, query: set[str], words: Counter[str]) -> float:
        total = 0.0
        for word in query & words.keys():
            sections = sum(word in other for other in self._words)
            rarity = math.log(1 + (len(self._words) - sections + 0.5) / (sections + 0.5))
            total += rarity * words[word] * 2.2 / (words[word] + 1.2 * (0.25 + 0.75 * words.total() / self._average))
        return total


class KnowledgeBaseRunbooks:
    def __init__(self, client, knowledge_base_id: str):
        """The client is a boto3 client for bedrock-agent-runtime."""
        self._client, self._id = client, knowledge_base_id

    def search(self, query, count):
        results = self._client.retrieve(
            knowledgeBaseId=self._id,
            retrievalQuery={"text": query[:1_000]},
            retrievalConfiguration={"managedSearchConfiguration": {"numberOfResults": count}},
        )["retrievalResults"]
        return [{"runbook": _file_name(result), "text": result["content"].get("text", "")[:MAX_TEXT]} for result in results]


def _file_name(result: dict) -> str:
    uri = result.get("location", {}).get("s3Location", {}).get("uri") or str(result.get("metadata", {}))
    match = re.search(r"([\w-]+\.md)\b", uri)
    return match[1] if match else "unknown"


def _words(text: str) -> list[str]:
    words = (word for word in re.findall(r"[a-z0-9]+", text.lower()) if word not in _FILLER)
    return [re.sub(r"(?<=\w{3})(ing|ed|es|s|e)$", "", word) for word in words]
