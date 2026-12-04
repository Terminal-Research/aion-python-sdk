"""A framework reply whose content has already streamed to the client."""

from dataclasses import dataclass

from a2a.types import Message, Role, Task


@dataclass(frozen=True)
class StateMessage:
    """Record the reply a node saved, in its position among the messages of that write.

    A sibling message can already have reached the task through a live status
    update. The same reply can also have delivered a file under its ID. Both
    cases keep the original position and the contents the node actually saved.
    """

    message: Message
    following_ids: tuple[str, ...] = ()

    def for_storage(
        self, stored: Task | None, message: Message, prior_ids: frozenset[str]
    ) -> Task | Message | None:
        """Use the normal message write for an append, or edit an existing position in a copy of the task."""
        if stored is None:
            return message
        entries = list(stored.history)
        if stored.status.HasField("message"):
            entries.append(stored.status.message)
        matches = [i for i, entry in enumerate(entries) if entry.message_id == message.message_id]
        if matches:
            if any(entries[i].role != Role.ROLE_AGENT for i in matches) or all(entries[i] == message for i in matches):
                return None
            updated = Task()
            updated.CopyFrom(stored)
            for i in matches:
                target = updated.history[i] if i < len(updated.history) else updated.status.message
                target.CopyFrom(message)
            return updated
        following = set(self.following_ids).difference(prior_ids)
        for i, entry in enumerate(entries):
            if entry.role == Role.ROLE_AGENT and entry.message_id in following:
                updated = Task()
                updated.CopyFrom(stored)
                updated.history.insert(i, message)
                return updated
        return message
