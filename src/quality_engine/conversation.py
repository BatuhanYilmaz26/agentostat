"""Exact checks for multi-turn agents, driven by a scripted user who never invents facts.

A replayed transcript stops making sense once the agent asks something new. ``simulate`` reacts
to the agent instead: it answers questions about facts the scenario lists, otherwise raises the
next request, and stops when nothing is left. No model is involved, so results are repeatable.

Questions are recognised by whole words. Languages written without spaces need their own user.
"""

import re
from collections import Counter
from collections.abc import Awaitable, Callable, Sequence
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from quality_engine.evaluation import normalized_key

UNKNOWN = "I don't have that information."
_SENTENCE_END = re.compile(r"(?<=[.?!\u061f])\s+|\n")
_QUESTION = ("?", "\u061f")  # The second one ends a question in Arabic script.


class _Record(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Turn(_Record):
    """One message. ``sources`` and ``tools`` record what the agent retrieved and completed."""

    role: Literal["user", "assistant"]
    text: str = Field(min_length=1, max_length=8_000)
    sources: tuple[str, ...] = ()
    tools: tuple[str, ...] = Field(default=(), description="Effects confirmed by a receipt")

    @model_validator(mode="after")
    def users_have_no_tools(self) -> Self:
        if not self.text.strip():
            raise ValueError("A turn needs text")
        if self.role == "user" and (self.sources or self.tools):
            raise ValueError("Only the assistant retrieves sources or completes tools")
        return self


class Scenario(_Record):
    """What the user wants, what they can answer, and which effects are correct."""

    id: str = Field(min_length=1, max_length=120)
    requests: tuple[str, ...] = Field(min_length=1, max_length=20)
    facts: dict[str, str] = Field(
        default_factory=dict, description="Phrase the agent would ask about, and the answer"
    )
    effects: tuple[str, ...] = Field(
        default=(), description="Every tool that must complete, once per listed occurrence"
    )

    @model_validator(mode="after")
    def usable(self) -> Self:
        if any(not _words(text) for text in (*self.requests, *self.facts, *self.facts.values())):
            raise ValueError("Requests, fact names and answers need letters or digits")
        return self


class Transcript(_Record):
    scenario: str
    turns: tuple[Turn, ...]
    ended: Literal["complete", "limit"]
    reasked: tuple[str, ...] = Field(default=(), description="Facts requested after being given")


ChatAgent = Callable[[Sequence[Turn]], Awaitable[Turn]]


async def simulate(agent: ChatAgent, scenario: Scenario, *, max_turns: int = 12) -> Transcript:
    """Let ``agent`` talk to the scripted user. ``max_turns`` bounds the assistant's replies."""
    if type(max_turns) is not int or not 1 <= max_turns <= 100:
        raise ValueError("Use between 1 and 100 assistant turns")
    pending = list(scenario.requests)
    turns = [Turn(role="user", text=pending.pop(0))]
    given = {name for name, value in scenario.facts.items() if _mentions(turns[0].text, value)}
    reasked: list[str] = []
    for _ in range(max_turns):
        reply = await agent(tuple(turns))
        if reply.role != "assistant":
            raise ValueError("The agent must return an assistant turn")
        turns.append(reply)
        parts = [part.strip() for part in _SENTENCE_END.split(reply.text)]
        questions = " ".join(part for part in parts if part.endswith(_QUESTION))
        asked = [name for name in scenario.facts if _mentions(questions, name)]
        if asked:
            # Repeating the value back is a confirmation, not a sign of having forgotten it.
            reasked += [
                name
                for name in asked
                if name in given and not _mentions(questions, scenario.facts[name])
            ]
            text = " ".join(scenario.facts[name] for name in asked)
        elif _asks_for_input(questions):
            text = " ".join([UNKNOWN, *pending[:1]])
            pending = pending[1:]
        elif pending:
            text = pending.pop(0)
        else:
            return _transcript(scenario, turns, "complete", reasked)
        given |= {name for name, value in scenario.facts.items() if _mentions(text, value)}
        turns.append(Turn(role="user", text=text))
    return _transcript(scenario, turns, "limit", reasked)


def _transcript(
    scenario: Scenario,
    turns: Sequence[Turn],
    ended: Literal["complete", "limit"],
    reasked: Sequence[str],
) -> Transcript:
    return Transcript(scenario=scenario.id, turns=tuple(turns), ended=ended, reasked=tuple(reasked))


def _mentions(text: str, phrase: str) -> bool:
    """Whole-word match, so the fact ``order`` is not found inside ``reorder``."""
    return f" {_words(phrase)} " in f" {_words(text)} "


def _words(text: str) -> str:
    return " ".join("".join(c if c.isalnum() else " " for c in normalized_key(text)).split())


def _asks_for_input(questions: str) -> bool:
    """A closing pleasantry ends the conversation. Any other question expects an answer."""
    words = _words(questions)
    return bool(words) and not any(p in words for p in ("anything else", "help with anything"))


def check_transcript(scenario: Scenario, transcript: Transcript) -> dict[str, bool]:
    """Outcomes that need no judge. Extra and duplicate effects fail like missing ones."""
    if transcript.scenario != scenario.id:
        raise ValueError("Transcript belongs to another scenario")
    completed = Counter(tool for turn in transcript.turns for tool in turn.tools)
    return {
        "finished": transcript.ended == "complete",
        "remembered": not transcript.reasked,
        "effects": completed == Counter(scenario.effects),
    }
