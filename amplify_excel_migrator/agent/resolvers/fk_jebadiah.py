"""Foreign-key decisions from a local Jebadiah model served by Ollama.

The Qwen chat framing is hard-coded so that `transformers` is not a dependency. It matches the model's own
tokenizer template with thinking off, and a golden test pins it. The prompt format and the temperature come
from Frontier Infra's Jebadiah and its AINode prompt (Apache-2.0).
"""

import json
import logging
import math
from typing import Any, Callable, Dict, List, Optional

import requests

from amplify_excel_migrator.agent.resolvers.fk import FkResolution, FkResolverBase

SAME_PERSON_QUESTION = (
    "The cell and the existing record name the same person or place, and differ only by a spelling variant, "
    "a typo, transliteration, a missing or added title, or punctuation."
)
# noul (yes/no) entry of the model card's temperatures.json
NOUL_TEMPERATURE = 1.3319
DEFAULT_MODEL = "hf.co/frontier-infra/jebadiah-4b-v2-GGUF:Q8_0"
DEFAULT_URL = "http://localhost:11434"

logger = logging.getLogger(__name__)

_PROMPT = (
    "<|im_start|>system\nYou are a decision function. Answer with the single letter of the best option and "
    "nothing else.<|im_end|>\n<|im_start|>user\nSTATE:\n{state}\n\nQUESTION: {question}\n\n"
    "OPTIONS:\nA. true: yes\nB. false: no\n\nAnswer with the label of one option and nothing else.<|im_end|>\n"
    "<|im_start|>assistant\n<think>\n\n</think>\n\n"
)


class JebadiahUnavailable(Exception):
    """Ollama could not answer."""


def build_prompt(cell: Any, record: str) -> str:
    state = json.dumps(
        {"cell": cell, "existing record": record},
        separators=(",", ":"),
        sort_keys=True,
        ensure_ascii=False,
        default=str,
    )
    return _PROMPT.format(state=state, question=SAME_PERSON_QUESTION)


class JebadiahClient:
    def __init__(
        self,
        model: str = DEFAULT_MODEL,
        base_url: str = DEFAULT_URL,
        # a first load from disk after a restart can take close to a minute
        timeout: float = 300.0,
        post: Callable[..., Any] = requests.post,
    ):
        self.model = model
        # the OpenAI-compatible URL is easy to pass by mistake, and /api/show under it answers 404
        self.base_url = base_url.rstrip("/").removesuffix("/v1")
        self._timeout = timeout
        self._post = post

    def yes_probability(self, cell: Any, record: str) -> float:
        body = {
            "model": self.model,
            "prompt": build_prompt(cell, record),
            "raw": True,
            "stream": False,
            "think": False,
            "logprobs": True,
            "top_logprobs": 20,
            "options": {"num_predict": 1, "temperature": 0},
        }
        try:
            reply = self._post(f"{self.base_url}/api/generate", json=body, timeout=self._timeout)
            reply.raise_for_status()
            logprobs: dict = {}
            for entry in reply.json()["logprobs"][0]["top_logprobs"]:
                logprobs.setdefault(entry["token"], entry["logprob"])
            if "A" not in logprobs and "B" not in logprobs:
                raise JebadiahUnavailable("Ollama's reply has neither answer label.")
            floor = min(logprobs.values())
            yes, no = logprobs.get("A", floor), logprobs.get("B", floor)
            top = max(yes, no)
            yes_weight, no_weight = (math.exp((value - top) / NOUL_TEMPERATURE) for value in (yes, no))
        except (requests.RequestException, ValueError, KeyError, IndexError, TypeError) as error:
            raise JebadiahUnavailable(f"Ollama could not answer: {error!r}") from error
        return yes_weight / (yes_weight + no_weight)

    def check(self) -> None:
        try:
            reply = self._post(f"{self.base_url}/api/show", json={"model": self.model}, timeout=self._timeout)
        except requests.RequestException as error:
            raise JebadiahUnavailable(f"Cannot reach Ollama at {self.base_url}: {error}") from error
        if reply.status_code == 404:
            raise JebadiahUnavailable(f"Model not found in Ollama. Run: ollama pull {self.model}")
        if reply.status_code >= 400:
            raise JebadiahUnavailable(f"Ollama at {self.base_url} answered /api/show with {reply.status_code}.")


class JebadiahFkResolver(FkResolverBase):
    """Maps to the candidate judged most likely the same, or creates when none reaches the threshold."""

    def __init__(self, client: Optional[JebadiahClient] = None, map_threshold: float = 0.5, top_n: int = 3):
        if not 0 <= map_threshold <= 1:
            raise ValueError("map_threshold must be between 0 and 1.")
        if top_n < 1:
            raise ValueError("top_n must be at least 1.")
        super().__init__()
        self.client = client or JebadiahClient()
        self._map_threshold = map_threshold
        self._top_n = top_n

    def _ask(
        self, sheet_name: str, column: str, bad_value: Any, closest_existing: List[Dict[str, Any]]
    ) -> Optional[FkResolution]:
        best_name: Optional[str] = None
        best_probability = 0.0
        for candidate in closest_existing[: self._top_n]:
            try:
                probability = self.client.yes_probability(bad_value, candidate["name"])
            except JebadiahUnavailable as error:
                logger.warning(f"No answer from {self.client.model} at {self.client.base_url}: {error}")
                return None
            if best_name is None or probability > best_probability:
                best_name, best_probability = candidate["name"], probability
        if best_name is None:
            return None
        if best_probability >= self._map_threshold:
            return FkResolution("map", best_name)
        return FkResolution("create", None)
