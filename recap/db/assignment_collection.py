"""Slot-keyed storage whose SQLAlchemy collection members are assignment rows."""

from collections.abc import MutableMapping, MutableSequence

from sqlalchemy.orm.collections import collection

_MISSING = object()


class AssignmentGroup(MutableSequence):
    """A live slot selection; edits go through the owning ORM collection."""

    def __init__(self, owner, slot):
        self._owner = owner
        self._orm_bound = getattr(owner, "_sa_adapter", None) is not None
        self.slot = slot
        self._rows = []
        self._members = set()

    def _attach(self, row, index=None):
        if row in self._members:
            return
        self._rows.insert(len(self._rows) if index is None else index, row)
        self._members.add(row)

    def _detach(self, row):
        self._rows.remove(row)
        self._members.discard(row)

    def __len__(self):
        return len(self._rows)

    def __getitem__(self, index):
        return self._rows[index]

    def __delitem__(self, index):
        self._validate_owner()
        rows = self._rows[index] if isinstance(index, slice) else [self._rows[index]]
        for row in list(rows):
            self._owner.remove(row)

    def __setitem__(self, index, value):
        rows = list(self._rows)
        rows[index] = value
        self._replace(rows)

    def _replace(self, rows):
        self._validate_owner()
        for row in rows:
            self._validate(row)
        rows = list(dict.fromkeys(rows))
        wanted = set(rows)
        current = set(self._members)
        for row in list(self._rows):
            if row not in wanted:
                self._owner.remove(row)
        for row in rows:
            if row not in current:
                self._owner.add(row, group=self)
        self._rows[:] = rows

    def reverse(self):
        self._validate_owner()
        self._rows.reverse()

    def _validate_owner(self):
        adapter = getattr(self._owner, "_sa_adapter", None)
        if self._orm_bound and (adapter is None or adapter.invalidated):
            raise ValueError("Assignment group is detached from its ORM relationship")
        current = self._owner.get(self.slot)
        if current is not None and current is not self:
            raise ValueError("Assignment group has been replaced")

    def _validate(self, row):
        self._validate_owner()
        if row.resource_slot is not self.slot:
            raise ValueError("Assignment does not belong to this slot")

    def insert(self, index, row):
        self._validate(row)
        self._owner.add(row, index=index, group=self)

    def extend(self, rows):
        self._validate_owner()
        super().extend(rows)

    def clear(self):
        self._validate_owner()
        super().clear()

    def pop(self, index=-1):
        self._validate_owner()
        return super().pop(index)

    def remove(self, row):
        self._validate_owner()
        super().remove(row)

    def __eq__(self, other):
        return (
            list(self) == list(other)
            if isinstance(other, MutableSequence | list)
            else NotImplemented
        )


class AssignmentCollection(MutableMapping):
    """ResourceSlot -> live collections, instrumented at individual-row granularity.

    Dictionary iteration exposes slots. SQLAlchemy's explicit iterator exposes
    rows from those stored groups, not a separate flat list. Empty groups are
    removed. UUID lookup indexes persisted slots and resolves initially transient
    keys once their database-generated identifiers are available.
    """

    __emulates__ = dict

    def __init__(self):
        self._groups = {}
        self._slots_by_id = {}
        self._pending_slots = set()

    def __getitem__(self, slot):
        return self._groups[slot]

    def __iter__(self):
        return iter(self._groups)

    def __len__(self):
        return len(self._groups)

    @collection.internally_instrumented
    def __setitem__(self, slot, rows):
        rows = list(rows)
        if any(row.resource_slot is not slot for row in rows):
            raise ValueError("Assignment does not belong to this slot")
        group = self.get(slot, AssignmentGroup(self, slot))
        group._replace(rows)

    @collection.internally_instrumented
    def __delitem__(self, slot):
        for row in list(self[slot]):
            self.remove(row)

    @collection.appender
    def add(self, row, index=None, group=None):
        slot = row.resource_slot
        if slot not in self._groups:
            self._groups[slot] = (
                group if group is not None else AssignmentGroup(self, slot)
            )
            if slot.id is None:
                self._pending_slots.add(slot)
            else:
                self._slots_by_id[slot.id] = slot
        self._groups[slot]._attach(row, index=index)

    @collection.remover
    def remove(self, row):
        slot = row.resource_slot
        group = self._groups[slot]
        group._detach(row)
        if not group:
            del self._groups[slot]
            self._pending_slots.discard(slot)
            self._slots_by_id.pop(slot.id, None)

    @collection.iterator
    def rows(self):
        return (row for group in self._groups.values() for row in group)

    def for_slot_id(self, slot_id):
        slot = self._slots_by_id.get(slot_id)
        if slot is None:
            for pending in tuple(self._pending_slots):
                if pending.id is not None:
                    self._slots_by_id[pending.id] = pending
                    self._pending_slots.remove(pending)
            slot = self._slots_by_id.get(slot_id)
        return self.get(slot, ())

    # Suppress dict's canned wrappers: they would emit group objects, not rows.
    @collection.internally_instrumented
    def clear(self):
        super().clear()

    @collection.internally_instrumented
    def pop(self, slot, default=_MISSING):
        if slot not in self:
            if default is _MISSING:
                raise KeyError(slot)
            return default
        rows = list(self[slot])
        del self[slot]
        return rows

    @collection.internally_instrumented
    def popitem(self):
        try:
            slot = next(iter(self))
        except StopIteration:
            raise KeyError("Assignment collection is empty") from None
        return slot, self.pop(slot)

    @collection.internally_instrumented
    def update(self, *args, **kwargs):
        super().update(*args, **kwargs)

    @collection.internally_instrumented
    def setdefault(self, slot, default=()):
        if slot not in self:
            self[slot] = default
        return self.get(slot, AssignmentGroup(self, slot))


def flatten_assignment_groups(target, values, initiator, *, keys):
    """Adapt bulk relationship replacement using SQLAlchemy's supported event."""
    rows = []
    for index, value in enumerate(values):
        group = value if isinstance(value, AssignmentGroup | list | tuple) else [value]
        if keys is not None and any(
            row.resource_slot is not keys[index] for row in group
        ):
            raise ValueError("Assignment does not belong to this slot")
        rows.extend(group)
    values[:] = rows
