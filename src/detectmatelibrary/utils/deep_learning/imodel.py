
from abc import ABC, abstractmethod

# Event id that fills a window before its session's first event. -1 is taken: a log that matches
# no template. Kept here, away from the JAX code, so the detector bases import without JAX.
PAD = -2


class DeepModel(ABC):
    def __init__(self) -> None:
        pass

    @abstractmethod
    def check_anomaly(self, seq: tuple[int, ...], top_k: int) -> bool:
        pass

    @abstractmethod
    def train(self, seqs: list[tuple[int, ...]], var_per: float) -> dict[str, int | float]:
        pass

    @abstractmethod
    def finetune(self, seqs: list[tuple[int, ...]], var_per: float, epochs: int = 2) -> None:
        pass
