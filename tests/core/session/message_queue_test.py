"""Order, holds and send now in the operator's message queue."""

from kerkov.core.session.message_queue import MessageQueue


def _texts(queue):
    return [entry.text for entry in queue.entries]


def test_messages_are_taken_in_order_and_commands_wait_for_the_turn_to_end():
    queue = MessageQueue()
    queue.add("first")
    queue.add("/effort high", is_command=True)
    queue.add("second")

    assert queue.take_message().text == "first"
    assert queue.take_message() is None
    assert _texts(queue) == ["/effort high", "second"]
    assert queue.take_next().text == "/effort high"
    assert queue.take_message().text == "second"
    assert queue.take_next() is None


def test_moving_an_entry_to_the_top_passes_a_command():
    queue = MessageQueue()
    queue.add("/clear", is_command=True)
    entry = queue.add("before clearing")

    assert queue.move_to_top(entry.id)

    assert _texts(queue) == ["before clearing", "/clear"]
    assert not queue.send_now_requested.is_set()


def test_actions_on_an_entry_that_left_the_queue_change_nothing():
    changes = []
    queue = MessageQueue(lambda: changes.append(1))
    delivered = queue.add("delivered")
    queue.add("waiting")
    queue.take_next()
    changes.clear()

    assert not queue.move_to_top(delivered.id)
    assert not queue.send_now(delivered.id)
    assert queue.remove(delivered.id) is None

    assert _texts(queue) == ["waiting"]
    assert not queue.send_now_requested.is_set()
    assert changes == []


def test_a_hold_lasts_until_the_operator_sends_again():
    queue = MessageQueue()
    entry = queue.add("held")
    queue.hold()

    assert queue.held
    assert queue.take_next() is None
    # Reordering is not sending.
    queue.move_to_top(entry.id)
    assert queue.held

    queue.add("sent")
    assert not queue.held
    assert queue.take_next().text == "held"


def test_resume_only_releases_a_held_queue_in_the_order_seen():
    queue = MessageQueue()
    first = queue.add("first")
    second = queue.add("second")
    assert not queue.resume(first.id)
    queue.hold()
    assert not queue.resume(second.id) and queue.held
    assert queue.resume(first.id) and queue.ready
    assert not queue.send_now_requested.is_set()
    assert not queue.resume(first.id)
    assert queue.take_next() == first and queue.take_next() == second


def test_send_now_goes_first_releases_a_hold_and_asks_for_the_turn_to_end():
    queue = MessageQueue()
    queue.add("first")
    urgent = queue.add("urgent")
    queue.hold()

    assert queue.send_now(urgent.id)

    assert not queue.held
    assert queue.send_now_requested.is_set()
    assert queue.take_next().text == "urgent"
    # Otherwise it would cancel the request that answers the message.
    assert not queue.send_now_requested.is_set()


def test_send_now_is_forgotten_when_its_entry_is_taken_back_or_held():
    queue = MessageQueue()
    first = queue.add("first")
    second = queue.add("second")

    queue.send_now(second.id)
    assert queue.remove(first.id) == first
    assert queue.send_now_requested.is_set()
    assert queue.remove(second.id) == second
    assert not queue.send_now_requested.is_set()

    queue.send_now(queue.add("third").id)
    queue.hold()
    assert not queue.send_now_requested.is_set()


def test_an_empty_queue_cannot_be_held():
    queue = MessageQueue()
    queue.hold()
    assert not queue.held

    entry = queue.add("only")
    queue.hold()
    queue.discard({entry.id})
    assert not queue.held
    assert len(queue) == 0
