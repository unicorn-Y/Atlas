from dataclasses import dataclass

import pytest

from atlas.engine.kernel.agent_loop.inbox_batch import compose_inbox_batch


@dataclass(frozen=True)
class Item:
    event_id: str
    lane: str


def test_new_turn_claim_orders_all_next_step_before_one_next_turn_item():
    steps = [Item("s1", "next-step"), Item("s2", "next-step")]
    turns = [Item("t1", "next-turn"), Item("t2", "next-turn")]

    batch = compose_inbox_batch(steps, turns, target="next-turn")

    assert batch == (steps[0], steps[1], turns[0])
    assert steps == [Item("s1", "next-step"), Item("s2", "next-step")]
    assert turns == [Item("t1", "next-turn"), Item("t2", "next-turn")]


def test_step_boundary_never_claims_a_queued_next_turn():
    steps = [Item("s1", "next-step")]
    turns = [Item("t1", "next-turn")]

    assert compose_inbox_batch(steps, turns, target="next-step") == (steps[0],)


@pytest.mark.parametrize("steps,turns", [
    ([Item("same", "next-step")], [Item("same", "next-turn")]),
    ([Item("", "next-step")], []),
    ([Item("wrong-lane", "next-turn")], []),
    ([], [Item("wrong-lane", "next-step")]),
])
def test_invalid_claim_batch_is_rejected(steps, turns):
    with pytest.raises(ValueError):
        compose_inbox_batch(steps, turns, target="next-turn")
