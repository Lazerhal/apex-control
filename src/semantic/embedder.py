"""Text into vectors, with qwen3-embedding:0.6b on this PC's GPU ("embed" in infra/litellm).

Two texts about the same thing get vectors that point the same way, whatever words they use. Every
call goes through the GPU broker and is logged in model_runs without its text (src/llm.py).
"""
from src import gpu_broker
from src.llm import EmbeddingModel

DIMENSIONS = 1024  # what the model gives
# How long a call may wait for its turn on the GPU, in seconds. A search that takes longer is no
# use to whoever waits on it; the index leaves the rest for its next run
SEARCH_WAIT, INDEX_WAIT = 30, 300

MAX_CHARS = 2_000   # of one piece: a few paragraphs, well inside the model's context (config.yaml)
MAX_PIECES = 20     # of one item. What is past them is not searched

# The model is trained to get a question with one line that says what it is for, and the texts it
# is compared with without one
QUESTION = ("Instruct: Given a search in a register of software projects, find the entries about "
            "the same thing\nQuery:{}")


def pieces(body: str) -> list[str]:
    """The text cut into at most MAX_PIECES of at most MAX_CHARS, at the end of a paragraph, a
    line, a sentence or a word where there is one in the second half of a piece."""
    found, rest = [], body.strip()
    while rest and len(found) < MAX_PIECES:
        cut = len(rest)
        if cut > MAX_CHARS:
            cut = MAX_CHARS
            for end in ("\n\n", "\n", ". ", " "):
                at = rest.rfind(end, MAX_CHARS // 2, MAX_CHARS)
                if at != -1:
                    cut = at + len(end)
                    break
        found.append(rest[:cut].strip())
        rest = rest[cut:].strip()
    return found or [""]


def worded(title: str, piece: str) -> str:
    """What the model gets for a piece: with the title, so that a later piece says what it is of."""
    return piece if piece.startswith(title) else f"{title}\n\n{piece}".strip()


class Embedder:
    def __init__(self, llm: EmbeddingModel):
        self.llm = llm

    @classmethod
    def for_search(cls, settings) -> "Embedder":
        """Someone waits on the answer."""
        return cls(EmbeddingModel("embed", settings.litellm_apex_key,
                                  gpu_kind=gpu_broker.INTERACTIVE, gpu_wait=SEARCH_WAIT))

    @classmethod
    def for_index(cls, settings) -> "Embedder":
        """Batch work, which stops while a /gpu hold is on."""
        return cls(EmbeddingModel("embed", settings.litellm_apex_key, gpu_kind=gpu_broker.BATCH,
                                  gpu_wait=INDEX_WAIT, gpu_stop_on_hold=True))

    @property
    def model(self) -> str:
        """Vectors of different models can't be compared: each is stored with its model's name."""
        return self.llm.model

    async def question(self, question: str) -> list[float]:
        """For what someone typed in a search."""
        (vector,) = await self.llm.embed([QUESTION.format(question)], DIMENSIONS,
                                         task_type="semantic.search")
        return vector

    async def texts(self, texts: list[str]) -> list[list[float]]:
        """For the pieces of items, as worded() gives them."""
        return await self.llm.embed(texts, DIMENSIONS, task_type="semantic.index")

    async def item(self, title: str, body: str) -> list[float]:
        """For an item that is not saved yet, such as a finding about to be made: its first piece."""
        (vector,) = await self.texts([worded(title.strip(), pieces(body)[0])])
        return vector
